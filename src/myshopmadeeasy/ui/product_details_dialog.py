from __future__ import annotations

import json
import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from dataclasses import dataclass

from PyQt6.QtCore import Qt, pyqtSignal, QSize, QTimer, QUrl
from PyQt6.QtGui import QAction, QTextCursor, QDesktopServices, QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QCompleter,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListView,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QHeaderView,
)

from myshopmadeeasy.db.database import ensure_taxonomy_support_objects
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.category_ai import (
    suggest_category_with_ollama,
    suggest_category_with_server_ai,
)
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.settings_store import (
    SETTINGS_KEY_AI_OLLAMA_MODEL,
    SETTINGS_KEY_AI_OLLAMA_URL,
    SETTINGS_KEY_AI_SERVER_API_KEY,
    SETTINGS_KEY_AI_SERVER_MODEL,
    SETTINGS_KEY_AI_SERVER_URL,
    SETTINGS_KEY_CATEGORY_SUGGEST_MODE,
    app_settings,
)
from myshopmadeeasy.ui.thumb_loader import ThumbLoader


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_values(raw: str) -> List[str]:
    """Parse option values from a text field.

    Supports comma/newline/pipe. Dedupe case-insensitive, preserve first casing.
    """
    raw = (raw or "").replace("|", ",").replace("\n", ",")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    out: List[str] = []
    seen = set()
    for p in parts:
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _values_to_text(vals: List[str]) -> str:
    return ", ".join([str(v).strip() for v in (vals or []) if str(v).strip()])


# ---------------------------
# Variants/options reconcile helpers (DB-first)
# ---------------------------


@dataclass
class VariantsReconcileResult:
    applied: bool
    # options that were dropped (e.g. due to max-3 truncation or explicit removal)
    removed_option_names: List[str]
    # option -> count of variants missing a value for that option
    missing_required: Dict[str, int]
    # option -> list of values that were present on variants but not in option values
    unknown_variant_values: Dict[str, List[str]]
    # option -> values that were auto-added to option values
    auto_added_option_values: Dict[str, List[str]]


def reconcile_variants_after_option_change(
    conn,
    *,
    product_id: int,
    desired_options: List[Dict[str, Any]],
    default_value_by_option: Optional[Dict[str, str]] = None,
    auto_add_unknown_values_to_options: bool = True,
    enforce_max_3_options: bool = True,
) -> VariantsReconcileResult:
    """Reconcile product options with variant selected options (PVSO) in a DB-first way.

    This function is designed to be called after editing product_options in the UI, BEFORE
    persisting (or alongside persisting) the final options state.

    Guarantees (when `applied=True`):
    - PVSO contains *no* option names that are not present in the final product options.
    - Each variant has a PVSO entry for each option name, *if* a default value was provided
      for that option in `default_value_by_option`.
    - If a variant has a value for an option that is not in the option's values list, and
      `auto_add_unknown_values_to_options=True`, that value is appended into values_json.

    Notes:
    - Shopify does NOT require that all option value combinations exist as variants.
      It DOES require that each existing variant has a valid value for each option.
    - No variant rows are deleted by this function.
    """

    pid = int(product_id)
    default_value_by_option = default_value_by_option or {}

    # Normalize desired option names and values
    desired_names_lc: List[str] = []
    desired_name_casing: Dict[str, str] = {}
    desired_values_lc: Dict[str, Set[str]] = {}
    desired_values_casing: Dict[str, Dict[str, str]] = {}

    for rec in desired_options or []:
        nm = str(rec.get("name") or "").strip()
        if not nm:
            continue
        nm_lc = nm.lower()
        if nm_lc not in desired_name_casing:
            desired_name_casing[nm_lc] = nm
            desired_names_lc.append(nm_lc)
        vals = rec.get("values") or []
        if not isinstance(vals, list):
            vals = []
        vset = desired_values_lc.setdefault(nm_lc, set())
        casemap = desired_values_casing.setdefault(nm_lc, {})
        for v in vals:
            sv = str(v).strip()
            if not sv:
                continue
            vlc = sv.lower()
            if vlc not in vset:
                vset.add(vlc)
                casemap[vlc] = sv

    # Enforce max 3 options at the *reconcile* layer as a safety net.
    removed_option_names: List[str] = []
    if enforce_max_3_options and len(desired_names_lc) > 3:
        # Keep first 3 in current order
        drop = desired_names_lc[3:]
        desired_names_lc = desired_names_lc[:3]
        for d in drop:
            removed_option_names.append(desired_name_casing.get(d, d))

    # Create set for case-insensitive matching of desired names
    desired_set_lc = set(desired_names_lc)

    # Load current option names from DB (source of truth for what existed before)
    existing_opt_names_lc: Set[str] = set()
    existing_opt_name_casing: Dict[str, str] = {}
    try:
        row = conn.execute(
            "SELECT option1_name, option2_name, option3_name FROM products WHERE id=?",
            (pid,),
        ).fetchone()
        if row:
            for i in range(1, 4):
                nm = row[i - 1]
                s = str(nm or "").strip()
                if not s:
                    continue
                lc = s.lower()
                existing_opt_names_lc.add(lc)
                if lc not in existing_opt_name_casing:
                    existing_opt_name_casing[lc] = s
    except Exception:
        pass

    # Options removed (from DB perspective): delete PVSO for those names.
    removed_from_db = sorted(existing_opt_names_lc - set(desired_names_lc))
    for lc in removed_from_db:
        removed_option_names.append(existing_opt_name_casing.get(lc, lc))

    # Also remove PVSO for explicitly dropped names (max-3) even if not present in product_options yet.
    removed_all_lc = set([n.lower() for n in removed_option_names if n])

    # Load variants (with current option values) for this product
    variant_data: List[Dict[str, Any]] = []
    try:
        rows = conn.execute(
            "SELECT shopify_gid, option1, option2, option3 FROM product_variants WHERE product_id=?",
            (pid,),
        ).fetchall()
        for r in rows:
            variant_data.append(
                {
                    "gid": str(r[0] or ""),
                    "option1": str(r[1] or "").strip(),
                    "option2": str(r[2] or "").strip(),
                    "option3": str(r[3] or "").strip(),
                }
            )
    except Exception:
        variant_data = []

    missing_required: Dict[str, int] = {}
    unknown_variant_values: Dict[str, List[str]] = {}
    auto_added_option_values: Dict[str, List[str]] = {}

    applied_any = False

    try:
        conn.execute("BEGIN")

        # 1) If there are no desired options, clear all option columns in variants table.
        if not desired_names_lc:
            conn.execute(
                "UPDATE product_variants SET option1='', option2='', option3='' WHERE product_id=?",
                (pid,),
            )
            applied_any = True

        # 2) Reconcile each variant
        for v in variant_data:
            vg = v["gid"]
            updated_vals = {}
            v_applied = False

            for i, opt_lc in enumerate(desired_names_lc, start=1):
                if i > 3:
                    break
                opt_name = desired_name_casing.get(opt_lc, opt_lc)
                col = f"option{i}"
                val = v.get(col, "")

                if val:
                    allowed = desired_values_lc.get(opt_lc, set())
                    if allowed and val.lower() not in allowed:
                        unknown_variant_values.setdefault(opt_name, [])
                        if val.lower() not in {
                            x.lower() for x in unknown_variant_values[opt_name]
                        }:
                            unknown_variant_values[opt_name].append(val)
                        if auto_add_unknown_values_to_options:
                            desired_values_lc.setdefault(opt_lc, set()).add(val.lower())
                            desired_values_casing.setdefault(opt_lc, {})[
                                val.lower()
                            ] = val
                            auto_added_option_values.setdefault(opt_name, [])
                            if val.lower() not in {
                                x.lower() for x in auto_added_option_values[opt_name]
                            }:
                                auto_added_option_values[opt_name].append(val)
                else:
                    # Missing value
                    missing_required[opt_name] = missing_required.get(opt_name, 0) + 1
                    default_val = str(
                        default_value_by_option.get(opt_name)
                        or default_value_by_option.get(opt_lc)
                        or ""
                    ).strip()
                    if default_val:
                        updated_vals[col] = default_val
                        v_applied = True
                        if auto_add_unknown_values_to_options:
                            vlc = default_val.lower()
                            if vlc not in desired_values_lc.setdefault(opt_lc, set()):
                                desired_values_lc[opt_lc].add(vlc)
                                desired_values_casing.setdefault(opt_lc, {})[vlc] = (
                                    default_val
                                )
                                auto_added_option_values.setdefault(opt_name, [])
                                if val.lower() not in {
                                    x.lower()
                                    for x in auto_added_option_values[opt_name]
                                }:
                                    auto_added_option_values[opt_name].append(
                                        default_val
                                    )

            if v_applied:
                set_sql = ", ".join([f"{k}=?" for k in updated_vals.keys()])
                params = list(updated_vals.values()) + [vg, pid]
                conn.execute(
                    f"UPDATE product_variants SET {set_sql} WHERE shopify_gid=? AND product_id=?",
                    tuple(params),
                )
                applied_any = True

        conn.commit()
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except:
            pass
        raise

    # 3) Persist option value expansions back into products table (flattened)
    if auto_add_unknown_values_to_options and auto_added_option_values:
        try:
            conn.execute("BEGIN")
            for i, opt_lc in enumerate(desired_names_lc, start=1):
                if i > 3:
                    break
                opt_name = desired_name_casing.get(opt_lc, opt_lc)
                if opt_name in auto_added_option_values:
                    new_vals = sorted(
                        list(desired_values_casing.get(opt_lc, {}).values()),
                        key=lambda x: x.lower(),
                    )
                    col = f"option{i}_values_json"
                    conn.execute(
                        f"UPDATE products SET {col}=? WHERE id=?",
                        (json.dumps(new_vals, ensure_ascii=False), pid),
                    )
            conn.commit()
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except:
                pass

    # Mark product changed columns
    if applied_any:
        try:
            row = conn.execute(
                "SELECT changed_columns FROM products WHERE id=? LIMIT 1", (pid,)
            ).fetchone()
            prev = str(row[0] or "") if row else ""
            cols = [c.strip() for c in prev.split(",") if c.strip()]
            lc = {c.lower() for c in cols}
            for col in ("variants", "options"):
                if col.lower() not in lc:
                    cols.append(col)
                    lc.add(col.lower())
            conn.execute(
                "UPDATE products SET changed=1, changed_columns=?, updated_at=datetime('now') WHERE id=?",
                (",".join(cols), pid),
            )
            conn.commit()
        except Exception:
            pass

    return VariantsReconcileResult(
        applied=applied_any,
        removed_option_names=removed_option_names,
        missing_required=missing_required,
        unknown_variant_values=unknown_variant_values,
        auto_added_option_values=auto_added_option_values,
    )


def _reconcile_placeholder():
    # End of file content to match
    pass


class ProductDetailsDialog(QDialog):
    """Details dialog for a single product (DB-first editor).

    Tabs:
      - Basics (editable)
      - Tags (editable)
      - Metafields (editable)
      - Options (editable)
      - Variants (editable: sku/barcode/price/compare-at)

    Notes:
      - DB-first edits (writes to local sqlite).
      - Shopify push happens later via SyncEngine "Upload changes".
    """

    img_thumb_ready = pyqtSignal(int, object)  # kept for compatibility; not used here
    product_changed = pyqtSignal(int)

    def __init__(
        self,
        db: ProductDatabase,
        product_row: Dict[str, Any],
        shopify_client: ShopifyClient | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.product = product_row
        self.client = shopify_client

        pid = product_row.get("id")
        if pid is None:
            raise ValueError("ProductDetailsDialog requires product_row['id']")
        self.pid = int(pid)
        # UI refresh hook (set by Variants tab)
        self._variants_refresh_cb = None

        self.setWindowTitle(f"Details — {product_row.get('title') or ''}")
        self.resize(960, 680)

        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)

        # Build tabs
        self._build_basics_tab(self.tabs)
        self._build_tags_tab(self.tabs)
        self._build_metafields_tab(self.tabs)
        self._build_options_tab(self.tabs)
        self._build_variants_tab(self.tabs)
        self._build_all_fields_tab(self.tabs)
        self._build_media_tab(self.tabs)

    # ---------------------------
    # Small DB helpers
    # ---------------------------

    def _fetchone(self, sql: str, params: tuple = ()):
        return self.db.conn.execute(sql, params).fetchone()

    def _fetchall_dicts(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        cur = self.db.conn.execute(sql, params)
        cols = [d[0] for d in (cur.description or [])]
        out: List[Dict[str, Any]] = []
        for row in cur.fetchall():
            try:
                out.append({cols[i]: row[i] for i in range(len(cols))})
            except Exception:
                out.append(dict(row))
        return out

    def _mark_product_changed(self, col: str) -> None:
        """Mark the product row as changed and append `col` into products.changed_columns."""
        col = (col or "").strip()
        if not col:
            return
        committed = False
        try:
            row = self.db.conn.execute(
                "SELECT changed_columns FROM products WHERE id=? LIMIT 1",
                (self.pid,),
            ).fetchone()
            prev = str(row[0] or "") if row else ""
            cols = [c.strip() for c in prev.split(",") if c.strip()]
            lc = {c.lower() for c in cols}
            if col.lower() not in lc:
                cols.append(col)
            new_cols = ",".join(cols)
            self.db.conn.execute(
                "UPDATE products SET changed=1, changed_columns=?, updated_at=datetime('now') WHERE id=?",
                (new_cols, self.pid),
            )
            self.db.conn.commit()
            committed = True
        except Exception:
            pass
        if committed:
            self._emit_product_changed()

    def _emit_product_changed(self) -> None:
        try:
            self.product_changed.emit(int(self.pid))
        except Exception:
            pass

    def _refresh_variants_ui(self) -> None:
        """UI-only refresh of the Variants tab (no DB writes)."""
        try:
            cb = getattr(self, "_variants_refresh_cb", None)
            if callable(cb):
                cb()
        except Exception:
            pass

    def _get_shopify_client(self) -> ShopifyClient:
        if self.client is not None:
            return self.client
        self.client = self.db.build_shopify_client_from_db()
        return self.client

    def _has_local_taxonomy_index(self) -> bool:
        try:
            row = self.db.conn.execute(
                """
                SELECT 1
                FROM sqlite_master
                WHERE type='table' AND name='shopify_taxonomy_nodes'
                LIMIT 1
                """
            ).fetchone()
            return bool(row)
        except Exception:
            return False

    def _count_local_taxonomy_nodes(self) -> int:
        if not self._has_local_taxonomy_index():
            return 0
        try:
            row = self.db.conn.execute(
                """
                SELECT COUNT(*)
                  FROM shopify_taxonomy_nodes
                 WHERE COALESCE(active, 1)=1
                """
            ).fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def _ensure_local_taxonomy_index(
        self, *, force: bool = False, interactive: bool = False
    ) -> bool:
        try:
            ensure_taxonomy_support_objects(self.db.conn)
        except Exception:
            pass

        existing_nodes = self._count_local_taxonomy_nodes()
        if existing_nodes > 0 and not force:
            return True

        try:
            client = self._get_shopify_client()
        except Exception as e:
            if interactive and existing_nodes <= 0:
                QMessageBox.warning(
                    self,
                    "Category taxonomy",
                    f"Local taxonomy bootstrap failed before search.\n\n{e}",
                )
            return existing_nodes > 0

        try:
            from myshopmadeeasy.shopify import taxonomy
        except Exception as e:
            if interactive and existing_nodes <= 0:
                QMessageBox.warning(
                    self,
                    "Category taxonomy",
                    f"Taxonomy helpers could not be loaded.\n\n{e}",
                )
            return existing_nodes > 0

        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            taxonomy.set_shopify_config_override(
                shop_url=client.shop_url,
                api_version=client.api_version,
                access_token=client.admin_token,
            )
            taxonomy.auto_update_taxonomy(
                self.db.conn,
                max_age_days=30,
                force=bool(force or existing_nodes <= 0),
            )
        except Exception as e:
            if interactive and existing_nodes <= 0:
                QMessageBox.warning(
                    self,
                    "Category taxonomy",
                    f"Could not build the local Shopify taxonomy index.\n\n{e}",
                )
            return existing_nodes > 0
        finally:
            try:
                taxonomy.clear_shopify_config_override()
            except Exception:
                pass
            QApplication.restoreOverrideCursor()

        return self._count_local_taxonomy_nodes() > 0

    def _build_taxonomy_json_item(
        self,
        *,
        title: str,
        product_type: str,
    ) -> Dict[str, Any]:
        tags_csv = ""
        option_rows: List[Dict[str, Any]] = []
        try:
            row = self.db.conn.execute(
                """
                SELECT tags,
                       option1_name, option1_values_json,
                       option2_name, option2_values_json,
                       option3_name, option3_values_json
                  FROM products
                 WHERE id=?
                 LIMIT 1
                """,
                (self.pid,),
            ).fetchone()
            if row:
                tags_csv = str(row[0] or "")
                for idx in range(1, 4):
                    name = str(row[(idx * 2) - 1] or "").strip()
                    values_raw = str(row[idx * 2] or "").strip()
                    if not name:
                        continue
                    vals: List[str] = []
                    if values_raw:
                        try:
                            parsed = json.loads(values_raw)
                            if isinstance(parsed, list):
                                vals = [
                                    str(v).strip() for v in parsed if str(v).strip()
                                ]
                        except Exception:
                            vals = []
                    option_rows.append({"name": name, "values": vals})
        except Exception:
            pass
        return {
            "title": str(title or "").strip(),
            "vendor": str(self.product.get("vendor") or "").strip(),
            "product_type": str(product_type or "").strip(),
            "tags": [t.strip() for t in tags_csv.split(",") if t.strip()],
            "options": option_rows,
        }

    def _search_local_taxonomy_categories(
        self,
        query_text: str,
        *,
        limit: int = 40,
    ) -> List[Dict[str, Any]]:
        query_s = str(query_text or "").strip()
        if not query_s or not self._has_local_taxonomy_index():
            return []
        tokens = [t.strip() for t in query_s.split() if t.strip()]
        if not tokens:
            tokens = [query_s]
        where_parts: List[str] = []
        params: List[str] = []
        for token in tokens[:8]:
            like = f"%{token}%"
            where_parts.append(
                "(LOWER(n.name) LIKE LOWER(?) OR LOWER(n.path) LIKE LOWER(?))"
            )
            params.extend([like, like])
        sql = f"""
            SELECT n.id, n.name, n.path, COALESCE(n.level, 0) AS level
              FROM shopify_taxonomy_nodes n
             WHERE COALESCE(n.active, 1)=1
               AND ({" AND ".join(where_parts)})
               AND NOT EXISTS (
                   SELECT 1
                     FROM shopify_taxonomy_nodes c
                    WHERE c.parent_id = n.id
                      AND COALESCE(c.active, 1)=1
               )
             ORDER BY
               CASE WHEN LOWER(n.path) = LOWER(?) THEN 0 ELSE 1 END,
               CASE WHEN LOWER(n.name) = LOWER(?) THEN 0 ELSE 1 END,
               level DESC,
               LENGTH(n.path) ASC
             LIMIT ?
        """
        params.extend([query_s, query_s, int(max(1, limit))])
        out: List[Dict[str, Any]] = []
        try:
            rows = self.db.conn.execute(sql, tuple(params)).fetchall()
        except Exception:
            return []
        for row in rows or []:
            out.append(
                {
                    "id": str(row[0] or "").strip(),
                    "name": str(row[1] or "").strip(),
                    "full_name": str(row[2] or row[1] or "").strip(),
                    "level": int(row[3] or 0),
                    "source": "local_taxonomy",
                }
            )
        return out

    def _search_shopify_categories(self, query_text: str) -> List[Dict[str, Any]]:
        local = self._search_local_taxonomy_categories(query_text, limit=40)
        if local:
            return local
        if self._ensure_local_taxonomy_index(interactive=False):
            local = self._search_local_taxonomy_categories(query_text, limit=40)
            if local:
                return local
        client = self._get_shopify_client()
        results = client.search_product_categories(query_text, first=40)
        for rec in results:
            rec["source"] = "shopify_api"
        return results

    def _suggest_shopify_categories(
        self,
        *,
        title: str,
        product_type: str,
    ) -> List[Dict[str, Any]]:
        if (
            not self._has_local_taxonomy_index()
            or self._count_local_taxonomy_nodes() <= 0
        ):
            if not self._ensure_local_taxonomy_index(interactive=False):
                return []
        if self._count_local_taxonomy_nodes() <= 0:
            return []
        try:
            from myshopmadeeasy.shopify.taxonomy_infer import rank_shopify_from_json
        except Exception:
            return []
        json_item = self._build_taxonomy_json_item(
            title=title, product_type=product_type
        )
        try:
            ranked = rank_shopify_from_json(
                self.db.conn,
                json_item=json_item,
                shop_display="",
                top_k=8,
            )
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        for rec in ranked or []:
            out.append(
                {
                    "id": str(rec.get("id") or "").strip(),
                    "name": str(rec.get("name") or "").strip(),
                    "full_name": str(rec.get("path") or rec.get("name") or "").strip(),
                    "level": int(rec.get("level") or 0),
                    "score": float(rec.get("score") or 0.0),
                    "source": "local_infer",
                }
            )
        return out

    def _category_suggest_mode(self) -> str:
        try:
            settings = app_settings()
            return (
                str(
                    settings.value(SETTINGS_KEY_CATEGORY_SUGGEST_MODE, "heuristic")
                    or "heuristic"
                ).strip()
                or "heuristic"
            )
        except Exception:
            return "heuristic"

    def _build_ai_category_candidates(
        self,
        *,
        title: str,
        product_type: str,
        limit: int = 12,
    ) -> List[Dict[str, Any]]:
        by_id: Dict[str, Dict[str, Any]] = {}

        def _add(rows: List[Dict[str, Any]]) -> None:
            for rec in rows or []:
                cid = str(rec.get("id") or "").strip()
                if not cid or cid in by_id:
                    continue
                by_id[cid] = dict(rec)

        _add(self._suggest_shopify_categories(title=title, product_type=product_type))
        for query_text in (
            str(title or "").strip(),
            str(product_type or "").strip(),
            f"{str(title or '').strip()} {str(product_type or '').strip()}".strip(),
        ):
            if not query_text:
                continue
            _add(self._search_local_taxonomy_categories(query_text, limit=limit))
            if len(by_id) >= limit:
                break

        rows = list(by_id.values())
        rows.sort(
            key=lambda rec: (
                0 if str(rec.get("source") or "") == "local_infer" else 1,
                -float(rec.get("score") or 0.0),
                -int(rec.get("level") or 0),
                len(str(rec.get("full_name") or rec.get("name") or "")),
            )
        )
        return rows[:limit]

    def _suggest_shopify_category_choice_ai(
        self,
        *,
        provider: str,
        title: str,
        product_type: str,
        category_edit: QLineEdit,
        category_state: Dict[str, str],
        category_info_label: QLabel | None = None,
    ) -> None:
        candidates = self._build_ai_category_candidates(
            title=title, product_type=product_type, limit=12
        )
        if not candidates:
            QMessageBox.information(
                self,
                "AI category suggestion",
                "No local category shortlist available for AI. Build the local taxonomy first or try a manual search.",
            )
            return

        settings = app_settings()
        product_payload = self._build_taxonomy_json_item(
            title=title, product_type=product_type
        )
        provider_label = "Local AI (Ollama)" if provider == "ai_local" else "Server AI"
        if provider == "ai_local":
            model_name = str(
                settings.value(SETTINGS_KEY_AI_OLLAMA_MODEL, "") or ""
            ).strip()
            endpoint_or_url = str(
                settings.value(SETTINGS_KEY_AI_OLLAMA_URL, "http://localhost:11434")
                or "http://localhost:11434"
            ).strip()
            endpoint_label = "Ollama URL"
        else:
            model_name = str(
                settings.value(SETTINGS_KEY_AI_SERVER_MODEL, "") or ""
            ).strip()
            endpoint_or_url = str(
                settings.value(
                    SETTINGS_KEY_AI_SERVER_URL,
                    "https://api.openai.com/v1/chat/completions",
                )
                or "https://api.openai.com/v1/chat/completions"
            ).strip()
            endpoint_label = "Server endpoint"

        self._show_ai_info_popup(
            title="AI category suggestion",
            text=(
                f"Provider: {provider_label}\n"
                f"Model: {model_name or '—'}\n"
                f"{endpoint_label}: {endpoint_or_url or '—'}\n"
                f"Candidate shortlist: {len(candidates)}\n"
                f"Title: {str(product_payload.get('title') or '').strip() or '—'}\n"
                f"Product type: {str(product_payload.get('product_type') or '').strip() or '—'}"
            ),
        )
        try:
            if provider == "ai_local":
                choice = suggest_category_with_ollama(
                    base_url=endpoint_or_url,
                    model=model_name,
                    product=product_payload,
                    candidates=candidates,
                )
            elif provider == "ai_server":
                choice = suggest_category_with_server_ai(
                    endpoint=endpoint_or_url,
                    api_key=str(
                        settings.value(SETTINGS_KEY_AI_SERVER_API_KEY, "") or ""
                    ).strip(),
                    model=model_name,
                    product=product_payload,
                    candidates=candidates,
                )
            else:
                raise RuntimeError(f"Unsupported AI provider: {provider}")
        except Exception as e:
            QMessageBox.warning(
                self,
                "AI category suggestion",
                f"AI suggestion failed.\n\n{e}\n\nCheck the AI settings in Instellingen > Algemeen.",
            )
            return

        if not choice:
            QMessageBox.information(
                self,
                "AI category suggestion",
                "The AI could not choose a reliable category from the shortlist.",
            )
            return

        choice["source"] = provider
        self._apply_category_choice(
            category_edit=category_edit,
            category_state=category_state,
            category_info_label=category_info_label,
            choice=choice,
        )

    def _apply_category_choice(
        self,
        *,
        category_edit: QLineEdit,
        category_state: Dict[str, str],
        category_info_label: QLabel | None,
        choice: Dict[str, Any],
    ) -> None:
        category_state["name"] = str(
            choice.get("full_name") or choice.get("name") or ""
        ).strip()
        category_state["gid"] = str(choice.get("id") or "").strip()
        category_edit.setText(category_state["name"])
        if category_info_label is not None:
            source = str(choice.get("source") or "").strip()
            score = choice.get("score")
            if source == "local_infer" and score is not None:
                category_info_label.setText(
                    f"Suggested locally (score {float(score):.2f})"
                )
            elif source == "ai_local":
                category_info_label.setText(
                    f"Suggested with local AI ({float(choice.get('confidence') or 0.0):.2f})"
                )
            elif source == "ai_server":
                category_info_label.setText(
                    f"Suggested with server AI ({float(choice.get('confidence') or 0.0):.2f})"
                )
            elif source == "local_taxonomy":
                category_info_label.setText("Picked from local taxonomy index")
            elif source == "shopify_api":
                category_info_label.setText("Picked from Shopify taxonomy search")
            else:
                category_info_label.setText("")

    def _show_ai_info_popup(
        self, *, title: str, text: str, auto_close_ms: int = 4000
    ) -> None:
        try:
            box = QMessageBox(self)
            box.setWindowTitle(str(title or "").strip() or "AI")
            box.setText(str(text or "").strip())
            box.setIcon(QMessageBox.Icon.Information)
            box.setStandardButtons(QMessageBox.StandardButton.NoButton)
            box.setModal(False)
            box.show()
            box.raise_()
            box.activateWindow()
            self._ai_info_popup = box

            def _close_popup() -> None:
                try:
                    if getattr(self, "_ai_info_popup", None) is box:
                        self._ai_info_popup = None
                    box.close()
                except Exception:
                    pass

            QTimer.singleShot(max(1000, int(auto_close_ms or 4000)), _close_popup)
        except Exception:
            pass

    def _choose_shopify_category(
        self,
        *,
        category_edit: QLineEdit,
        category_state: Dict[str, str],
        category_info_label: QLabel | None = None,
    ) -> None:
        query_text, ok = QInputDialog.getText(
            self,
            "Choose category",
            "Search category:",
            text=str(category_edit.text() or "").strip(),
        )
        if not ok:
            return
        query_text = str(query_text or "").strip()
        if not query_text:
            return
        try:
            results = self._search_shopify_categories(query_text)
        except Exception as e:
            QMessageBox.warning(self, "Category", str(e))
            return
        if not results:
            QMessageBox.information(
                self,
                "Category",
                "No categories found for that search.",
            )
            return

        labels = []
        for rec in results:
            label = str(rec.get("full_name") or rec.get("name") or "").strip()
            source = str(rec.get("source") or "").strip()
            if source == "local_taxonomy":
                label = f"{label} [local]"
            elif source == "shopify_api":
                label = f"{label} [shopify]"
            labels.append(label)
        choice, ok = QInputDialog.getItem(
            self,
            "Choose category",
            "Matching categories:",
            labels,
            0,
            False,
        )
        if not ok:
            return
        choice_s = str(choice or "").strip()
        if not choice_s:
            return
        for rec in results:
            label = str(rec.get("full_name") or rec.get("name") or "").strip()
            source = str(rec.get("source") or "").strip()
            decorated = label
            if source == "local_taxonomy":
                decorated = f"{label} [local]"
            elif source == "shopify_api":
                decorated = f"{label} [shopify]"
            if decorated != choice_s:
                continue
            self._apply_category_choice(
                category_edit=category_edit,
                category_state=category_state,
                category_info_label=category_info_label,
                choice=rec,
            )
            return

    def _suggest_shopify_category_choice(
        self,
        *,
        title: str,
        product_type: str,
        category_edit: QLineEdit,
        category_state: Dict[str, str],
        category_info_label: QLabel | None = None,
    ) -> None:
        results = self._suggest_shopify_categories(
            title=title, product_type=product_type
        )
        if not results:
            QMessageBox.information(
                self,
                "Category suggestion",
                "No local taxonomy suggestion available. Populate the local taxonomy index or choose manually.",
            )
            return
        labels = []
        for rec in results:
            labels.append(
                f"{str(rec.get('full_name') or rec.get('name') or '').strip()} "
                f"(score {float(rec.get('score') or 0.0):.2f})"
            )
        choice, ok = QInputDialog.getItem(
            self,
            "Suggested categories",
            "Suggested matches:",
            labels,
            0,
            False,
        )
        if not ok:
            return
        choice_s = str(choice or "").strip()
        if not choice_s:
            return
        for idx, rec in enumerate(results):
            label = (
                f"{str(rec.get('full_name') or rec.get('name') or '').strip()} "
                f"(score {float(rec.get('score') or 0.0):.2f})"
            )
            if label != choice_s:
                continue
            self._apply_category_choice(
                category_edit=category_edit,
                category_state=category_state,
                category_info_label=category_info_label,
                choice=rec,
            )
            return

    def _ensure_media_thumb_loader(self) -> ThumbLoader:
        loader = getattr(self, "_media_thumb_loader", None)
        if loader is not None:
            return loader
        loader = ThumbLoader(self)
        try:
            rows = self.db.conn.execute("PRAGMA database_list").fetchall()
            db_path = ""
            for r in rows:
                if len(r) >= 3 and str(r[1]) == "main":
                    db_path = str(r[2] or "")
                    break
            if db_path:
                ns = hashlib.sha1(
                    db_path.encode("utf-8"), usedforsecurity=False
                ).hexdigest()
                loader.set_namespace(ns)
        except Exception:
            pass
        self._media_thumb_loader = loader
        loader.updated.connect(self._refresh_all_media_thumbs)
        return loader

    def _is_image_media(self, media_type: str | None) -> bool:
        mt = (media_type or "").strip().lower()
        if not mt:
            return True
        return mt == "mediaimage" or "image" in mt

    def _apply_media_thumb_to_item(
        self, item: QTableWidgetItem, url: str | None, media_type: str | None
    ) -> None:
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        item.setData(Qt.ItemDataRole.UserRole, url or "")
        item.setData(Qt.ItemDataRole.UserRole + 1, media_type or "")

        loader = self._ensure_media_thumb_loader()
        if self._is_image_media(media_type) and url:
            pix = loader.get(url, cache_role="all")
            if pix is None:
                loader.request(url, cache_role="all")
                item.setIcon(loader.placeholder_icon(48))
                item.setToolTip("Loading thumbnail…")
            else:
                item.setIcon(QIcon(pix))
                item.setToolTip(url)
        else:
            item.setIcon(loader.placeholder_icon(48))
            item.setToolTip("No thumbnail")

    def _render_media_thumb_item(
        self, url: str | None, media_type: str | None
    ) -> QTableWidgetItem:
        item = QTableWidgetItem("")
        self._apply_media_thumb_to_item(item, url, media_type)
        return item

    def _refresh_all_media_thumbs(self) -> None:
        for table, url_col in (
            (getattr(self, "_media_tbl", None), 3),
            (getattr(self, "_all_media_tbl", None), 2),
            (getattr(self, "_variants_tbl", None), 0),
            (getattr(self, "_variant_media_tbl", None), 2),
        ):
            if table is None:
                continue

            # Guard against deleted widgets / detached tables
            try:
                if table.parent() is None:
                    continue
            except RuntimeError:
                continue

            try:
                self._refresh_thumb_table(table, url_col=url_col, thumb_col=0)
            except RuntimeError:
                continue

    def _refresh_thumb_table(
        self, table: QTableWidget, url_col: int, thumb_col: int = 0
    ) -> None:
        try:
            row_count = table.rowCount()
        except RuntimeError:
            return

        # Prevent itemChanged / internal updates during icon refresh
        try:
            table.blockSignals(True)
            for r in range(row_count):
                try:
                    url = ""
                    media_type = ""

                    # Read URL/media_type from existing thumb item (if present)
                    thumb_item = table.item(r, thumb_col)
                    if thumb_item is not None:
                        try:
                            url = str(thumb_item.data(Qt.ItemDataRole.UserRole) or "")
                        except RuntimeError:
                            url = ""
                        try:
                            media_type = str(
                                thumb_item.data(Qt.ItemDataRole.UserRole + 1) or ""
                            )
                        except RuntimeError:
                            media_type = ""

                    # Fallback: read URL from URL column
                    if not url:
                        url_item = table.item(r, url_col)
                        url = (url_item.text() or "") if url_item else ""

                    # Fallback: read media_type from Type column (assumes Type is directly left of URL)
                    if not media_type:
                        try:
                            type_item = table.item(r, max(0, url_col - 1))
                            media_type = (type_item.text() or "") if type_item else ""
                        except RuntimeError:
                            media_type = ""

                    # Ensure thumb item exists
                    item = table.item(r, thumb_col)
                    if item is None:
                        item = QTableWidgetItem("")
                        table.setItem(r, thumb_col, item)

                    # Apply icon + tooltip to existing item (must be safe internally)
                    try:
                        self._apply_media_thumb_to_item(item, url, media_type)
                    except RuntimeError:
                        # item got deleted mid-update; skip
                        continue

                except RuntimeError:
                    continue

        finally:
            try:
                table.blockSignals(False)
            except Exception:
                pass

    def _on_media_table_clicked(
        self,
        table: QTableWidget,
        row: int,
        col: int,
        *,
        url_col: int,
        thumb_col: int = 0,
    ) -> None:
        if col not in (thumb_col, url_col):
            return
        url = ""
        try:
            thumb_item = table.item(row, thumb_col)
            if thumb_item is not None:
                url = thumb_item.data(Qt.ItemDataRole.UserRole) or ""
        except RuntimeError:
            return
        if not url:
            try:
                url_item = table.item(row, url_col)
                url = (url_item.text() or "") if url_item else ""
            except RuntimeError:
                return
        if not url:
            return
        QDesktopServices.openUrl(QUrl(url))

    # ---------------------------
    # Basics tab
    # ---------------------------

    def _build_basics_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        base = {
            "handle": "",
            "title": "",
            "vendor": "",
            "product_type": "",
            "status": "",
            "seo_title": "",
            "seo_description": "",
            "template_suffix": "",
            "category": "",
            "category_gid": "",
            "body_html": "",
        }

        try:
            product_cols = {
                str(r[1] or "")
                for r in self.db.conn.execute("PRAGMA table_info(products)").fetchall()
            }
            has_category_gid = "category_gid" in product_cols
            rowb = self._fetchone(
                (
                    """
                    SELECT handle, title, vendor, product_type, status,
                           seo_title, seo_description, template_suffix, category, category_gid, body_html, raw_json
                      FROM products
                     WHERE id=?
                     LIMIT 1
                    """
                    if has_category_gid
                    else """
                    SELECT handle, title, vendor, product_type, status,
                           seo_title, seo_description, template_suffix, category, body_html, raw_json
                      FROM products
                     WHERE id=?
                     LIMIT 1
                    """
                ),
                (self.pid,),
            )
            if rowb:
                base["handle"] = rowb[0] or ""
                base["title"] = rowb[1] or ""
                base["vendor"] = rowb[2] or ""
                base["product_type"] = rowb[3] or ""
                base["status"] = rowb[4] or ""
                base["seo_title"] = rowb[5] or ""
                base["seo_description"] = rowb[6] or ""
                base["template_suffix"] = rowb[7] or ""
                base["category"] = rowb[8] or ""
                if has_category_gid:
                    base["category_gid"] = rowb[9] or ""
                    base["body_html"] = rowb[10] or ""
                    raw_json = rowb[11] or ""
                else:
                    base["body_html"] = rowb[9] or ""
                    raw_json = rowb[10] or ""
                if (not base["category_gid"]) and raw_json:
                    try:
                        obj = json.loads(str(raw_json or ""))
                        node = (
                            (
                                (obj.get("productCategory") or {}).get(
                                    "productTaxonomyNode"
                                )
                                or {}
                            )
                            if isinstance(obj, dict)
                            else {}
                        )
                        base["category_gid"] = str(node.get("id") or "").strip()
                    except Exception:
                        pass
        except Exception:
            # fallback to passed row
            base["title"] = str(self.product.get("title") or "")
            base["vendor"] = str(self.product.get("vendor") or "")
            base["product_type"] = str(self.product.get("product_type") or "")
            base["status"] = str(self.product.get("status") or "")
            base["body_html"] = str(self.product.get("body_html") or "")
            base["handle"] = str(self.product.get("handle") or "")
            base["seo_title"] = str(self.product.get("seo_title") or "")
            base["seo_description"] = str(self.product.get("seo_description") or "")
            base["template_suffix"] = str(self.product.get("template_suffix") or "")
            base["category"] = str(self.product.get("category") or "")
            raw_json = str(self.product.get("raw_json") or "")
            if raw_json:
                try:
                    obj = json.loads(raw_json)
                    node = (obj.get("productCategory") or {}).get(
                        "productTaxonomyNode"
                    ) or {}
                    base["category_gid"] = str(node.get("id") or "").strip()
                except Exception:
                    pass

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        form.setFormAlignment(Qt.AlignmentFlag.AlignTop)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)

        def _row(label: str, widget: QWidget) -> None:
            form.addRow(f"{label}:", widget)

        title_edit = QLineEdit(base["title"])
        title_edit.setPlaceholderText("Title")
        _row("Title", title_edit)

        vendor_edit = QLineEdit(base["vendor"])
        vendor_edit.setPlaceholderText("Vendor")
        _row("Vendor", vendor_edit)

        ptype_edit = QLineEdit(base["product_type"])
        ptype_edit.setPlaceholderText("Product type")
        _row("Product type", ptype_edit)

        status_combo = QComboBox()
        status_combo.addItems(["", "ACTIVE", "DRAFT", "ARCHIVED"])
        if base["status"] and base["status"] not in {"ACTIVE", "DRAFT", "ARCHIVED"}:
            status_combo.insertItem(1, base["status"])
        status_combo.setCurrentText(base["status"])
        _row("Status", status_combo)

        handle_edit = QLineEdit(base["handle"])
        handle_edit.setReadOnly(True)
        _row("Handle", handle_edit)

        category_state = {
            "name": str(base["category"] or "").strip(),
            "gid": str(base["category_gid"] or "").strip(),
        }
        cat_edit = QLineEdit(base["category"])
        cat_edit.setReadOnly(True)
        cat_info = QLabel("")
        cat_info.setStyleSheet("color: rgba(0,0,0,0.6);")
        cat_suggest_btn = QToolButton()
        cat_suggest_btn.setText("Suggest")
        cat_suggest_btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        cat_btn = QPushButton("Choose…")
        cat_clear_btn = QPushButton("Clear")
        cat_row = QWidget()
        cat_row_lay = QVBoxLayout(cat_row)
        cat_row_lay.setContentsMargins(0, 0, 0, 0)
        cat_row_lay.setSpacing(4)
        cat_top = QHBoxLayout()
        cat_top.setContentsMargins(0, 0, 0, 0)
        cat_top.setSpacing(6)
        cat_top.addWidget(cat_edit, 1)
        cat_top.addWidget(cat_suggest_btn)
        cat_top.addWidget(cat_btn)
        cat_top.addWidget(cat_clear_btn)
        cat_row_lay.addLayout(cat_top)
        cat_row_lay.addWidget(cat_info)
        if category_state["gid"]:
            cat_info.setText("Current category")
        _row("Category", cat_row)

        seo_title_edit = QLineEdit(base["seo_title"])
        seo_title_edit.setPlaceholderText("SEO title")
        _row("SEO Title", seo_title_edit)

        seo_desc_edit = QLineEdit(base["seo_description"])
        seo_desc_edit.setPlaceholderText("SEO description")
        _row("SEO Description", seo_desc_edit)

        tpl_edit = QLineEdit(base["template_suffix"])
        tpl_edit.setPlaceholderText("template suffix")
        _row("Template", tpl_edit)

        lay.addLayout(form)

        lay.addWidget(QLabel("Body HTML"))
        body_edit = QTextEdit()
        body_edit.setAcceptRichText(False)
        body_edit.setPlainText(base["body_html"])
        body_edit.setUndoRedoEnabled(True)
        lay.addWidget(body_edit, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_undo = QPushButton("Undo")
        btn_redo = QPushButton("Redo")
        btn_save = QPushButton("Save")
        btn_save.setEnabled(False)
        btn_row.addWidget(btn_undo)
        btn_row.addWidget(btn_redo)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)

        btn_undo.clicked.connect(body_edit.undo)
        btn_redo.clicked.connect(body_edit.redo)

        original = {
            "title": base["title"],
            "vendor": base["vendor"],
            "product_type": base["product_type"],
            "status": base["status"],
            "seo_title": base["seo_title"],
            "seo_description": base["seo_description"],
            "template_suffix": base["template_suffix"],
            "category": category_state["name"],
            "category_gid": category_state["gid"],
            "body_html": base["body_html"],
        }

        def current() -> Dict[str, str]:
            return {
                "title": title_edit.text(),
                "vendor": vendor_edit.text(),
                "product_type": ptype_edit.text(),
                "status": status_combo.currentText(),
                "seo_title": seo_title_edit.text(),
                "seo_description": seo_desc_edit.text(),
                "template_suffix": tpl_edit.text(),
                "category": str(category_state.get("name") or "").strip(),
                "category_gid": str(category_state.get("gid") or "").strip(),
                "body_html": body_edit.toPlainText(),
            }

        def set_dirty() -> None:
            btn_save.setEnabled(current() != original)

        for wid in (
            title_edit,
            vendor_edit,
            ptype_edit,
            seo_title_edit,
            seo_desc_edit,
            tpl_edit,
        ):
            wid.textChanged.connect(set_dirty)
        status_combo.currentTextChanged.connect(set_dirty)
        body_edit.textChanged.connect(set_dirty)
        cat_btn.clicked.connect(
            lambda: (
                self._choose_shopify_category(
                    category_edit=cat_edit,
                    category_state=category_state,
                    category_info_label=cat_info,
                ),
                set_dirty(),
            )
        )

        def suggest_category(mode: str | None = None) -> None:
            chosen_mode = (
                str(mode or self._category_suggest_mode() or "heuristic").strip()
                or "heuristic"
            )
            if chosen_mode == "ai_local":
                self._suggest_shopify_category_choice_ai(
                    provider="ai_local",
                    title=title_edit.text(),
                    product_type=ptype_edit.text(),
                    category_edit=cat_edit,
                    category_state=category_state,
                    category_info_label=cat_info,
                )
            elif chosen_mode == "ai_server":
                self._suggest_shopify_category_choice_ai(
                    provider="ai_server",
                    title=title_edit.text(),
                    product_type=ptype_edit.text(),
                    category_edit=cat_edit,
                    category_state=category_state,
                    category_info_label=cat_info,
                )
            else:
                self._suggest_shopify_category_choice(
                    title=title_edit.text(),
                    product_type=ptype_edit.text(),
                    category_edit=cat_edit,
                    category_state=category_state,
                    category_info_label=cat_info,
                )
            set_dirty()

        suggest_menu = QMenu(cat_suggest_btn)
        act_suggest_heur = QAction("Heuristic", cat_suggest_btn)
        act_suggest_heur.triggered.connect(lambda: suggest_category("heuristic"))
        suggest_menu.addAction(act_suggest_heur)
        act_suggest_ai_local = QAction("AI local", cat_suggest_btn)
        act_suggest_ai_local.triggered.connect(lambda: suggest_category("ai_local"))
        suggest_menu.addAction(act_suggest_ai_local)
        act_suggest_ai_server = QAction("AI server", cat_suggest_btn)
        act_suggest_ai_server.triggered.connect(lambda: suggest_category("ai_server"))
        suggest_menu.addAction(act_suggest_ai_server)
        cat_suggest_btn.setMenu(suggest_menu)
        cat_suggest_btn.clicked.connect(lambda: suggest_category(None))

        def clear_category() -> None:
            category_state["name"] = ""
            category_state["gid"] = ""
            cat_edit.clear()
            cat_info.clear()
            set_dirty()

        cat_clear_btn.clicked.connect(clear_category)

        def save() -> None:
            nonlocal original
            try:
                cur = current()
                changed_any = False
                for k, v in cur.items():
                    if k == "category_gid":
                        continue
                    if k == "category":
                        if v != original.get("category", "") or cur.get(
                            "category_gid", ""
                        ) != original.get("category_gid", ""):
                            self.db.conn.execute(
                                "UPDATE products SET category=?, category_gid=?, updated_at=datetime('now') WHERE id=?",
                                (v, cur.get("category_gid") or None, self.pid),
                            )
                            self.db.conn.commit()
                            self.db.mark_cell_changed(self.pid, "category")
                            self.product["category"] = v
                            self.product["category_gid"] = cur.get("category_gid") or ""
                            changed_any = True
                        continue
                    if v != original.get(k, ""):
                        self.db.update_cell(self.pid, k, v)
                        self.db.mark_cell_changed(self.pid, k)
                        self.product[k] = v
                        changed_any = True
                original = cur
                btn_save.setEnabled(False)
                try:
                    self.setWindowTitle(f"Details — {cur.get('title') or ''}")
                except Exception:
                    pass
                if changed_any:
                    self._emit_product_changed()
            except Exception as e:
                QMessageBox.critical(self, "Basics", str(e))

        btn_save.clicked.connect(save)

        def autosave_if_dirty() -> None:
            try:
                if current() != original:
                    save()
            except Exception:
                pass

        self._autosave_basics = autosave_if_dirty

        tabs.addTab(w, "Basics")

    # ---------------------------
    # Tags tab (robust chips using QListWidget)
    # ---------------------------

    def _build_tags_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        db_tags = ""
        try:
            rowt = self._fetchone("SELECT tags FROM products WHERE id=?", (self.pid,))
            if rowt and rowt[0] is not None:
                db_tags = str(rowt[0])
        except Exception:
            db_tags = str(self.product.get("tags") or "")

        tags_edit = QTextEdit()
        tags_edit.setPlaceholderText("1 tag per line (or comma-separated)")
        tags_edit.setPlainText((db_tags or "").replace(",", "\n"))
        tags_edit.setUndoRedoEnabled(True)
        lay.addWidget(tags_edit, 1)

        add_row = QHBoxLayout()
        add_input = QLineEdit()
        add_input.setPlaceholderText("Add tag…")
        btn_add = QPushButton("Add")
        add_row.addWidget(add_input, 1)
        add_row.addWidget(btn_add)
        lay.addLayout(add_row)

        # Autocomplete suggestions
        suggestions: List[str] = []
        try:
            rows_s = self.db.conn.execute(
                "SELECT tags FROM products WHERE tags IS NOT NULL AND tags != ''"
            ).fetchall()
            seen_s = set()
            for rr in rows_s:
                if not rr or rr[0] is None:
                    continue
                for t in str(rr[0]).split(","):
                    tt = t.strip()
                    if not tt:
                        continue
                    k = tt.lower()
                    if k in seen_s:
                        continue
                    seen_s.add(k)
                    suggestions.append(tt)
        except Exception:
            suggestions = []

        completer = QCompleter(suggestions)
        completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        completer.setFilterMode(Qt.MatchFlag.MatchContains)
        add_input.setCompleter(completer)

        chips_list = QListWidget()
        chips_list.setViewMode(QListView.ViewMode.IconMode)
        chips_list.setFlow(QListView.Flow.LeftToRight)
        chips_list.setWrapping(True)
        chips_list.setResizeMode(QListView.ResizeMode.Adjust)
        chips_list.setMovement(QListView.Movement.Static)
        chips_list.setSpacing(6)
        chips_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        chips_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        chips_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        chips_list.setFrameShape(QFrame.Shape.NoFrame)
        chips_list.setIconSize(QSize(1, 1))
        lay.addWidget(chips_list)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_undo = QPushButton("Undo")
        btn_redo = QPushButton("Redo")
        btn_save = QPushButton("Save")
        btn_save.setEnabled(False)
        btn_row.addWidget(btn_undo)
        btn_row.addWidget(btn_redo)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)

        btn_undo.clicked.connect(tags_edit.undo)
        btn_redo.clicked.connect(tags_edit.redo)

        def normalize_tags(raw: str) -> str:
            parts: List[str] = []
            for line in raw.replace(",", "\n").splitlines():
                t = line.strip()
                if t:
                    parts.append(t)
            out: List[str] = []
            seen = set()
            for t in parts:
                k = t.lower()
                if k in seen:
                    continue
                seen.add(k)
                out.append(t)
            return ",".join(out)

        def set_tags_text(normalized_csv: str) -> None:
            text = (normalized_csv or "").replace(",", "\n")
            cursor = tags_edit.textCursor()
            cursor.beginEditBlock()
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.insertText(text)
            cursor.endEditBlock()

        def current_normalized() -> str:
            return normalize_tags(tags_edit.toPlainText())

        def render_chips(normalized_csv: str) -> None:
            chips_list.clear()
            tags = [t.strip() for t in (normalized_csv or "").split(",") if t.strip()]
            if not tags:
                empty = QLabel("No tags")
                empty.setStyleSheet("color:#888;")
                empty.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
                it = QListWidgetItem()
                it.setSizeHint(empty.sizeHint())
                chips_list.addItem(it)
                chips_list.setItemWidget(it, empty)
                return

            for t in tags:
                chip = QFrame()
                chip.setStyleSheet(
                    "QFrame { background: rgba(0,0,0,0.08); border-radius: 12px; }"
                )
                chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

                chip_l = QHBoxLayout(chip)
                chip_l.setContentsMargins(8, 3, 6, 3)
                chip_l.setSpacing(6)

                lab = QLabel(t)
                btn_x = QToolButton()
                btn_x.setText("×")
                btn_x.setStyleSheet("QToolButton { border: none; padding: 0px 2px; }")

                chip_l.addWidget(lab)
                chip_l.addWidget(btn_x)

                def make_remove(tag_text: str):
                    def _remove() -> None:
                        cur = current_normalized()
                        parts2 = [x.strip() for x in cur.split(",") if x.strip()]
                        out2 = [x for x in parts2 if x.lower() != tag_text.lower()]
                        set_tags_text(",".join(out2))

                    return _remove

                btn_x.clicked.connect(make_remove(t))

                chip.adjustSize()
                item = QListWidgetItem()
                item.setSizeHint(chip.sizeHint())
                chips_list.addItem(item)
                chips_list.setItemWidget(item, chip)

        original = normalize_tags(tags_edit.toPlainText())
        render_chips(original)

        def update_dirty() -> None:
            cur = current_normalized()
            render_chips(cur)
            btn_save.setEnabled(cur != original)

        tags_edit.textChanged.connect(update_dirty)

        def save() -> None:
            nonlocal original
            try:
                normalized = current_normalized()
                self.db.update_cell(self.pid, "tags", normalized)
                self.db.mark_cell_changed(self.pid, "tags")
                self.product["tags"] = normalized
                original = normalized
                btn_save.setEnabled(False)
                render_chips(original)
                self._emit_product_changed()
            except Exception as e:
                QMessageBox.critical(self, "Tags", str(e))

        btn_save.clicked.connect(save)

        def autosave_if_dirty() -> None:
            nonlocal original
            cur = current_normalized()
            if cur == original:
                return
            try:
                self.db.update_cell(self.pid, "tags", cur)
                self.db.mark_cell_changed(self.pid, "tags")
                self.product["tags"] = cur
                original = cur
                btn_save.setEnabled(False)
                self._emit_product_changed()
            except Exception:
                pass

        self._autosave_tags = autosave_if_dirty

        def add_tag_from_input() -> None:
            raw = (add_input.text() or "").strip()
            if not raw:
                return
            cur = current_normalized()
            parts = [x.strip() for x in cur.split(",") if x.strip()]
            if raw.lower() in {p.lower() for p in parts}:
                add_input.clear()
                return
            parts.append(raw)
            set_tags_text(",".join(parts))
            add_input.clear()

        btn_add.clicked.connect(add_tag_from_input)
        add_input.returnPressed.connect(add_tag_from_input)
        btn_undo.clicked.connect(tags_edit.undo)
        btn_redo.clicked.connect(tags_edit.redo)
        btn_save.clicked.connect(save)

        tabs.addTab(w, "Tags")

    # ---------------------------
    # Metafields tab (editable)
    # ---------------------------

    def _build_metafields_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        mf_rows: List[Dict[str, Any]] = []
        try:
            mf_rows = self._fetchall_dicts(
                "SELECT id, namespace, key, type, value FROM product_metafields WHERE product_id=? ORDER BY namespace, key",
                (self.pid,),
            )
        except Exception:
            mf_rows = []

        container = QWidget()
        v = QVBoxLayout(container)
        v.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(container)
        lay.addWidget(scroll, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_metaobjects = QPushButton("Metaobjects…")
        btn_save = QPushButton("Save")
        btn_save.setEnabled(False)
        btn_row.addWidget(btn_metaobjects)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)

        mf_current: Dict[tuple[str, str], Dict[str, Any]] = {}
        mf_removed: set[tuple[str, str]] = set()

        for r in mf_rows:
            ns = str(r.get("namespace") or "").strip()
            k = str(r.get("key") or "").strip()
            if not ns or not k:
                continue
            mf_current[(ns, k)] = {
                "id": r.get("id"),
                "namespace": ns,
                "key": k,
                "type": r.get("type") or "",
                "value": r.get("value") or "",
            }

        def mark_dirty() -> None:
            btn_save.setEnabled(True)

        def render_rows() -> None:
            while v.count():
                it = v.takeAt(0)
                ww = it.widget() if it else None
                if ww is not None:
                    ww.setParent(None)
                    ww.deleteLater()

            for ns, k in sorted(
                mf_current.keys(), key=lambda x: (x[0].lower(), x[1].lower())
            ):
                rec = mf_current[(ns, k)]

                row_frame = QFrame()
                row_frame.setStyleSheet(
                    "QFrame { background: rgba(0,0,0,0.04); border-radius: 8px; }"
                )
                hl = QHBoxLayout(row_frame)
                hl.setContentsMargins(8, 6, 6, 6)
                hl.setSpacing(8)

                lab = QLabel(f"{ns}.{k}")
                lab.setMinimumWidth(220)

                type_edit = QLineEdit(str(rec.get("type") or ""))
                type_edit.setPlaceholderText("type")
                type_edit.setMaximumWidth(180)

                val_edit = QLineEdit(str(rec.get("value") or ""))
                val_edit.setPlaceholderText("value")

                btn_x = QToolButton()
                btn_x.setText("×")
                btn_x.setStyleSheet("QToolButton { border: none; padding: 0px 6px; }")

                def make_on_change(
                    key_tuple: tuple[str, str], val_w: QLineEdit, type_w: QLineEdit
                ):
                    def _changed() -> None:
                        if key_tuple in mf_current:
                            mf_current[key_tuple]["value"] = val_w.text()
                            mf_current[key_tuple]["type"] = type_w.text()
                            mark_dirty()

                    return _changed

                val_edit.textChanged.connect(
                    make_on_change((ns, k), val_edit, type_edit)
                )
                type_edit.textChanged.connect(
                    make_on_change((ns, k), val_edit, type_edit)
                )

                def make_remove(key_tuple: tuple[str, str]):
                    def _remove() -> None:
                        mf_removed.add(key_tuple)
                        mf_current.pop(key_tuple, None)
                        mark_dirty()
                        render_rows()

                    return _remove

                btn_x.clicked.connect(make_remove((ns, k)))

                hl.addWidget(lab)
                hl.addWidget(type_edit)
                hl.addWidget(val_edit, 1)
                hl.addWidget(btn_x)

                v.addWidget(row_frame)

            v.addStretch(1)

        render_rows()

        def save() -> None:
            try:
                # delete removed
                for ns, k in mf_removed:
                    self.db.conn.execute(
                        "DELETE FROM product_metafields WHERE product_id=? AND namespace=? AND key=?",
                        (self.pid, ns, k),
                    )

                ts = _now_iso()
                for (ns, k), rec in mf_current.items():
                    mtype = (rec.get("type") or "").strip() or None
                    mval = rec.get("value") or ""
                    raw_json = json.dumps(
                        {"namespace": ns, "key": k, "type": mtype, "value": mval},
                        ensure_ascii=False,
                    )

                    self.db.conn.execute(
                        """
                        INSERT INTO product_metafields (
                          product_id, shopify_gid, namespace, key, type, value, raw_json,
                          changed, changed_columns, created_at, updated_at
                        )
                        VALUES (?, NULL, ?, ?, ?, ?, ?, 1, 'value', ?, ?)
                        ON CONFLICT(product_id, namespace, key) DO UPDATE SET
                          type=excluded.type,
                          value=excluded.value,
                          raw_json=excluded.raw_json,
                          changed=1,
                          changed_columns='value',
                          updated_at=excluded.updated_at;
                        """,
                        (self.pid, ns, k, mtype, mval, raw_json, ts, ts),
                    )

                self.db.conn.commit()
                mf_removed.clear()
                btn_save.setEnabled(False)
                self._mark_product_changed("metafields")
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Metafields", str(e))

        btn_save.clicked.connect(save)
        btn_metaobjects.clicked.connect(self._open_metaobjects_for_product)

        def autosave_if_dirty() -> None:
            if not btn_save.isEnabled():
                return
            try:
                save()
            except Exception:
                pass

        self._autosave_metafields = autosave_if_dirty

        tabs.addTab(w, "Metafields")

    def _open_metaobjects_for_product(self) -> None:
        try:
            row = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metaobject_references' LIMIT 1"
            ).fetchone()
            row2 = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metaobjects' LIMIT 1"
            ).fetchone()
            if not row or not row2:
                QMessageBox.warning(
                    self, "Metaobjects", "Metaobject index not available."
                )
                return
        except Exception:
            try:
                QMessageBox.warning(
                    self, "Metaobjects", "Metaobject index not available."
                )
            except Exception:
                pass
            return

        title = str(self.product.get("title") or "").strip()
        if title:
            dlg_title = f"Metaobjects — {title}"
        else:
            dlg_title = "Metaobjects"

        try:
            from myshopmadeeasy.ui.product_metaobjects_dialog import (
                ProductMetaobjectsDialog,
            )

            dlg = ProductMetaobjectsDialog(self.db, product_id=self.pid, parent=self)
            if dlg_title:
                try:
                    dlg.setWindowTitle(dlg_title)
                except Exception:
                    pass
            dlg.exec()
        except Exception as e:
            try:
                QMessageBox.warning(self, "Metaobjects", str(e))
            except Exception:
                pass

    # ---------------------------
    # Options tab (editable)
    # ---------------------------

    def _build_options_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        tbl = QTableWidget(0, 4)
        tbl.setHorizontalHeaderLabels(["Pos", "Name", "Values", "#"])
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        tbl.verticalHeader().setVisible(False)
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(tbl, 1)

        act = QHBoxLayout()
        ed_name = QLineEdit()
        ed_name.setPlaceholderText("Option name (e.g. Size)")
        ed_pos = QLineEdit()
        ed_pos.setPlaceholderText("Pos")
        ed_pos.setMaximumWidth(60)
        ed_vals = QLineEdit()
        ed_vals.setPlaceholderText("Values (comma/newline/|)")
        btn_upsert = QPushButton("Upsert")
        btn_remove = QPushButton("Remove selected")
        btn_rebuild = QPushButton("Rebuild from variants")
        btn_save = QPushButton("Save")
        btn_save.setEnabled(False)

        act.addWidget(QLabel("Name"))
        act.addWidget(ed_name)
        act.addWidget(QLabel("Pos"))
        act.addWidget(ed_pos)
        act.addWidget(ed_vals, 1)
        act.addWidget(btn_upsert)
        act.addWidget(btn_remove)
        act.addWidget(btn_rebuild)
        act.addWidget(btn_save)
        lay.addLayout(act)

        state = {"dirty": False, "rendering": False, "selected_variant_id": None}

        def _is_shopify_placeholder_option(n: str, v: str) -> bool:
            n_lc = (n or "").strip().lower()
            v_lc = (v or "").strip().lower()
            return n_lc == "title" and v_lc == "default title"

        def _load_variants_basic() -> list[dict]:
            rows = self.db.conn.execute(
                "SELECT id, shopify_gid, raw_json FROM product_variants WHERE product_id=? ORDER BY id",
                (self.pid,),
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "id": int(r[0]),
                        "variant_gid": str(r[1] or ""),
                        "raw_json": str(r[2] or ""),
                    }
                )
            return out

        def _selected_options_map_by_variant_gid(
            variants: list[dict],
        ) -> dict[str, dict[str, str]]:
            by_gid = {
                str(v["variant_gid"]): {}
                for v in variants
                if str(v.get("variant_gid") or "")
            }

            # 1) Try to use the optionN columns in product_variants
            try:
                # We need to know the option names to build the map
                opt_names = load_from_db()  # list of {id, name, position, values}
                name_by_pos = {o["position"]: o["name"].lower() for o in opt_names}

                gids = [
                    str(v["variant_gid"])
                    for v in variants
                    if str(v.get("variant_gid") or "")
                ]
                for i in range(0, len(gids), 900):
                    chunk = gids[i : i + 900]
                    q = ",".join("?" for _ in chunk)
                    rows = self.db.conn.execute(
                        f"""
                        SELECT shopify_gid, option1, option2, option3
                          FROM product_variants
                         WHERE product_id=?
                           AND shopify_gid IN ({q})
                        """,
                        (self.pid, *chunk),
                    ).fetchall()
                    for vg, o1, o2, o3 in rows:
                        vg = str(vg or "")
                        if not vg:
                            continue
                        if 1 in name_by_pos and o1:
                            by_gid[vg][name_by_pos[1]] = str(o1)
                        if 2 in name_by_pos and o2:
                            by_gid[vg][name_by_pos[2]] = str(o2)
                        if 3 in name_by_pos and o3:
                            by_gid[vg][name_by_pos[3]] = str(o3)

                # If we got any values, we are done
                if any(by_gid.values()):
                    return by_gid
            except Exception:
                pass

            # 2) Fallback raw_json.selectedOptions (same as before)
            for v in variants:
                vg = str(v.get("variant_gid") or "")
                raw = str(v.get("raw_json") or "")
                if not vg or not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                sel = obj.get("selectedOptions")
                if isinstance(sel, list):
                    for it in sel:
                        if not isinstance(it, dict):
                            continue
                        nm = str(it.get("name") or "").strip()
                        vv = str(it.get("value") or "").strip()
                        if nm and vv:
                            by_gid.setdefault(vg, {})[nm.lower()] = vv
            return by_gid

        def _reconcile_after_option_change(
            desired_rows: List[Dict[str, Any]],
            default_value_by_option: Optional[Dict[str, str]] = None,
        ) -> VariantsReconcileResult:
            return reconcile_variants_after_option_change(
                self.db.conn,
                product_id=self.pid,
                desired_options=desired_rows,
                default_value_by_option=default_value_by_option or {},
                auto_add_unknown_values_to_options=True,
                enforce_max_3_options=True,
            )

        def _ensure_variants_have_option(
            option_name: str, option_values: list[str]
        ) -> Optional[str]:
            """
            Ensure all existing variants have a value for option_name.
            """
            nm = (option_name or "").strip()
            if not nm:
                return ""

            variants = _load_variants_basic()
            if not variants:
                return ""

            by_gid = _selected_options_map_by_variant_gid(variants)
            nm_lc = nm.lower()
            missing = [
                v["variant_gid"]
                for v in variants
                if v.get("variant_gid")
                and nm_lc not in by_gid.get(v["variant_gid"], {})
            ]
            if not missing:
                return ""

            choices = [v for v in (option_values or []) if str(v).strip()]
            chosen: str = ""

            if choices:
                chosen_val, ok = QInputDialog.getItem(
                    self,
                    "Choose value",
                    f"Option '{nm}' was added. Choose a value to apply to {len(missing)} existing variant(s):",
                    choices,
                    0,
                    False,
                )
                if not ok:
                    return None
                chosen = str(chosen_val or "").strip()
                if not chosen:
                    return None
            else:
                chosen_val, ok = QInputDialog.getText(
                    self,
                    "Choose value",
                    f"Option '{nm}' was added. Enter a value to apply to {len(missing)} existing variant(s):",
                )
                if not ok:
                    return None
                chosen = str(chosen_val or "").strip()
                if not chosen:
                    return None

            # DB-first reconcile: fills option1,2,3 and may add chosen into option values
            try:
                desired = normalize_positions(current_state())
                _reconcile_after_option_change(
                    desired_rows=desired, default_value_by_option={nm: chosen}
                )
                self._mark_product_changed("variants")
                self._refresh_variants_ui()
            except Exception:
                pass

            return chosen

        def _remove_option_from_all_variants(option_name: str) -> None:
            # Reconcile will handle this by clearing the respective optionN column
            # when the option name is no longer present in desired_options.
            pass

        def set_dirty() -> None:
            if state["rendering"]:
                return
            state["dirty"] = True
            btn_save.setEnabled(True)

        def load_from_db() -> List[Dict[str, Any]]:
            row = self.db.conn.execute(
                "SELECT option1_name, option1_values_json, option2_name, option2_values_json, option3_name, option3_values_json FROM products WHERE id=?",
                (self.pid,),
            ).fetchone()
            if not row:
                return []

            out: List[Dict[str, Any]] = []
            for i in range(1, 4):
                name = row[f"option{i}_name"]
                vj = row[f"option{i}_values_json"]
                if not name:
                    continue

                vals: List[str] = []
                try:
                    if isinstance(vj, str):
                        obj = json.loads(vj)
                    else:
                        obj = vj
                    if isinstance(obj, list):
                        vals = [str(x).strip() for x in obj if str(x).strip()]
                except Exception:
                    vals = []
                out.append({"id": i, "name": name, "position": i, "values": vals})
            return out

        def render_table(rows: List[Dict[str, Any]]) -> None:
            state["rendering"] = True
            try:
                tbl.blockSignals(True)
                tbl.setRowCount(0)
                for rec in rows:
                    r = tbl.rowCount()
                    tbl.insertRow(r)
                    it_pos = QTableWidgetItem(str(int(rec.get("position") or 0)))
                    it_name = QTableWidgetItem(str(rec.get("name") or ""))
                    it_vals = QTableWidgetItem(_values_to_text(rec.get("values") or []))
                    it_cnt = QTableWidgetItem(str(len(rec.get("values") or [])))
                    # last column readonly
                    it_cnt.setFlags(it_cnt.flags() & ~Qt.ItemFlag.ItemIsEditable)

                    tbl.setItem(r, 0, it_pos)
                    tbl.setItem(r, 1, it_name)
                    tbl.setItem(r, 2, it_vals)
                    tbl.setItem(r, 3, it_cnt)

                btn_remove.setEnabled(tbl.rowCount() > 0)
            finally:
                tbl.blockSignals(False)
                state["rendering"] = False

        def current_state() -> List[Dict[str, Any]]:
            rows: List[Dict[str, Any]] = []
            for r in range(tbl.rowCount()):
                try:
                    pos = int((tbl.item(r, 0).text() or "0").strip())
                except Exception:
                    pos = 0
                name = (tbl.item(r, 1).text() or "").strip()
                vals = _parse_values(tbl.item(r, 2).text() or "")
                if not name:
                    continue
                rows.append({"name": name, "position": pos, "values": vals})
            rows.sort(key=lambda x: (x["position"], x["name"].lower()))
            return rows

        def normalize_positions(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            # Step 2: normalize positions to 1..N (and N<=3 enforced at save)
            rows = list(rows)
            rows.sort(key=lambda x: (x.get("position", 0), x.get("name", "").lower()))
            for i, rec in enumerate(rows, start=1):
                rec["position"] = i
            return rows

        def save() -> None:
            """Persist options into products table and reconcile PVSO."""
            rows = normalize_positions(current_state())

            # Enforce max 3 options at save-time
            if len(rows) > 3:
                QMessageBox.warning(
                    self,
                    "Options",
                    "Shopify supports max 3 options per product. Only the first 3 will be saved.",
                )
                rows = rows[:3]

            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")

                # Prepare the update values
                opt_data = {}
                for i in range(1, 4):
                    if i <= len(rows):
                        rec = rows[i - 1]
                        name = str(rec.get("name") or "").strip()
                        vals = rec.get("values") or []
                        vals = [str(x).strip() for x in vals if str(x).strip()]

                        opt_data[f"option{i}_name"] = name
                        opt_data[f"option{i}_values_json"] = json.dumps(
                            vals, ensure_ascii=False
                        )
                    else:
                        opt_data[f"option{i}_name"] = None
                        opt_data[f"option{i}_values_json"] = None

                self.db.conn.execute(
                    """
                    UPDATE products 
                       SET option1_name=?, option1_values_json=?,
                           option2_name=?, option2_values_json=?,
                           option3_name=?, option3_values_json=?,
                           changed=1,
                           updated_at=?
                     WHERE id=?
                    """,
                    (
                        opt_data["option1_name"],
                        opt_data["option1_values_json"],
                        opt_data["option2_name"],
                        opt_data["option2_values_json"],
                        opt_data["option3_name"],
                        opt_data["option3_values_json"],
                        ts,
                        self.pid,
                    ),
                )

                self.db.conn.commit()
                self._mark_product_changed("options")
                state["dirty"] = False
                btn_save.setEnabled(False)
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Options", str(e))
                return

            # 2) Reconcile PVSO/options values AFTER products update.
            try:
                res = _reconcile_after_option_change(desired_rows=rows)
            except Exception:
                res = None
            if res and getattr(res, "applied", False):
                self._refresh_variants_ui()

            # 3) If variants are missing required option values, prompt for defaults and re-run reconcile.
            if res and res.missing_required:
                msg_lines = ["Some variants are missing values for new option(s):", ""]
                for opt, cnt in res.missing_required.items():
                    msg_lines.append(f"• {opt}: {cnt} variant(s)")
                QMessageBox.warning(self, "Options / Variants", "\n".join(msg_lines))

                default_map: Dict[str, str] = {}
                values_by_name = {
                    str(r.get("name") or ""): list(r.get("values") or []) for r in rows
                }

                for opt in res.missing_required.keys():
                    choices = [v for v in values_by_name.get(opt, []) if str(v).strip()]
                    if choices:
                        chosen, ok = QInputDialog.getItem(
                            self,
                            "Choose value",
                            f"Choose a value for option '{opt}' to apply to missing variants:",
                            choices,
                            0,
                            False,
                        )
                        if not ok:
                            continue
                        chosen = str(chosen or "").strip()
                    else:
                        chosen, ok = QInputDialog.getText(
                            self,
                            "Choose value",
                            f"Enter a value for option '{opt}' to apply to missing variants:",
                        )
                        if not ok:
                            continue
                        chosen = str(chosen or "").strip()

                    if chosen:
                        default_map[opt] = chosen

                if default_map:
                    try:
                        res2 = _reconcile_after_option_change(
                            desired_rows=rows, default_value_by_option=default_map
                        )
                        if res2 and getattr(res2, "applied", False):
                            self._mark_product_changed("variants")
                            self._refresh_variants_ui()
                    except Exception:
                        pass

            # 4) Re-render the table from the in-memory rows we just saved.
            render_table(normalize_positions(load_from_db()))
            self._refresh_variants_ui()

        def upsert_from_fields() -> None:
            name = (ed_name.text() or "").strip()
            if not name:
                return
            try:
                pos = int((ed_pos.text() or "0").strip())
            except Exception:
                pos = 0
            vals = _parse_values(ed_vals.text() or "")

            rows_before = current_state()
            rows = [dict(r) for r in rows_before]

            # upsert by name
            found = False
            for rec in rows:
                if str(rec.get("name") or "").lower() == name.lower():
                    if pos:
                        rec["position"] = pos
                    have = {str(v).lower() for v in (rec.get("values") or [])}
                    new_vals: List[str] = list(rec.get("values") or [])
                    for v in vals:
                        lv = v.lower()
                        if lv not in have:
                            new_vals.append(v)
                            have.add(lv)
                    rec["values"] = new_vals
                    found = True
                    break

            if not found:
                rows.append({"name": name, "position": pos, "values": vals})

            rows = normalize_positions(rows)

            # Find option values after upsert (for popup choices)
            opt_vals: List[str] = []
            for rec in rows:
                if str(rec.get("name") or "").lower() == name.lower():
                    opt_vals = list(rec.get("values") or [])
                    break

            # Ask for default if variants miss this option. Update UI after popup.
            try:
                chosen = _ensure_variants_have_option(name, opt_vals)
                if chosen is None:
                    # user cancelled -> do NOT modify table
                    return
                if chosen:
                    # ensure chosen exists in this option's values (case-insensitive)
                    for rec in rows:
                        if str(rec.get("name") or "").lower() == name.lower():
                            have = {str(v).lower() for v in (rec.get("values") or [])}
                            if chosen.lower() not in have:
                                rec.setdefault("values", []).append(chosen)
                            # reflect in the values input too (nice UX)
                            ed_vals.setText(_values_to_text(rec.get("values") or []))
                            break
            except Exception:
                pass

            render_table(rows)
            set_dirty()

        def remove_selected() -> None:
            sel = tbl.selectionModel().selectedRows() if tbl.selectionModel() else []
            if not sel:
                return
            r = sel[0].row()
            nm = (tbl.item(r, 1).text() or "").strip()
            if not nm:
                return

            rows = [rec for rec in current_state() if rec["name"].lower() != nm.lower()]
            rows = normalize_positions(rows)

            # Immediate PVSO cleanup for this option name (DB-first), so variants don't keep dangling options.
            _remove_option_from_all_variants(nm)

            render_table(rows)
            set_dirty()

        def rebuild_from_variants() -> None:
            name_to_vals: Dict[str, List[str]] = {}

            # Use optionN columns in product_variants + names in products
            try:
                row_opt = self.db.conn.execute(
                    "SELECT option1_name, option2_name, option3_name FROM products WHERE id = ?",
                    (self.pid,),
                ).fetchone()
                if row_opt:
                    opt_names = [str(n) for n in row_opt if n]
                    vrows = self.db.conn.execute(
                        "SELECT option1, option2, option3, raw_json FROM product_variants WHERE product_id=?",
                        (self.pid,),
                    ).fetchall()
                    for r in vrows:
                        raw = str(r[3] or "")
                        # Try columns first
                        for i, name in enumerate(opt_names):
                            val = str(r[i] or "").strip()
                            if val and not _is_shopify_placeholder_option(name, val):
                                lst = name_to_vals.setdefault(name, [])
                                if val.lower() not in {x.lower() for x in lst}:
                                    lst.append(val)

                        # Fallback for names not in opt_names (via raw_json)
                        if raw:
                            try:
                                obj = json.loads(raw)
                                sel = obj.get("selectedOptions")
                                if isinstance(sel, list):
                                    for it in sel:
                                        n = str(it.get("name") or "").strip()
                                        v = str(it.get("value") or "").strip()
                                        if (
                                            n
                                            and v
                                            and not _is_shopify_placeholder_option(n, v)
                                        ):
                                            if n.lower() not in {
                                                on.lower() for on in opt_names
                                            }:
                                                lst = name_to_vals.setdefault(n, [])
                                                if v.lower() not in {
                                                    x.lower() for x in lst
                                                }:
                                                    lst.append(v)
                            except:
                                pass
            except Exception:
                pass

            new_rows: List[Dict[str, Any]] = []
            for i, (n, vals) in enumerate(name_to_vals.items(), start=1):
                new_rows.append({"name": n, "position": i, "values": vals})
            new_rows = normalize_positions(new_rows)

            try:
                _reconcile_after_option_change(desired_rows=new_rows)
            except Exception:
                pass
            render_table(new_rows)
            set_dirty()

        btn_upsert.clicked.connect(upsert_from_fields)
        btn_remove.clicked.connect(remove_selected)
        btn_rebuild.clicked.connect(rebuild_from_variants)
        btn_save.clicked.connect(save)

        def autosave_options_if_dirty() -> None:
            if not btn_save.isEnabled():
                return
            try:
                save()
            except Exception:
                pass

        self._autosave_options = autosave_options_if_dirty

        tbl.itemChanged.connect(lambda _it: set_dirty())

        render_table(normalize_positions(load_from_db()))

        tabs.addTab(w, "Options")

    # ---------------------------
    # Variants tab (editable: sku/barcode/price/compare-at)
    # ---------------------------

    def _build_variants_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(6)

        main_row = QHBoxLayout()
        left_w = QWidget()
        left_lay = QVBoxLayout(left_w)
        right_w = QWidget()
        right_lay = QVBoxLayout(right_w)
        main_row.addWidget(left_w, 3)
        main_row.addWidget(right_w, 2)
        lay.addLayout(main_row, 1)

        tbl = QTableWidget(0, 8)
        self._variants_tbl = tbl
        tbl.setHorizontalHeaderLabels(
            [
                "Image",
                "Variant ID",
                "Title",
                "Selected options",
                "SKU",
                "Barcode",
                "Price",
                "Compare-at",
            ]
        )
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(56)
        tbl.setIconSize(QSize(48, 48))
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        tbl.setColumnWidth(0, 56)
        tbl.cellClicked.connect(
            lambda r, c, t=tbl: self._on_media_table_clicked(
                t, r, c, url_col=0, thumb_col=0
            )
        )
        left_lay.addWidget(tbl, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_save = QPushButton("Save")
        btn_save.setEnabled(False)
        btn_row.addWidget(btn_save)
        left_lay.addLayout(btn_row)

        def table_exists(name: str) -> bool:
            try:
                row = self.db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (name,),
                ).fetchone()
                return bool(row)
            except Exception:
                return False

        def table_columns(name: str) -> Set[str]:
            try:
                rows = self.db.conn.execute(f"PRAGMA table_info({name})").fetchall()
                return {r[1] for r in rows}
            except Exception:
                return set()

        variant_media_cols = (
            table_columns("variant_media") if table_exists("variant_media") else set()
        )
        variant_media_available = (
            bool(variant_media_cols)
            and {"variant_id", "media_id"} <= variant_media_cols
        )
        variant_media_has_role = "role" in variant_media_cols
        variant_media_has_pos = "position" in variant_media_cols
        variant_media_has_created = "created_at" in variant_media_cols
        variant_media_has_updated = "updated_at" in variant_media_cols
        variants_cols = (
            table_columns("product_variants")
            if table_exists("product_variants")
            else set()
        )
        variants_has_image_media = "image_media_id" in variants_cols

        panel_title = QLabel("Variant Media")
        panel_title.setStyleSheet("font-weight: 600;")
        right_lay.addWidget(panel_title)

        variant_media_info = QLabel(
            "Variant media linking is not available (variant_media table missing)."
        )
        variant_media_info.setWordWrap(True)
        variant_media_info.setVisible(not variant_media_available)
        right_lay.addWidget(variant_media_info)

        variant_media_row = QHBoxLayout()
        variant_media_count = QLabel("Linked media: 0")
        variant_media_row.addWidget(variant_media_count)
        variant_media_row.addStretch(1)
        right_lay.addLayout(variant_media_row)

        variant_media_btn_row = QHBoxLayout()
        btn_vm_add = QPushButton("Add link…")
        btn_vm_remove = QPushButton("Remove link")
        btn_vm_primary = QPushButton("Set as primary")
        btn_vm_clear = QPushButton("Clear primary")
        variant_media_btn_row.addWidget(btn_vm_add)
        variant_media_btn_row.addWidget(btn_vm_remove)
        variant_media_btn_row.addWidget(btn_vm_primary)
        variant_media_btn_row.addWidget(btn_vm_clear)
        right_lay.addLayout(variant_media_btn_row)

        variant_media_tbl = QTableWidget(0, 6)
        self._variant_media_tbl = variant_media_tbl
        variant_media_tbl.setHorizontalHeaderLabels(
            ["Thumb", "Type", "URL", "Alt", "Role", "Pos"]
        )
        variant_media_tbl.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        variant_media_tbl.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        variant_media_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        variant_media_tbl.verticalHeader().setVisible(False)
        variant_media_tbl.verticalHeader().setDefaultSectionSize(56)
        variant_media_tbl.setIconSize(QSize(48, 48))
        vm_hdr = variant_media_tbl.horizontalHeader()
        vm_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        vm_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        vm_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        vm_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        vm_hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        vm_hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        variant_media_tbl.setColumnWidth(0, 56)
        right_lay.addWidget(variant_media_tbl, 1)

        variant_media_tbl.cellClicked.connect(
            lambda r, c, t=variant_media_tbl: self._on_media_table_clicked(
                t, r, c, url_col=2, thumb_col=0
            )
        )

        state = {"dirty": False, "rendering": False, "selected_variant_id": None}

        def _load_option_order() -> List[str]:
            try:
                row = self.db.conn.execute(
                    "SELECT option1_name, option2_name, option3_name FROM products WHERE id=?",
                    (self.pid,),
                ).fetchone()
                if not row:
                    return []
                out: List[str] = []
                for nm in row:
                    if nm:
                        out.append(str(nm))
                return out
            except Exception:
                return []

        option_order = _load_option_order()

        def _append_changed_column(prev: str, col: str) -> str:
            col = (col or "").strip()
            if not col:
                return prev or ""
            cols = [c.strip() for c in (prev or "").split(",") if c.strip()]
            lc = {c.lower() for c in cols}
            if col.lower() not in lc:
                cols.append(col)
            return ",".join(cols)

        def _mark_variant_changed(variant_id: int, col: str) -> None:
            ts = _now_iso()
            try:
                row = self.db.conn.execute(
                    "SELECT changed_columns FROM product_variants WHERE id=?",
                    (variant_id,),
                ).fetchone()
                prev = str(row[0] or "") if row else ""
                new_cols = _append_changed_column(prev, col)
                self.db.conn.execute(
                    """
                    UPDATE product_variants
                       SET changed=1,
                           changed_columns=?,
                           updated_at=?
                     WHERE id=?
                    """,
                    (new_cols, ts, variant_id),
                )
            except Exception:
                pass

        def current_variant_id() -> Optional[int]:
            try:
                row = tbl.currentRow()
            except Exception:
                return None
            if row < 0:
                return None
            item = tbl.item(row, 1)
            if item is None:
                return None
            try:
                return int((item.text() or "0").strip())
            except Exception:
                return None

        def load_media_map() -> Dict[int, Dict[str, str]]:
            out: Dict[int, Dict[str, str]] = {}
            if not table_exists("product_media"):
                return out
            try:
                rows = self.db.conn.execute(
                    """
                    SELECT id, url, media_type
                    FROM product_media
                    WHERE product_id=?
                    """,
                    (self.pid,),
                ).fetchall()
                for r in rows:
                    try:
                        mid = int(r[0])
                    except Exception:
                        continue
                    out[mid] = {
                        "url": str(r[1] or ""),
                        "media_type": str(r[2] or ""),
                    }
            except Exception:
                return out
            return out

        # Expose to other tabs (Options tab) for UI-only refresh after reconcile.
        self._variants_refresh_cb = self._refresh_variants_ui

        def set_dirty() -> None:
            if state["rendering"]:
                return
            state["dirty"] = True
            btn_save.setEnabled(True)

        def variant_opt_str(variant_gid: str, raw_json: str) -> Tuple[str, str]:
            """Return (display_title, selected_options_str).

            display_title is derived from option_order if available; otherwise it falls back.
            selected_options_str is ordered and ignores stray PVSO names.
            """
            vg = (variant_gid or "").strip()

            # Collect selected options (name->value)
            sel_map: Dict[str, str] = {}

            if vg:
                try:
                    # We need to know which option column maps to which name
                    # Using row data from load_from_db logic (current options in memory or DB)
                    row_opt = self.db.conn.execute(
                        "SELECT option1_name, option2_name, option3_name, option1, option2, option3 FROM products JOIN product_variants ON products.id = product_variants.product_id WHERE products.id = ? AND product_variants.shopify_gid = ?",
                        (self.pid, vg),
                    ).fetchone()
                    if row_opt:
                        for i in range(1, 4):
                            nm = str(row_opt[i - 1] or "").strip()
                            vv = str(row_opt[i + 2] or "").strip()
                            if nm and vv:
                                sel_map[nm.lower()] = vv
                except Exception:
                    sel_map = {}

            # Fallback: parse raw_json.selectedOptions
            if not sel_map and raw_json:
                try:
                    obj = json.loads(raw_json)
                except Exception:
                    obj = None
                if isinstance(obj, dict):
                    sel = obj.get("selectedOptions")
                    if isinstance(sel, list):
                        for it in sel:
                            if not isinstance(it, dict):
                                continue
                            n = str(it.get("name") or "").strip()
                            v = str(it.get("value") or "").strip()
                            if n and v:
                                sel_map[n.lower()] = v
                # Strip Shopify single-variant placeholder: Title=Default Title
                try:
                    if sel_map.get("title", "").strip().lower() == "default title":
                        sel_map.pop("title", None)
                except Exception:
                    pass

            # Build ordered strings
            parts: List[str] = []
            title_parts: List[str] = []

            if option_order:
                for nm in option_order:
                    v = sel_map.get(nm.lower())
                    if v:
                        parts.append(f"{nm}={v}")
                        title_parts.append(v)
            else:
                # No option_order: show whatever we have, sorted by name
                for nm_lc in sorted(sel_map.keys()):
                    parts.append(f"{nm_lc}={sel_map[nm_lc]}")

            selected_str = " | ".join(parts)
            display_title = " / ".join(title_parts) if title_parts else ""
            return display_title, selected_str

        def load_variants() -> List[Dict[str, Any]]:
            media_map = load_media_map()
            if variants_has_image_media:
                rows = self.db.conn.execute(
                    """
                    SELECT id,
                           shopify_gid,
                           title,
                           sku,
                           barcode,
                           price,
                           compare_at_price,
                           raw_json,
                           image_media_id
                    FROM product_variants
                    WHERE product_id = ?
                    ORDER BY id
                    """,
                    (self.pid,),
                ).fetchall()
            else:
                rows = self.db.conn.execute(
                    """
                    SELECT id,
                           shopify_gid,
                           title,
                           sku,
                           barcode,
                           price,
                           compare_at_price,
                           raw_json
                    FROM product_variants
                    WHERE product_id = ?
                    ORDER BY id
                    """,
                    (self.pid,),
                ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                variant_gid = str(r[1] or "")
                raw = str(r[7] or "")
                db_title = str(r[2] or "")
                disp_title, opts_str = variant_opt_str(variant_gid, raw)
                image_media_id = r[8] if variants_has_image_media else None
                image_url = ""
                image_media_type = ""
                if image_media_id is not None:
                    try:
                        media_info = media_map.get(int(image_media_id), {})
                        image_url = str(media_info.get("url") or "")
                        image_media_type = str(media_info.get("media_type") or "")
                    except Exception:
                        image_url = ""
                        image_media_type = ""
                out.append(
                    {
                        "id": int(r[0]),
                        "variant_gid": variant_gid,
                        "title": disp_title or db_title,
                        "sku": str(r[3] or ""),
                        "barcode": str(r[4] or ""),
                        "price": str(r[5] or ""),
                        "compare_at_price": str(r[6] or ""),
                        "opts": opts_str,
                        "image_url": image_url,
                        "image_media_type": image_media_type,
                        "image_media_id": image_media_id,
                    }
                )
            return out

        def render(rows: List[Dict[str, Any]]) -> None:
            state["rendering"] = True
            try:
                tbl.blockSignals(True)
                prev_selected = current_variant_id()
                tbl.setRowCount(0)
                for rec in rows:
                    r = tbl.rowCount()
                    tbl.insertRow(r)

                    tbl.setItem(
                        r,
                        0,
                        self._render_media_thumb_item(
                            rec.get("image_url"), rec.get("image_media_type")
                        ),
                    )
                    tbl.setItem(r, 1, QTableWidgetItem(str(rec["id"])))
                    tbl.setItem(r, 2, QTableWidgetItem(rec["title"]))
                    tbl.setItem(r, 3, QTableWidgetItem(rec["opts"]))

                    tbl.setItem(r, 4, QTableWidgetItem(rec["sku"]))
                    tbl.setItem(r, 5, QTableWidgetItem(rec["barcode"]))
                    tbl.setItem(r, 6, QTableWidgetItem(rec["price"]))
                    tbl.setItem(r, 7, QTableWidgetItem(rec["compare_at_price"]))

                    # make first 4 cols read-only
                    for cc in (0, 1, 2, 3):
                        it = tbl.item(r, cc)
                        if it is not None:
                            it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if prev_selected is not None:
                    for r in range(tbl.rowCount()):
                        it = tbl.item(r, 1)
                        if it and it.text().strip() == str(prev_selected):
                            tbl.selectRow(r)
                            break
            finally:
                tbl.blockSignals(False)
                state["rendering"] = False

        def set_variant_media_enabled(enabled: bool) -> None:
            variant_media_tbl.setEnabled(enabled)
            btn_vm_add.setEnabled(enabled)
            btn_vm_remove.setEnabled(enabled)
            btn_vm_primary.setEnabled(enabled and variants_has_image_media)
            btn_vm_clear.setEnabled(enabled and variants_has_image_media)

        def clear_variant_media() -> None:
            variant_media_tbl.setRowCount(0)
            variant_media_count.setText("Linked media: 0")

        def load_variant_media_rows(variant_id: int) -> List[Dict[str, Any]]:
            if not variant_media_available:
                return []
            role_expr = "vm.role" if variant_media_has_role else "NULL AS role"
            pos_expr = "vm.position" if variant_media_has_pos else "NULL AS position"
            order_expr = "vm.position" if variant_media_has_pos else "vm.id"
            try:
                rows = self.db.conn.execute(
                    f"""
                    SELECT vm.id,
                           pm.id,
                           pm.media_type,
                           pm.url,
                           pm.alt_text,
                           {role_expr},
                           {pos_expr}
                    FROM variant_media vm
                    JOIN product_media pm ON pm.id = vm.media_id
                    WHERE vm.variant_id=?
                    ORDER BY COALESCE({order_expr}, 999999), vm.id
                    """,
                    (variant_id,),
                ).fetchall()
            except Exception:
                return []
            out: List[Dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "link_id": r[0],
                        "media_id": r[1],
                        "media_type": str(r[2] or ""),
                        "url": str(r[3] or ""),
                        "alt_text": str(r[4] or ""),
                        "role": str(r[5] or ""),
                        "position": r[6],
                    }
                )
            return out

        def render_variant_media(rows: List[Dict[str, Any]]) -> None:
            variant_media_tbl.setRowCount(0)
            for rec in rows:
                r = variant_media_tbl.rowCount()
                variant_media_tbl.insertRow(r)

                thumb_item = self._render_media_thumb_item(
                    rec.get("url"), rec.get("media_type")
                )
                thumb_item.setData(Qt.ItemDataRole.UserRole + 2, rec.get("link_id"))
                thumb_item.setData(Qt.ItemDataRole.UserRole + 3, rec.get("media_id"))
                variant_media_tbl.setItem(r, 0, thumb_item)

                variant_media_tbl.setItem(
                    r, 1, QTableWidgetItem(rec.get("media_type") or "")
                )
                variant_media_tbl.setItem(r, 2, QTableWidgetItem(rec.get("url") or ""))
                variant_media_tbl.setItem(
                    r, 3, QTableWidgetItem(rec.get("alt_text") or "")
                )
                variant_media_tbl.setItem(r, 4, QTableWidgetItem(rec.get("role") or ""))
                variant_media_tbl.setItem(
                    r,
                    5,
                    QTableWidgetItem(
                        "" if rec.get("position") is None else str(rec.get("position"))
                    ),
                )

                for cc in range(1, 6):
                    it = variant_media_tbl.item(r, cc)
                    if it is not None:
                        it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
            variant_media_count.setText(f"Linked media: {len(rows)}")

        def refresh_variant_media_panel() -> None:
            if not variant_media_available:
                set_variant_media_enabled(False)
                variant_media_info.setVisible(True)
                clear_variant_media()
                return

            variant_media_info.setVisible(False)
            vid = current_variant_id()
            state["selected_variant_id"] = vid
            if not vid:
                set_variant_media_enabled(False)
                clear_variant_media()
                return

            set_variant_media_enabled(True)
            rows = load_variant_media_rows(vid)
            render_variant_media(rows)

        def selected_variant_media_link() -> Tuple[Optional[int], Optional[int]]:
            row = variant_media_tbl.currentRow()
            if row < 0:
                return (None, None)
            item = variant_media_tbl.item(row, 0)
            if item is None:
                return (None, None)
            link_id = item.data(Qt.ItemDataRole.UserRole + 2)
            media_id = item.data(Qt.ItemDataRole.UserRole + 3)
            try:
                link_id = int(link_id) if link_id is not None else None
            except Exception:
                link_id = None
            try:
                media_id = int(media_id) if media_id is not None else None
            except Exception:
                media_id = None
            return (link_id, media_id)

        def pick_media_id() -> Optional[int]:
            if not table_exists("product_media"):
                QMessageBox.information(
                    self, "Variant media", "No product media table found."
                )
                return None
            try:
                rows = self.db.conn.execute(
                    """
                    SELECT id, media_type, url, alt_text, position
                    FROM product_media
                    WHERE product_id=?
                    ORDER BY COALESCE(position, 999999), id
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                rows = []
            if not rows:
                QMessageBox.information(
                    self, "Variant media", "No media available for this product."
                )
                return None

            dlg = QDialog(self)
            dlg.setWindowTitle("Select media")
            dlg.resize(720, 420)
            v = QVBoxLayout(dlg)
            tbl_pick = QTableWidget(0, 5)
            tbl_pick.setHorizontalHeaderLabels(["Thumb", "Type", "URL", "Alt", "Pos"])
            tbl_pick.setSelectionBehavior(
                QAbstractItemView.SelectionBehavior.SelectRows
            )
            tbl_pick.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
            tbl_pick.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
            tbl_pick.verticalHeader().setVisible(False)
            tbl_pick.verticalHeader().setDefaultSectionSize(56)
            tbl_pick.setIconSize(QSize(48, 48))
            ph = tbl_pick.horizontalHeader()
            ph.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            ph.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            ph.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            ph.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            ph.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            tbl_pick.setColumnWidth(0, 56)
            v.addWidget(tbl_pick, 1)

            for r in rows:
                media_id, media_type, url, alt_text, pos = r
                row_idx = tbl_pick.rowCount()
                tbl_pick.insertRow(row_idx)
                thumb_item = self._render_media_thumb_item(
                    str(url or ""), str(media_type or "")
                )
                thumb_item.setData(Qt.ItemDataRole.UserRole + 2, media_id)
                tbl_pick.setItem(row_idx, 0, thumb_item)
                tbl_pick.setItem(row_idx, 1, QTableWidgetItem(str(media_type or "")))
                tbl_pick.setItem(row_idx, 2, QTableWidgetItem(str(url or "")))
                tbl_pick.setItem(row_idx, 3, QTableWidgetItem(str(alt_text or "")))
                tbl_pick.setItem(
                    row_idx, 4, QTableWidgetItem("" if pos is None else str(pos))
                )
                for cc in range(1, 5):
                    it = tbl_pick.item(row_idx, cc)
                    if it is not None:
                        it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)

            btns = QHBoxLayout()
            btns.addStretch(1)
            btn_cancel = QPushButton("Cancel")
            btn_ok = QPushButton("Select")
            btns.addWidget(btn_cancel)
            btns.addWidget(btn_ok)
            v.addLayout(btns)
            btn_cancel.clicked.connect(dlg.reject)
            btn_ok.clicked.connect(dlg.accept)
            tbl_pick.doubleClicked.connect(dlg.accept)

            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            row = tbl_pick.currentRow()
            if row < 0:
                return None
            item = tbl_pick.item(row, 0)
            if item is None:
                return None
            media_id = item.data(Qt.ItemDataRole.UserRole + 2)
            try:
                return int(media_id)
            except Exception:
                return None

        def add_variant_media_link() -> None:
            if not variant_media_available:
                QMessageBox.information(
                    self,
                    "Variant media",
                    "Variant media linking is not available (variant_media table missing).",
                )
                return
            variant_id = current_variant_id()
            if not variant_id:
                return
            media_id = pick_media_id()
            if not media_id:
                return
            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")
                next_pos = None
                if variant_media_has_pos:
                    row = self.db.conn.execute(
                        "SELECT MAX(position) FROM variant_media WHERE variant_id=?",
                        (variant_id,),
                    ).fetchone()
                    try:
                        next_pos = int(row[0]) + 1 if row and row[0] is not None else 1
                    except Exception:
                        next_pos = 1

                cols = ["variant_id", "media_id"]
                vals: List[Any] = [variant_id, media_id]
                if variant_media_has_role:
                    cols.append("role")
                    vals.append(None)
                if variant_media_has_pos:
                    cols.append("position")
                    vals.append(next_pos)
                if variant_media_has_created:
                    cols.append("created_at")
                    vals.append(ts)
                if variant_media_has_updated:
                    cols.append("updated_at")
                    vals.append(ts)

                placeholders = ", ".join(["?"] * len(vals))
                sql = f"INSERT OR IGNORE INTO variant_media ({', '.join(cols)}) VALUES ({placeholders})"
                self.db.conn.execute(sql, tuple(vals))
                _mark_variant_changed(variant_id, "variant_media")
                self.db.conn.commit()
                self._mark_product_changed("variants")
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Variant media", str(e))
                return
            refresh_variant_media_panel()

        def remove_variant_media_link() -> None:
            if not variant_media_available:
                return
            variant_id = current_variant_id()
            if not variant_id:
                return
            link_id, _media_id = selected_variant_media_link()
            if not link_id:
                return
            try:
                self.db.conn.execute("BEGIN")
                self.db.conn.execute("DELETE FROM variant_media WHERE id=?", (link_id,))
                _mark_variant_changed(variant_id, "variant_media")
                self.db.conn.commit()
                self._mark_product_changed("variants")
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Variant media", str(e))
                return
            refresh_variant_media_panel()

        def set_primary_media() -> None:
            if not variants_has_image_media:
                QMessageBox.information(
                    self, "Variant media", "image_media_id column not available."
                )
                return
            variant_id = current_variant_id()
            if not variant_id:
                return
            _link_id, media_id = selected_variant_media_link()
            if not media_id:
                return
            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")
                self.db.conn.execute(
                    """
                    UPDATE product_variants
                       SET image_media_id=?,
                           updated_at=?
                     WHERE id=?
                    """,
                    (media_id, ts, variant_id),
                )
                _mark_variant_changed(variant_id, "image_media_id")
                self.db.conn.commit()
                self._mark_product_changed("variants")
            except Exception as e:
                QMessageBox.critical(self, "Variant media", str(e))
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                return
            render(load_variants())
            refresh_variant_media_panel()

        def clear_primary_media() -> None:
            if not variants_has_image_media:
                QMessageBox.information(
                    self, "Variant media", "image_media_id column not available."
                )
                return
            variant_id = current_variant_id()
            if not variant_id:
                return
            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")
                self.db.conn.execute(
                    """
                    UPDATE product_variants
                       SET image_media_id=NULL,
                           updated_at=?
                     WHERE id=?
                    """,
                    (ts, variant_id),
                )
                _mark_variant_changed(variant_id, "image_media_id")
                self.db.conn.commit()
                self._mark_product_changed("variants")
            except Exception as e:
                QMessageBox.critical(self, "Variant media", str(e))
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                return
            render(load_variants())
            refresh_variant_media_panel()

        def save() -> None:
            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")
                for r in range(tbl.rowCount()):
                    vid = int((tbl.item(r, 1).text() or "0").strip())
                    sku = (tbl.item(r, 4).text() or "").strip()
                    barcode = (tbl.item(r, 5).text() or "").strip()
                    price = (tbl.item(r, 6).text() or "").strip()
                    ca = (tbl.item(r, 7).text() or "").strip()

                    self.db.conn.execute(
                        """
                        UPDATE product_variants
                           SET sku=?,
                               barcode=?,
                               price=?,
                               compare_at_price=?,
                               changed=1,
                               changed_columns='sku,barcode,price,compare_at_price',
                               updated_at=?
                         WHERE id=?
                        """,
                        (sku, barcode, price, ca, ts, vid),
                    )

                self.db.conn.commit()
                self._mark_product_changed("variants")
                # refresh UI titles/selected options after save
                try:
                    self._refresh_variants_ui()
                except Exception:
                    pass
                state["dirty"] = False
                btn_save.setEnabled(False)
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Variants", str(e))

        tbl.itemChanged.connect(lambda _it: set_dirty())
        btn_save.clicked.connect(save)
        btn_vm_add.clicked.connect(add_variant_media_link)
        btn_vm_remove.clicked.connect(remove_variant_media_link)
        btn_vm_primary.clicked.connect(set_primary_media)
        btn_vm_clear.clicked.connect(clear_primary_media)

        def on_variant_selection_changed() -> None:
            if state["rendering"]:
                return
            refresh_variant_media_panel()

        tbl.itemSelectionChanged.connect(on_variant_selection_changed)

        def autosave_variants_if_dirty() -> None:
            if not btn_save.isEnabled():
                return
            try:
                save()
            except Exception:
                pass

        self._autosave_variants = autosave_variants_if_dirty

        render(load_variants())
        refresh_variant_media_panel()

        def refresh_variants_tab() -> None:
            nonlocal option_order
            option_order = _load_option_order()
            render(load_variants())
            refresh_variant_media_panel()

        self._variants_refresh_cb = refresh_variants_tab

        tabs.addTab(w, "Variants")

    # ---------------------------
    # All fields tab (dynamic columns)
    # ---------------------------

    def _build_all_fields_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        sub_tabs = QTabWidget()
        lay.addWidget(sub_tabs, 1)

        def open_main_tab(name: str) -> None:
            for i in range(tabs.count()):
                if tabs.tabText(i) == name:
                    tabs.setCurrentIndex(i)
                    return

        def table_exists(name: str) -> bool:
            try:
                row = self.db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (name,),
                ).fetchone()
                return bool(row)
            except Exception:
                return False

        def table_columns(name: str) -> Set[str]:
            try:
                rows = self.db.conn.execute(f"PRAGMA table_info({name})").fetchall()
                return {r[1] for r in rows}
            except Exception:
                return set()

        def is_long_text(text: str) -> bool:
            return len(text) > 80 or "\n" in text

        def truncate_text(text: str) -> str:
            if not is_long_text(text):
                return text
            return text[:77] + "..."

        # ---------------------------
        # Product sub-tab
        # ---------------------------

        product_tab = QWidget()
        product_lay = QVBoxLayout(product_tab)

        product_tbl = QTableWidget(0, 2)
        product_tbl.setHorizontalHeaderLabels(["Field", "Value"])
        product_tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        product_tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        product_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        product_tbl.verticalHeader().setVisible(False)
        product_hdr = product_tbl.horizontalHeader()
        product_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        product_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        product_lay.addWidget(product_tbl, 1)

        cols: List[str] = []
        values: Dict[str, Any] = {}
        try:
            cols = [
                r[1]
                for r in self.db.conn.execute("PRAGMA table_info(products)").fetchall()
            ]
            row = self.db.conn.execute(
                "SELECT * FROM products WHERE id=?",
                (self.pid,),
            ).fetchone()
            if row:
                values = {cols[i]: row[i] for i in range(len(cols))}
        except Exception:
            cols = list(self.product.keys())
            values = dict(self.product)

        product_tbl.setRowCount(len(cols))
        for i, field in enumerate(cols):
            item = QTableWidgetItem(field)
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            product_tbl.setItem(i, 0, item)
            val_str = "" if values.get(field) is None else str(values.get(field))
            val_item = QTableWidgetItem(truncate_text(val_str))
            val_item.setFlags(val_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            val_item.setToolTip(val_str)
            product_tbl.setItem(i, 1, val_item)

        sub_tabs.addTab(product_tab, "Product")

        # ---------------------------
        # Metafields sub-tab
        # ---------------------------

        meta_tab = QWidget()
        meta_lay = QVBoxLayout(meta_tab)
        meta_row = QHBoxLayout()
        meta_count = QLabel("Count: 0")
        meta_btn = QPushButton("Open Metafields tab")
        meta_btn.clicked.connect(lambda: open_main_tab("Metafields"))
        meta_row.addWidget(meta_count)
        meta_row.addStretch(1)
        meta_row.addWidget(meta_btn)
        meta_lay.addLayout(meta_row)

        meta_tbl = QTableWidget(0, 4)
        meta_tbl.setHorizontalHeaderLabels(["Namespace", "Key", "Type", "Value"])
        meta_tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        meta_tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        meta_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        meta_tbl.verticalHeader().setVisible(False)
        meta_hdr = meta_tbl.horizontalHeader()
        meta_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        meta_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        meta_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        meta_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        meta_lay.addWidget(meta_tbl, 1)

        meta_rows: List[Tuple[Any, Any, Any, Any]] = []
        if table_exists("product_metafields"):
            try:
                meta_rows = self.db.conn.execute(
                    """
                    SELECT namespace, key, type, value
                    FROM product_metafields
                    WHERE product_id=?
                    ORDER BY namespace, key
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                meta_rows = []
        meta_tbl.setRowCount(len(meta_rows))
        for i, r in enumerate(meta_rows):
            for c, val in enumerate(r):
                s = "" if val is None else str(val)
                it = QTableWidgetItem(truncate_text(s))
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(s)
                meta_tbl.setItem(i, c, it)
        meta_count.setText(f"Count: {len(meta_rows)}")

        sub_tabs.addTab(meta_tab, "Metafields")

        # ---------------------------
        # Options sub-tab
        # ---------------------------

        options_tab = QWidget()
        options_lay = QVBoxLayout(options_tab)
        options_row = QHBoxLayout()
        options_count = QLabel("Count: 0")
        options_btn = QPushButton("Open Options tab")
        options_btn.clicked.connect(lambda: open_main_tab("Options"))
        options_row.addWidget(options_count)
        options_row.addStretch(1)
        options_row.addWidget(options_btn)
        options_lay.addLayout(options_row)

        options_tbl = QTableWidget(0, 3)
        options_tbl.setHorizontalHeaderLabels(["Pos", "Name", "Values"])
        options_tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        options_tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        options_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        options_tbl.verticalHeader().setVisible(False)
        options_hdr = options_tbl.horizontalHeader()
        options_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        options_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        options_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        options_lay.addWidget(options_tbl, 1)

        option_rows: List[Tuple[Any, Any, Any]] = []
        if table_exists("product_options"):
            try:
                option_rows = self.db.conn.execute(
                    """
                    SELECT position, name, values_json
                    FROM product_options
                    WHERE product_id=?
                    ORDER BY position
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                option_rows = []
        else:
            prod_cols = table_columns("products")
            for i in range(1, 4):
                name_col = f"option{i}_name"
                values_col = f"option{i}_values_json"
                if name_col not in prod_cols and values_col not in prod_cols:
                    continue
                nm = values.get(name_col) if values else ""
                vals = values.get(values_col) if values else ""
                if not (str(nm or "").strip() or str(vals or "").strip()):
                    continue
                option_rows.append((i, nm, vals))

        options_tbl.setRowCount(len(option_rows))
        for i, r in enumerate(option_rows):
            pos, name, vals_raw = r
            try:
                vals = json.loads(vals_raw) if vals_raw else []
                if isinstance(vals, list):
                    vals_str = ", ".join([str(v) for v in vals if str(v).strip()])
                else:
                    vals_str = str(vals)
            except Exception:
                vals_str = "" if vals_raw is None else str(vals_raw)
            cells = [pos, name, vals_str]
            for c, val in enumerate(cells):
                s = "" if val is None else str(val)
                it = QTableWidgetItem(truncate_text(s))
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(s)
                options_tbl.setItem(i, c, it)
        options_count.setText(f"Count: {len(option_rows)}")

        sub_tabs.addTab(options_tab, "Options")

        # ---------------------------
        # Variants sub-tab
        # ---------------------------

        variants_tab = QWidget()
        variants_lay = QVBoxLayout(variants_tab)
        variants_row = QHBoxLayout()
        variants_count = QLabel("Count: 0")
        variants_btn = QPushButton("Open Variants tab")
        variants_btn.clicked.connect(lambda: open_main_tab("Variants"))
        variants_row.addWidget(variants_count)
        variants_row.addStretch(1)
        variants_row.addWidget(variants_btn)
        variants_lay.addLayout(variants_row)

        variants_tbl = QTableWidget(0, 8)
        variants_tbl.setHorizontalHeaderLabels(
            ["GID", "Title", "SKU", "Price", "Compare-at", "Opt1", "Opt2", "Opt3"]
        )
        variants_tbl.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        variants_tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        variants_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        variants_tbl.verticalHeader().setVisible(False)
        variants_hdr = variants_tbl.horizontalHeader()
        variants_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        variants_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        variants_hdr.setSectionResizeMode(7, QHeaderView.ResizeMode.ResizeToContents)
        variants_lay.addWidget(variants_tbl, 1)

        variant_rows: List[Tuple[Any, ...]] = []
        if table_exists("product_variants"):
            try:
                variant_rows = self.db.conn.execute(
                    """
                    SELECT shopify_gid, title, sku, price, compare_at_price, option1, option2, option3
                    FROM product_variants
                    WHERE product_id=?
                    ORDER BY id
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                variant_rows = []
        variants_tbl.setRowCount(len(variant_rows))
        for i, r in enumerate(variant_rows):
            for c, val in enumerate(r):
                s = "" if val is None else str(val)
                it = QTableWidgetItem(truncate_text(s))
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(s)
                variants_tbl.setItem(i, c, it)
        variants_count.setText(f"Count: {len(variant_rows)}")

        sub_tabs.addTab(variants_tab, "Variants")

        # ---------------------------
        # Media sub-tab
        # ---------------------------

        media_tab = QWidget()
        media_lay = QVBoxLayout(media_tab)
        media_row = QHBoxLayout()
        media_count = QLabel("Count: 0")
        media_btn = QPushButton("Open Media tab")
        media_btn.clicked.connect(lambda: open_main_tab("Media"))
        media_row.addWidget(media_count)
        media_row.addStretch(1)
        media_row.addWidget(media_btn)
        media_lay.addLayout(media_row)

        media_tbl = QTableWidget(0, 5)
        self._all_media_tbl = media_tbl
        media_tbl.setHorizontalHeaderLabels(["Thumb", "Type", "URL", "Alt", "Pos"])
        media_tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        media_tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        media_tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        media_tbl.verticalHeader().setVisible(False)
        media_tbl.verticalHeader().setDefaultSectionSize(56)
        media_tbl.setIconSize(QSize(48, 48))
        media_hdr = media_tbl.horizontalHeader()
        media_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        media_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        media_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        media_hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        media_hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        media_tbl.setColumnWidth(0, 56)
        media_lay.addWidget(media_tbl, 1)

        media_tbl.cellClicked.connect(
            lambda r, c, t=media_tbl: self._on_media_table_clicked(
                t, r, c, url_col=2, thumb_col=0
            )
        )

        media_rows: List[Tuple[Any, Any, Any, Any]] = []
        if table_exists("product_media"):
            try:
                media_rows = self.db.conn.execute(
                    """
                    SELECT media_type, url, alt_text, position
                    FROM product_media
                    WHERE product_id=?
                    ORDER BY COALESCE(position, 999999), id
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                media_rows = []

        media_tbl.setRowCount(len(media_rows))
        for i, r in enumerate(media_rows):
            media_type, url, alt, pos = r
            media_tbl.setItem(
                i,
                0,
                self._render_media_thumb_item(str(url or ""), str(media_type or "")),
            )
            cells = [media_type, url, alt, pos]
            for c, val in enumerate(cells, start=1):
                s = "" if val is None else str(val)
                it = QTableWidgetItem(truncate_text(s))
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(s)
                media_tbl.setItem(i, c, it)
        media_count.setText(f"Count: {len(media_rows)}")

        sub_tabs.addTab(media_tab, "Media")

        tabs.addTab(w, "All fields")

    # ---------------------------
    # Media tab (product_media manager)
    # ---------------------------

    def _build_media_tab(self, tabs: QTabWidget) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        btn_row = QHBoxLayout()
        btn_add = QPushButton("Add URL...")
        btn_remove = QPushButton("Remove selected")
        btn_up = QPushButton("Move up")
        btn_down = QPushButton("Move down")
        btn_save = QPushButton("Save")
        btn_row.addWidget(btn_add)
        btn_row.addWidget(btn_remove)
        btn_row.addWidget(btn_up)
        btn_row.addWidget(btn_down)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        lay.addLayout(btn_row)

        tbl = QTableWidget(0, 6)
        self._media_tbl = tbl
        tbl.setHorizontalHeaderLabels(["Thumb", "Pos", "Type", "URL", "Alt", "Changed"])
        tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        tbl.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        tbl.verticalHeader().setVisible(False)
        tbl.verticalHeader().setDefaultSectionSize(56)
        tbl.setIconSize(QSize(48, 48))
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        tbl.setColumnWidth(0, 56)
        lay.addWidget(tbl, 1)

        tbl.cellClicked.connect(
            lambda r, c, t=tbl: self._on_media_table_clicked(
                t, r, c, url_col=3, thumb_col=0
            )
        )

        def load_media_rows() -> List[Dict[str, Any]]:
            try:
                rows = self.db.conn.execute(
                    """
                    SELECT id, media_type, url, alt_text, position, preview_image_url, changed
                    FROM product_media
                    WHERE product_id=?
                    ORDER BY COALESCE(position, 999999), id
                    """,
                    (self.pid,),
                ).fetchall()
            except Exception:
                return []
            out: List[Dict[str, Any]] = []
            for r in rows:
                out.append(
                    {
                        "id": int(r[0]),
                        "media_type": str(r[1] or ""),
                        "url": str(r[2] or ""),
                        "alt_text": str(r[3] or ""),
                        "position": r[4],
                        "preview_image_url": str(r[5] or ""),
                        "changed": r[6] if r[6] is not None else 0,
                    }
                )
            return out

        def render(rows: List[Dict[str, Any]]) -> None:
            tbl.setRowCount(0)
            for rec in rows:
                r = tbl.rowCount()
                tbl.insertRow(r)

                tbl.setItem(
                    r, 0, self._render_media_thumb_item(rec["url"], rec["media_type"])
                )

                pos_item = QTableWidgetItem(
                    "" if rec["position"] is None else str(rec["position"])
                )
                pos_item.setData(Qt.ItemDataRole.UserRole, rec["id"])
                tbl.setItem(r, 1, pos_item)

                type_item = QTableWidgetItem(rec["media_type"])
                type_item.setFlags(type_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                tbl.setItem(r, 2, type_item)

                url_item = QTableWidgetItem(rec["url"])
                url_item.setToolTip(rec["url"])
                url_item.setFlags(url_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                tbl.setItem(r, 3, url_item)

                alt_item = QTableWidgetItem(rec["alt_text"])
                tbl.setItem(r, 4, alt_item)

                ch_item = QTableWidgetItem(str(rec["changed"]))
                ch_item.setFlags(ch_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                tbl.setItem(r, 5, ch_item)

        def rows_from_table() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            for r in range(tbl.rowCount()):
                pos_item = tbl.item(r, 1)
                rec_id = pos_item.data(Qt.ItemDataRole.UserRole) if pos_item else None
                out.append(
                    {
                        "id": int(rec_id) if rec_id is not None else 0,
                        "media_type": (tbl.item(r, 2).text() or "")
                        if tbl.item(r, 2)
                        else "",
                        "url": (tbl.item(r, 3).text() or "") if tbl.item(r, 3) else "",
                        "alt_text": (tbl.item(r, 4).text() or "")
                        if tbl.item(r, 4)
                        else "",
                        "position": (tbl.item(r, 1).text() or "")
                        if tbl.item(r, 1)
                        else "",
                        "changed": (tbl.item(r, 5).text() or "")
                        if tbl.item(r, 5)
                        else "",
                    }
                )
            return out

        def renumber_positions() -> None:
            for r in range(tbl.rowCount()):
                item = tbl.item(r, 1)
                if item is not None:
                    item.setText(str(r + 1))

        def add_url() -> None:
            url, ok = QInputDialog.getText(self, "Add media", "URL")
            if not ok or not url.strip():
                return
            media_types = ["MediaImage", "Video", "ExternalVideo", "Model3d", ""]
            media_type, ok = QInputDialog.getItem(
                self, "Add media", "Media type", media_types, 0, False
            )
            if not ok:
                return
            try:
                row = self.db.conn.execute(
                    "SELECT MAX(position) FROM product_media WHERE product_id=?",
                    (self.pid,),
                ).fetchone()
                max_pos = int(row[0]) if row and row[0] is not None else 0
            except Exception:
                max_pos = 0

            position = max_pos + 1
            preview_url = url if media_type == "MediaImage" else ""
            ts = _now_iso()
            try:
                self.db.conn.execute(
                    """
                    INSERT INTO product_media
                        (product_id, shopify_gid, media_type, url, alt_text, position,
                         preview_image_url, sources_json, raw_json, changed, changed_columns,
                         created_at, updated_at)
                    VALUES (?, NULL, ?, ?, ?, ?, ?, NULL, NULL, 1, ?, ?, ?)
                    """,
                    (
                        self.pid,
                        media_type,
                        url,
                        "",
                        position,
                        preview_url,
                        "url,media_type,position",
                        ts,
                        ts,
                    ),
                )
                self.db.conn.commit()
                self._mark_product_changed("media")
                render(load_media_rows())
            except Exception as e:
                QMessageBox.critical(self, "Media", str(e))

        def remove_selected() -> None:
            row = tbl.currentRow()
            if row < 0:
                return
            pos_item = tbl.item(row, 1)
            if pos_item is None:
                return
            rec_id = pos_item.data(Qt.ItemDataRole.UserRole)
            if rec_id is None:
                return
            try:
                gid_row = self.db.conn.execute(
                    "SELECT shopify_gid FROM product_media WHERE id=?",
                    (int(rec_id),),
                ).fetchone()
                if gid_row and gid_row[0]:
                    QMessageBox.warning(
                        self,
                        "Remove media",
                        "This will remove locally; upload will be needed to affect Shopify.",
                    )
            except Exception:
                pass
            try:
                self.db.conn.execute(
                    "DELETE FROM product_media WHERE id=?", (int(rec_id),)
                )
                self.db.conn.commit()
                self._mark_product_changed("media")
                render(load_media_rows())
            except Exception as e:
                QMessageBox.critical(self, "Media", str(e))

        def move_row(delta: int) -> None:
            row = tbl.currentRow()
            if row < 0:
                return
            new_row = row + delta
            if new_row < 0 or new_row >= tbl.rowCount():
                return
            rows = rows_from_table()
            rows[row], rows[new_row] = rows[new_row], rows[row]
            render(rows)
            renumber_positions()
            tbl.selectRow(new_row)

        def save() -> None:
            ts = _now_iso()
            try:
                self.db.conn.execute("BEGIN")
                for r in range(tbl.rowCount()):
                    pos_item = tbl.item(r, 1)
                    if pos_item is None:
                        continue
                    rec_id = pos_item.data(Qt.ItemDataRole.UserRole)
                    if rec_id is None:
                        continue
                    alt = (tbl.item(r, 4).text() or "") if tbl.item(r, 4) else ""
                    position = r + 1
                    pos_item.setText(str(position))
                    self.db.conn.execute(
                        """
                        UPDATE product_media
                           SET alt_text=?,
                               position=?,
                               changed=1,
                               changed_columns='alt_text,position',
                               updated_at=?
                         WHERE id=?
                        """,
                        (alt, position, ts, int(rec_id)),
                    )
                self.db.conn.commit()
                self._mark_product_changed("media")
                render(load_media_rows())
            except Exception as e:
                try:
                    self.db.conn.rollback()
                except Exception:
                    pass
                QMessageBox.critical(self, "Media", str(e))

        btn_add.clicked.connect(add_url)
        btn_remove.clicked.connect(remove_selected)
        btn_up.clicked.connect(lambda: move_row(-1))
        btn_down.clicked.connect(lambda: move_row(1))
        btn_save.clicked.connect(save)

        render(load_media_rows())

        tabs.addTab(w, "Media")

    # ---------------------------
    # Close event: autosave safe tabs
    # ---------------------------

    def closeEvent(self, event) -> None:  # type: ignore[override]
        for attr in (
            "_autosave_basics",
            "_autosave_tags",
            "_autosave_metafields",
            "_autosave_options",
            "_autosave_variants",
        ):
            try:
                fn = getattr(self, attr, None)
                if callable(fn):
                    fn()
            except Exception:
                pass
        super().closeEvent(event)
