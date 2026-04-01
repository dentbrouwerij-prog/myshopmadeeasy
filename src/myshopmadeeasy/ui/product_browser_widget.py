# src/myshopmadeeasy/ui/product_browser_widget.py
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import (
    Qt,
    QByteArray,
    QAbstractTableModel,
    QAbstractListModel,
    QModelIndex,
    pyqtSignal,
    QSize,
    QTimer,
    QItemSelectionModel,
    QEvent,
    QSortFilterProxyModel,
    QRect,
    QRectF,
)
from PyQt6.QtGui import (
    QColor,
    QBrush,
    QIcon,
    QFontMetrics,
    QAction,
    QPen,
    QPalette,
    QPainter,
    QPixmap,
)
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QTableView,
    QListView,
    QStackedWidget,
    QLabel,
    QMessageBox,
    QAbstractItemView,
    QTextEdit,
    QCheckBox,
    QScrollArea,
    QWidget,
    QLineEdit,
    QHeaderView,
    QInputDialog,
    QMenu,
    QToolButton,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QStyle,
    QSizePolicy,
)

from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.sync.sync_plan import SyncEngine
from myshopmadeeasy.ui.sync_preview_dialog import SyncPreviewDialog
from myshopmadeeasy.ui.filter_builder import (
    FilterClause,
    ProductFilterProxy,
    FilterBuilderDialog,
    clauses_from_json,
    summarize_clauses,
)
from myshopmadeeasy.ui.collection_metafield_utils import (
    collection_mf_key,
    collection_mf_legacy_keys,
    collection_mf_namespace,
)
from myshopmadeeasy.ui.saved_filters_dialog import SavedFiltersDialog
from myshopmadeeasy.ui.settings_store import app_settings
from myshopmadeeasy.ui.shopify_write_guard import (
    get_write_client_or_warn,
    log_shopify_write_operation,
)
from myshopmadeeasy.ui.thumb_loader import ThumbLoader
from myshopmadeeasy.ui.warnings_copy import build_app_managed_warning_text
from myshopmadeeasy.ui.flow_layout import FlowLayout

HIDDEN_OPTIONS_BODY_SNIPPET = "hidden product used with the Product Options application"
APP_MANAGED_DETECTION_THRESHOLD = 4


@dataclass
class ProductBrowserConfig:
    # behavior
    selection_mode: bool = False
    allow_open_details: bool = True

    # subset
    product_id_allowlist: Optional[List[int]] = None
    product_gid_allowlist: Optional[List[str]] = None

    # UI toggles
    show_status_label: bool = True
    show_filters_status_label: bool = True
    show_last_index_label: bool = True

    enable_reload_from_shopify: bool = True
    enable_columns_button: bool = True
    enable_saved_filters_button: bool = True
    enable_show_hidden_options_checkbox: bool = True
    enable_grid_toggle_button: bool = True

    enable_adhoc_filter: bool = False
    enable_clear_button: bool = False
    enable_upload_button: bool = False
    enable_collections_button: bool = False
    enable_metaobjects_button: bool = False

    show_selection_footer: bool = False


@dataclass
class SessionFilterPreset:
    key: str
    name: str
    filters: List[FilterClause]
    enabled: bool = True
    summary: str = ""
    locked: bool = False
    focus_entry: Dict[str, Any] | None = None


MEMBERSHIP_STATE_COLORS = {
    "IN_COLLECTION": QColor("#3FAF4D"),
    "NOT_IN_COLLECTION": QColor("#E0E0E0"),
    "PENDING_ADD": QColor("#9CCC65"),
    "PENDING_REMOVE": QColor("#D9822B"),
    "UNKNOWN": QColor("#B0B0B0"),
}

MEMBERSHIP_FILL_COLORS = {
    "IN_COLLECTION": QColor(63, 175, 77, 58),
    "PENDING_ADD": QColor(156, 204, 101, 72),
    "PENDING_REMOVE": QColor(217, 130, 43, 64),
}


DEFAULT_UI_FLAGS_EDITOR = {
    "show_status_label": True,
    "show_saved_filters": True,
    "show_columns_button": True,
    "show_reload_button": False,
    "show_clear_button": False,
    "show_ad_hoc_filter": False,
    "show_upload_button": False,
    "show_show_hidden_options_checkbox": True,
    "show_collections_button": False,
    "show_metaobjects_button": False,
    "show_view_toggle_button": True,
    "show_filters_status_label": True,
    "show_last_index_label": True,
}


DEFAULT_UI_FLAGS_SELECTOR = {
    "show_status_label": False,
    "show_saved_filters": True,
    "show_columns_button": True,
    "show_reload_button": False,
    "show_clear_button": False,
    "show_ad_hoc_filter": False,
    "show_upload_button": False,
    "show_show_hidden_options_checkbox": True,
    "show_collections_button": False,
    "show_metaobjects_button": False,
    "show_view_toggle_button": True,
    "show_filters_status_label": False,
    "show_last_index_label": False,
}


def _resolve_ui_flags(mode: str, overrides: dict[str, bool] | None) -> dict[str, bool]:
    base = DEFAULT_UI_FLAGS_EDITOR if mode == "editor" else DEFAULT_UI_FLAGS_SELECTOR
    merged = dict(base)
    if overrides:
        for key, val in overrides.items():
            merged[key] = bool(val)
    return merged


def _normalize_whitelist_ids(ids: Optional[List[int]]) -> Optional[List[int]]:
    if ids is None:
        return None
    seen: Set[int] = set()
    norm: List[int] = []
    for v in ids:
        try:
            pid = int(v)
        except Exception:
            continue
        if pid in seen:
            continue
        seen.add(pid)
        norm.append(pid)
    return norm


def _normalize_whitelist_gids(gids: Optional[List[str]]) -> Optional[List[str]]:
    if gids is None:
        return None
    seen: Set[str] = set()
    norm: List[str] = []
    for v in gids:
        s = str(v or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        norm.append(s)
    return norm


CHANGED_ROW_TOOLTIP = (
    "Amber 'Changed' badge means this product has local pending changes (changed=1 or changed_columns is not empty). "
    "This is unrelated to collection membership."
)
SEARCH_ACTIVE_LIMIT = 2000


def is_product_pending(row: Dict[str, Any] | None) -> bool:
    if not row:
        return False
    try:
        if int(row.get("changed") or 0) == 1:
            return True
    except Exception:
        pass
    return str(row.get("changed_columns") or "").strip() != ""


def is_hidden_options_product(row: Dict[str, Any]) -> bool:
    try:
        product_type = (row.get("product_type") or "").strip()
        if product_type == "OPTIONS_HIDDEN_PRODUCTS":
            return True
        body_html = row.get("body_html")
        if body_html:
            return HIDDEN_OPTIONS_BODY_SNIPPET in str(body_html).lower()
    except Exception:
        return False
    return False


def _normalize_search_text(text: str) -> str:
    return " ".join(str(text or "").strip().split())


def _search_terms(text: str) -> List[str]:
    normalized = _normalize_search_text(text)
    if not normalized:
        return []
    raw_parts = [p.strip() for p in normalized.split(" ") if p.strip()]
    parts: List[str] = []
    for part in raw_parts:
        if part.lower() in {"or", "|"}:
            continue
        cleaned = part.strip(" ,;\"'")
        if cleaned:
            parts.append(cleaned)
    if not parts:
        parts = [normalized]
    seen: Set[str] = set()
    out: List[str] = []
    for part in parts:
        key = part.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(part)
        if len(out) >= 8:
            break
    return out


def _build_search_where_sql(
    search_text: str, *, include_variant_identity: bool = False
) -> tuple[str, tuple]:
    terms = _search_terms(search_text)
    if not terms:
        return ("", ())
    fields = ("title", "handle", "vendor", "product_type", "tags", "status")
    groups: List[str] = []
    params: List[str] = []
    for term in terms:
        like = f"%{term.lower()}%"
        inner: List[str] = []
        for field in fields:
            inner.append(f"LOWER(COALESCE(products.{field},'')) LIKE ?")
            params.append(like)
        if include_variant_identity:
            inner.append(
                "EXISTS ("
                "SELECT 1 FROM product_variants v "
                "WHERE v.product_id = products.id "
                "AND (LOWER(COALESCE(v.sku,'')) LIKE ? OR LOWER(COALESCE(v.barcode,'')) LIKE ?)"
                ")"
            )
            params.append(like)
            params.append(like)
        groups.append(f"({' OR '.join(inner)})")
    return (f"({' OR '.join(groups)})", tuple(params))


def app_managed_detection_score(row: Dict[str, Any]) -> Tuple[int, List[str]]:
    score = 0
    reasons: List[str] = []

    def add_if(cond: bool, points: int, reason: str) -> None:
        nonlocal score
        if cond:
            score += points
            reasons.append(reason)

    try:
        product_type = str(row.get("product_type") or "").lower()
        add_if("hidden" in product_type, 3, "product_type contains 'hidden'")
        add_if("options" in product_type, 3, "product_type contains 'options'")

        body_html = str(row.get("body_html") or "").lower()
        add_if("do not delete" in body_html, 3, "body_html contains 'do not delete'")
        add_if("hidden product" in body_html, 3, "body_html contains 'hidden product'")

        title = str(row.get("title") or "").lower()
        add_if("do not delete" in title, 2, "title contains 'do not delete'")
        add_if("hidden" in title, 2, "title contains 'hidden'")

        handle = str(row.get("handle") or "").lower()
        add_if("hidden" in handle, 2, "handle contains 'hidden'")
        add_if("option" in handle, 2, "handle contains 'option'")

        vendor = str(row.get("vendor") or "").lower()
        for token in ("easify", "globo", "bold", "hulk", "option"):
            add_if(token in vendor, 1, f"vendor contains '{token}'")
    except Exception:
        return (0, [])

    return (score, reasons)


def is_app_managed_product(row: Dict[str, Any]) -> bool:
    score, _ = app_managed_detection_score(row)
    return score >= APP_MANAGED_DETECTION_THRESHOLD


# ---------------------------------------------------------------------
# Product TABLE model
# ---------------------------------------------------------------------


class ProductTableModel(QAbstractTableModel):
    DERIVED_COLS = {
        "details_loaded",
        "variants_count",
        "images_count",
        "metafields_count",
        "options_count",
        "featured_thumb",
        "override",
    }

    EDITABLE_COLS = {
        "title",
        "body_html",
        "vendor",
        "product_type",
        "status",
        "tags",
        "seo_title",
        "seo_description",
        "template_suffix",
    }

    FRIENDLY_HEADERS = {
        "shopify_gid": "Shopify ID",
        "body_html": "Description HTML",
        "product_type": "Product Type",
        "changed": "Changed",
        "changed_columns": "Changed Columns",
        "details_loaded": "Details loaded",
        "variants_count": "Variants",
        "images_count": "Images",
        "metafields_count": "Metafields",
        "options_count": "Options",
        "featured_thumb": "Featured",
        "seo_title": "SEO Title",
        "seo_description": "SEO Description",
        "template_suffix": "Template",
        "override": "Override",
    }

    def __init__(
        self,
        db: ProductDatabase,
        parent=None,
        *,
        whitelist_ids: Optional[List[int]] = None,
        whitelist_gids: Optional[List[str]] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.thumb_loader = ThumbLoader(self)
        self.thumb_loader.updated.connect(self._on_thumbs_updated)

        self._all_db_cols = [
            r[1] for r in self.db.conn.execute("PRAGMA table_info(products)").fetchall()
        ]
        try:
            self._has_product_variants_table = bool(
                self.db.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='product_variants' LIMIT 1"
                ).fetchone()
            )
        except Exception:
            self._has_product_variants_table = False
        self._available_cols = list(self._all_db_cols)
        for c in sorted(self.DERIVED_COLS):
            if c not in self._available_cols:
                self._available_cols.append(c)

        try:
            stored = self.db.get_visible_product_columns()
        except Exception:
            stored = None

        if stored is not None:
            self._visible_cols = [c for c in stored if c in self._available_cols]
        else:
            self._visible_cols = ["featured_thumb", "title", "vendor", "status"]

        self._filter_cols: List[str] = []

        self._count_cache: Dict[str, Dict[int, int]] = {
            "variants_count": {},
            "images_count": {},
            "metafields_count": {},
            "options_count": {},
        }

        self._count_sig: Dict[str, tuple] = {}

        self._image_urls: Dict[int, List[str]] = {}
        self._first_image_url: Dict[int, str] = {}
        self._current_image_idx: Dict[int, int] = {}
        self._search_text: str = ""
        self._search_results_capped: bool = False
        self.show_hidden_options_products = False
        self._whitelist_ids: Optional[List[int]] = _normalize_whitelist_ids(
            whitelist_ids
        )
        self._whitelist_gids: Optional[List[str]] = _normalize_whitelist_gids(
            whitelist_gids
        )
        if self._whitelist_ids is not None:
            self._whitelist_gids = None

        self.rows: List[Dict[str, Any]] = []
        self.reload()

    def get_available_columns(self) -> List[str]:
        return list(self._available_cols)

    def get_visible_columns(self) -> List[str]:
        return list(self._visible_cols)

    def column_name_at(self, col_idx: int) -> str:
        return self._visible_cols[col_idx]

    def get_filterable_columns(self) -> List[str]:
        return [c for c in self._available_cols if c not in self.DERIVED_COLS]

    def set_filter_columns(self, cols: List[str]) -> None:
        self._filter_cols = [str(c) for c in (cols or []) if str(c).strip()]

    def get_search_text(self) -> str:
        return self._search_text

    def is_search_results_capped(self) -> bool:
        return bool(self._search_results_capped)

    def set_search_text(self, text: str, *, reload_model: bool = True) -> None:
        normalized = _normalize_search_text(text)
        if normalized == self._search_text:
            return
        self._search_text = normalized
        if reload_model:
            self.reload()

    def ensure_columns_loaded(self, cols: List[str]) -> None:
        """
        Ensure filter columns exist in row dicts.
        Easiest safe strategy: just reload() so the DB fetch includes current visible cols + core cols.
        (Filters operate on model.rows dict; if a filter column is missing, we need a reload anyway.)
        """
        if not cols:
            return
        # If any requested column isn't currently present in rows, reload.
        if not self.rows:
            self.reload()
            return
        missing = [c for c in cols if c not in self.rows[0]]
        if missing:
            self.reload()

    def set_visible_columns(self, cols: List[str]) -> None:
        new_cols = [c for c in cols if c in self._available_cols]
        seen: Set[str] = set()
        ordered: List[str] = []
        for c in new_cols:
            if c not in seen:
                ordered.append(c)
                seen.add(c)

        self._visible_cols = ordered
        try:
            self.db.set_visible_product_columns(self._visible_cols)
        except Exception:
            pass
        self.reload()

    def set_whitelist_ids(self, ids: Optional[List[int]]) -> None:
        norm = _normalize_whitelist_ids(ids)
        next_gids = None if norm is not None else self._whitelist_gids
        if self._whitelist_ids == norm and self._whitelist_gids == next_gids:
            return
        self._whitelist_ids = norm
        self._whitelist_gids = next_gids
        self.reload()

    def set_whitelist_gids(self, gids: Optional[List[str]]) -> None:
        norm = _normalize_whitelist_gids(gids)
        next_ids = None if norm is not None else self._whitelist_ids
        if self._whitelist_gids == norm and self._whitelist_ids == next_ids:
            return
        self._whitelist_gids = norm
        self._whitelist_ids = next_ids
        self.reload()

    def set_show_hidden_options_products(self, show: bool) -> None:
        self.show_hidden_options_products = bool(show)

    def _iter_id_batches(
        self, ids: List[int], *, batch_size: int = 800
    ) -> List[List[int]]:
        if not ids:
            return []
        return [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]

    def _iter_str_batches(
        self, items: List[str], *, batch_size: int = 800
    ) -> List[List[str]]:
        if not items:
            return []
        return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]

    def _fetch_rows_by_ids(
        self,
        db_cols: List[str],
        ids: List[int],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for batch in self._iter_id_batches(ids, batch_size=800):
            q = ",".join("?" for _ in batch)
            where_sql = f"id IN ({q})"
            if extra_where_sql:
                where_sql = f"({where_sql}) AND ({extra_where_sql})"
            rows.extend(
                self.db.fetch_products(
                    db_cols,
                    where_sql=where_sql,
                    params=tuple(batch) + tuple(extra_params),
                    limit=limit,
                )
            )
            if limit is not None and len(rows) >= int(limit):
                break
        order = {pid: idx for idx, pid in enumerate(ids)}
        rows.sort(key=lambda r: order.get(int(r.get("id") or -1), len(order)))
        if limit is not None:
            return rows[: int(limit)]
        return rows

    def _fetch_rows_by_gids(
        self,
        db_cols: List[str],
        gids: List[str],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for batch in self._iter_str_batches(gids, batch_size=800):
            q = ",".join("?" for _ in batch)
            where_sql = f"shopify_gid IN ({q})"
            if extra_where_sql:
                where_sql = f"({where_sql}) AND ({extra_where_sql})"
            rows.extend(
                self.db.fetch_products(
                    db_cols,
                    where_sql=where_sql,
                    params=tuple(batch) + tuple(extra_params),
                    limit=limit,
                )
            )
            if limit is not None and len(rows) >= int(limit):
                break
        order = {gid: idx for idx, gid in enumerate(gids)}
        rows.sort(key=lambda r: order.get(str(r.get("shopify_gid") or ""), len(order)))
        if limit is not None:
            return rows[: int(limit)]
        return rows

    def _fetch_rows(
        self,
        db_cols: List[str],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        if self._whitelist_ids is not None:
            if not self._whitelist_ids:
                return []
            return self._fetch_rows_by_ids(
                db_cols,
                self._whitelist_ids,
                extra_where_sql=extra_where_sql,
                extra_params=extra_params,
                limit=limit,
            )
        if self._whitelist_gids is not None:
            if not self._whitelist_gids:
                return []
            return self._fetch_rows_by_gids(
                db_cols,
                self._whitelist_gids,
                extra_where_sql=extra_where_sql,
                extra_params=extra_params,
                limit=limit,
            )
        return self.db.fetch_products(
            db_cols, where_sql=extra_where_sql, params=extra_params, limit=limit
        )

    def _current_product_ids(self) -> List[int]:
        ids: List[int] = []
        for r in self.rows:
            pid = r.get("id")
            if pid is None:
                continue
            try:
                ids.append(int(pid))
            except Exception:
                continue
        return ids

    def _rebuild_light_caches(self) -> None:
        """
        Light caches for current rows only:
        - image urls (for thumbs)
        - does NOT compute variants/images/metafields/options counts
        """
        self._image_urls = {}
        self._first_image_url = {}

        ids = self._current_product_ids()
        if not ids:
            return

        try:
            for batch in self._iter_id_batches(ids, batch_size=800):
                q = ",".join("?" for _ in batch)
                rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, url
                      FROM product_media
                     WHERE product_id IN ({q})
                       AND url IS NOT NULL AND url != ''
                       AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
                     ORDER BY product_id, COALESCE(position, 999999), id
                    """,
                    tuple(batch),
                ).fetchall()

                for pid, url in rows:
                    pid_i = int(pid)
                    u = str(url)
                    self._image_urls.setdefault(pid_i, []).append(u)
                    if pid_i not in self._first_image_url:
                        self._first_image_url[pid_i] = u
        except Exception:
            self._image_urls = {}
            self._first_image_url = {}

    def _ensure_count_cache(self, kind: str) -> None:
        """Populate count cache for *current rows only* (batched)."""
        if kind not in self._count_cache:
            return

        ids = self._current_product_ids()
        sig = (len(ids), min(ids) if ids else None, max(ids) if ids else None)

        # already built for current set
        if self._count_sig.get(kind) == sig and self._count_cache.get(kind):
            return

        self._count_cache[kind] = {}
        self._count_sig[kind] = sig

        table_map = {
            "variants_count": "product_variants",
            "images_count": "product_media",
            "metafields_count": "product_metafields",
            "options_count": "products",
        }
        t = table_map.get(kind)
        if not t or not ids:
            return

        try:
            for batch in self._iter_id_batches(ids, batch_size=800):
                q = ",".join("?" for _ in batch)
                if kind == "images_count":
                    rows = self.db.conn.execute(
                        f"""
                        SELECT product_id, COUNT(*)
                          FROM {t}
                         WHERE product_id IN ({q})
                           AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
                         GROUP BY product_id
                        """,
                        tuple(batch),
                    ).fetchall()
                elif kind == "options_count":
                    rows = self.db.conn.execute(
                        f"""
                        SELECT id,
                               (CASE WHEN option1_name IS NOT NULL THEN 1 ELSE 0 END +
                                CASE WHEN option2_name IS NOT NULL THEN 1 ELSE 0 END +
                                CASE WHEN option3_name IS NOT NULL THEN 1 ELSE 0 END)
                          FROM {t}
                         WHERE id IN ({q})
                        """,
                        tuple(batch),
                    ).fetchall()
                else:
                    rows = self.db.conn.execute(
                        f"SELECT product_id, COUNT(*) FROM {t} WHERE product_id IN ({q}) GROUP BY product_id",
                        tuple(batch),
                    ).fetchall()
                for pid, cnt in rows:
                    self._count_cache[kind][int(pid)] = int(cnt)
        except Exception:
            pass

    def _get_count(self, kind: str, pid_i: int) -> int:
        self._ensure_count_cache(kind)
        return int(self._count_cache.get(kind, {}).get(int(pid_i), 0))

    def _on_thumbs_updated(self) -> None:
        if not self.rows or not self._visible_cols:
            return
        tl = self.index(0, 0)
        br = self.index(len(self.rows) - 1, max(0, len(self._visible_cols) - 1))
        self.dataChanged.emit(tl, br, [Qt.ItemDataRole.DecorationRole])

    def _current_image_url(self, row: Dict[str, Any]) -> str | None:
        pid = row.get("id")
        if pid is None:
            return None
        pid_i = int(pid)

        urls = self._image_urls.get(pid_i) or []
        if not urls:
            return None

        idx = int(self._current_image_idx.get(pid_i, 0)) % len(urls)
        return urls[idx]

    def cycle_product_image(self, product_id: int, delta: int) -> None:
        try:
            pid = int(product_id)
            urls = self._image_urls.get(pid) or []
            if not urls:
                return

            cur = int(self._current_image_idx.get(pid, 0))
            cur = (cur + delta) % len(urls)
            self._current_image_idx[pid] = cur

            # repaint row (DecorationRole)
            for r, rec in enumerate(self.rows):
                if int(rec.get("id") or -1) == pid:
                    left = self.index(r, 0)
                    right = self.index(r, max(0, self.columnCount() - 1))
                    self.dataChanged.emit(left, right, [Qt.ItemDataRole.DecorationRole])
                    break
        except Exception:
            pass

    def reload(self) -> None:
        self.beginResetModel()
        self._search_results_capped = False

        # Always fetch core keys so proxy/selection works even if no visible DB cols
        db_cols = ["id", "shopify_gid", "changed", "changed_columns", "deleted"]

        # fetch visible DB cols
        for c in self._visible_cols:
            if c in self._all_db_cols and c not in db_cols:
                db_cols.append(c)

        # include filter columns so proxy filters work even if those columns are not visible
        for c in self._filter_cols or []:
            if c in self._all_db_cols and c not in db_cols:
                db_cols.append(c)

        # This is only needed if you keep featured_media_json around as extra source,
        # but harmless to include when visible_thumb is selected.
        if (
            "featured_thumb" in self._visible_cols
            and "featured_media_json" not in db_cols
        ):
            if "featured_media_json" in self._all_db_cols:
                db_cols.append("featured_media_json")

        if not self.show_hidden_options_products:
            for extra_col in ("product_type", "body_html"):
                if extra_col in self._all_db_cols and extra_col not in db_cols:
                    db_cols.append(extra_col)

        search_where_sql, search_params = _build_search_where_sql(
            self._search_text,
            include_variant_identity=self._has_product_variants_table,
        )
        search_active = bool(search_where_sql)

        fetch_limit = (SEARCH_ACTIVE_LIMIT + 1) if search_active else None
        self.rows = self._fetch_rows(
            db_cols,
            extra_where_sql=search_where_sql,
            extra_params=search_params,
            limit=fetch_limit,
        )
        if search_active and len(self.rows) > SEARCH_ACTIVE_LIMIT:
            self._search_results_capped = True
            self.rows = self.rows[:SEARCH_ACTIVE_LIMIT]
        if not self.show_hidden_options_products:
            self.rows = [r for r in self.rows if not is_hidden_options_product(r)]
        for r in self.rows:
            r.setdefault("override", "")
            r.setdefault("override_source_key", "")
            r.setdefault("override_is_legacy", False)
        self._count_sig = {}
        self._rebuild_light_caches()
        self.endResetModel()

    # --- Qt model methods ---

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self._visible_cols)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None

        row = self.rows[index.row()]
        col_name = self._visible_cols[index.column()]
        pending = is_product_pending(row)
        pending_delete = bool(int(row.get("deleted") or 0) == 1)

        # Sort role (proxy sorts on this)
        if role == Qt.ItemDataRole.UserRole:
            if col_name == "override":
                ov = str(row.get("override") or "").strip().upper()
                order_map = {"": 0, "INCL": 1, "EXCL": 2}
                return order_map.get(ov, 0)
            if col_name in {
                "variants_count",
                "images_count",
                "metafields_count",
                "options_count",
            }:
                pid = row.get("id")
                return self._get_count(col_name, int(pid)) if pid else -1

            if col_name == "details_loaded":
                sync = self.db.get_nested_sync(row.get("shopify_gid"))
                if not sync:
                    return 0
                done = bool(
                    sync.get("variants_done")
                    and sync.get("images_done")
                    and sync.get("metafields_done")
                )
                return 2 if done else 1

            if col_name == "featured_thumb":
                pid = row.get("id")
                return 1 if (pid and int(pid) in self._first_image_url) else 0

            val = row.get(col_name)
            if val is None:
                return ""
            if isinstance(val, (int, float)):
                return val
            s = str(val).strip()
            try:
                return int(s)
            except Exception:
                return s.lower()

        # Derived: details_loaded
        if col_name == "details_loaded" and role in (
            Qt.ItemDataRole.DisplayRole,
            Qt.ItemDataRole.EditRole,
        ):
            sync = self.db.get_nested_sync(row.get("shopify_gid"))
            if not sync:
                return "—"
            return (
                "✓"
                if (
                    sync.get("variants_done")
                    and sync.get("images_done")
                    and sync.get("metafields_done")
                )
                else "…"
            )

        # Derived: featured_thumb (uses product_media)
        if col_name == "featured_thumb":
            if role == Qt.ItemDataRole.DecorationRole:
                view = self.parent()
                icon_px = 48
                try:
                    if hasattr(view, "table"):
                        icon_px = int(view.table.iconSize().width())
                except Exception:
                    pass
                icon_px = max(1, int(icon_px))

                # current image if available, else first image fallback
                pid = row.get("id")
                url = self._current_image_url(row)
                first_url = ""
                if not url and pid is not None:
                    first_url = self._first_image_url.get(int(pid)) or ""
                    url = first_url
                elif pid is not None:
                    first_url = self._first_image_url.get(int(pid)) or ""

                if not url:
                    return self.thumb_loader.placeholder_icon(icon_px)

                cache_role = "primary_thumb" if first_url and url == first_url else "all"
                pix = self.thumb_loader.get(url, cache_role=cache_role)
                if pix is None:
                    self.thumb_loader.request(url, cache_role=cache_role)
                    return self.thumb_loader.placeholder_icon(icon_px)

                return QIcon(pix)

            if role == Qt.ItemDataRole.ToolTipRole:
                pid = row.get("id")
                url = self._current_image_url(row) or (
                    self._first_image_url.get(int(pid)) if pid is not None else ""
                )
                tips: List[str] = [url if url else "No image"]
                if pending:
                    tips.append(CHANGED_ROW_TOOLTIP)
                return "\n".join(tips)

            if role == Qt.ItemDataRole.TextAlignmentRole:
                return Qt.AlignmentFlag.AlignCenter

            if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
                return None

        # Derived: count columns
        if col_name in {
            "variants_count",
            "images_count",
            "metafields_count",
            "options_count",
        } and role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            pid = row.get("id")
            if not pid:
                return "0"
            pid_i = int(pid)
            cached = self._count_cache.get(col_name, {}).get(pid_i)
            return str(self._get_count(col_name, pid_i))

        # Normal display/edit
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if col_name == "override":
                return str(row.get("override") or "").strip().upper()
            v = row.get(col_name)
            if col_name == "title" and pending_delete:
                title = "" if v is None else str(v)
                return f"[DELETE] {title}".strip()
            return "" if v is None else v
        if role == Qt.ItemDataRole.TextAlignmentRole and col_name == "override":
            return Qt.AlignmentFlag.AlignCenter
        if role == Qt.ItemDataRole.ToolTipRole and col_name == "override":
            label = str(row.get("override") or "").strip().upper()
            source_key = str(row.get("override_source_key") or "").strip()
            is_legacy = bool(row.get("override_is_legacy"))
            if not label:
                return None
            tips = [f"{label} override"]
            if is_legacy and source_key:
                tips.append(f"legacy key: {source_key}")
            return "\n".join(tips)
        if role == Qt.ItemDataRole.ToolTipRole and pending:
            if pending_delete:
                return "Pending delete to Shopify.\nUse 'Upload changes' to remove this product remotely."
            return CHANGED_ROW_TOOLTIP

        # Background
        if role == Qt.ItemDataRole.BackgroundRole:
            if pending_delete:
                return QBrush(QColor(255, 230, 230))
            if col_name == "details_loaded":
                sync = self.db.get_nested_sync(row.get("shopify_gid"))
                if (
                    sync
                    and sync.get("variants_done")
                    and sync.get("images_done")
                    and sync.get("metafields_done")
                ):
                    return QBrush(QColor(220, 255, 220))

        return None

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            col = self._visible_cols[section]
            return self.FRIENDLY_HEADERS.get(col, col)
        return section + 1

    def flags(self, index: QModelIndex) -> Qt.ItemFlags:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled
        col_name = self._visible_cols[index.column()]
        if col_name in self.DERIVED_COLS or col_name in {
            "id",
            "changed",
            "changed_columns",
        }:
            return base
        if col_name not in self.EDITABLE_COLS:
            return base
        return base | Qt.ItemFlag.ItemIsEditable

    def setData(
        self, index: QModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole
    ) -> bool:
        if not index.isValid() or role != Qt.ItemDataRole.EditRole:
            return False
        row = self.rows[index.row()]
        col_name = self._visible_cols[index.column()]
        if col_name in self.DERIVED_COLS or col_name not in self.EDITABLE_COLS:
            return False
        if str(row.get(col_name)) == str(value):
            return False

        row_id = row["id"]
        row[col_name] = value
        self.db.update_cell(row_id, col_name, value)
        self.db.mark_cell_changed(row_id, col_name)

        row["changed"] = 1
        existing = (row.get("changed_columns") or "").strip()
        cols = set(filter(None, existing.split(",")))
        cols.add(col_name)
        row["changed_columns"] = ",".join(sorted(cols))

        self.dataChanged.emit(
            index, index, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole]
        )
        return True

    def update_row_from_db(self, product_id: int, updates: Dict[str, Any]) -> bool:
        try:
            pid = int(product_id)
        except Exception:
            return False
        if not updates:
            return False

        row_idx = -1
        for i, rec in enumerate(self.rows):
            try:
                if int(rec.get("id")) == pid:
                    row_idx = i
                    break
            except Exception:
                continue
        if row_idx < 0:
            return False

        self.rows[row_idx].update(dict(updates))
        col_count = self.columnCount()
        if col_count <= 0:
            return True
        left = self.index(row_idx, 0)
        right = self.index(row_idx, col_count - 1)
        self.dataChanged.emit(
            left,
            right,
            [
                Qt.ItemDataRole.DisplayRole,
                Qt.ItemDataRole.EditRole,
                Qt.ItemDataRole.BackgroundRole,
                Qt.ItemDataRole.DecorationRole,
                Qt.ItemDataRole.ToolTipRole,
                Qt.ItemDataRole.UserRole,
            ],
        )
        return True


# ---------------------------------------------------------------------
# Grid / card model
# ---------------------------------------------------------------------


class ProductCardModel(QAbstractListModel):
    def __init__(
        self,
        db: ProductDatabase,
        parent=None,
        *,
        whitelist_ids: Optional[List[int]] = None,
        whitelist_gids: Optional[List[str]] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.thumb_loader = ThumbLoader(self)
        self.thumb_loader.updated.connect(self._on_thumbs_updated)

        self.rows: List[Dict[str, Any]] = []
        self.visible_cols: List[str] = []
        self.filters: List[FilterClause] = []

        self.icon_px = 64
        self.card_size = QSize(260, 140)

        self._all_db_cols = [
            r[1] for r in self.db.conn.execute("PRAGMA table_info(products)").fetchall()
        ]
        try:
            self._has_product_variants_table = bool(
                self.db.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='product_variants' LIMIT 1"
                ).fetchone()
            )
        except Exception:
            self._has_product_variants_table = False
        self._image_urls: Dict[int, List[str]] = {}
        self._current_image_idx: Dict[int, int] = {}
        self._search_text: str = ""
        self._search_results_capped: bool = False
        self.show_hidden_options_products = False
        self._thumb_only_mode = False
        self._whitelist_ids: Optional[List[int]] = _normalize_whitelist_ids(
            whitelist_ids
        )
        self._whitelist_gids: Optional[List[str]] = _normalize_whitelist_gids(
            whitelist_gids
        )
        if self._whitelist_ids is not None:
            self._whitelist_gids = None

        self.reload()

    def set_layout(self, *, icon_px: int, card_w: int, card_h: int) -> None:
        self.icon_px = int(icon_px)
        self.card_size = QSize(int(card_w), int(card_h))

    def set_filters(self, filters: List[FilterClause]) -> None:
        self.filters = filters
        self.reload()

    def get_search_text(self) -> str:
        return self._search_text

    def is_search_results_capped(self) -> bool:
        return bool(self._search_results_capped)

    def set_search_text(self, text: str, *, reload_model: bool = True) -> None:
        normalized = _normalize_search_text(text)
        if normalized == self._search_text:
            return
        self._search_text = normalized
        if reload_model:
            self.reload()

    def set_visible_columns(self, cols: List[str]) -> None:
        """Set visible columns for card view (kept in-memory; may be persisted elsewhere)."""
        self.visible_cols = list(cols or [])

    def set_whitelist_ids(self, ids: Optional[List[int]]) -> None:
        norm = _normalize_whitelist_ids(ids)
        next_gids = None if norm is not None else self._whitelist_gids
        if self._whitelist_ids == norm and self._whitelist_gids == next_gids:
            return
        self._whitelist_ids = norm
        self._whitelist_gids = next_gids
        self.reload()

    def set_whitelist_gids(self, gids: Optional[List[str]]) -> None:
        norm = _normalize_whitelist_gids(gids)
        next_ids = None if norm is not None else self._whitelist_ids
        if self._whitelist_gids == norm and self._whitelist_ids == next_ids:
            return
        self._whitelist_gids = norm
        self._whitelist_ids = next_ids
        self.reload()

    def set_thumb_only_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._thumb_only_mode == enabled:
            return
        self._thumb_only_mode = enabled
        if self.rows:
            top = self.index(0, 0)
            bottom = self.index(len(self.rows) - 1, 0)
            self.dataChanged.emit(
                top, bottom, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole]
            )

    def is_thumb_only_mode(self) -> bool:
        return bool(self._thumb_only_mode)

    def is_thumb_only_effective(self) -> bool:
        return self.is_thumb_only_mode() or self._is_thumb_only()

    def _is_thumb_only(self) -> bool:
        return self.visible_cols == ["featured_thumb"]

    def _card_text_columns(self) -> List[str]:
        exclude = {
            "id",
            "shopify_gid",
            "raw_json",
            "featured_thumb",
            "override",
            "changed",
            "changed_columns",
            "details_loaded",
            "variants_count",
            "images_count",
            "metafields_count",
            "options_count",
        }
        return [c for c in self.visible_cols if c not in exclude]

    def set_show_hidden_options_products(self, show: bool) -> None:
        self.show_hidden_options_products = bool(show)

    def cycle_product_image(self, product_id: int, delta: int) -> None:
        try:
            pid = int(product_id)
            urls = self._image_urls.get(pid) or []
            if not urls:
                return
            cur = int(self._current_image_idx.get(pid, 0))
            cur = (cur + delta) % len(urls)
            self._current_image_idx[pid] = cur

            for i, rec in enumerate(self.rows):
                if int(rec.get("id") or -1) == pid:
                    mi = self.index(i, 0)
                    self.dataChanged.emit(mi, mi, [Qt.ItemDataRole.DecorationRole])
                    break
        except Exception:
            pass

    def _on_thumbs_updated(self) -> None:
        if not self.rows:
            return
        top = self.index(0, 0)
        bottom = self.index(len(self.rows) - 1, 0)
        self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.DecorationRole])

    def _iter_id_batches(
        self, ids: List[int], *, batch_size: int = 800
    ) -> List[List[int]]:
        if not ids:
            return []
        return [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]

    def _iter_str_batches(
        self, items: List[str], *, batch_size: int = 800
    ) -> List[List[str]]:
        if not items:
            return []
        return [items[i : i + batch_size] for i in range(0, len(items), batch_size)]

    def _fetch_rows_by_ids(
        self,
        cols: List[str],
        ids: List[int],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for batch in self._iter_id_batches(ids, batch_size=800):
            q = ",".join("?" for _ in batch)
            where_sql = f"id IN ({q})"
            if extra_where_sql:
                where_sql = f"({where_sql}) AND ({extra_where_sql})"
            rows.extend(
                self.db.fetch_products(
                    cols,
                    where_sql=where_sql,
                    params=tuple(batch) + tuple(extra_params),
                    limit=limit,
                )
            )
            if limit is not None and len(rows) >= int(limit):
                break
        order = {pid: idx for idx, pid in enumerate(ids)}
        rows.sort(key=lambda r: order.get(int(r.get("id") or -1), len(order)))
        if limit is not None:
            return rows[: int(limit)]
        return rows

    def _fetch_rows_by_gids(
        self,
        cols: List[str],
        gids: List[str],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for batch in self._iter_str_batches(gids, batch_size=800):
            q = ",".join("?" for _ in batch)
            where_sql = f"shopify_gid IN ({q})"
            if extra_where_sql:
                where_sql = f"({where_sql}) AND ({extra_where_sql})"
            rows.extend(
                self.db.fetch_products(
                    cols,
                    where_sql=where_sql,
                    params=tuple(batch) + tuple(extra_params),
                    limit=limit,
                )
            )
            if limit is not None and len(rows) >= int(limit):
                break
        order = {gid: idx for idx, gid in enumerate(gids)}
        rows.sort(key=lambda r: order.get(str(r.get("shopify_gid") or ""), len(order)))
        if limit is not None:
            return rows[: int(limit)]
        return rows

    def _fetch_rows(
        self,
        cols: List[str],
        *,
        extra_where_sql: str = "",
        extra_params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        if self._whitelist_ids is not None:
            if not self._whitelist_ids:
                return []
            return self._fetch_rows_by_ids(
                cols,
                self._whitelist_ids,
                extra_where_sql=extra_where_sql,
                extra_params=extra_params,
                limit=limit,
            )
        if self._whitelist_gids is not None:
            if not self._whitelist_gids:
                return []
            return self._fetch_rows_by_gids(
                cols,
                self._whitelist_gids,
                extra_where_sql=extra_where_sql,
                extra_params=extra_params,
                limit=limit,
            )
        return self.db.fetch_products(
            cols, where_sql=extra_where_sql, params=extra_params, limit=limit
        )

    def reload(self) -> None:
        self.beginResetModel()
        self._search_results_capped = False

        # Prefer in-memory visible_cols (set by Columns dialog). Fallback to DB only if not set.
        if not self.visible_cols:
            try:
                visible = self.db.get_visible_product_columns()
            except Exception:
                visible = None
            if visible is None:
                visible = ["featured_thumb", "title", "vendor", "status"]
            self.visible_cols = list(visible)

        cols = ["id", "shopify_gid", "changed", "changed_columns", "deleted"]
        for c in self.visible_cols:
            if c in self._all_db_cols and c not in cols:
                cols.append(c)

        # include filter columns
        for f in self.filters:
            if f.column in self._all_db_cols and f.column not in cols:
                cols.append(f.column)

        if not self.show_hidden_options_products:
            for extra_col in ("product_type", "body_html"):
                if extra_col in self._all_db_cols and extra_col not in cols:
                    cols.append(extra_col)

        search_where_sql, search_params = _build_search_where_sql(
            self._search_text,
            include_variant_identity=self._has_product_variants_table,
        )
        search_active = bool(search_where_sql)

        fetch_limit = (SEARCH_ACTIVE_LIMIT + 1) if search_active else None
        self.rows = self._fetch_rows(
            cols,
            extra_where_sql=search_where_sql,
            extra_params=search_params,
            limit=fetch_limit,
        )
        if search_active and len(self.rows) > SEARCH_ACTIVE_LIMIT:
            self._search_results_capped = True
            self.rows = self.rows[:SEARCH_ACTIVE_LIMIT]

        if not self.show_hidden_options_products:
            self.rows = [r for r in self.rows if not is_hidden_options_product(r)]

        if self.filters:
            self.rows = [
                r for r in self.rows if all(f.matches(r) for f in self.filters)
            ]
        for r in self.rows:
            r.setdefault("override", "")
            r.setdefault("override_source_key", "")
            r.setdefault("override_is_legacy", False)

        # image urls for current rows
        try:
            # Dedupe ids, preserve order
            ids: List[int] = []
            seen_ids: Set[int] = set()
            for rec in self.rows:
                v = rec.get("id")
                if v is None:
                    continue
                try:
                    pid_i = int(v)
                except Exception:
                    continue
                if pid_i in seen_ids:
                    continue
                seen_ids.add(pid_i)
                ids.append(pid_i)

            self._image_urls = {}

            if ids:
                for i in range(0, len(ids), 800):
                    batch = ids[i : i + 800]
                    if not batch:
                        continue
                    q = ",".join("?" for _ in batch)
                    rows = self.db.conn.execute(
                        f"""
                        SELECT product_id, url
                          FROM product_media
                         WHERE product_id IN ({q})
                           AND url IS NOT NULL
                           AND url != ''
                           AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
                         ORDER BY product_id, COALESCE(position, 999999), id
                        """,
                        tuple(batch),
                    ).fetchall()

                    for pid, url in rows:
                        u = (str(url) if url is not None else "").strip()
                        if not u:
                            continue
                        self._image_urls.setdefault(int(pid), []).append(u)
        except Exception:
            self._image_urls = {}

        self.endResetModel()

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid():
            return None

        row = self.rows[index.row()]

        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if getattr(self, "_thumb_only_mode", False):
                return ""
            if self._is_thumb_only():
                return ""
            display_cols = self._card_text_columns()
            if not display_cols:
                return ""

            lines: List[str] = []
            for c in display_cols:
                v = row.get(c)
                if v is None:
                    continue
                s = str(v).strip()
                if s:
                    lines.append(s)
            return "\n".join(lines)

        if role == Qt.ItemDataRole.DecorationRole:
            pid = row.get("id")
            if pid is None:
                return None
            pid_i = int(pid)

            urls = self._image_urls.get(pid_i) or []
            if not urls:
                return None

            idx = int(self._current_image_idx.get(pid_i, 0)) % len(urls)
            url = urls[idx]

            cache_role = "primary_thumb" if idx == 0 else "all"
            pix = self.thumb_loader.get(url, cache_role=cache_role)
            if pix is None:
                self.thumb_loader.request(url, cache_role=cache_role)
                return self.thumb_loader.placeholder_icon(self.icon_px)
            return QIcon(pix)

        if role == Qt.ItemDataRole.ToolTipRole:
            tips: List[str] = []
            label = str(row.get("override") or "").strip().upper()
            if label:
                tips.append(f"{label} override")
            source_key = str(row.get("override_source_key") or "").strip()
            if bool(row.get("override_is_legacy")) and source_key:
                tips.append(f"legacy key: {source_key}")
            if is_product_pending(row):
                tips.append(CHANGED_ROW_TOOLTIP)
            return "\n".join(tips) if tips else None

        if role == Qt.ItemDataRole.SizeHintRole:
            return self.card_size

        if role == Qt.ItemDataRole.UserRole:
            return row

        return None

    def update_row_from_db(self, product_id: int, updates: Dict[str, Any]) -> bool:
        try:
            pid = int(product_id)
        except Exception:
            return False
        if not updates:
            return False

        row_idx = -1
        for i, rec in enumerate(self.rows):
            try:
                if int(rec.get("id")) == pid:
                    row_idx = i
                    break
            except Exception:
                continue
        if row_idx < 0:
            return False

        self.rows[row_idx].update(dict(updates))
        idx = self.index(row_idx, 0)
        self.dataChanged.emit(
            idx,
            idx,
            [
                Qt.ItemDataRole.DisplayRole,
                Qt.ItemDataRole.DecorationRole,
                Qt.ItemDataRole.BackgroundRole,
                Qt.ItemDataRole.ToolTipRole,
                Qt.ItemDataRole.UserRole,
            ],
        )
        return True


# ---------------------------------------------------------------------
# Sync preview dialog (dry-run)
# ---------------------------------------------------------------------


class _LegacySyncPreviewDialog(QDialog):
    def __init__(self, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sync preview")
        self.resize(900, 600)

        lay = QVBoxLayout(self)
        edit = QTextEdit()
        edit.setReadOnly(True)
        edit.setPlainText(text)
        lay.addWidget(edit, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_run = QPushButton("Run sync")
        btns.addWidget(self.btn_cancel)
        btns.addWidget(self.btn_run)
        lay.addLayout(btns)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_run.clicked.connect(self.accept)


# ---------------------------------------------------------------------
# Columns dialog
# ---------------------------------------------------------------------


class ColumnsDialog(QDialog):
    def __init__(
        self, available_cols: List[str], visible_cols: List[str], parent=None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Kolommen")
        self.resize(520, 620)

        self._checks: Dict[str, QCheckBox] = {}
        visible = set(visible_cols)

        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll, 1)

        inner = QWidget()
        v = QVBoxLayout(inner)

        for col in available_cols:
            cb = QCheckBox(col)
            cb.setChecked(col in visible)
            self._checks[col] = cb
            v.addWidget(cb)

        v.addStretch(1)
        scroll.setWidget(inner)

        btns = QHBoxLayout()
        btn_ok = QPushButton("OK")
        btn_cancel = QPushButton("Annuleren")
        btn_ok.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_ok)
        outer.addLayout(btns)

    def selected_columns(self) -> List[str]:
        return [c for c, cb in self._checks.items() if cb.isChecked()]


class _MembershipBorderDelegate(QStyledItemDelegate):
    def __init__(self, browser: "ProductBrowserWidget", parent=None) -> None:
        super().__init__(parent)
        self._browser = browser

    def _draw_state_badge(
        self,
        painter: QPainter,
        rect: QRect,
        label: str,
        *,
        bg: QColor,
        fg: QColor,
    ) -> None:
        text = str(label or "").strip()
        if not text:
            return
        pad_x = 8
        pad_y = 2
        fm = painter.fontMetrics()
        w = fm.horizontalAdvance(text) + (pad_x * 2)
        h = fm.height() + (pad_y * 2)
        badge = QRect(
            rect.right() - w - 6,
            rect.top() + 6,
            w,
            h,
        )
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(badge, 7, 7)
        painter.setPen(fg)
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _draw_override_badge(self, painter: QPainter, rect: QRect, label: str) -> None:
        label = str(label or "").strip().upper()
        if label not in {"INCL", "EXCL"}:
            return
        bg = QColor("#2E7D32") if label == "INCL" else QColor("#C62828")
        fg = QColor("#FFFFFF")
        pad_x = 8
        pad_y = 3
        fm = painter.fontMetrics()
        w = fm.horizontalAdvance(label) + (pad_x * 2)
        h = fm.height() + (pad_y * 2)
        badge = QRect(
            rect.center().x() - (w // 2),
            rect.center().y() - (h // 2),
            w,
            h,
        )
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(badge, 7, 7)
        painter.setPen(fg)
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:  # type: ignore[override]
        row = self._browser._row_for_table_index(index)
        fill_color = self._browser._membership_fill_color(row)
        if fill_color is not None:
            painter.save()
            painter.fillRect(option.rect, fill_color)
            painter.restore()
        col_name = ""
        try:
            src = self._browser.proxy.mapToSource(index)
            if src.isValid():
                col_name = self._browser.model.column_name_at(src.column())
        except Exception:
            col_name = ""

        if col_name == "override":
            opt = QStyleOptionViewItem(option)
            self.initStyleOption(opt, index)
            opt.text = ""
            style = opt.widget.style() if opt.widget else QApplication.style()
            style.drawControl(
                QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget
            )
            self._draw_override_badge(
                painter,
                option.rect.adjusted(4, 4, -4, -4),
                self._browser._override_label_for_row(row),
            )
        else:
            super().paint(painter, option, index)

        if index.column() == 0:
            color = self._browser._membership_border_color(row)
        else:
            color = None
        if color is not None:
            painter.save()
            painter.setPen(QPen(color, 4))
            rect = option.rect
            painter.drawLine(rect.left(), rect.top(), rect.left(), rect.bottom())
            painter.restore()

        badge_col_name = self._browser._table_state_badge_column_name()
        if col_name != badge_col_name:
            return
        if row and bool(int(row.get("deleted") or 0) == 1):
            self._draw_state_badge(
                painter,
                option.rect.adjusted(4, 2, -4, -2),
                "Delete",
                bg=QColor(198, 40, 40, 150),
                fg=QColor("#FFFFFF"),
            )
        elif is_product_pending(row):
            self._draw_state_badge(
                painter,
                option.rect.adjusted(4, 2, -4, -2),
                "Changed",
                bg=QColor(248, 225, 106, 150),
                fg=QColor("#2D2D2D"),
            )


class _ProductGridDelegate(QStyledItemDelegate):
    def __init__(
        self, browser: "ProductBrowserWidget", card_model: ProductCardModel, parent=None
    ) -> None:
        super().__init__(parent)
        self._browser = browser
        self._card_model = card_model
        self._dpr_debug_budget = 10 if os.environ.get("MSE_DEBUG_DPR") == "1" else 0

    def _draw_centered_icon(
        self, painter: QPainter, rect: QRect, icon: QIcon, size: QSize
    ) -> None:
        actual_size = icon.actualSize(size)
        if not actual_size.isValid():
            actual_size = size
        pix = icon.pixmap(actual_size)
        if pix.isNull():
            return
        dpr = float(pix.devicePixelRatio() or 1.0)
        if dpr <= 0:
            dpr = 1.0
        logical_w = float(pix.width()) / dpr
        logical_h = float(pix.height()) / dpr
        draw_rect = rect.adjusted(2, 2, -2, -2)
        x = float(draw_rect.x()) + (float(draw_rect.width()) - logical_w) / 2.0
        y = float(draw_rect.y()) + (float(draw_rect.height()) - logical_h) / 2.0
        target = QRectF(x, y, logical_w, logical_h)
        source = QRectF(0.0, 0.0, float(pix.width()), float(pix.height()))
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawPixmap(target, pix, source)
        painter.restore()
        if self._dpr_debug_budget > 0:
            print(
                f"[dpr] grid dpr={dpr:.2f} pix={pix.width()}x{pix.height()} "
                f"logical={logical_w:.1f}x{logical_h:.1f} rect={draw_rect.width()}x{draw_rect.height()}"
            )
            self._dpr_debug_budget -= 1

    def _draw_override_badge(self, painter: QPainter, rect: QRect, label: str) -> None:
        label = str(label or "").strip().upper()
        if label not in {"INCL", "EXCL"}:
            return
        bg = QColor("#2E7D32") if label == "INCL" else QColor("#C62828")
        fg = QColor("#FFFFFF")
        pad_x = 8
        pad_y = 3
        fm = painter.fontMetrics()
        w = fm.horizontalAdvance(label) + (pad_x * 2)
        h = fm.height() + (pad_y * 2)
        badge = QRect(
            rect.right() - w - 6,
            rect.top() + 6,
            w,
            h,
        )
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg)
        painter.drawRoundedRect(badge, 7, 7)
        painter.setPen(fg)
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    def _draw_changed_label(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        *,
        bg: QColor | None = None,
        fg: QColor | None = None,
    ) -> None:
        label = str(text or "").strip() or "Changed"
        fm = painter.fontMetrics()
        pad_x = 8
        pad_y = 2
        w = fm.horizontalAdvance(label) + (pad_x * 2)
        h = fm.height() + (pad_y * 2)
        badge = QRect(
            rect.left() + 6,
            rect.top() + 6,
            w,
            h,
        )
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg or QColor("#F8E16A"))
        painter.drawRoundedRect(badge, 7, 7)
        painter.setPen(fg or QColor("#2D2D2D"))
        painter.drawText(badge, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()

    def _text_lines_for_row(self, row_dict: Dict[str, Any] | None) -> List[str]:
        if not row_dict:
            return []
        cols = self._card_model._card_text_columns()
        lines: List[str] = []
        for col in cols:
            raw = row_dict.get(col)
            txt = " ".join(str(raw or "").split()).strip()
            lines.append(txt or "—")
        return lines

    def _draw_card_contents(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
        card_rect: QRect,
        row_dict: Dict[str, Any] | None,
        *,
        thumb_only: bool,
    ) -> None:
        padding = 8
        gap = 6
        content_rect = card_rect.adjusted(padding, padding, -padding, -padding)
        if content_rect.width() <= 2 or content_rect.height() <= 2:
            return

        icon = option.icon
        if icon.isNull():
            maybe_icon = index.data(Qt.ItemDataRole.DecorationRole)
            if isinstance(maybe_icon, QIcon):
                icon = maybe_icon

        if thumb_only:
            if not icon.isNull():
                size = option.decorationSize
                if not size.isValid():
                    size = content_rect.size()
                self._draw_centered_icon(painter, content_rect, icon, size)
            return

        text_lines = self._text_lines_for_row(row_dict)
        fm = painter.fontMetrics()
        line_h = max(1, fm.lineSpacing())
        text_h = len(text_lines) * line_h
        icon_h = content_rect.height()
        if text_h > 0:
            icon_h -= text_h + gap
        icon_h = max(24, icon_h)
        icon_rect = QRect(
            content_rect.left(),
            content_rect.top(),
            content_rect.width(),
            min(icon_h, content_rect.height()),
        )
        if not icon.isNull():
            size = option.decorationSize
            if not size.isValid():
                size = icon_rect.size()
            self._draw_centered_icon(painter, icon_rect, icon, size)

        if text_h <= 0:
            return
        text_rect = QRect(
            content_rect.left(),
            min(content_rect.bottom(), icon_rect.bottom() + gap),
            content_rect.width(),
            content_rect.bottom() - min(content_rect.bottom(), icon_rect.bottom() + gap) + 1,
        )
        if text_rect.width() <= 2 or text_rect.height() <= 2:
            return
        text_color = option.palette.color(QPalette.ColorRole.Text)
        painter.save()
        painter.setPen(text_color)
        y = text_rect.top()
        for line in text_lines:
            if y + line_h > text_rect.bottom() + 1:
                break
            line_rect = QRect(text_rect.left(), y, text_rect.width(), line_h)
            elided = fm.elidedText(
                str(line or ""),
                Qt.TextElideMode.ElideRight,
                max(8, line_rect.width()),
            )
            painter.drawText(
                line_rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided,
            )
            y += line_h
        painter.restore()

    def paint(
        self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex
    ) -> None:  # type: ignore[override]
        painter.save()
        painter.setClipRect(option.rect)
        try:
            thumb_only = self._card_model.is_thumb_only_effective()
            row = index.data(Qt.ItemDataRole.UserRole)
            row_dict = row if isinstance(row, dict) else None
            pending = is_product_pending(row_dict)
            pending_delete = bool(int((row_dict or {}).get("deleted") or 0) == 1)
            color = self._browser._membership_border_color(row_dict)
            fill_color = self._browser._membership_fill_color(row_dict)
            override_label = self._browser._override_label_for_row(row_dict)
            rect = option.rect.adjusted(4, 4, -4, -4)
            if rect.width() <= 4 or rect.height() <= 4:
                return

            painter.save()
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill_color or option.palette.color(QPalette.ColorRole.Base))
            painter.drawRoundedRect(QRectF(rect), 8, 8)
            painter.restore()
            self._draw_card_contents(
                painter,
                option,
                index,
                rect,
                row_dict,
                thumb_only=thumb_only,
            )

            # Outer membership border (collection planner/provider states).
            if color is not None:
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setPen(QPen(color, 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(QRectF(rect.adjusted(1, 1, -1, -1)), 8, 8)
                painter.restore()

            # Selection border (always visible on selected rows/items).
            if option.state & QStyle.StateFlag.State_Selected:
                sel_color = option.palette.color(QPalette.ColorRole.Highlight)
                painter.save()
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                painter.setPen(QPen(sel_color, 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRoundedRect(QRectF(rect.adjusted(2, 2, -2, -2)), 8, 8)
                painter.restore()

            # Changed indicator in grid mode: label (no yellow border).
            if pending_delete:
                self._draw_changed_label(
                    painter,
                    rect,
                    "Delete",
                    bg=QColor(198, 40, 40, 150),
                    fg=QColor("#FFFFFF"),
                )
            elif pending:
                self._draw_changed_label(
                    painter,
                    rect,
                    "Changed",
                    bg=QColor(248, 225, 106, 150),
                    fg=QColor("#2D2D2D"),
                )
            self._draw_override_badge(
                painter,
                rect,
                override_label,
            )
        finally:
            painter.restore()


# ---------------------------------------------------------------------
# Product browser widget
# ---------------------------------------------------------------------


class ProductBrowserWidget(QWidget):
    request_bulk_sync = pyqtSignal()
    request_incremental_sync = pyqtSignal()
    collection_created = pyqtSignal(str)
    selection_changed = pyqtSignal()
    membership_toggled = pyqtSignal(str, str)
    opened_details = pyqtSignal(int)

    def __init__(
        self,
        *,
        db: ProductDatabase,
        thumb_ns: str,
        mode: str,
        shopify_client: ShopifyClient | None = None,
        db_path: Path | None = None,
        product_id_whitelist: List[int] | None = None,
        product_gid_whitelist: List[str] | None = None,
        ui_flags: dict[str, bool] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        mode = (mode or "editor").strip()
        if mode not in {"editor", "selector", "collection_planner"}:
            mode = "editor"
        self.client = shopify_client
        self.db = db
        self._mode = mode
        flags = _resolve_ui_flags(mode, ui_flags)
        self._config = ProductBrowserConfig(
            selection_mode=(mode == "selector"),
            allow_open_details=(mode == "editor"),
            show_status_label=flags.get("show_status_label", True),
            show_filters_status_label=flags.get(
                "show_filters_status_label", flags.get("show_status_label", True)
            ),
            show_last_index_label=flags.get(
                "show_last_index_label", flags.get("show_status_label", True)
            ),
            enable_reload_from_shopify=flags.get("show_reload_button", True),
            enable_columns_button=flags.get("show_columns_button", True),
            enable_saved_filters_button=flags.get("show_saved_filters", True),
            enable_show_hidden_options_checkbox=flags.get(
                "show_show_hidden_options_checkbox", True
            ),
            enable_grid_toggle_button=flags.get("show_view_toggle_button", True),
            enable_adhoc_filter=flags.get("show_ad_hoc_filter", False),
            enable_clear_button=flags.get("show_clear_button", False),
            enable_upload_button=flags.get("show_upload_button", False),
            enable_collections_button=flags.get("show_collections_button", False),
            enable_metaobjects_button=flags.get("show_metaobjects_button", False),
            show_selection_footer=(mode == "selector"),
        )
        if self.client is None and self._config.enable_reload_from_shopify:
            self._config = replace(self._config, enable_reload_from_shopify=False)
        self._show_grid_selection_border = mode == "collection_planner"
        self._membership_state_provider: Callable[[Dict[str, Any]], str] | None = None
        self._on_double_click: Callable[[Dict[str, Any]], None] | None = None
        self._selected_gid_set: set[str] = set()
        self._selected_ids: set[int] = set()  # compatibility cache, derived from gids
        self._last_show_selected_only: bool = False
        self._bulk_status_clock: tuple[int, int] | None = None
        self._syncing_selection = False
        self._override_key: str = ""
        self._override_by_pid: Dict[int, str] = {}
        self._override_source_key_by_pid: Dict[int, str] = {}
        self._override_is_legacy_by_pid: Dict[int, bool] = {}
        self._product_id_whitelist = _normalize_whitelist_ids(product_id_whitelist)
        self._product_gid_whitelist = _normalize_whitelist_gids(product_gid_whitelist)
        self._show_selected_only_enabled: bool = False
        self._show_selected_only_snapshot_ids: List[int] | None = None
        if self._product_gid_whitelist is not None:
            self._product_id_whitelist = None

        self._settings = app_settings()
        self.setObjectName("ProductBrowserRoot")

        # Persist visible columns per DB (hash of db_path). Falls back to thumb namespace or global key.
        try:
            if db_path:
                self._cols_ns = hashlib.sha1(
                    str(db_path).encode("utf-8"), usedforsecurity=False
                ).hexdigest()
            elif thumb_ns:
                self._cols_ns = str(thumb_ns)
            else:
                self._cols_ns = "global"
        except Exception:
            self._cols_ns = "global"
        self._cols_settings_key = f"ui/product_editor/visible_columns/{self._cols_ns}"
        self._show_hidden_options_settings_key = (
            f"ui/product_editor/show_hidden_options/{self._cols_ns}"
        )
        self._grid_tile_px_key = f"ui/product_browser/grid_tile_px/{self._cols_ns}"
        self._table_row_height_key = (
            f"ui/product_browser/table_row_height/{self._cols_ns}"
        )
        self._last_view_settings_key = (
            f"ui/product_browser/last_view_mode/{self._cols_ns}"
        )
        self._use_bulk_when_eligible_settings_key = (
            f"ui/upload/use_bulk_when_eligible/{self._cols_ns}"
        )
        raw_grid_tile = self._settings.value(self._grid_tile_px_key, None)
        raw_grid_tile_s = ""
        if raw_grid_tile is not None:
            raw_grid_tile_s = str(raw_grid_tile).strip()
        self._grid_manual_sizing_enabled = (
            raw_grid_tile is not None and raw_grid_tile_s != ""
        )
        self._grid_tile_px = self._clamp_grid_tile_px(
            self._coerce_int(raw_grid_tile, 260)
        )
        self._table_row_height = self._clamp_table_row_height(
            self._coerce_int(self._settings.value(self._table_row_height_key, 56), 56)
        )

        self._active_filters: List[FilterClause] = []
        self._session_filter_presets: List[SessionFilterPreset] = []
        self._saved_filters_enabled = True
        self._search_debounce_timer = QTimer(self)
        self._search_debounce_timer.setSingleShot(True)
        self._search_debounce_timer.setInterval(200)
        self._search_debounce_timer.timeout.connect(self._apply_search_from_ui)
        self._show_hidden_options_products = self._load_show_hidden_options_products()
        try:
            self.db.ensure_default_ui_filters()
        except Exception:
            pass

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        self.header_container = QWidget(self)
        self.header_container.setObjectName("BrowserHeaderContainer")
        header_v = QVBoxLayout(self.header_container)
        header_v.setContentsMargins(0, 0, 0, 0)
        header_v.setSpacing(4)

        self.info_label = None
        self.filters_status_label = None
        self.last_index_label = None

        self._bulk_eligibility_tooltip_base = "Bulk eligible means the selected changes could be executed via Shopify Bulk (v1)."
        self._svg_icon_cache: Dict[Tuple[str, int, float], QIcon] = {}
        self._badge_pix_cache: Dict[Tuple[str, int, float], QPixmap] = {}
        self._bulk_eligibility_pending_ids: List[int] = []
        self._bulk_eligibility_timer = QTimer(self)
        self._bulk_eligibility_timer.setSingleShot(True)
        self._bulk_eligibility_timer.setInterval(500)
        self._bulk_eligibility_timer.timeout.connect(
            self._refresh_bulk_eligibility_indicator_now
        )
        self._build_browser_actions()

        self.main_menu_bar = QWidget(self)
        self.main_menu_bar.setObjectName("BrowserMainMenuBar")
        main_menu_layout = QHBoxLayout(self.main_menu_bar)
        main_menu_layout.setContentsMargins(0, 0, 0, 0)
        main_menu_layout.setSpacing(4)
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search title, vendor, handle, tags, SKU…")
        self.search_edit.setMinimumWidth(260)
        self.search_edit.setMaximumWidth(420)
        self.search_edit.setToolTip(
            "Search products by title, vendor, handle, tags, type, status, SKU, or barcode."
        )
        self.btn_search_clear = QToolButton(self)
        self.btn_search_clear.setText("✕")
        self.btn_search_clear.setToolTip("Clear search")
        self.btn_search_clear.setAutoRaise(True)
        self.btn_search_clear.setEnabled(False)
        self.search_widget = QWidget(self)
        self.search_layout = QHBoxLayout(self.search_widget)
        self.search_layout.setContentsMargins(0, 0, 0, 0)
        self.search_layout.setSpacing(2)
        self.search_layout.addWidget(self.search_edit, 1)
        self.search_layout.addWidget(self.btn_search_clear)
        self.search_widget.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed
        )
        self.btn_selection_actions = self._make_menu_button(
            "Selection ▾",
            "Selection actions",
            self.selection_actions_menu,
        )
        self.btn_manage_actions = self._make_menu_button(
            "Manage ▾",
            "Selection management actions",
            self.manage_actions_menu,
        )
        self.btn_sync_actions = self._make_menu_button(
            "Sync ▾",
            "Sync actions",
            self.sync_actions_menu,
        )
        main_menu_layout.addWidget(self.btn_selection_actions)
        main_menu_layout.addWidget(self.btn_manage_actions)
        main_menu_layout.addWidget(self.btn_sync_actions)
        main_menu_layout.addStretch(1)
        header_v.addWidget(self.main_menu_bar)

        self.info_bar = QWidget(self)
        self.info_bar.setObjectName("BrowserInfoBar")
        self.info_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.info_bar_flow = FlowLayout(self.info_bar, margin=0, hspacing=6, vspacing=4)

        self.lbl_filtered = self._make_info_chip("Filtered: 0 / 0")
        self.lbl_selected_total = self._make_info_chip("Selected: 0 / 0")
        self.lbl_changed_visible = self._make_info_chip("Changed: 0 / 0")
        self.lbl_filters = self._make_info_chip("Filters: 0")
        self.lbl_search = self._make_info_chip("Search: —")
        self.lbl_search.setVisible(False)
        self.lbl_search_cap = self._make_info_chip("Cap: 2000+")
        self.lbl_search_cap.setVisible(False)
        self.lbl_search_cap.setToolTip(
            "Search results are capped at 2000 for performance. Refine your search to narrow further."
        )
        self.lbl_bulk_eligible = QLabel("Bulk: —", self.info_bar)
        self.lbl_bulk_eligible.setStyleSheet(
            "QLabel { border: none; background: transparent; padding: 0; }"
        )
        self.chk_bulk_eligible = QCheckBox(self.info_bar)
        self.chk_bulk_eligible.setEnabled(False)
        self.chk_bulk_eligible.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chk_bulk_eligible.setToolTip(self._bulk_eligibility_tooltip_base)
        self.bulk_eligible_chip = QWidget(self.info_bar)
        bulk_chip_layout = QHBoxLayout(self.bulk_eligible_chip)
        bulk_chip_layout.setContentsMargins(8, 2, 8, 2)
        bulk_chip_layout.setSpacing(4)
        bulk_chip_layout.addWidget(self.lbl_bulk_eligible)
        bulk_chip_layout.addWidget(self.chk_bulk_eligible)
        self.bulk_eligible_chip.setStyleSheet(
            "QWidget { background: rgba(191,141,72,0.10); border: 1px solid rgba(191,141,72,0.22); border-radius: 10px; }"
        )
        for chip in (
            self.lbl_filtered,
            self.lbl_selected_total,
            self.lbl_changed_visible,
            self.lbl_filters,
            self.lbl_search,
            self.lbl_search_cap,
            self.bulk_eligible_chip,
        ):
            self.info_bar_flow.addWidget(chip)

        header_v.addWidget(self.info_bar)

        self.session_filters_host = QWidget(self)
        self.session_filters_host.setObjectName("BrowserSessionFiltersHost")
        self.session_filters_layout = QVBoxLayout(self.session_filters_host)
        self.session_filters_layout.setContentsMargins(0, 0, 0, 0)
        self.session_filters_layout.setSpacing(6)
        self.session_filters_host.hide()
        header_v.addWidget(self.session_filters_host)

        self.btn_reload_incremental = None
        self.btn_reload = None
        if self._config.enable_reload_from_shopify:
            self.btn_reload_incremental = self._make_icon_button(
                "refresh",
                "Quick sync from Shopify\nOnly download products changed since the last sync.\nNot an exact mirror; Shopify deletions may remain local until a full sync.",
            )
            self.btn_reload = self._make_icon_button(
                "db",
                "Full mirror sync from Shopify\nReplace the local products mirror with the current Shopify state.\nThis is the exact but slower sync.",
            )

        self.btn_columns = None
        if self._config.enable_columns_button:
            self.btn_columns = self._make_icon_button(
                "columns",
                "Columns\nChoose visible columns.",
            )

        self.btn_manage_indexes = self._make_icon_button(
            "indexes",
            "Indexes\nOpen index manager.",
        )

        self.btn_filter = None
        if self._config.enable_adhoc_filter:
            self.btn_filter = self._make_icon_button(
                "filter",
                "Ad-hoc filter\nApply temporary filter rules.",
            )

        self.btn_filter_clear = None
        if self._config.enable_adhoc_filter and self._config.enable_clear_button:
            self.btn_filter_clear = self._make_icon_button(
                "clear",
                "Clear filters\nRemove temporary filters.",
            )
            self.btn_filter_clear.setEnabled(False)

        self.btn_saved_filters = None
        if self._config.enable_saved_filters_button:
            self.btn_saved_filters = self._make_icon_button(
                "filter",
                "Filters\nManage reusable filter sets.",
            )

        self.chk_show_hidden_options = None
        if self._config.enable_show_hidden_options_checkbox:
            self.chk_show_hidden_options = self._make_icon_button(
                "checkbox",
                "Show hidden options products\nInclude hidden options products in this view.",
            )
            self.chk_show_hidden_options.setCheckable(True)

        self.btn_collections = None
        if self._config.enable_collections_button:
            self.btn_collections = self._make_icon_button(
                "collection",
                "Collections\nOpen collection tools.",
            )

        self.btn_metaobjects = None
        if self._config.enable_metaobjects_button:
            self.btn_metaobjects = self._make_icon_button(
                "meta",
                "Metaobjects\nOpen metaobject tools.",
            )

        self.btn_view = None
        if self._config.enable_grid_toggle_button:
            self.btn_view = self._make_icon_button(
                "grid",
                "Toggle grid/table view\nSwitch between card and table layouts.",
            )
        self.btn_make_collection = None
        if self._mode == "editor":
            self.btn_make_collection = self._make_action_button(
                self.act_make_collection,
                text_beside_icon=True,
                size=34,
                icon_px=18,
            )
        self.btn_new_product = None
        if self._mode == "editor":
            self.btn_new_product = self._make_icon_button(
                "plus",
                "New product\nCreate a new local product draft.",
            )
        self.btn_size_minus = self._make_icon_button(
            "zoom_out",
            "Decrease tile size",
        )
        self.btn_size_plus = self._make_icon_button(
            "zoom_in",
            "Increase tile size",
        )

        self.btn_upload = None
        self.chk_use_bulk_when_eligible = None
        if self._config.enable_upload_button:
            self.chk_use_bulk_when_eligible = self._make_icon_button(
                "bolt",
                "Use Bulk when eligible\nPrefer Shopify Bulk v1 when available.",
            )
            self.chk_use_bulk_when_eligible.setCheckable(True)
            self.chk_use_bulk_when_eligible.setChecked(
                self._load_use_bulk_when_eligible()
            )
            self.btn_upload = self._make_icon_button(
                "upload_all",
                "Upload all pending changes\nPreview and apply all pending product changes to Shopify.",
            )
        self.btn_show_selected_only = self._make_action_button(self.act_show_selected_only)
        self.btn_clear_visible_selection = self._make_action_button(
            self.act_clear_visible_selection
        )
        self.btn_clear_all_selection = self._make_action_button(
            self.act_clear_all_selection
        )
        self.btn_manage_tags = self._make_action_button(self.act_manage_tags)
        self.btn_manage_metafields = self._make_action_button(
            self.act_manage_metafields
        )
        self.btn_manage_metaobjects = self._make_action_button(
            self.act_manage_metaobjects
        )
        self.btn_manage_options = self._make_action_button(self.act_manage_options)
        self.btn_duplicate_selected = self._make_action_button(
            self.act_duplicate_selected
        )
        self.btn_delete_selected = self._make_action_button(self.act_delete_selected)
        self.btn_sync_upload = self._make_action_button(self.act_mark_selected_pending)

        self.view_controls_bar = QWidget(self)
        self.view_controls_bar.setObjectName("BrowserViewControlsBar")
        view_controls_layout = QHBoxLayout(self.view_controls_bar)
        view_controls_layout.setContentsMargins(0, 0, 0, 0)
        view_controls_layout.setSpacing(4)
        for btn in (
            self.btn_upload,
            self.btn_make_collection,
            self.btn_new_product,
            self.btn_columns,
            self.btn_saved_filters,
            self.chk_show_hidden_options,
            self.btn_size_minus,
            self.btn_size_plus,
            self.btn_view,
        ):
            if btn is not None:
                view_controls_layout.addWidget(btn)
        if self._config.enable_adhoc_filter:
            for btn in (self.btn_filter, self.btn_filter_clear):
                if btn is not None:
                    view_controls_layout.addWidget(btn)
        self.btn_actions = QPushButton("Actions ▾", self.view_controls_bar)
        self.btn_actions.setToolTip("Open actions menu")
        view_controls_layout.addStretch(1)
        view_controls_layout.addWidget(self.btn_actions)
        self.view_controls_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        # Legacy buttons are no longer placed directly on the header row.
        # Keep them alive for existing callbacks/state, but never show them as floating widgets.
        for _legacy_btn in (
            self.btn_reload_incremental,
            self.btn_reload,
            self.btn_manage_indexes,
            self.btn_collections,
            self.btn_metaobjects,
            self.chk_use_bulk_when_eligible,
        ):
            if _legacy_btn is not None:
                _legacy_btn.setVisible(False)

        self.selection_action_bar = QWidget(self)
        self.selection_action_bar.setObjectName("SelectionActionBar")
        self.selection_action_bar.setProperty("hasSelection", False)
        self.selection_action_bar.setStyleSheet(
            "QWidget#SelectionActionBar { border-radius: 6px; }"
            "QWidget#SelectionActionBar[hasSelection=\"true\"] {"
            "  background: rgba(191,141,72,0.10);"
            "  border: 1px solid rgba(191,141,72,0.22);"
            "}"
            "QWidget#SelectionActionBar[hasSelection=\"false\"] {"
            "  background: rgba(255,250,243,0.96);"
            "  border: 1px solid rgba(189,165,126,0.22);"
            "}"
            "QWidget#SelectionActionBar[hasSelection=\"false\"] QLabel {"
            "  color: rgba(93,72,52,0.78);"
            "}"
        )
        selection_layout = QHBoxLayout(self.selection_action_bar)
        selection_layout.setContentsMargins(8, 6, 8, 6)
        selection_layout.setSpacing(6)
        self.lbl_selection_total = QLabel("0 selected")
        self.lbl_selection_visible = QLabel("(0 visible)")
        selection_layout.addWidget(self.lbl_selection_total)
        selection_layout.addWidget(self.lbl_selection_visible)
        selection_layout.addSpacing(8)
        selection_layout.addWidget(self.btn_show_selected_only)
        selection_layout.addWidget(self.btn_clear_visible_selection)
        selection_layout.addWidget(self.btn_clear_all_selection)
        selection_layout.addSpacing(8)
        for btn in (
            self.btn_manage_tags,
            self.btn_manage_metafields,
            self.btn_manage_metaobjects,
            self.btn_manage_options,
            self.btn_duplicate_selected,
            self.btn_delete_selected,
        ):
            selection_layout.addWidget(btn)
        selection_layout.addSpacing(8)
        selection_layout.addWidget(self.btn_sync_upload)
        selection_layout.addStretch(1)
        selection_layout.addWidget(self.search_widget, 0)
        self.selection_action_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.selection_action_bar.setMinimumHeight(
            self.selection_action_bar.sizeHint().height()
        )

        header_v.addWidget(self.view_controls_bar)
        header_v.addWidget(self.selection_action_bar)
        layout.addWidget(self.header_container)

        self.stack = QStackedWidget()
        layout.addWidget(self.stack, 1)

        self.table = QTableView()
        self.table.setObjectName("BrowserProductTable")
        self.stack.addWidget(self.table)

        self.grid = QListView()
        self.grid.setObjectName("BrowserProductGrid")
        self.stack.addWidget(self.grid)

        self.selection_footer = None
        if self._config.selection_mode and self._config.show_selection_footer:
            self.selection_footer = QLabel("Selected: 0")
            layout.addWidget(self.selection_footer)

        # Models
        self.model = ProductTableModel(
            self.db,
            self,
            whitelist_ids=self._product_id_whitelist,
            whitelist_gids=self._product_gid_whitelist,
        )

        persisted_cols = self._load_persisted_visible_columns()
        if persisted_cols:
            # Table model validates/filters to available cols.
            self.model.set_visible_columns(persisted_cols)

        if self.chk_show_hidden_options is not None:
            self.chk_show_hidden_options.setChecked(self._show_hidden_options_products)
        self.model.set_show_hidden_options_products(self._show_hidden_options_products)
        self.model.reload()

        self.proxy = ProductFilterProxy(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setDynamicSortFilter(True)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.proxy.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)

        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.table.horizontalHeader().setSortIndicatorShown(False)
        self.table.horizontalHeader().sortIndicatorChanged.connect(
            self._sync_card_model_order_to_table_proxy
        )
        self.table.setAlternatingRowColors(True)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setIconSize(QSize(48, 48))
        self.table.verticalHeader().setDefaultSectionSize(56)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        if self._mode != "editor":
            self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table_delegate = _MembershipBorderDelegate(self, self.table)
        self.table.setItemDelegate(self._table_delegate)
        self.table.doubleClicked.connect(self._on_table_double_click)
        # Context menu for table
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._open_table_context_menu)

        self.card_model = ProductCardModel(
            self.db,
            self,
            whitelist_ids=self._product_id_whitelist,
            whitelist_gids=self._product_gid_whitelist,
        )
        try:
            self.card_model.set_visible_columns(self.model.get_visible_columns())
        except Exception:
            pass
        self.card_model.set_show_hidden_options_products(
            self._show_hidden_options_products
        )
        self.card_model.reload()
        if product_id_whitelist is not None:
            self.set_product_whitelist_ids(product_id_whitelist)
        if product_gid_whitelist is not None:
            self.set_product_whitelist_gids(product_gid_whitelist)
        self.grid.setModel(self.card_model)
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setFlow(QListView.Flow.LeftToRight)
        self.grid.setWrapping(True)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setSpacing(12)
        self.grid.setUniformItemSizes(True)
        self.grid.setWordWrap(False)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.grid.doubleClicked.connect(self._on_grid_double_click)
        self.grid.setStyleSheet(
            "QListView::item:selected { background: transparent; border: none; }"
            "QListView::item:selected:active { background: transparent; border: none; }"
            "QListView::item:selected:!active { background: transparent; border: none; }"
            "QListView::item:focus { outline: none; }"
        )
        self._grid_base_stylesheet = self.grid.styleSheet()
        self._grid_delegate = _ProductGridDelegate(self, self.card_model, self.grid)
        self.grid.setItemDelegate(self._grid_delegate)
        # Context menu for grid
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._open_grid_context_menu)
        try:
            self.proxy.modelReset.connect(self._sync_card_model_order_to_table_proxy)
        except Exception:
            pass
        try:
            self.proxy.layoutChanged.connect(self._sync_card_model_order_to_table_proxy)
        except Exception:
            pass
        try:
            # Keep the initial order identical to the DB/source model until the user
            # explicitly sorts a table column.
            self.proxy.sort(-1)
        except Exception:
            pass

        initial_view_mode = "table"
        try:
            raw_view = self._settings.value(self._last_view_settings_key, "")
            raw_view_s = str(raw_view or "").strip().lower()
            if raw_view_s == "grid":
                initial_view_mode = "grid"
        except Exception:
            initial_view_mode = "table"
        self.stack.setCurrentIndex(1 if initial_view_mode == "grid" else 0)

        # Per-DB thumbnail namespace
        self._thumb_ns = str(thumb_ns or "")
        self.model.thumb_loader.set_namespace(self._thumb_ns)
        self.card_model.thumb_loader.set_namespace(self._thumb_ns)

        self._apply_table_row_height(self._table_row_height, persist=False)
        if self._grid_manual_sizing_enabled:
            self._apply_grid_tile_size(self._grid_tile_px, persist=False)
        else:
            self.apply_grid_layout()

        # Install wheel filters for Alt/Cmd image cycling
        self.table.viewport().installEventFilter(self)
        self.grid.viewport().installEventFilter(self)
        self.search_edit.installEventFilter(self)

        try:
            sm_table = self.table.selectionModel()
            if sm_table is not None:
                sm_table.selectionChanged.connect(self.update_selection_from_views)
        except Exception:
            pass
        try:
            sm_grid = self.grid.selectionModel()
            if sm_grid is not None:
                sm_grid.selectionChanged.connect(self.update_selection_from_views)
        except Exception:
            pass
        if self.selection_footer is not None:
            self.selection_changed.connect(self._update_selection_footer)
            self._update_selection_footer()

        # Signals
        if self.btn_reload_incremental is not None:
            self.btn_reload_incremental.clicked.connect(self.on_incremental_sync_clicked)
        if self.btn_reload is not None:
            self.btn_reload.clicked.connect(self.on_reload_clicked)
        if self.btn_columns is not None:
            self.btn_columns.clicked.connect(self.on_columns_clicked)
        if self.btn_manage_indexes is not None:
            self.btn_manage_indexes.clicked.connect(self.open_index_manager)
        if self.btn_filter is not None:
            self.btn_filter.clicked.connect(self.on_filter_clicked)
        if self.btn_filter_clear is not None:
            self.btn_filter_clear.clicked.connect(self.on_filter_clear_clicked)
        if self.btn_saved_filters is not None:
            self.btn_saved_filters.clicked.connect(self.on_saved_filters_clicked)
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.returnPressed.connect(self._on_search_return_pressed)
        self.btn_search_clear.clicked.connect(self._clear_search_text)
        if self.chk_show_hidden_options is not None:
            self.chk_show_hidden_options.toggled.connect(
                self.on_show_hidden_options_toggled
            )
        if self.btn_collections is not None:
            self.btn_collections.clicked.connect(self.open_collections_dialog)
        if self.btn_metaobjects is not None:
            self.btn_metaobjects.clicked.connect(self.open_metaobjects_dialog)
        if self.btn_view is not None:
            self.btn_view.clicked.connect(self.toggle_view)
        if self.btn_new_product is not None:
            self.btn_new_product.clicked.connect(self._create_new_product_local_db)
        if self.btn_size_minus is not None:
            self.btn_size_minus.clicked.connect(self._on_size_minus)
        if self.btn_size_plus is not None:
            self.btn_size_plus.clicked.connect(self._on_size_plus)
        if hasattr(self, "btn_actions") and self.btn_actions is not None:
            self.btn_actions.clicked.connect(self._open_actions_menu)
        if self.btn_upload is not None:
            self.btn_upload.clicked.connect(self.on_upload_all_clicked)
        if self.chk_use_bulk_when_eligible is not None:
            self.chk_use_bulk_when_eligible.toggled.connect(
                self._on_use_bulk_when_eligible_toggled
            )
        self.selection_changed.connect(
            lambda: self._refresh_info_bar(debounce_bulk=True)
        )

        self._apply_effective_filters()
        self.refresh_override_cache()
        self._update_filters_status_label()
        self._update_view_toggle_button_tooltip()
        self._update_size_button_tooltips()
        self._apply_selection_to_current_view()
        self._update_bulk_checkbox_state()
        self._refresh_info_bar(debounce_bulk=False)
        self._update_selection_action_bar_state()

    # ---------------- event filter (Alt/Cmd + scroll to cycle product images) ----------------

    def eventFilter(self, obj, event):  # type: ignore[override]
        if (
            obj is getattr(self, "search_edit", None)
            and event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Escape
        ):
            self._clear_search_text()
            event.accept()
            return True

        if event.type() == QEvent.Type.Wheel:
            mods = event.modifiers()

            # Alt OR Cmd triggers cycling
            if mods & (
                Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier
            ):
                dy = event.angleDelta().y()
                if dy == 0:
                    return False

                # UX detail: inverted direction
                # scroll up => previous, scroll down => next
                delta = -1 if dy > 0 else 1

                # GRID: cycle hovered card
                if obj is self.grid.viewport():
                    pos = event.position().toPoint()
                    idx = self.grid.indexAt(pos)
                    if idx.isValid():
                        rec = self.card_model.rows[idx.row()]
                        pid = rec.get("id")
                        if pid is not None:
                            self.card_model.cycle_product_image(int(pid), delta)
                            event.accept()
                            return True

                # TABLE: only cycle if hovering featured_thumb column
                if obj is self.table.viewport():
                    pos = event.position().toPoint()
                    proxy_idx = self.table.indexAt(pos)
                    if proxy_idx.isValid():
                        src_idx = self.proxy.mapToSource(proxy_idx)
                        if src_idx.isValid():
                            try:
                                col_name = self.model.column_name_at(src_idx.column())
                            except Exception:
                                col_name = ""
                            if col_name == "featured_thumb":
                                rec = self.model.rows[src_idx.row()]
                                pid = rec.get("id")
                                if pid is not None:
                                    self.model.cycle_product_image(int(pid), delta)
                                    event.accept()
                                    return True

        return super().eventFilter(obj, event)

    def _on_search_text_changed(self, _text: str) -> None:
        if hasattr(self, "btn_search_clear") and self.btn_search_clear is not None:
            self.btn_search_clear.setEnabled(bool((self.search_edit.text() or "").strip()))
        self._search_debounce_timer.start()

    def _on_search_return_pressed(self) -> None:
        self._search_debounce_timer.stop()
        self._apply_search_from_ui()

    def _clear_search_text(self) -> None:
        self._search_debounce_timer.stop()
        if (self.search_edit.text() or "").strip():
            self.search_edit.blockSignals(True)
            self.search_edit.clear()
            self.search_edit.blockSignals(False)
        self._apply_search_from_ui()

    def _apply_search_from_ui(self) -> None:
        text = _normalize_search_text(self.search_edit.text() or "")
        if (
            text == self.model.get_search_text()
            and text == self.card_model.get_search_text()
        ):
            return
        self.model.set_search_text(text, reload_model=False)
        self.card_model.set_search_text(text, reload_model=False)
        self._apply_effective_filters()

    def _icons_dir(self) -> Path:
        return Path(__file__).resolve().parents[1] / "assets" / "icons"

    def _badge_icons_dir(self) -> Path:
        return Path(__file__).resolve().parent / "icons"

    def _render_svg_to_pixmap(self, svg_path: Path, px: int) -> QPixmap | None:
        try:
            if not svg_path.exists():
                return None
            dpr_getter = getattr(self, "devicePixelRatioF", None)
            dpr = float(dpr_getter() if callable(dpr_getter) else 1.0)
            if dpr <= 0:
                dpr = 1.0
            size = max(1, int(round(float(px) * dpr)))
            pm = QPixmap(size, size)
            if pm.isNull():
                return None
            pm.fill(Qt.GlobalColor.transparent)
            raw = svg_path.read_bytes()
            renderer = QSvgRenderer()
            if not renderer.load(QByteArray(raw)):
                return None
            painter = QPainter(pm)
            renderer.render(painter)
            painter.end()
            pm.setDevicePixelRatio(dpr)
            if pm.isNull():
                return None
            return pm
        except Exception:
            return None

    def _icon(self, name: str, px: int = 18) -> QIcon:
        icon_name = str(name or "").strip()
        if not icon_name:
            return QIcon()
        try:
            dpr_getter = getattr(self, "devicePixelRatioF", None)
            dpr = float(dpr_getter() if callable(dpr_getter) else 1.0)
            if dpr <= 0:
                dpr = 1.0
            key = (icon_name, int(px), round(dpr, 2))
            cached = self._svg_icon_cache.get(key)
            if cached is not None and not cached.isNull():
                return cached

            svg_path = self._icons_dir() / f"{icon_name}.svg"
            pm = self._render_svg_to_pixmap(svg_path, int(px))
            if pm is None:
                return QIcon()
            icon = QIcon(pm)
            self._svg_icon_cache[key] = icon
            return icon
        except Exception:
            return QIcon()

    def _badge_pix(self, key: str, px: int) -> QPixmap | None:
        badge_key = str(key or "").strip()
        if not badge_key:
            return None
        px_i = max(1, int(px))
        try:
            dpr_getter = getattr(self, "devicePixelRatioF", None)
            dpr = float(dpr_getter() if callable(dpr_getter) else 1.0)
            if dpr <= 0:
                dpr = 1.0
            cache_key = (badge_key, px_i, round(dpr, 2))
            cached = self._badge_pix_cache.get(cache_key)
            if cached is not None and not cached.isNull():
                return cached

            svg_path = self._badge_icons_dir() / f"{badge_key}.svg"
            pm = self._render_svg_to_pixmap(svg_path, px_i)
            if pm is None or pm.isNull():
                size = max(1, int(round(float(px_i) * dpr)))
                pm = QPixmap(size, size)
                if pm.isNull():
                    return None
                pm.fill(Qt.GlobalColor.transparent)
                painter = QPainter(pm)
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                pen = QPen(QColor("#C9A21B"))
                pen.setWidth(max(1, int(round(size * 0.1))))
                painter.setPen(pen)
                painter.setBrush(QColor("#F7D23E"))
                inset = max(1.0, float(size) * 0.08)
                painter.drawEllipse(
                    QRectF(
                        inset,
                        inset,
                        float(size) - (inset * 2.0),
                        float(size) - (inset * 2.0),
                    )
                )
                painter.end()
                pm.setDevicePixelRatio(dpr)

            self._badge_pix_cache[cache_key] = pm
            return pm
        except Exception:
            return None

    def _make_icon_button(
        self, icon_name: str, tooltip: str, *, size: int = 32, icon_px: int = 18
    ) -> QPushButton:
        btn = QPushButton("", self)
        icon = self._icon(icon_name, px=icon_px)
        if icon.isNull():
            btn.setText("?")
        else:
            btn.setIcon(icon)
            btn.setText("")
        btn.setToolTip(str(tooltip or ""))
        btn.setAccessibleName(str(tooltip or "").splitlines()[0].strip())
        btn.setFixedSize(int(size), int(size))
        btn.setIconSize(QSize(int(icon_px), int(icon_px)))
        btn.setFlat(True)
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setStyleSheet(
            "QPushButton { border: none; padding: 0; }"
            "QPushButton:hover { background: rgba(191,141,72,0.10); border-radius: 6px; }"
            "QPushButton:pressed { background: rgba(191,141,72,0.16); border-radius: 6px; }"
        )
        return btn

    def _make_action(
        self,
        text: str,
        fn: Callable[[], None],
        *,
        icon_name: str = "",
        tooltip: str = "",
        checkable: bool = False,
    ) -> QAction:
        act = QAction(str(text or ""), self)
        if icon_name:
            icon = self._icon(icon_name, px=18)
            if not icon.isNull():
                act.setIcon(icon)
        tip = str(tooltip or "").strip()
        if tip:
            act.setToolTip(tip)
            act.setStatusTip(tip)
        act.setCheckable(bool(checkable))
        act.triggered.connect(
            lambda _checked=False, _label=str(text or ""), _fn=fn: self._safe_invoke_menu_handler(
                _label, _fn
            )
        )
        return act

    def _make_action_button(
        self,
        action: QAction,
        *,
        size: int = 32,
        icon_px: int = 18,
        text_beside_icon: bool = False,
    ) -> QToolButton:
        btn = QToolButton(self)
        btn.setDefaultAction(action)
        btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
            if text_beside_icon
            else Qt.ToolButtonStyle.ToolButtonIconOnly
        )
        btn.setAutoRaise(True)
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        if text_beside_icon:
            btn.setFixedHeight(int(size))
        else:
            btn.setFixedSize(int(size), int(size))
        btn.setIconSize(QSize(int(icon_px), int(icon_px)))
        btn.setStyleSheet(
            (
                "QToolButton { border: none; padding: 0 8px; border-radius: 6px; }"
                if text_beside_icon
                else "QToolButton { border: none; padding: 0; border-radius: 6px; }"
            )
            + "QToolButton:hover { background: rgba(191,141,72,0.10); }"
            + "QToolButton:pressed { background: rgba(191,141,72,0.16); }"
        )

        def _sync_action_button() -> None:
            tip = str(action.toolTip() or action.text() or "").strip()
            btn.setToolTip(tip)
            btn.setAccessibleName(str(action.text() or "").strip())
            btn.setText(str(action.text() or "").strip() if text_beside_icon else "")

        action.changed.connect(_sync_action_button)
        _sync_action_button()
        return btn

    def _make_menu_button(self, text: str, tooltip: str, menu: QMenu) -> QToolButton:
        btn = QToolButton(self)
        btn.setText(str(text or ""))
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        btn.setMenu(menu)
        btn.setAutoRaise(True)
        btn.setToolTip(str(tooltip or ""))
        btn.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        btn.setStyleSheet(
            "QToolButton { border: none; padding: 4px 8px; border-radius: 6px; font-weight: 600; }"
            "QToolButton:hover { background: rgba(191,141,72,0.10); }"
            "QToolButton:pressed { background: rgba(191,141,72,0.16); }"
            "QToolButton::menu-indicator { image: none; width: 0; }"
        )
        return btn

    def _build_browser_actions(self) -> None:
        self.act_show_selected_only = self._make_action(
            "Show selected only",
            self._on_show_selected_only_clicked,
            icon_name="checkbox",
            tooltip="Show selected only\nFilter the view to selected products only.",
            checkable=True,
        )
        self.act_clear_visible_selection = self._make_action(
            "Clear visible selection",
            self._clear_visible_selection,
            icon_name="minus",
            tooltip="Clear selection for visible items\nUnselect only the currently visible selection.",
        )
        self.act_clear_all_selection = self._make_action(
            "Clear all selection",
            self._clear_all_selection,
            icon_name="clear",
            tooltip="Clear all selection\nUnselect all selected products.",
        )
        self.act_manage_tags = self._make_action(
            "Tags…",
            self.open_bulk_tags_dialog,
            icon_name="tag",
            tooltip="Tags\nAdd, remove, and rename tags for the current selection.",
        )
        self.act_manage_metafields = self._make_action(
            "Metafields…",
            self.open_bulk_metafields_dialog,
            icon_name="meta",
            tooltip="Metafields\nManage metafields for the current selection.",
        )
        self.act_manage_metaobjects = self._make_action(
            "Metaobjects…",
            self._open_selected_metaobjects_action,
            icon_name="metaobjects",
            tooltip="Metaobjects\nOpen metaobject tools for the current selection.",
        )
        self.act_manage_options = self._make_action(
            "Options…",
            self.open_bulk_options_dialog,
            icon_name="options",
            tooltip="Options\nManage options in bulk for the current selection.",
        )
        self.act_duplicate_selected = self._make_action(
            "Duplicate (local DB)…",
            self._duplicate_selected_local_db,
            icon_name="duplicate",
            tooltip="Duplicate\nCreate a local duplicate of the selected product.",
        )
        self.act_make_collection = self._make_action(
            "Make collection",
            self.open_make_collection_dialog,
            icon_name="collection",
            tooltip="Make collection\nCreate a manual or smart collection from selected or visible products.",
        )
        self.act_delete_selected = self._make_action(
            "Delete…",
            self._bulk_delete_selected_products_db,
            icon_name="delete",
            tooltip="Delete\nRemove selected products from the local mirror only.",
        )
        self.act_unmark_delete_selected = self._make_action(
            "Unmark for deletion",
            self._unmark_selected_products_deleted_db,
            icon_name="clear",
            tooltip="Unmark for deletion\nClear the pending Shopify delete flag for the current selection.",
        )
        self.act_mark_selected_pending = self._make_action(
            "Mark selected Pending",
            self._mark_selected_pending,
            icon_name="upload_selected",
            tooltip="Mark selected Pending\nQueue the selected products for the dashboard pending upload.",
        )
        self.act_mark_selected_priority = self._make_action(
            "Mark selected Priority",
            self._mark_selected_priority,
            icon_name="bolt",
            tooltip="Mark selected Priority\nQueue the selected products for the dashboard priority upload.",
        )
        self.act_clear_selected_sync_state = self._make_action(
            "Clear selected sync state",
            self._clear_selected_sync_state,
            icon_name="clear",
            tooltip="Clear selected sync state\nRemove pending/priority/error queue state from the selection.",
        )
        self.act_sync_upload_all = self._make_action(
            "Upload all pending changes…",
            self.on_upload_all_clicked,
            icon_name="upload_all",
            tooltip="Upload all pending changes\nPreview and apply all pending product changes to Shopify.",
        )
        self.act_sync_quick = self._make_action(
            "Quick sync from Shopify",
            self.on_incremental_sync_clicked,
            icon_name="refresh",
            tooltip="Quick sync from Shopify\nOnly download products changed since the last sync.",
        )
        self.act_sync_full = self._make_action(
            "Full mirror sync from Shopify",
            self.on_reload_clicked,
            icon_name="db",
            tooltip="Full mirror sync from Shopify\nRefresh the full local mirror from Shopify.",
        )

        self.selection_actions_menu = QMenu(self)
        for action in (
            self.act_show_selected_only,
            self.act_clear_visible_selection,
            self.act_clear_all_selection,
        ):
            self.selection_actions_menu.addAction(action)

        self.manage_actions_menu = QMenu(self)
        for action in (
            self.act_manage_tags,
            self.act_manage_metafields,
            self.act_manage_metaobjects,
            self.act_manage_options,
            self.act_duplicate_selected,
        ):
            self.manage_actions_menu.addAction(action)
        self.manage_actions_menu.addSeparator()
        self.manage_actions_menu.addAction(self.act_delete_selected)
        self.manage_actions_menu.addAction(self.act_unmark_delete_selected)

        self.sync_actions_menu = QMenu(self)
        self.sync_actions_menu.addAction(self.act_sync_upload_all)
        self.sync_actions_menu.addSeparator()
        self.sync_actions_menu.addAction(self.act_mark_selected_pending)
        self.sync_actions_menu.addAction(self.act_mark_selected_priority)
        self.sync_actions_menu.addAction(self.act_clear_selected_sync_state)
        self.sync_actions_menu.addSeparator()
        self.sync_actions_menu.addAction(self.act_sync_quick)
        self.sync_actions_menu.addAction(self.act_sync_full)

    def _make_info_chip(self, text: str) -> QLabel:
        lbl = QLabel(str(text or ""), self.info_bar)
        lbl.setStyleSheet(
            "QLabel {"
            " background: rgba(255,250,243,0.96);"
            " border: 1px solid rgba(189,165,126,0.24);"
            " border-radius: 10px;"
            " padding: 2px 8px;"
            " color: #5d4834;"
            "}"
        )
        return lbl

    def _update_view_toggle_button_tooltip(self) -> None:
        btn = self.btn_view
        if btn is None:
            return
        if self.stack.currentIndex() == 0:
            tip = "Switch to grid view"
            icon_name = "grid"
        else:
            tip = "Switch to table view"
            icon_name = "table"
        btn.setToolTip(tip)
        btn.setAccessibleName(tip)
        icon = self._icon(icon_name, px=max(1, int(btn.iconSize().width())))
        if icon.isNull():
            btn.setText("Grid" if icon_name == "grid" else "Table")
        else:
            btn.setIcon(icon)
            btn.setText("")

    # ---------------- public API ----------------

    def refresh(self) -> None:
        prev_syncing = self._syncing_selection
        self._syncing_selection = True
        try:
            try:
                self.model.reload()
            except Exception:
                pass
            try:
                self.card_model.reload()
            except Exception:
                pass
        finally:
            self._syncing_selection = prev_syncing
        try:
            self._apply_effective_filters()
        except Exception:
            pass
        try:
            self.refresh_override_cache()
        except Exception:
            pass
        self.apply_grid_layout()
        self._adjust_override_column_width()
        self._update_filters_status_label()
        self._sync_card_model_order_to_table_proxy()
        self.table.viewport().update()
        self.grid.viewport().update()
        self._refresh_info_bar(debounce_bulk=False)

    def _normalize_override_value(self, value: Any) -> str:
        v = str(value or "").strip().lower()
        if v == "incl":
            return "INCL"
        if v == "excl":
            return "EXCL"
        return ""

    def _apply_override_rows(self) -> None:
        for row in self.model.rows:
            try:
                pid = int(row.get("id"))
            except Exception:
                row["override"] = ""
                row["override_source_key"] = ""
                row["override_is_legacy"] = False
                continue
            row["override"] = self._override_by_pid.get(pid, "")
            row["override_source_key"] = self._override_source_key_by_pid.get(pid, "")
            row["override_is_legacy"] = bool(
                self._override_is_legacy_by_pid.get(pid, False)
            )
        for row in self.card_model.rows:
            try:
                pid = int(row.get("id"))
            except Exception:
                row["override"] = ""
                row["override_source_key"] = ""
                row["override_is_legacy"] = False
                continue
            row["override"] = self._override_by_pid.get(pid, "")
            row["override_source_key"] = self._override_source_key_by_pid.get(pid, "")
            row["override_is_legacy"] = bool(
                self._override_is_legacy_by_pid.get(pid, False)
            )

    def set_override_key(self, key: str) -> None:
        next_key = collection_mf_key(key)
        if self._override_key == next_key:
            return
        self._override_key = next_key
        self.refresh_override_cache()

    def refresh_override_cache(self) -> None:
        if self._mode != "collection_planner":
            self._override_by_pid = {}
            self._override_source_key_by_pid = {}
            self._override_is_legacy_by_pid = {}
            self._apply_override_rows()
            self.table.viewport().update()
            self.grid.viewport().update()
            return

        ids: List[int] = []
        seen: set[int] = set()
        for row in self.model.rows:
            try:
                pid = int(row.get("id"))
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)

        self._override_by_pid = {}
        self._override_source_key_by_pid = {}
        self._override_is_legacy_by_pid = {}
        has_metafields = False
        try:
            table_exists_fn = getattr(self.db, "_table_exists", None)
            if callable(table_exists_fn):
                has_metafields = bool(table_exists_fn("product_metafields"))
        except Exception:
            has_metafields = False

        if self._override_key and ids and has_metafields:
            try:
                namespace = collection_mf_namespace()
                legacy_keys = collection_mf_legacy_keys(self._override_key)
                keys = [self._override_key] + [
                    k for k in legacy_keys if k and k != self._override_key
                ]
                key_rank = {k: i for i, k in enumerate(keys)}
                chosen_rank: Dict[int, int] = {}
                for i in range(0, len(ids), 800):
                    batch = ids[i : i + 800]
                    if not batch:
                        continue
                    key_q = ",".join("?" for _ in keys)
                    id_q = ",".join("?" for _ in batch)
                    rows = self.db.conn.execute(
                        f"""
                        SELECT product_id, key, value, id
                        FROM product_metafields
                        WHERE namespace=?
                          AND key IN ({key_q})
                          AND product_id IN ({id_q})
                        ORDER BY id DESC
                        """,
                        (namespace, *keys, *batch),
                    ).fetchall()
                    for pid, key, value, _row_id in rows:
                        label = self._normalize_override_value(value)
                        if label:
                            pid_i = int(pid)
                            key_s = str(key or "")
                            rank = int(key_rank.get(key_s, 999))
                            prev_rank = chosen_rank.get(pid_i)
                            if prev_rank is not None and prev_rank <= rank:
                                continue
                            chosen_rank[pid_i] = rank
                            self._override_by_pid[pid_i] = label
                            self._override_source_key_by_pid[pid_i] = key_s
                            self._override_is_legacy_by_pid[pid_i] = bool(rank > 0)
            except Exception:
                self._override_by_pid = {}
                self._override_source_key_by_pid = {}
                self._override_is_legacy_by_pid = {}

        self._apply_override_rows()
        self.table.viewport().update()
        self.grid.viewport().update()

    def _override_label_for_row(self, row: Dict[str, Any] | None) -> str:
        if not row:
            return ""
        try:
            pid = int(row.get("id"))
        except Exception:
            return self._normalize_override_value(row.get("override"))
        label = self._override_by_pid.get(pid)
        if label:
            return label
        return self._normalize_override_value(row.get("override"))

    def set_product_whitelist_ids(self, ids: List[int] | None) -> None:
        norm = _normalize_whitelist_ids(ids)
        next_gids = None if norm is not None else self._product_gid_whitelist
        if (
            self._product_id_whitelist == norm
            and self._product_gid_whitelist == next_gids
        ):
            return
        self._product_id_whitelist = norm
        self._product_gid_whitelist = next_gids
        self._apply_effective_whitelists_to_models()
        self.refresh()

    def set_product_whitelist_gids(self, gids: List[str] | None) -> None:
        norm = _normalize_whitelist_gids(gids)
        next_ids = None if norm is not None else self._product_id_whitelist
        if (
            self._product_gid_whitelist == norm
            and self._product_id_whitelist == next_ids
        ):
            return
        self._product_gid_whitelist = norm
        self._product_id_whitelist = next_ids
        self._apply_effective_whitelists_to_models()
        self.refresh()

    def set_membership_state_provider(
        self, fn: Callable[[Dict[str, Any]], str] | None
    ) -> None:
        self._membership_state_provider = fn
        if fn is not None:
            self._show_grid_selection_border = True
        self.table.viewport().update()
        self.grid.viewport().update()

    def set_on_double_click(self, fn: Callable[[Dict[str, Any]], None] | None) -> None:
        self._on_double_click = fn

    # ---------------- membership helpers ----------------

    def _membership_state_for_row(self, row: Dict[str, Any]) -> str:
        if self._membership_state_provider is None or not row:
            return "UNKNOWN"
        try:
            return str(self._membership_state_provider(row) or "UNKNOWN")
        except Exception:
            return "UNKNOWN"

    def _membership_border_color(self, row: Dict[str, Any] | None) -> QColor | None:
        if not row or self._membership_state_provider is None:
            return None
        state = self._membership_state_for_row(row)
        return MEMBERSHIP_STATE_COLORS.get(state)

    def _membership_fill_color(self, row: Dict[str, Any] | None) -> QColor | None:
        if not row or self._membership_state_provider is None:
            return None
        state = self._membership_state_for_row(row)
        return MEMBERSHIP_FILL_COLORS.get(state)

    def _table_state_badge_column_name(self) -> str:
        try:
            visible = list(getattr(self.model, "_visible_cols", []) or [])
        except Exception:
            visible = []
        for preferred in ("title", "vendor", "status"):
            if preferred in visible:
                return preferred
        for col in visible:
            if str(col or "").strip() and str(col or "").strip() != "featured_thumb":
                return str(col)
        return "featured_thumb"

    def _toggle_membership_for_row(self, row: Dict[str, Any]) -> None:
        gid = str(row.get("shopify_gid") or "")
        if not gid:
            return
        state = self._membership_state_for_row(row)
        if state == "UNKNOWN":
            QMessageBox.information(
                self,
                "Membership",
                "Membership is unknown for this collection. Run Bulk Sync first.",
            )
            return
        if state == "IN_COLLECTION":
            new_state = "PENDING_REMOVE"
        elif state == "PENDING_REMOVE":
            new_state = "IN_COLLECTION"
        elif state == "NOT_IN_COLLECTION":
            new_state = "PENDING_ADD"
        elif state == "PENDING_ADD":
            new_state = "NOT_IN_COLLECTION"
        else:
            new_state = state
        self.membership_toggled.emit(gid, new_state)

    # ---------------- UX helpers ----------------
    def _bulk_delete_selected_products_db(self) -> None:
        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("No selection.")
            return

        # 1) Warn check first (this may show its own confirmation dialog)
        if not self._warn_if_rule_matches_selection("delete", product_ids):
            return

        warned = bool(getattr(self, "_last_warn_triggered", False))

        # 2) Only show the normal confirm if we did NOT already warn
        if not warned:
            n = len(product_ids)
            msg = (
                f"This will mark {n} product(s) for deletion.\n\n"
                "Products that already exist in Shopify will become pending deletes and must still be uploaded.\n"
                "Products that only exist locally will be removed immediately.\n\n"
                "Proceed?"
            )
            if (
                QMessageBox.question(
                    self,
                    "Confirm delete",
                    msg,
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return

        try:
            summary = self.db.mark_products_deleted_local(product_ids)
        except Exception as e:
            QMessageBox.critical(self, "Delete products", str(e))
            return

        # Refresh views
        try:
            self._apply_effective_filters()
            self.apply_grid_layout()
        except Exception:
            pass

        marked_deleted = int((summary or {}).get("marked_deleted") or 0)
        removed_local = int((summary or {}).get("removed_local") or 0)
        parts = []
        if marked_deleted:
            parts.append(f"{marked_deleted} pending Shopify delete")
        if removed_local:
            parts.append(f"{removed_local} local-only removed")
        self._toast(", ".join(parts) if parts else "No products changed.")

    def _unmark_selected_products_deleted_db(self) -> None:
        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("No selection.")
            return

        try:
            summary = self.db.unmark_products_deleted_local(product_ids)
        except Exception as e:
            QMessageBox.critical(self, "Unmark for deletion", str(e))
            return

        try:
            self._apply_effective_filters()
            self.apply_grid_layout()
        except Exception:
            pass

        unmarked = int((summary or {}).get("unmarked_deleted") or 0)
        if unmarked:
            self._toast(f"{unmarked} product(s) unmarked for deletion.")
        else:
            self._toast("No pending deletes in selection.")

    def _install_title_header_plus(self) -> None:
        # Zoek welke kolom "title" is in de zichtbare kolommen
        try:
            title_col = self.model.get_visible_columns().index("title")
        except Exception:
            return  # title niet zichtbaar -> geen knop

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(title_col, QHeaderView.ResizeMode.Stretch)

        btn = self._make_icon_button("plus", "Add")
        btn.setParent(self.table)
        btn.setFixedSize(22, 22)
        btn.setIconSize(QSize(14, 14))
        btn.clicked.connect(self._bulk_add_tag_db)

        # Plaats knop rechts in de header-sectie
        def _reposition() -> None:
            try:
                x = (
                    hdr.sectionPosition(title_col)
                    + hdr.sectionSize(title_col)
                    - btn.sizeHint().width()
                    - 6
                )
                y = (hdr.height() - btn.sizeHint().height()) // 2
                btn.move(max(0, x), max(0, y))
                btn.show()
            except Exception:
                pass

        # Positioneer nu en bij resize/section resize
        _reposition()
        hdr.sectionResized.connect(lambda *_: _reposition())
        hdr.geometriesChanged.connect(_reposition)

        self._title_header_btn = btn

    def _should_hide_hidden_options_products(self) -> bool:
        return not self._show_hidden_options_products

    def _sync_hidden_options_filter(self) -> None:
        show = not self._should_hide_hidden_options_products()
        self.model.set_show_hidden_options_products(show)
        self.card_model.set_show_hidden_options_products(show)

    def _effective_whitelist_ids(self) -> List[int] | None:
        if self._show_selected_only_enabled:
            return (
                list(self._show_selected_only_snapshot_ids)
                if self._show_selected_only_snapshot_ids is not None
                else []
            )
        return (
            list(self._product_id_whitelist)
            if self._product_id_whitelist is not None
            else None
        )

    def _effective_whitelist_gids(self) -> List[str] | None:
        if self._show_selected_only_enabled:
            return None
        return (
            list(self._product_gid_whitelist)
            if self._product_gid_whitelist is not None
            else None
        )

    def _apply_effective_whitelists_to_models(self) -> None:
        ids = self._effective_whitelist_ids()
        gids = self._effective_whitelist_gids()
        self.model.set_whitelist_gids(gids)
        self.card_model.set_whitelist_gids(gids)
        self.model.set_whitelist_ids(ids)
        self.card_model.set_whitelist_ids(ids)

    def _set_show_selected_only_checked(self, enabled: bool) -> None:
        btn = self.btn_show_selected_only
        if btn is None:
            return
        next_enabled = bool(enabled)
        if btn.isChecked() == next_enabled:
            return
        btn.blockSignals(True)
        btn.setChecked(next_enabled)
        btn.blockSignals(False)

    def _row_gid(self, row: Dict[str, Any] | None) -> str:
        if not row:
            return ""
        gid = str(row.get("shopify_gid") or "").strip()
        if gid:
            return gid
        pid = self._row_id(row)
        if pid is None:
            return ""
        # Local-only products may not have a Shopify gid yet; keep them selectable
        # with a stable fallback token derived from the local product id.
        return f"id:{int(pid)}"

    def _is_local_selection_token(self, value: str | None) -> bool:
        value_s = str(value or "").strip()
        return value_s.startswith("id:")

    def _selection_token_to_id(self, value: str | None) -> int | None:
        value_s = str(value or "").strip()
        if not value_s.startswith("id:"):
            return None
        try:
            return int(value_s.split(":", 1)[1])
        except Exception:
            return None

    def _row_id(self, row: Dict[str, Any] | None) -> int | None:
        if not row:
            return None
        try:
            raw = row.get("id")
            if raw is None:
                return None
            return int(raw)
        except Exception:
            return None

    def _selected_snapshot_ids(self) -> List[int]:
        return self.get_selected_product_ids_total()

    def _selected_snapshot_gids(self) -> List[str]:
        return self.get_selected_product_gids_total()

    def _collect_loaded_gid_id_maps(self) -> tuple[Dict[str, int], Dict[int, str]]:
        gid_to_id: Dict[str, int] = {}
        id_to_gid: Dict[int, str] = {}
        for rows in (self.model.rows, self.card_model.rows):
            for rec in rows or []:
                gid = self._row_gid(rec)
                pid = self._row_id(rec)
                if not gid or pid is None:
                    continue
                gid_to_id.setdefault(gid, pid)
                id_to_gid.setdefault(pid, gid)
        return gid_to_id, id_to_gid

    def _lookup_ids_for_gids(self, gids: List[str]) -> Dict[str, int]:
        out: Dict[str, int] = {}
        clean = [str(g).strip() for g in (gids or []) if str(g).strip()]
        if not clean:
            return out
        real_gids: List[str] = []
        for gid in clean:
            local_id = self._selection_token_to_id(gid)
            if local_id is not None:
                out[gid] = int(local_id)
                continue
            real_gids.append(gid)
        if not real_gids:
            return out
        for i in range(0, len(real_gids), 800):
            batch = real_gids[i : i + 800]
            q = ",".join("?" for _ in batch)
            try:
                rows = self.db.conn.execute(
                    f"SELECT id, shopify_gid FROM products WHERE shopify_gid IN ({q})",
                    tuple(batch),
                ).fetchall()
            except Exception:
                continue
            for pid, gid in rows:
                gid_s = str(gid or "").strip()
                if not gid_s:
                    continue
                try:
                    out[gid_s] = int(pid)
                except Exception:
                    continue
        return out

    def _lookup_gids_for_ids(self, ids: List[int]) -> Dict[int, str]:
        out: Dict[int, str] = {}
        clean: List[int] = []
        for raw in ids or []:
            try:
                clean.append(int(raw))
            except Exception:
                continue
        if not clean:
            return out
        for i in range(0, len(clean), 800):
            batch = clean[i : i + 800]
            q = ",".join("?" for _ in batch)
            try:
                rows = self.db.conn.execute(
                    f"SELECT id, shopify_gid FROM products WHERE id IN ({q})",
                    tuple(batch),
                ).fetchall()
            except Exception:
                continue
            for pid, gid in rows:
                gid_s = str(gid or "").strip()
                if not gid_s:
                    continue
                try:
                    out[int(pid)] = gid_s
                except Exception:
                    continue
        return out

    def get_selected_product_gids_total(self) -> List[str]:
        gids = [
            g
            for g in self._selected_gid_set
            if str(g).strip() and not self._is_local_selection_token(str(g))
        ]
        gids.sort()
        return gids

    def get_selected_product_ids_total(self) -> List[int]:
        selection_keys = [str(g).strip() for g in self._selected_gid_set if str(g).strip()]
        if not selection_keys:
            self._selected_ids = set()
            return []
        gid_to_id_loaded, _ = self._collect_loaded_gid_id_maps()
        missing = [
            g
            for g in selection_keys
            if g not in gid_to_id_loaded and self._selection_token_to_id(g) is None
        ]
        gid_to_id_db = self._lookup_ids_for_gids(missing) if missing else {}
        out: List[int] = []
        for gid in selection_keys:
            pid = gid_to_id_loaded.get(gid)
            if pid is None:
                pid = self._selection_token_to_id(gid)
            if pid is None:
                pid = gid_to_id_db.get(gid)
            if pid is None:
                continue
            out.append(int(pid))
        out = sorted({int(v) for v in out})
        self._selected_ids = set(out)
        return out

    def _enable_show_selected_only_snapshot(self) -> None:
        snapshot_ids = self._selected_snapshot_ids()
        if not snapshot_ids:
            self._set_show_selected_only_checked(False)
            self._toast("No selection.")
            return
        self._show_selected_only_enabled = True
        self._show_selected_only_snapshot_ids = list(snapshot_ids)
        self._set_show_selected_only_checked(True)
        self._apply_effective_whitelists_to_models()
        self.refresh()
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self._last_show_selected_only = True
        self._refresh_info_bar(debounce_bulk=False)

    def _disable_show_selected_only_snapshot(self) -> None:
        was_enabled = bool(self._show_selected_only_enabled)
        self._show_selected_only_enabled = False
        self._show_selected_only_snapshot_ids = None
        self._set_show_selected_only_checked(False)
        if not was_enabled:
            self._refresh_info_bar(debounce_bulk=False)
            return
        self._apply_effective_whitelists_to_models()
        self.refresh()
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self._last_show_selected_only = False
        self._refresh_info_bar(debounce_bulk=False)

    def _on_show_selected_only_clicked(self, checked: bool) -> None:
        if checked:
            if not self._show_selected_only_enabled:
                self._enable_show_selected_only_snapshot()
            return
        self._disable_show_selected_only_snapshot()

    def _clear_visible_selection(self) -> None:
        visible_gids = self._visible_gids_from_current_view()
        if not visible_gids:
            return
        self._selected_gid_set -= set(visible_gids)
        if self._show_selected_only_enabled and not self._selected_gid_set:
            self._disable_show_selected_only_snapshot()
            self._update_selection_action_bar_state()
            self.selection_changed.emit()
            return
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self._update_selection_action_bar_state()
        self.selection_changed.emit()

    def _clear_all_selection(self) -> None:
        if not self._selected_gid_set:
            return
        self._selected_gid_set.clear()
        if self._show_selected_only_enabled:
            self._disable_show_selected_only_snapshot()
            self._update_selection_action_bar_state()
            self.selection_changed.emit()
            return
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self._update_selection_action_bar_state()
        self.selection_changed.emit()

    def clear_all_selection(self) -> None:
        self._clear_all_selection()

    def clear_visible_selection(self) -> None:
        self._clear_visible_selection()

    def apply_selection_to_views(self) -> None:
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()

    def update_selection_from_views(self, *_args) -> None:
        self._on_view_selection_changed()
        self._update_selection_action_bar_state()

    def _selected_product_ids(self) -> List[int]:
        return self.get_selected_product_ids_total()

    def get_selected_product_ids(self) -> List[int]:
        return self.get_selected_product_ids_total()

    def get_selected_product_gids(self) -> List[str]:
        return self.get_selected_product_gids_total()

    def selected_product_ids(self) -> List[int]:
        return self.get_selected_product_ids_total()

    def selected_product_gids(self) -> List[str]:
        return self.get_selected_product_gids_total()

    def set_selected_product_ids(self, ids: List[int]) -> None:
        id_vals: List[int] = []
        for raw in ids or []:
            try:
                id_vals.append(int(raw))
            except Exception:
                continue
        _, id_to_gid_loaded = self._collect_loaded_gid_id_maps()
        missing = [pid for pid in id_vals if pid not in id_to_gid_loaded]
        id_to_gid_db = self._lookup_gids_for_ids(missing) if missing else {}
        gids: set[str] = set()
        for pid in id_vals:
            gid = str(id_to_gid_loaded.get(pid) or id_to_gid_db.get(pid) or "").strip()
            if gid:
                gids.add(gid)
                continue
            gids.add(f"id:{int(pid)}")
        self._selected_gid_set = gids
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self.selection_changed.emit()

    def _update_selection_footer(self) -> None:
        if self.selection_footer is None:
            return
        count = len(self._selected_gid_set)
        self.selection_footer.setText(f"Selected: {count}")

    def _extract_selected_gids_from_table(self) -> set[str]:
        gids: set[str] = set()
        try:
            sm = self.table.selectionModel()
            rows = sm.selectedRows() if sm else []
            for idx in rows:
                try:
                    src = self.proxy.mapToSource(idx)
                    if not src.isValid():
                        continue
                    row_idx = int(src.row())
                    if row_idx < 0 or row_idx >= len(self.model.rows):
                        continue
                    rec = self.model.rows[row_idx]
                    gid = self._row_gid(rec)
                    if gid:
                        gids.add(gid)
                except Exception:
                    continue
        except Exception:
            pass
        return gids

    def _extract_selected_gids_from_grid(self) -> set[str]:
        gids: set[str] = set()
        try:
            sm = self.grid.selectionModel()
            idxs = sm.selectedIndexes() if sm else []
            for idx in idxs:
                try:
                    row_idx = int(idx.row())
                    if row_idx < 0 or row_idx >= len(self.card_model.rows):
                        continue
                    rec = self.card_model.rows[row_idx]
                    gid = self._row_gid(rec)
                    if gid:
                        gids.add(gid)
                except Exception:
                    continue
        except Exception:
            pass
        return gids

    def _visible_ids_from_table(self) -> set[int]:
        ids: set[int] = set()
        try:
            if not hasattr(self, "proxy") or self.proxy is None:
                return ids
            row_count = int(self.proxy.rowCount())
            for r in range(row_count):
                try:
                    proxy_idx = self.proxy.index(r, 0)
                    if not proxy_idx.isValid():
                        continue
                    src_idx = self.proxy.mapToSource(proxy_idx)
                    if not src_idx.isValid():
                        continue
                    src_row = int(src_idx.row())
                    if src_row < 0 or src_row >= len(self.model.rows):
                        continue
                    rec = self.model.rows[src_row]
                    pid = self._row_id(rec)
                    if pid is None:
                        continue
                    ids.add(pid)
                except Exception:
                    continue
        except Exception:
            pass
        return ids

    def _visible_gids_from_table(self) -> set[str]:
        gids: set[str] = set()
        try:
            if not hasattr(self, "proxy") or self.proxy is None:
                return gids
            row_count = int(self.proxy.rowCount())
            for r in range(row_count):
                try:
                    proxy_idx = self.proxy.index(r, 0)
                    if not proxy_idx.isValid():
                        continue
                    src_idx = self.proxy.mapToSource(proxy_idx)
                    if not src_idx.isValid():
                        continue
                    src_row = int(src_idx.row())
                    if src_row < 0 or src_row >= len(self.model.rows):
                        continue
                    rec = self.model.rows[src_row]
                    gid = self._row_gid(rec)
                    if gid:
                        gids.add(gid)
                except Exception:
                    continue
        except Exception:
            pass
        return gids

    def _visible_ids_from_grid(self) -> set[int]:
        ids: set[int] = set()
        try:
            for rec in self.card_model.rows or []:
                pid = self._row_id(rec)
                if pid is not None:
                    ids.add(pid)
        except Exception:
            pass
        return ids

    def _visible_gids_from_grid(self) -> set[str]:
        gids: set[str] = set()
        try:
            for rec in self.card_model.rows or []:
                gid = self._row_gid(rec)
                if gid:
                    gids.add(gid)
        except Exception:
            pass
        return gids

    def _replace_visible_selection(
        self, *, visible_ids: set[int], selected_visible_ids: set[int]
    ) -> None:
        # Backward-compatible no-op shim; canonical selection is gid-based.
        _ = visible_ids
        _ = selected_visible_ids

    def _visible_ids_from_current_view(self) -> set[int]:
        if self.stack.currentIndex() == 1:
            return self._visible_ids_from_grid()
        return self._visible_ids_from_table()

    def _visible_gids_from_current_view(self) -> set[str]:
        if self.stack.currentIndex() == 1:
            return self._visible_gids_from_grid()
        return self._visible_gids_from_table()

    def _selected_gids_from_current_view(self) -> set[str]:
        if self.stack.currentIndex() == 1:
            return self._extract_selected_gids_from_grid()
        return self._extract_selected_gids_from_table()

    def _apply_selection_to_current_view(self) -> None:
        if self._syncing_selection:
            return
        self._syncing_selection = True
        try:
            gids = set(self._selected_gid_set)
            if self.stack.currentIndex() == 1:
                self._apply_selection_to_grid(gids)
            else:
                self._apply_selection_to_table(gids)
        finally:
            self._syncing_selection = False

    def _apply_selection_to_inactive_view(self) -> None:
        if self._syncing_selection:
            return
        self._syncing_selection = True
        try:
            gids = set(self._selected_gid_set)
            if self.stack.currentIndex() == 1:
                self._apply_selection_to_table(gids)
            else:
                self._apply_selection_to_grid(gids)
        finally:
            self._syncing_selection = False

    def _apply_selection_to_table(self, gids: set[str]) -> None:
        try:
            sm = self.table.selectionModel()
            if sm is None:
                return
            sm.blockSignals(True)
            sm.clearSelection()
            flags = (
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows
            )
            for src_row, rec in enumerate(self.model.rows or []):
                gid = self._row_gid(rec)
                if not gid or gid not in gids:
                    continue
                src_index = self.model.index(src_row, 0)
                if not src_index.isValid():
                    continue
                proxy_index = self.proxy.mapFromSource(src_index)
                if not proxy_index.isValid():
                    continue
                sm.select(proxy_index, flags)
        except Exception:
            pass
        finally:
            try:
                sm = self.table.selectionModel()
                if sm is not None:
                    sm.blockSignals(False)
            except Exception:
                pass

    def _apply_selection_to_grid(self, gids: set[str]) -> None:
        try:
            sm = self.grid.selectionModel()
            if sm is None:
                return
            sm.blockSignals(True)
            sm.clearSelection()
            for row_idx, rec in enumerate(self.card_model.rows or []):
                gid = self._row_gid(rec)
                if not gid or gid not in gids:
                    continue
                idx = self.card_model.index(row_idx, 0)
                if not idx.isValid():
                    continue
                sm.select(idx, QItemSelectionModel.SelectionFlag.Select)
        except Exception:
            pass
        finally:
            try:
                sm = self.grid.selectionModel()
                if sm is not None:
                    sm.blockSignals(False)
            except Exception:
                pass

    def _sync_canonical_from_active_view(self) -> None:
        try:
            self.update_selection_from_views()
        except Exception:
            pass

    def _sync_views_from_canonical(self) -> None:
        gids = set(self._selected_gid_set)
        self._apply_selection_to_table(gids)
        self._apply_selection_to_grid(gids)

    def _on_view_selection_changed(self, *_args) -> None:
        if self._syncing_selection:
            return
        visible_gids = self._visible_gids_from_current_view()
        selected_visible = self._selected_gids_from_current_view()
        prev_selected_visible = set(self._selected_gid_set) & set(visible_gids)
        added = selected_visible - prev_selected_visible
        removed = prev_selected_visible - selected_visible
        if not added and not removed:
            self.selection_changed.emit()
            return
        self._selected_gid_set |= added
        self._selected_gid_set -= removed

        self._apply_selection_to_inactive_view()
        self.selection_changed.emit()

    def _on_table_selection_changed(self, *_args) -> None:
        self._on_view_selection_changed(*_args)

    def _on_grid_selection_changed(self, *_args) -> None:
        self._on_view_selection_changed(*_args)

    def _toggle_table_selection(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        sm = self.table.selectionModel()
        if not sm:
            return
        if sm.isSelected(index):
            sm.select(
                index,
                QItemSelectionModel.SelectionFlag.Deselect
                | QItemSelectionModel.SelectionFlag.Rows,
            )
        else:
            sm.select(
                index,
                QItemSelectionModel.SelectionFlag.Select
                | QItemSelectionModel.SelectionFlag.Rows,
            )

    def _toggle_grid_selection(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        sm = self.grid.selectionModel()
        if not sm:
            return
        if sm.isSelected(index):
            sm.select(index, QItemSelectionModel.SelectionFlag.Deselect)
        else:
            sm.select(index, QItemSelectionModel.SelectionFlag.Select)

    def _row_for_table_index(self, index: QModelIndex) -> Dict[str, Any] | None:
        if not index.isValid():
            return None
        try:
            src = self.proxy.mapToSource(index)
        except Exception:
            return None
        if not src.isValid():
            return None
        if src.row() < 0 or src.row() >= len(self.model.rows):
            return None
        return self.model.rows[src.row()]

    def _row_for_grid_index(self, index: QModelIndex) -> Dict[str, Any] | None:
        if not index.isValid():
            return None
        if index.row() < 0 or index.row() >= len(self.card_model.rows):
            return None
        return self.card_model.rows[index.row()]

    def _handle_double_click(
        self, row: Dict[str, Any], *, table: bool, index: QModelIndex
    ) -> None:
        if self._on_double_click is not None:
            self._on_double_click(row)
            return
        if self._mode == "collection_planner":
            self._toggle_membership_for_row(row)
            return
        if self._config.selection_mode:
            if table:
                self._toggle_table_selection(index)
            else:
                self._toggle_grid_selection(index)
            return
        if self._config.allow_open_details:
            if table:
                self.open_details_dialog_table(index)
            else:
                self.open_details_dialog_grid(index)

    def _on_table_double_click(self, index: QModelIndex) -> None:
        row = self._row_for_table_index(index)
        if not row:
            return
        self._handle_double_click(row, table=True, index=index)

    def _on_grid_double_click(self, index: QModelIndex) -> None:
        row = self._row_for_grid_index(index)
        if not row:
            return
        self._handle_double_click(row, table=False, index=index)

    def _bulk_add_tag_db(self) -> None:
        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("Geen selectie: selecteer eerst één of meer producten.")
            return

        tag, ok = QInputDialog.getText(self, "Tag toevoegen", "Tag:")
        if not ok:
            return

        tag = (tag or "").strip()
        if not tag:
            self._toast("Lege tag: afgebroken.")
            return

        n = len(product_ids)
        msg = (
            f"Dit voegt de tag '{tag}' toe aan {n} geselecteerde product(en).\n\n"
            "• Dedupe is case-insensitive (tag wordt niet dubbel toegevoegd)\n"
            "• Dit is DB-first; upload naar Shopify gebeurt pas bij 'Upload changes'.\n\n"
            "Doorgaan?"
        )
        if (
            QMessageBox.question(
                self,
                "Bevestigen",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        if not self._warn_if_rule_matches_selection("edit", product_ids):
            return

        changed = 0
        try:
            self.db.conn.execute("BEGIN")
            for pid in product_ids:
                row = self.db.conn.execute(
                    "SELECT tags FROM products WHERE id=? LIMIT 1", (pid,)
                ).fetchone()
                tags_csv = str(row[0] or "") if row else ""
                parts = [t.strip() for t in tags_csv.split(",") if t.strip()]

                if tag.lower() in {t.lower() for t in parts}:
                    continue

                parts.append(tag)
                new_csv = ",".join(parts)

                self.db.conn.execute(
                    "UPDATE products SET tags=?, updated_at=? WHERE id=?",
                    (
                        new_csv,
                        self.db.conn.execute("SELECT datetime('now')").fetchone()[0],
                        pid,
                    ),
                )
                # mark changed flags
                self.db.mark_cell_changed(pid, "tags")
                changed += 1

            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Bulk tag", str(e))
            return

        # refresh views
        self._apply_effective_filters()
        self.apply_grid_layout()

        self._toast(f"Tag '{tag}' toegevoegd bij {changed} product(en).")

    def _toast(self, text: str, ms: int = 1600) -> None:
        if self.info_label is not None:
            self.info_label.setText(text)
        toast = QLabel(text, self)
        toast.setStyleSheet(
            "QLabel { background: rgba(30,30,30,200); color: white; padding: 6px 10px; border-radius: 6px; }"
        )
        toast.adjustSize()
        toast.move(12, 12)
        toast.show()
        QTimer.singleShot(ms, toast.hide)
        QTimer.singleShot(ms, toast.deleteLater)

    def _safe_scalar(self, sql: str, params: tuple = ()) -> int | None:
        try:
            row = self.db.conn.execute(sql, params).fetchone()
            if not row:
                return None
            return int(row[0])
        except Exception:
            return None

    def open_bulk_options_dialog(self) -> None:
        from myshopmadeeasy.ui.bulk_options_dialog import BulkOptionsDialog

        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("Geen selectie.")
            return

        dlg = BulkOptionsDialog(self.db, product_ids, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        summary = dlg.apply_to_db()

        # Refresh views
        self._apply_effective_filters()
        self.apply_grid_layout()

        self._toast(
            f"Bulk options applied: products={summary.get('products', 0)} "
            f"opts_updated={summary.get('options_updated', 0)} "
            f"vals_added={summary.get('values_added', 0)} "
            f"vals_removed={summary.get('values_removed', 0)}"
        )

    # ---------------- view controls ----------------

    def toggle_view(self) -> None:
        if not self._config.enable_grid_toggle_button:
            return
        self._sync_canonical_from_active_view()
        if self.stack.currentIndex() == 0:
            self.stack.setCurrentIndex(1)
            self._sync_card_model_order_to_table_proxy()
        else:
            self.stack.setCurrentIndex(0)
        try:
            mode = "grid" if self.stack.currentIndex() == 1 else "table"
            self._settings.setValue(self._last_view_settings_key, mode)
        except Exception:
            pass
        if self._is_grid_view_active():
            if self._grid_manual_sizing_enabled:
                self._apply_grid_tile_size(self._grid_tile_px, persist=False)
            else:
                self.apply_grid_layout()
        else:
            self._apply_table_row_height(self._table_row_height, persist=False)
        self.apply_selection_to_views()
        self._update_view_toggle_button_tooltip()
        self._update_size_button_tooltips()
        self._refresh_info_bar(debounce_bulk=True)

    def _is_grid_view_active(self) -> bool:
        return self.stack.currentWidget() is self.grid

    def _sync_card_model_order_to_table_proxy(self, *_args) -> None:
        if not hasattr(self, "proxy") or self.proxy is None:
            return
        if not hasattr(self, "card_model") or self.card_model is None:
            return
        try:
            hdr = self.table.horizontalHeader()
            if hdr is not None and int(hdr.sortIndicatorSection()) < 0:
                hdr.setSortIndicatorShown(False)
        except Exception:
            pass
        try:
            proxy_rows = int(self.proxy.rowCount())
        except Exception:
            return
        if proxy_rows <= 0 or not getattr(self.card_model, "rows", None):
            return

        ordered_ids: List[int] = []
        for row_idx in range(proxy_rows):
            try:
                proxy_idx = self.proxy.index(row_idx, 0)
                if not proxy_idx.isValid():
                    continue
                src_idx = self.proxy.mapToSource(proxy_idx)
                if not src_idx.isValid():
                    continue
                rec = self.model.rows[src_idx.row()]
                pid = int(rec.get("id") or 0)
                if pid > 0:
                    ordered_ids.append(pid)
            except Exception:
                continue
        if not ordered_ids:
            return

        order = {pid: idx for idx, pid in enumerate(ordered_ids)}
        existing = list(self.card_model.rows or [])
        reordered = sorted(
            existing,
            key=lambda rec: (
                order.get(int(rec.get("id") or -1), len(order)),
                -int(rec.get("id") or 0),
            ),
        )
        old_ids = [int(rec.get("id") or 0) for rec in existing]
        new_ids = [int(rec.get("id") or 0) for rec in reordered]
        if old_ids == new_ids:
            return

        self.card_model.beginResetModel()
        self.card_model.rows = reordered
        self.card_model.endResetModel()

    def _on_size_plus(self) -> None:
        if self._is_grid_view_active():
            self._grid_manual_sizing_enabled = True
            self._apply_grid_tile_size(self._grid_tile_px + 20, persist=True)
        else:
            self._apply_table_row_height(self._table_row_height + 8, persist=True)
        self._update_size_button_tooltips()

    def _on_size_minus(self) -> None:
        if self._is_grid_view_active():
            self._grid_manual_sizing_enabled = True
            self._apply_grid_tile_size(self._grid_tile_px - 20, persist=True)
        else:
            self._apply_table_row_height(self._table_row_height - 8, persist=True)
        self._update_size_button_tooltips()

    def _update_size_button_tooltips(self) -> None:
        if self._is_grid_view_active():
            plus_tip = "Grid: Bigger tiles"
            minus_tip = "Grid: Smaller tiles"
        else:
            plus_tip = "Table: Taller rows"
            minus_tip = "Table: Shorter rows"
        if self.btn_size_plus is not None:
            self.btn_size_plus.setToolTip(plus_tip)
            self.btn_size_plus.setAccessibleName(plus_tip)
        if self.btn_size_minus is not None:
            self.btn_size_minus.setToolTip(minus_tip)
            self.btn_size_minus.setAccessibleName(minus_tip)

    def _clamp_grid_tile_px(self, tile_px: int) -> int:
        return max(36, min(520, int(tile_px)))

    def _clamp_table_row_height(self, row_h: int) -> int:
        return max(36, min(520, int(row_h)))

    def _apply_grid_tile_size(self, tile_px: int, *, persist: bool = True) -> None:
        tile_px = self._clamp_grid_tile_px(tile_px)
        self._grid_tile_px = tile_px
        card_w = tile_px
        try:
            visible = self.model.get_visible_columns()
        except Exception:
            visible = []
        visible_set = set(visible)
        has_thumb = "featured_thumb" in visible_set
        thumb_only = self._is_thumb_only_columns(
            visible
        ) and self._is_thumb_only_columns(self.card_model.visible_cols)
        exclude = {
            "id",
            "shopify_gid",
            "raw_json",
            "featured_thumb",
            "override",
            "changed",
            "changed_columns",
            "details_loaded",
            "variants_count",
            "images_count",
            "metafields_count",
            "options_count",
        }
        display_cols = [c for c in self.card_model.visible_cols if c not in exclude]
        lines = len(display_cols) if (display_cols and not thumb_only) else 0
        padding = 8
        gap = 6
        fm = QFontMetrics(self.grid.font())
        text_h = lines * max(1, fm.lineSpacing())
        if has_thumb:
            icon_px = max(24, min(card_w - (padding * 2), int(card_w * 0.9)))
            card_h = (padding * 2) + icon_px + (gap if lines > 0 else 0) + text_h
        else:
            icon_px = 0
            card_h = (padding * 2) + max(text_h, max(1, fm.lineSpacing()))
        card_h = max(36, int(card_h))
        icon_w = icon_px
        icon_h = icon_px
        self.grid.setGridSize(QSize(card_w, card_h))
        self.grid.setIconSize(QSize(icon_w, icon_h))
        self.card_model.set_layout(
            icon_px=min(icon_w, icon_h),
            card_w=card_w,
            card_h=card_h,
        )
        self.grid.viewport().update()
        if persist:
            try:
                self._settings.setValue(self._grid_tile_px_key, int(tile_px))
            except Exception:
                pass

    def _apply_table_row_height(self, row_h: int, *, persist: bool = True) -> None:
        row_h = self._clamp_table_row_height(row_h)
        self._table_row_height = row_h
        self.table.verticalHeader().setDefaultSectionSize(row_h)
        icon_px = max(24, row_h - 8)
        self.table.setIconSize(QSize(icon_px, icon_px))
        self.table.viewport().update()
        if persist:
            try:
                self._settings.setValue(self._table_row_height_key, int(row_h))
            except Exception:
                pass

    def on_columns_clicked(self) -> None:
        if not self._config.enable_columns_button:
            return
        dlg = ColumnsDialog(
            self.model.get_available_columns(), self.model.get_visible_columns(), self
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        cols = dlg.selected_columns()
        self._save_persisted_visible_columns(cols)
        self._sync_hidden_options_filter()

        self.model.set_visible_columns(cols)
        self.card_model.set_visible_columns(cols)
        self._apply_effective_filters()
        self._adjust_override_column_width()
        self.apply_grid_layout()

    def on_show_hidden_options_toggled(self, checked: bool) -> None:
        if not self._config.enable_show_hidden_options_checkbox:
            return
        self._show_hidden_options_products = bool(checked)
        self._save_show_hidden_options_products(self._show_hidden_options_products)
        self._sync_hidden_options_filter()
        self._apply_effective_filters()
        self.apply_grid_layout()

    def set_show_hidden_options_products_for_session(self, show: bool) -> None:
        self._show_hidden_options_products = bool(show)
        if self.chk_show_hidden_options is not None:
            self.chk_show_hidden_options.blockSignals(True)
            self.chk_show_hidden_options.setChecked(self._show_hidden_options_products)
            self.chk_show_hidden_options.blockSignals(False)
        self._sync_hidden_options_filter()
        self._apply_effective_filters()
        self.apply_grid_layout()

    def _load_persisted_visible_columns(self) -> List[str] | None:
        try:
            raw = self._settings.value(self._cols_settings_key, "")
            raw_s = str(raw or "").strip()
            if not raw_s:
                return None
            cols = json.loads(raw_s)
            if isinstance(cols, list):
                return [str(c) for c in cols if str(c).strip()]
        except Exception:
            return None
        return None

    def _save_persisted_visible_columns(self, cols: List[str]) -> None:
        try:
            payload = json.dumps(list(cols or []), ensure_ascii=False)
            self._settings.setValue(self._cols_settings_key, payload)
        except Exception:
            pass

    def _load_show_hidden_options_products(self) -> bool:
        try:
            raw = self._settings.value(self._show_hidden_options_settings_key, False)
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return bool(raw)
            return str(raw or "").strip().lower() in {"1", "true", "yes", "y", "on"}
        except Exception:
            return False

    def _save_show_hidden_options_products(self, show: bool) -> None:
        try:
            self._settings.setValue(self._show_hidden_options_settings_key, bool(show))
        except Exception:
            pass

    def _coerce_int(self, value: Any, default: int) -> int:
        try:
            return int(value)
        except Exception:
            return int(default)

    def _load_use_bulk_when_eligible(self) -> bool:
        try:
            raw = self._settings.value(self._use_bulk_when_eligible_settings_key, False)
            if isinstance(raw, bool):
                return raw
            if isinstance(raw, (int, float)):
                return bool(raw)
            return str(raw or "").strip().lower() in {"1", "true", "yes", "y", "on"}
        except Exception:
            return False

    def _save_use_bulk_when_eligible(self, enabled: bool) -> None:
        try:
            self._settings.setValue(
                self._use_bulk_when_eligible_settings_key, bool(enabled)
            )
        except Exception:
            pass

    def _on_use_bulk_when_eligible_toggled(self, checked: bool) -> None:
        self._save_use_bulk_when_eligible(bool(checked))

    def _visible_product_ids(self) -> list[int]:
        """
        Return product IDs that are currently visible in the active view
        (i.e., after proxy filtering/sorting).
        """
        if self.stack.currentIndex() == 1:
            return sorted(self._visible_ids_from_grid())
        return sorted(self._visible_ids_from_table())

    def _visible_selected_gids(self) -> set[str]:
        visible = self._visible_gids_from_current_view()
        return {gid for gid in self._selected_gid_set if gid in visible}

    def _safe_count_changed_for_ids(self, ids: List[int]) -> int:
        unique_ids: List[int] = []
        seen: set[int] = set()
        for raw in ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            unique_ids.append(pid)

        if not unique_ids:
            return 0
        try:
            total = 0
            for i in range(0, len(unique_ids), 800):
                batch = unique_ids[i : i + 800]
                if not batch:
                    continue
                q = ",".join("?" for _ in batch)
                row = self.db.conn.execute(
                    f"SELECT COUNT(*) FROM products WHERE changed=1 AND id IN ({q})",
                    tuple(batch),
                ).fetchone()
                total += int((row[0] if row else 0) or 0)
            return int(total)
        except Exception:
            changed_by_id: Dict[int, int] = {}
            cnt = 0
            for row in self.model.rows or []:
                try:
                    pid = int(row.get("id"))
                    changed_by_id[pid] = int(row.get("changed") or 0)
                except Exception:
                    continue
            for pid in unique_ids:
                try:
                    if int(changed_by_id.get(pid) or 0) == 1:
                        cnt += 1
                except Exception:
                    continue
            return cnt

    def _safe_count_pending_delete_for_ids(self, ids: List[int]) -> int:
        unique_ids: List[int] = []
        seen: set[int] = set()
        for raw in ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            unique_ids.append(pid)

        if not unique_ids:
            return 0
        try:
            total = 0
            for i in range(0, len(unique_ids), 800):
                batch = unique_ids[i : i + 800]
                if not batch:
                    continue
                q = ",".join("?" for _ in batch)
                row = self.db.conn.execute(
                    f"SELECT COUNT(*) FROM products WHERE deleted=1 AND id IN ({q})",
                    tuple(batch),
                ).fetchone()
                total += int((row[0] if row else 0) or 0)
            return int(total)
        except Exception:
            deleted_by_id: Dict[int, int] = {}
            cnt = 0
            for row in self.model.rows or []:
                try:
                    pid = int(row.get("id"))
                    deleted_by_id[pid] = int(row.get("deleted") or 0)
                except Exception:
                    continue
            for pid in unique_ids:
                try:
                    if int(deleted_by_id.get(pid) or 0) == 1:
                        cnt += 1
                except Exception:
                    continue
            return cnt

    def _total_universe_count(self) -> int:
        if self._show_selected_only_enabled:
            return len(
                {
                    int(v)
                    for v in (self._show_selected_only_snapshot_ids or [])
                    if v is not None
                }
            )
        if self._product_id_whitelist is not None:
            return len({int(v) for v in self._product_id_whitelist if v is not None})
        if self._product_gid_whitelist is not None:
            return len(
                {str(v).strip() for v in self._product_gid_whitelist if str(v).strip()}
            )
        if self._show_hidden_options_products:
            try:
                row = self.db.conn.execute("SELECT COUNT(*) FROM products").fetchone()
                return int((row[0] if row else 0) or 0)
            except Exception:
                return 0

        try:
            row = self.db.conn.execute(
                """
                SELECT COUNT(*)
                FROM products
                WHERE LOWER(COALESCE(product_type, '')) != ?
                  AND LOWER(COALESCE(body_html, '')) NOT LIKE ?
                """,
                ("options_hidden_products", f"%{HIDDEN_OPTIONS_BODY_SNIPPET}%"),
            ).fetchone()
            return int((row[0] if row else 0) or 0)
        except Exception:
            try:
                row = self.db.conn.execute("SELECT COUNT(*) FROM products").fetchone()
                return int((row[0] if row else 0) or 0)
            except Exception:
                return 0

    def _database_total_count(self) -> int:
        try:
            row = self.db.conn.execute("SELECT COUNT(*) FROM products").fetchone()
            return int((row[0] if row else 0) or 0)
        except Exception:
            return 0

    def _has_subset_scope(self) -> bool:
        return (
            self._show_selected_only_enabled
            or self._product_id_whitelist is not None
            or self._product_gid_whitelist is not None
        )

    def _compose_bulk_eligible_tooltip(self, detail: str) -> str:
        detail_s = str(detail or "").strip()
        if not detail_s:
            return self._bulk_eligibility_tooltip_base
        return f"{self._bulk_eligibility_tooltip_base}\n{detail_s}"

    def _apply_bulk_eligibility_state(
        self, *, selected_ids: List[int], eligible: bool, reason: str
    ) -> None:
        detail = str(reason or "").strip()
        indicator_tip = self._compose_bulk_eligible_tooltip(detail)
        if not selected_ids:
            self.lbl_bulk_eligible.setText("Bulk: —")
        elif eligible:
            self.lbl_bulk_eligible.setText("Bulk: ✓")
        else:
            self.lbl_bulk_eligible.setText("Bulk: —")
        self.chk_bulk_eligible.setChecked(bool(eligible))
        self.chk_bulk_eligible.setToolTip(indicator_tip)
        self.bulk_eligible_chip.setToolTip(indicator_tip)

        chk = getattr(self, "chk_use_bulk_when_eligible", None)
        if chk is None:
            return
        if self.client is None:
            chk.setEnabled(False)
            chk.setToolTip("No Shopify client configured.")
            return
        if not selected_ids:
            chk.setEnabled(False)
            chk.setToolTip("Select products to evaluate Bulk eligibility.")
            return
        if eligible:
            chk.setEnabled(True)
            chk.setToolTip(
                "Use Bulk when eligible\nSelection can run through Shopify Bulk v1."
            )
            return
        chk.setEnabled(False)
        chk.setToolTip(
            f"Bulk not eligible: {detail}"
            if detail
            else "Bulk not eligible for current selection."
        )

    def _refresh_bulk_eligibility_indicator_now(self) -> None:
        selected_ids = list(self._bulk_eligibility_pending_ids or [])
        if self.client is None:
            self._apply_bulk_eligibility_state(
                selected_ids=selected_ids,
                eligible=False,
                reason="No Shopify client configured.",
            )
            return
        if not selected_ids:
            self._apply_bulk_eligibility_state(
                selected_ids=selected_ids,
                eligible=False,
                reason="Select products to evaluate Bulk eligibility.",
            )
            return

        try:
            engine = SyncEngine(db=self.db, client=self.client)
            plan = engine.plan_apply(
                scope="products", selection={"product_ids": selected_ids}
            )
            if plan.is_empty():
                self._apply_bulk_eligibility_state(
                    selected_ids=selected_ids,
                    eligible=False,
                    reason="No pending changes in selection.",
                )
                return
            eligible = bool(engine.is_bulk_v1_eligible(plan))
            reason = (
                ""
                if eligible
                else str(
                    engine.bulk_v1_ineligibility_reason(plan)
                    if hasattr(engine, "bulk_v1_ineligibility_reason")
                    else ""
                ).strip()
            )
            self._apply_bulk_eligibility_state(
                selected_ids=selected_ids, eligible=eligible, reason=reason
            )
        except Exception:
            self._apply_bulk_eligibility_state(
                selected_ids=selected_ids,
                eligible=False,
                reason="Bulk eligibility could not be determined.",
            )

    def _schedule_bulk_eligibility_refresh(
        self, *, selected_ids: Optional[List[int]] = None, immediate: bool = False
    ) -> None:
        ids = list(
            selected_ids if selected_ids is not None else self._selected_product_ids()
        )
        self._bulk_eligibility_pending_ids = ids
        if immediate:
            self._bulk_eligibility_timer.stop()
            self._refresh_bulk_eligibility_indicator_now()
            return
        self._bulk_eligibility_timer.start()

    def _update_selection_action_bar_state(self) -> None:
        total_selected_count, visible_selected_count = self._selected_counts_for_actions_menu()
        visible_product_count = len(self._visible_product_ids())
        has_selection = bool(total_selected_count > 0)
        allow_mutation = self._mode == "editor"
        selected_enabled = bool(has_selection and allow_mutation)
        selected_ids = self._selected_product_ids() if has_selection else []
        can_unmark_delete = bool(
            selected_enabled and self._safe_count_pending_delete_for_ids(selected_ids) > 0
        )
        can_upload_all = bool(
            self._config.enable_upload_button
            and self.client is not None
            and callable(getattr(self, "on_upload_all_clicked", None))
        )
        can_mark_queue = bool(selected_enabled)
        can_reload = bool(
            self._config.enable_reload_from_shopify
            and callable(getattr(self, "on_incremental_sync_clicked", None))
            and callable(getattr(self, "on_reload_clicked", None))
        )

        if hasattr(self, "lbl_selection_total"):
            self.lbl_selection_total.setText(f"{int(total_selected_count)} selected")
        if hasattr(self, "lbl_selection_visible"):
            self.lbl_selection_visible.setText(f"({int(visible_selected_count)} visible)")

        if self.btn_show_selected_only is not None:
            if self._show_selected_only_enabled:
                show_selected_tip = (
                    "Back to previous filters\nRestore the previous filter scope."
                )
            else:
                show_selected_tip = (
                    "Show selected only\nNarrow to the current selected set."
                )
            self.btn_show_selected_only.setToolTip(show_selected_tip)
            if hasattr(self, "act_show_selected_only"):
                self.act_show_selected_only.setToolTip(show_selected_tip)
                self.act_show_selected_only.setStatusTip(show_selected_tip)
                self.act_show_selected_only.setEnabled(has_selection)
                self.act_show_selected_only.setChecked(
                    bool(has_selection and self._show_selected_only_enabled)
                )
            self.btn_show_selected_only.setEnabled(has_selection)

        if self.btn_clear_visible_selection is not None:
            self.btn_clear_visible_selection.setEnabled(
                bool(has_selection and visible_selected_count > 0)
            )
        if hasattr(self, "act_clear_visible_selection"):
            self.act_clear_visible_selection.setEnabled(
                bool(has_selection and visible_selected_count > 0)
            )
        if self.btn_clear_all_selection is not None:
            self.btn_clear_all_selection.setEnabled(has_selection)
        if hasattr(self, "act_clear_all_selection"):
            self.act_clear_all_selection.setEnabled(has_selection)
        if hasattr(self, "act_manage_tags"):
            self.act_manage_tags.setEnabled(selected_enabled)
        if hasattr(self, "act_manage_metafields"):
            self.act_manage_metafields.setEnabled(selected_enabled)
        if hasattr(self, "act_manage_metaobjects"):
            self.act_manage_metaobjects.setEnabled(has_selection)
        if hasattr(self, "act_manage_options"):
            self.act_manage_options.setEnabled(selected_enabled)
        if hasattr(self, "act_duplicate_selected"):
            self.act_duplicate_selected.setEnabled(selected_enabled)
        if hasattr(self, "act_delete_selected"):
            self.act_delete_selected.setEnabled(selected_enabled)
        if hasattr(self, "act_unmark_delete_selected"):
            self.act_unmark_delete_selected.setEnabled(can_unmark_delete)
        if hasattr(self, "act_mark_selected_pending"):
            self.act_mark_selected_pending.setEnabled(can_mark_queue)
        if hasattr(self, "act_mark_selected_priority"):
            self.act_mark_selected_priority.setEnabled(can_mark_queue)
        if hasattr(self, "act_clear_selected_sync_state"):
            self.act_clear_selected_sync_state.setEnabled(can_mark_queue)
        if hasattr(self, "act_sync_upload_all"):
            self.act_sync_upload_all.setEnabled(can_upload_all)
        if hasattr(self, "act_sync_quick"):
            self.act_sync_quick.setEnabled(can_reload)
        if hasattr(self, "act_sync_full"):
            self.act_sync_full.setEnabled(can_reload)
        if self.btn_upload is not None:
            self.btn_upload.setEnabled(can_upload_all)
        can_make_collection = bool(
            self._mode == "editor"
            and self.client is not None
            and (total_selected_count > 0 or visible_product_count > 0)
        )
        if hasattr(self, "act_make_collection"):
            self.act_make_collection.setEnabled(can_make_collection)
        if getattr(self, "btn_make_collection", None) is not None:
            self.btn_make_collection.setEnabled(can_make_collection)
        if hasattr(self, "btn_selection_actions") and self.btn_selection_actions is not None:
            self.btn_selection_actions.setEnabled(has_selection)
        if hasattr(self, "btn_manage_actions") and self.btn_manage_actions is not None:
            self.btn_manage_actions.setEnabled(has_selection)
        if hasattr(self, "btn_sync_actions") and self.btn_sync_actions is not None:
            self.btn_sync_actions.setEnabled(bool(can_upload_all or can_mark_queue or can_reload))

        if self.selection_action_bar.property("hasSelection") != has_selection:
            self.selection_action_bar.setProperty("hasSelection", has_selection)
            try:
                style = self.selection_action_bar.style()
                if style is not None:
                    style.unpolish(self.selection_action_bar)
                    style.polish(self.selection_action_bar)
            except Exception:
                pass
            self.selection_action_bar.update()

    def _refresh_context_bar(self, *, debounce_bulk: bool = True) -> None:
        visible_ids = self._visible_product_ids()
        visible_count = len(visible_ids)
        total_count = self._total_universe_count()
        database_total = self._database_total_count()
        selected_ids = self._selected_product_ids()
        selected_total = len(self._selected_gid_set)
        selected_visible = self._visible_selected_gids()
        changed_visible = self._safe_count_changed_for_ids(visible_ids)
        changed_selected = self._safe_count_changed_for_ids(selected_ids)
        saved_names = (
            self._get_active_saved_filter_names()
            if self._config.enable_saved_filters_button
            else []
        )
        session_names = self._get_active_session_filter_names()
        filters_count = len(saved_names)
        filters_count += len(session_names)
        if self._config.enable_adhoc_filter:
            filters_count += len(self._active_filters)

        if self._has_subset_scope() and database_total > 0 and total_count != database_total:
            self.lbl_filtered.setText(f"Filtered: {visible_count} / {total_count} subset of {database_total}")
            self.lbl_filtered.setToolTip(
                "Visible products after current filters/search within the opened subset,\n"
                "followed by subset size and total products in the database."
            )
        else:
            self.lbl_filtered.setText(f"Filtered: {visible_count} / {total_count}")
            self.lbl_filtered.setToolTip("")
        self.lbl_selected_total.setText(
            f"Selected: {len(selected_visible)} / {selected_total}"
        )
        self.lbl_changed_visible.setText(f"Changed: {changed_visible} / {changed_selected}")
        self.lbl_filters.setText(f"Filters: {filters_count}")
        search_txt = str(self.model.get_search_text() or "").strip()
        if search_txt:
            self.lbl_search.setText(f"Search: {search_txt}")
            self.lbl_search.setVisible(True)
        else:
            self.lbl_search.setVisible(False)
        search_capped = bool(
            search_txt
            and (
                self.model.is_search_results_capped()
                or self.card_model.is_search_results_capped()
            )
        )
        self.lbl_search_cap.setVisible(search_capped)
        self._update_saved_filters_button_tooltip(
            saved_names=saved_names,
            session_names=session_names,
        )
        self._update_reload_button_tooltip()
        self._update_selection_action_bar_state()
        self._schedule_bulk_eligibility_refresh(
            selected_ids=selected_ids, immediate=not debounce_bulk
        )

    def _refresh_info_bar(self, *, debounce_bulk: bool = True) -> None:
        self._refresh_context_bar(debounce_bulk=debounce_bulk)

    def _update_bulk_checkbox_state(self) -> None:
        self._schedule_bulk_eligibility_refresh(immediate=True)

    def _load_enabled_saved_filters(self) -> List[FilterClause]:
        if not self._config.enable_saved_filters_button or not self._saved_filters_enabled:
            return []
        try:
            rows = self.db.list_ui_filters("products")
        except Exception:
            return []

        clauses: List[FilterClause] = []
        for rec in rows:
            try:
                if int(rec.get("is_enabled") or 0) != 1:
                    continue
            except Exception:
                continue
            raw = str(rec.get("definition_json") or "")
            if not raw:
                continue
            parsed = clauses_from_json(raw)
            if parsed:
                clauses.extend(parsed)
        return clauses

    def _get_active_saved_filter_names(self) -> List[str]:
        try:
            rows = self.db.list_ui_filters("products")
        except Exception:
            return []

        names: List[str] = []
        for rec in rows or []:
            try:
                if int(rec.get("is_enabled") or 0) != 1:
                    continue
            except Exception:
                continue
            name = str(rec.get("name") or "").strip()
            if not name:
                continue
            names.append(name)
        names.sort(key=lambda s: s.lower())
        return names

    def _get_active_session_filter_names(self) -> List[str]:
        return [
            str(preset.name or "").strip()
            for preset in self._session_filter_presets
            if bool(preset.enabled)
            and (bool(preset.filters) or str(preset.summary or "").strip())
            and str(preset.name or "").strip()
        ]

    def _get_session_filter_presets_for_dialog(self) -> List[Dict[str, Any]]:
        presets: List[Dict[str, Any]] = []
        for preset in self._session_filter_presets:
            clauses = [
                clause for clause in (preset.filters or [])
                if isinstance(clause, FilterClause)
            ]
            if not clauses:
                continue
            presets.append(
                {
                    "key": str(preset.key or "").strip(),
                    "name": str(preset.name or "").strip() or "Opened filters",
                    "enabled": bool(preset.enabled),
                    "summary": summarize_clauses(clauses),
                }
            )
        return presets

    def _current_opened_focus_entries(self) -> List[Dict[str, Any]]:
        entries: List[Dict[str, Any]] = []
        for preset in self._session_filter_presets:
            if not bool(preset.enabled):
                continue
            focus_entry = preset.focus_entry
            if isinstance(focus_entry, dict):
                entries.append(dict(focus_entry))
        return entries

    def _refresh_session_filter_presets_ui(self) -> None:
        while self.session_filters_layout.count():
            item = self.session_filters_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

        visible_presets = [
            preset
            for preset in self._session_filter_presets
            if any(isinstance(clause, FilterClause) for clause in (preset.filters or []))
            or str(preset.summary or "").strip()
        ]
        self.session_filters_host.setVisible(bool(visible_presets))
        if not visible_presets:
            return

        for preset in visible_presets:
            row = QWidget(self.session_filters_host)
            row.setObjectName("BrowserSessionFilterRow")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(12, 8, 12, 8)
            row_layout.setSpacing(10)

            title_text = str(preset.name or "").strip() or "Opened filter"
            summary_text = str(preset.summary or "").strip()
            if summary_text and summary_text != title_text:
                title_text = f"{title_text}\n{summary_text}"
            title = QLabel(title_text, row)
            title.setObjectName("BrowserSessionFilterLabel")
            title.setWordWrap(True)
            row_layout.addWidget(title, 1)

            toggle = QCheckBox(row)
            toggle.setObjectName("BrowserSessionFilterToggle")
            toggle.setChecked(bool(preset.enabled))
            toggle.setEnabled(bool(preset.filters) and not bool(preset.locked))
            if bool(preset.filters) and not bool(preset.locked):
                toggle.setToolTip("Turn this opened filter on or off.")
            else:
                toggle.setToolTip("This opened focus is part of the current subset and cannot be toggled here.")
            toggle.toggled.connect(
                lambda checked, preset_key=str(preset.key or ""): self.set_session_filter_preset_enabled(
                    preset_key, checked
                )
            )
            row_layout.addWidget(toggle, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

            row.setStyleSheet(
                """
                QWidget#BrowserSessionFilterRow {
                    background: rgba(255, 249, 240, 0.92);
                    border: 1px solid #dbc4a1;
                    border-radius: 12px;
                }
                QLabel#BrowserSessionFilterLabel {
                    color: #5d472f;
                    font-size: 12px;
                    font-weight: 600;
                }
                QCheckBox#BrowserSessionFilterToggle {
                    spacing: 0;
                }
                QCheckBox#BrowserSessionFilterToggle::indicator {
                    width: 34px;
                    height: 20px;
                    border-radius: 10px;
                    border: 1px solid #cfb792;
                    background: #eadbc6;
                }
                QCheckBox#BrowserSessionFilterToggle::indicator:checked {
                    border: 1px solid #0f766e;
                    background: #14b8a6;
                }
                """
            )
            self.session_filters_layout.addWidget(row)

    def _active_filters_count(
        self,
        saved_names: Optional[List[str]] = None,
        session_names: Optional[List[str]] = None,
    ) -> int:
        names = saved_names if saved_names is not None else self._get_active_saved_filter_names()
        active_session_names = (
            session_names
            if session_names is not None
            else self._get_active_session_filter_names()
        )
        count = len(names)
        count += len(active_session_names)
        if self._config.enable_adhoc_filter:
            count += len(self._active_filters)
        return count

    def _update_saved_filters_button_tooltip(
        self,
        *,
        saved_names: Optional[List[str]] = None,
        session_names: Optional[List[str]] = None,
    ) -> None:
        btn = self.btn_saved_filters
        if btn is None:
            return
        names = saved_names if saved_names is not None else self._get_active_saved_filter_names()
        active_session_names = (
            session_names
            if session_names is not None
            else self._get_active_session_filter_names()
        )
        lines = [
            "Filters",
            "Manage reusable filter sets.",
            "",
            f"Active saved filters ({len(names)}):",
        ]
        if names:
            for name in names:
                lines.append(f"- {name}")
        else:
            lines.append("- none")
        lines.append("")
        lines.append(f"Active opened filters ({len(active_session_names)}):")
        if active_session_names:
            for name in active_session_names:
                lines.append(f"- {name}")
        else:
            lines.append("- none")
        if self._config.enable_adhoc_filter:
            lines.append("")
            lines.append(f"Ad-hoc clauses: {len(self._active_filters)}")
        btn.setToolTip("\n".join(lines))

    def _last_products_index_job(self) -> Dict[str, Any] | None:
        try:
            jobs = [
                self.db.get_last_bulk_job("products_incremental"),
                self.db.get_last_bulk_job("products"),
                self.db.get_last_bulk_job("products_metafields_variants_media"),
            ]
            jobs = [j for j in jobs if j]
            if not jobs:
                return None
            return max(jobs, key=lambda j: int(j.get("id") or 0))
        except Exception:
            return None

    def _last_indexed_timestamp(self) -> str:
        job = self._last_products_index_job()
        ts = (job or {}).get("finished_at") or (job or {}).get("started_at")
        return str(ts or "—")

    def _latest_bulk_error_message(self) -> str | None:
        try:
            jobs = [
                self.db.get_last_bulk_job("products_incremental"),
                self.db.get_last_bulk_job("products"),
                self.db.get_last_bulk_job("products_metafields_variants_media"),
                self.db.get_last_bulk_job("variant_media"),
                self.db.get_last_bulk_job("collections_metadata"),
            ]
        except Exception:
            jobs = []
        failed_states = {"FAILED", "ERROR", "CANCELED", "CANCELLED"}
        newest_id = -1
        newest_msg: str | None = None
        for job in jobs:
            if not job:
                continue
            status = str(job.get("status") or "").upper()
            if status not in failed_states:
                continue
            try:
                job_id = int(job.get("id") or 0)
            except Exception:
                job_id = 0
            msg = str(job.get("error_message") or "").strip()
            if not msg:
                code = str(job.get("error_code") or "").strip()
                if code:
                    msg = f"code={code}"
            if not msg:
                msg = f"status={status}"
            if job_id >= newest_id:
                newest_id = job_id
                newest_msg = msg
        return newest_msg

    def _update_reload_button_tooltip(self) -> None:
        last_indexed = self._last_indexed_timestamp()
        common_lines = [
            "",
            f"Last indexed: {last_indexed}",
        ]

        try:
            from myshopmadeeasy.ui.settings_dialog import SettingsDialog

            auto_enabled = bool(SettingsDialog.get_bulk_auto_enabled(default=True))
            stale_hours = int(SettingsDialog.get_bulk_stale_hours(default=24))
            common_lines.append(
                f"Auto bulk: {'On' if auto_enabled else 'Off'} (stale window: {stale_hours}h)"
            )
        except Exception:
            pass

        if self._bulk_status_clock is not None:
            mm, ss = self._bulk_status_clock
            common_lines.append(f"Bulk sync running: {int(mm):02d}:{int(ss):02d}")

        last_error = self._latest_bulk_error_message()
        if last_error:
            common_lines.append(f"Last bulk error: {last_error}")

        if self.btn_reload_incremental is not None:
            lines = [
                "Quick sync from Shopify",
                "Only download products changed since the last sync.",
                "Faster, but not an exact mirror.",
            ] + list(common_lines)
            self.btn_reload_incremental.setToolTip("\n".join(lines))

        if self.btn_reload is not None:
            lines = [
                "Full mirror sync from Shopify",
                "Replace the local products mirror with current Shopify state.",
                "Slower, but exact for products.",
            ] + list(common_lines)
            self.btn_reload.setToolTip("\n".join(lines))

    def _load_warn_rules(self) -> List[List[FilterClause]]:
        self._last_warn_rule_names = []
        try:
            rows = self.db.list_ui_filters("products")
        except Exception:
            return []

        rules: List[List[FilterClause]] = []
        names: List[str] = []
        for rec in rows:
            try:
                if int(rec.get("is_warn_enabled") or 0) != 1:
                    continue
            except Exception:
                continue
            raw = str(rec.get("definition_json") or "")
            if not raw:
                continue
            parsed = clauses_from_json(raw)
            if not parsed:
                continue
            rules.append(parsed)
            names.append(str(rec.get("name") or ""))
        self._last_warn_rule_names = names
        return rules

    def _warn_if_rule_matches_selection(
        self, action: str, product_ids: List[int]
    ) -> bool:
        self._last_warn_triggered = False
        if not product_ids:
            return True

        rules = self._load_warn_rules()
        if not rules:
            return True

        base_cols = ["id", "title", "handle", "vendor", "product_type", "body_html"]
        rule_cols: Set[str] = set()
        for rule in rules:
            for clause in rule:
                col = str(getattr(clause, "column", "") or "").strip()
                if col:
                    rule_cols.add(col)

        try:
            db_cols = {
                r["name"]
                for r in self.db.conn.execute("PRAGMA table_info(products);").fetchall()
            }
        except Exception:
            db_cols = set()

        columns: List[str] = []
        for col in base_cols + sorted(rule_cols):
            if col in db_cols and col not in columns:
                columns.append(col)
        if not columns:
            columns = ["id"] if "id" in db_cols else []

        matched_ids: Set[int] = set()
        example_titles: List[str] = []
        matched_rule_names: Set[str] = set()
        rule_names = getattr(self, "_last_warn_rule_names", [])

        for i in range(0, len(product_ids), 900):
            batch = product_ids[i : i + 900]
            if not batch:
                continue
            q = ",".join("?" for _ in batch)
            cols_sql = ", ".join(columns) if columns else "*"
            rows = self.db.conn.execute(
                f"SELECT {cols_sql} FROM products WHERE id IN ({q})",
                tuple(batch),
            ).fetchall()

            for row in rows:
                row_dict = dict(row)
                for rule_idx, rule in enumerate(rules):
                    try:
                        if not all(clause.matches(row_dict) for clause in rule):
                            continue
                    except Exception:
                        continue

                    pid = row_dict.get("id")
                    if pid is not None:
                        try:
                            matched_ids.add(int(pid))
                        except Exception:
                            pass

                    title = str(row_dict.get("title") or "").strip()
                    if (
                        title
                        and title not in example_titles
                        and len(example_titles) < 3
                    ):
                        example_titles.append(title)

                    if rule_idx < len(rule_names):
                        name = str(rule_names[rule_idx] or "").strip()
                        if name:
                            matched_rule_names.add(name)
                    break

        if not matched_ids:
            return True
        self._last_warn_triggered = True
        count = len(matched_ids)
        details = [f"Matches: {count} product(s)"]
        if example_titles:
            details.append(f"Examples: {', '.join(example_titles[:3])}")
        if matched_rule_names:
            ordered = [n for n in rule_names if n in matched_rule_names]
            if ordered:
                details.append(f"Rules: {', '.join(ordered[:2])}")

        body = (
            "Some selected products match a warning rule. These products may be managed by "
            "external apps (options/add-ons). Editing/deleting them may break storefront behavior."
        )
        msg = body
        if details:
            msg += "\n\n" + "\n".join(details)
        msg += "\n\nProceed?"

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Warning")
        box.setText(msg)
        btn_proceed = box.addButton("Proceed", QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_cancel)
        box.exec()
        return box.clickedButton() == btn_proceed

    def _current_effective_filters(self) -> List[FilterClause]:
        enabled_saved = self._load_enabled_saved_filters()
        enabled_session_filters: List[FilterClause] = []
        for preset in self._session_filter_presets:
            if not bool(preset.enabled):
                continue
            enabled_session_filters.extend(
                [
                    clause for clause in (preset.filters or [])
                    if isinstance(clause, FilterClause)
                ]
            )
        effective = list(enabled_session_filters) + list(enabled_saved)
        if self._config.enable_adhoc_filter:
            effective += list(self._active_filters)
        return effective

    def _apply_effective_filters(self) -> None:
        effective = self._current_effective_filters()
        filter_cols = [f.column for f in effective if getattr(f, "column", None)]
        self.model.set_filter_columns(filter_cols)
        needed = [f.column for f in effective]
        if needed:
            self.model.ensure_columns_loaded(needed)
        self.proxy.set_filters(effective)
        self.card_model.filters = list(effective)
        prev_syncing = self._syncing_selection
        self._syncing_selection = True
        try:
            self.model.reload()
            self.card_model.reload()
        finally:
            self._syncing_selection = prev_syncing
        self._apply_selection_to_current_view()
        self._apply_selection_to_inactive_view()
        self.refresh_override_cache()
        self._adjust_override_column_width()
        self._refresh_session_filter_presets_ui()
        self._update_filters_status_label()
        self._refresh_info_bar(debounce_bulk=False)
        self._update_selection_action_bar_state()

    def set_external_filters(
        self,
        filters: List[FilterClause],
        *,
        name: str = "Opened filters",
        key: str = "external",
    ) -> None:
        normalized = [f for f in (filters or []) if isinstance(f, FilterClause)]
        if normalized:
            preset_key = str(key or "external").strip() or "external"
            self._session_filter_presets = [
                SessionFilterPreset(
                    key=f"{preset_key}:{idx}",
                    name=(str(name or "").strip() or summarize_clauses([clause])) if len(normalized) == 1 else summarize_clauses([clause]),
                    filters=[clause],
                    enabled=True,
                    summary=summarize_clauses([clause]),
                )
                for idx, clause in enumerate(normalized)
            ]
        else:
            self._session_filter_presets = []
        self._apply_effective_filters()

    def set_external_focus_entries(
        self,
        entries: List[Dict[str, Any]],
        *,
        fallback_filters: Optional[List[FilterClause]] = None,
        key: str = "external",
    ) -> None:
        presets: List[SessionFilterPreset] = []
        preset_key = str(key or "external").strip() or "external"
        for idx, entry in enumerate(entries or []):
            if not isinstance(entry, dict):
                continue
            label = str(entry.get("label") or "").strip() or "Opened filter"
            clause_spec = entry.get("clause")
            filters: List[FilterClause] = []
            if isinstance(clause_spec, dict):
                column = str(clause_spec.get("column") or "").strip()
                op = str(clause_spec.get("op") or "").strip()
                if column and op:
                    filters = [
                        FilterClause(
                            column=column,
                            op=op,
                            value=str(clause_spec.get("value") or "").strip(),
                            case_sensitive=bool(clause_spec.get("case_sensitive")),
                        )
                    ]
            product_ids = [
                int(v) for v in (entry.get("product_ids") or [])
                if str(v).strip()
            ]
            if not filters and not product_ids:
                continue
            summary_parts: List[str] = []
            if filters:
                summary_parts.append(summarize_clauses(filters))
            if product_ids:
                summary_parts.append(f"Subset: {len(product_ids)} products")
            presets.append(
                SessionFilterPreset(
                    key=f"{preset_key}:{idx}",
                    name=label,
                    filters=filters,
                    enabled=True,
                    summary=" · ".join(part for part in summary_parts if part),
                    locked=not bool(filters),
                    focus_entry=dict(entry),
                )
            )

        if not presets:
            self.set_external_filters(
                [f for f in (fallback_filters or []) if isinstance(f, FilterClause)],
                name="Opened filters",
                key=key,
            )
            return

        self._session_filter_presets = presets
        self._apply_effective_filters()

    def set_session_filter_preset_enabled(self, key: str, enabled: bool) -> None:
        target_key = str(key or "").strip()
        changed = False
        for preset in self._session_filter_presets:
            if str(preset.key or "").strip() != target_key:
                continue
            next_enabled = bool(enabled)
            if preset.enabled == next_enabled:
                break
            preset.enabled = next_enabled
            changed = True
            break
        if changed:
            self._apply_effective_filters()

    def set_saved_filters_enabled(self, enabled: bool) -> None:
        self._saved_filters_enabled = bool(enabled)
        self._apply_effective_filters()

    def open_bulk_metafields_dialog(self) -> None:
        """Open bulk metafields editor for the current selection (DB-first)."""
        from myshopmadeeasy.ui.bulk_metafields_dialog import BulkMetafieldsDialog

        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("Geen selectie: selecteer eerst één of meer producten.")
            return

        dlg = BulkMetafieldsDialog(self.db, product_ids, self)
        dlg.exec()

        # Refresh after dialog closes
        self._apply_effective_filters()
        self.apply_grid_layout()

    def open_bulk_metaobjects_dialog(self) -> None:
        """Open bulk metaobjects editor for the current selection (DB-first)."""
        from myshopmadeeasy.ui.bulk_metaobjects_dialog import BulkMetaobjectsDialog

        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("Geen selectie: selecteer eerst één of meer producten.")
            return

        dlg = BulkMetaobjectsDialog(self.db, product_ids, self)
        dlg.exec()

        self._apply_effective_filters()
        self.apply_grid_layout()

    def on_saved_filters_clicked(self) -> None:
        if not self._config.enable_saved_filters_button:
            return
        dlg = SavedFiltersDialog(
            self.db,
            "products",
            self.model.get_filterable_columns(),
            self,
            extra_filters=self._get_session_filter_presets_for_dialog(),
            on_extra_filter_toggled=self.set_session_filter_preset_enabled,
        )
        dlg.filters_changed.connect(self._apply_effective_filters)
        dlg.filters_changed.connect(self._update_filters_status_label)
        dlg.filters_changed.connect(
            lambda *_: self._refresh_info_bar(debounce_bulk=False)
        )
        dlg.finished.connect(lambda *_: self._apply_effective_filters())
        dlg.finished.connect(lambda *_: self._update_filters_status_label())
        dlg.finished.connect(lambda *_: self._refresh_info_bar(debounce_bulk=False))
        dlg.exec()

    def on_filter_clicked(self) -> None:
        if not self._config.enable_adhoc_filter:
            return
        dlg = FilterBuilderDialog(
            self.model.get_filterable_columns(), self._active_filters, self
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        self._active_filters = dlg.get_filters()
        if self.btn_filter_clear is not None:
            self.btn_filter_clear.setEnabled(bool(self._active_filters))
        self._apply_effective_filters()
        self._update_filters_status_label()
        self.apply_grid_layout()

    def on_filter_clear_clicked(self) -> None:
        if not self._config.enable_adhoc_filter or not self._config.enable_clear_button:
            return
        self._active_filters = []
        if self.btn_filter_clear is not None:
            self.btn_filter_clear.setEnabled(False)
        self._apply_effective_filters()
        self._update_filters_status_label()
        self._toast("Ad-hoc filter cleared.")

    # ---------------- bulk reload ----------------

    def on_incremental_sync_clicked(self) -> None:
        if not self._config.enable_reload_from_shopify:
            return
        try:
            self.request_incremental_sync.emit()
            self._toast("Quick sync gestart…")
        except Exception as e:
            try:
                QMessageBox.warning(self, "Quick sync", str(e))
            except Exception:
                pass

    def on_reload_clicked(self) -> None:
        if not self._config.enable_reload_from_shopify:
            return
        try:
            self.request_bulk_sync.emit()
            self._toast("Full mirror sync gestart…")
        except Exception as e:
            try:
                QMessageBox.warning(self, "Full mirror sync", str(e))
            except Exception:
                pass

    def on_bulk_refresh(self) -> None:
        try:
            self._sync_hidden_options_filter()
            self._apply_effective_filters()
            self.apply_grid_layout()
            self._update_last_index_label()
            self._update_filters_status_label()
            try:
                has_metafields = bool(
                    self._safe_scalar(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='product_metafields'"
                    )
                )
                if has_metafields:
                    summary = self.db.rebuild_metaobject_reference_index()
                    try:
                        print(
                            json.dumps(
                                {
                                    "event": "metaobjects_rebuild",
                                    "metaobjects": summary.get("metaobjects"),
                                    "references": summary.get("references"),
                                }
                            )
                        )
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                if self._config.enable_reload_from_shopify:
                    vm_cnt = self._safe_scalar("SELECT COUNT(*) FROM variant_media")
                    vm_label = "—" if vm_cnt is None else str(vm_cnt)
                    col_cnt = self._safe_scalar("SELECT COUNT(*) FROM collections")
                    col_label = "—" if col_cnt is None else str(col_cnt)
                    self._toast(
                        f"Bulk refresh completed. Variant media links: {vm_label}. Collections: {col_label}",
                        ms=2000,
                    )
            except Exception:
                pass
            self._refresh_info_bar(debounce_bulk=False)
        except Exception:
            pass

    def _update_filters_status_label(self) -> None:
        saved_names = (
            self._get_active_saved_filter_names()
            if self._config.enable_saved_filters_button
            else []
        )
        session_names = self._get_active_session_filter_names()
        self._update_saved_filters_button_tooltip(
            saved_names=saved_names,
            session_names=session_names,
        )
        if hasattr(self, "lbl_filters") and self.lbl_filters is not None:
            self.lbl_filters.setText(
                f"Filters: {self._active_filters_count(saved_names, session_names)}"
            )

    # ---------------- open details ----------------

    def _fetch_product_updates_from_db(self, product_id: int) -> Dict[str, Any] | None:
        try:
            pid = int(product_id)
        except Exception:
            return None

        columns: List[str] = [
            "id",
            "shopify_gid",
            "title",
            "vendor",
            "status",
            "tags",
            "product_type",
            "body_html",
            "seo_title",
            "seo_description",
            "template_suffix",
            "changed",
            "changed_columns",
        ]
        try:
            for col in self.model.get_visible_columns():
                c = str(col or "").strip()
                if c and c not in columns:
                    columns.append(c)
        except Exception:
            pass
        try:
            for col in self.card_model.visible_cols:
                c = str(col or "").strip()
                if c and c not in columns:
                    columns.append(c)
        except Exception:
            pass

        try:
            rows = self.db.fetch_products(columns, where_sql="id=?", params=(pid,))
            if rows:
                return dict(rows[0])
        except Exception as exc:
            print(f"[ui] failed to fetch product refresh row for id={pid}: {exc}")
        return None

    def _on_product_changed_from_details(self, product_id: int) -> None:
        updates = self._fetch_product_updates_from_db(product_id)
        if not updates:
            print(
                f"[ui] product_changed refresh skipped: no DB row for id={product_id}"
            )
            return

        table_updated = False
        card_updated = False
        try:
            table_updated = self.model.update_row_from_db(product_id, updates)
        except Exception as exc:
            print(f"[ui] table live-update failed for product_id={product_id}: {exc}")
        try:
            card_updated = self.card_model.update_row_from_db(product_id, updates)
        except Exception as exc:
            print(f"[ui] grid live-update failed for product_id={product_id}: {exc}")

        if not table_updated and not card_updated:
            try:
                self._apply_effective_filters()
                self.apply_grid_layout()
            except Exception as exc:
                print(
                    f"[ui] fallback reload failed after product_changed for id={product_id}: {exc}"
                )
            return

        self._refresh_info_bar(debounce_bulk=True)

    def open_details_dialog_table(self, index: QModelIndex) -> None:
        from myshopmadeeasy.ui.product_details_dialog import ProductDetailsDialog

        src = self.proxy.mapToSource(index)
        row = self.model.rows[src.row()]
        try:
            pid = row.get("id")
            if pid is not None:
                self.opened_details.emit(int(pid))
        except Exception:
            pass
        dlg = ProductDetailsDialog(self.db, row, self.client, self)
        dlg.product_changed.connect(self._on_product_changed_from_details)
        dlg.exec()

    def open_details_dialog_grid(self, index: QModelIndex) -> None:
        from myshopmadeeasy.ui.product_details_dialog import ProductDetailsDialog

        row = self.card_model.rows[index.row()]
        try:
            pid = row.get("id")
            if pid is not None:
                self.opened_details.emit(int(pid))
        except Exception:
            pass
        dlg = ProductDetailsDialog(self.db, row, self.client, self)
        dlg.product_changed.connect(self._on_product_changed_from_details)
        dlg.exec()

    # ---------------- grid layout ----------------

    def _is_thumb_only_columns(self, cols: List[str]) -> bool:
        return [str(c) for c in (cols or [])] == ["featured_thumb"]

    def set_thumb_only_style(self, enabled: bool) -> None:
        enabled = bool(enabled)
        try:
            self.card_model.set_thumb_only_mode(enabled)
        except Exception:
            pass

        base_stylesheet = getattr(self, "_grid_base_stylesheet", "")
        if enabled:
            self.grid.setStyleSheet(
                f"{base_stylesheet}\nQListView::item {{ color: transparent; }}"
            )
        else:
            self.grid.setStyleSheet(base_stylesheet)
        self.grid.viewport().update()

    def apply_grid_layout(self) -> None:
        if not self._is_grid_view_active():
            return
        try:
            visible = self.model.get_visible_columns()
        except Exception:
            visible = []

        visible_set = set(visible)
        has_thumb = "featured_thumb" in visible_set
        exclude = {
            "id",
            "shopify_gid",
            "raw_json",
            "featured_thumb",
            "override",
            "changed",
            "changed_columns",
            "details_loaded",
            "variants_count",
            "images_count",
            "metafields_count",
            "options_count",
        }
        display_cols = [c for c in self.card_model.visible_cols if c not in exclude]
        thumb_only = self._is_thumb_only_columns(
            visible
        ) and self._is_thumb_only_columns(self.card_model.visible_cols)
        self.set_thumb_only_style(thumb_only)

        if self._grid_manual_sizing_enabled:
            self._apply_grid_tile_size(self._grid_tile_px, persist=False)
            return

        padding = 8
        gap = 6
        fm = QFontMetrics(self.grid.font())

        if not visible_set:
            icon_px = 96
            card_w = 240
            card_h = 140
            self.grid.setIconSize(QSize(icon_px, icon_px))
            self.grid.setGridSize(QSize(card_w, card_h))
            self.card_model.set_layout(icon_px=icon_px, card_w=card_w, card_h=card_h)
            return

        if has_thumb:
            viewport_w = max(300, self.grid.viewport().width())
            target_w = 240
            cols = max(1, viewport_w // target_w)
            card_w = max(200, viewport_w // cols)
            icon_px = max(48, int(card_w * 0.9))

            text_h = 0
            if display_cols and not thumb_only:
                lines = len(display_cols)
                text_h = lines * fm.lineSpacing()

            card_h = (padding * 2) + icon_px + (gap if text_h > 0 else 0) + text_h
            self.grid.setIconSize(QSize(icon_px, icon_px))
        else:
            icon_px = 0
            lines = max(1, len(display_cols))
            text_h = lines * fm.lineSpacing()
            card_w = 280
            card_h = padding + text_h + padding
            self.grid.setIconSize(QSize(icon_px, icon_px))

        self.grid.setGridSize(QSize(card_w, card_h))
        self.card_model.set_layout(icon_px=icon_px, card_w=card_w, card_h=card_h)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._is_grid_view_active() and not self._grid_manual_sizing_enabled:
            self.apply_grid_layout()

    def _set_selected_products_sync_state(self, state: str) -> None:
        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("No products selected.")
            return
        if state == "pending":
            changed = self.db.mark_items_pending("products", product_ids)
            message = f"{changed} product(en) marked Pending."
        elif state == "priority":
            changed = self.db.mark_items_priority("products", product_ids)
            message = f"{changed} product(en) marked Priority."
        else:
            changed = self.db.clear_sync_state("products", product_ids)
            message = f"Sync state cleared for {changed} product(en)."
        self.model.reload()
        self.card_model.reload()
        self._sync_selection_to_models()
        self._update_selection_footer()
        self._toast(message)

    def _mark_selected_pending(self) -> None:
        self._set_selected_products_sync_state("pending")

    def _mark_selected_priority(self) -> None:
        self._set_selected_products_sync_state("priority")

    def _clear_selected_sync_state(self) -> None:
        self._set_selected_products_sync_state("none")

    # ---------------- upload ----------------

    def _selected_counts_for_actions_menu(self) -> tuple[int, int]:
        total_selected = 0
        try:
            gids = getattr(self, "_selected_gid_set", None)
            if isinstance(gids, set):
                total_selected = len([g for g in gids if str(g).strip()])
            else:
                total_selected = len(self.get_selected_product_ids())
        except Exception:
            total_selected = 0

        visible_selected = 0
        try:
            visible_selected = len(self._visible_selected_gids())
        except Exception:
            try:
                visible_ids = set(self._visible_product_ids())
                selected_ids = {int(v) for v in self.get_selected_product_ids()}
                visible_selected = len(visible_ids & selected_ids)
            except Exception:
                visible_selected = 0
        return int(total_selected), int(visible_selected)

    def _safe_invoke_menu_handler(self, label: str, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as exc:
            try:
                QMessageBox.warning(self, str(label or "Action"), str(exc))
            except Exception:
                pass

    def _add_menu_action(
        self,
        menu: QMenu,
        text: str,
        fn: Callable[[], None],
        *,
        enabled: bool = True,
        tooltip: str | None = None,
    ) -> QAction:
        act = menu.addAction(str(text or ""))
        act.setEnabled(bool(enabled))
        tip = str(tooltip or "").strip()
        if tip:
            act.setToolTip(tip)
            act.setStatusTip(tip)
        act.triggered.connect(
            lambda _checked=False, _label=str(text or ""), _fn=fn: self._safe_invoke_menu_handler(
                _label, _fn
            )
        )
        return act

    def _call_first_available_handler(self, names: tuple[str, ...]) -> bool:
        seen: set[int] = set()
        widgets: List[QWidget] = []
        cur = self
        while cur is not None:
            widgets.append(cur)
            cur = cur.parentWidget()
        win = self.window()
        if isinstance(win, QWidget):
            widgets.append(win)

        for widget in widgets:
            wid = id(widget)
            if wid in seen:
                continue
            seen.add(wid)
            for name in names:
                fn = getattr(widget, name, None)
                if callable(fn):
                    fn()
                    return True
        return False

    def _open_db_explorer_action(self) -> None:
        if self._call_first_available_handler(
            ("open_db_explorer", "open_db_explorer_dialog")
        ):
            return
        QMessageBox.information(
            self,
            "DB Explorer",
            "DB Explorer is available from the main window.",
        )

    def _open_settings_action(self) -> None:
        if self._call_first_available_handler(("open_settings", "open_settings_dialog")):
            return
        QMessageBox.information(
            self,
            "Settings",
            "Settings are available from the main window.",
        )

    def _get_single_selected_product_id(self) -> int | None:
        visible_ids: set[int] = set()
        try:
            if self._is_grid_view_active():
                sm = self.grid.selectionModel()
                idxs = sm.selectedIndexes() if sm is not None else []
                for idx in idxs:
                    if not idx.isValid():
                        continue
                    row = self._row_for_grid_index(idx)
                    if not row:
                        continue
                    try:
                        pid = int(row.get("id"))
                    except Exception:
                        continue
                    visible_ids.add(pid)
            else:
                sm = self.table.selectionModel()
                idxs = sm.selectedRows() if sm is not None else []
                for idx in idxs:
                    if not idx.isValid():
                        continue
                    row = self._row_for_table_index(idx)
                    if not row:
                        continue
                    try:
                        pid = int(row.get("id"))
                    except Exception:
                        continue
                    visible_ids.add(pid)
        except Exception:
            visible_ids = set()

        if len(visible_ids) == 1:
            return int(next(iter(visible_ids)))

        selected_gids = [
            str(g or "").strip()
            for g in (getattr(self, "_selected_gid_set", set()) or set())
            if str(g or "").strip()
        ]
        if len(selected_gids) == 1:
            try:
                row = self.db.conn.execute(
                    "SELECT id FROM products WHERE shopify_gid=? LIMIT 1",
                    (selected_gids[0],),
                ).fetchone()
                if row and row[0] is not None:
                    return int(row[0])
            except Exception:
                pass

        try:
            ids = self.get_selected_product_ids()
            if len(ids) == 1:
                return int(ids[0])
        except Exception:
            pass
        return None

    def _open_product_metaobjects(self, product_id: int) -> None:
        try:
            from myshopmadeeasy.ui.product_metaobjects_dialog import ProductMetaobjectsDialog
        except Exception:
            QMessageBox.information(
                self,
                "Metaobjects",
                "Product Metaobjects dialog is not available in this build. Opening workspace Metaobjects instead.",
            )
            self._open_global_metaobjects()
            return

        try:
            try:
                dlg = ProductMetaobjectsDialog(
                    db=self.db,
                    client=self.client,
                    product_id=int(product_id),
                    parent=self,
                )
            except TypeError:
                dlg = ProductMetaobjectsDialog(
                    db=self.db,
                    product_id=int(product_id),
                    parent=self,
                )
            dlg.exec()
        except Exception as exc:
            msg = str(exc or "").strip()
            if self.client is None and (
                "shopify" in msg.lower() or "client" in msg.lower()
            ):
                QMessageBox.warning(
                    self,
                    "Metaobjects",
                    "Shopify client is not configured.",
                )
                return
            QMessageBox.warning(self, "Metaobjects", msg or "Could not open Metaobjects.")

    def _open_global_metaobjects(self) -> None:
        try:
            from myshopmadeeasy.ui.metaobjects_dialog import MetaobjectsDialog
        except Exception:
            QMessageBox.information(
                self,
                "Metaobjects",
                "Metaobjects dialog is not available in this build.",
            )
            return

        try:
            dlg = MetaobjectsDialog(self.db, self.client, self)
            dlg.exec()
        except Exception as exc:
            msg = str(exc or "").strip()
            if self.client is None and (
                "shopify" in msg.lower() or "client" in msg.lower()
            ):
                QMessageBox.warning(
                    self,
                    "Metaobjects",
                    "Shopify client is not configured.",
                )
                return
            QMessageBox.warning(self, "Metaobjects", msg or "Could not open Metaobjects.")

    def _open_selected_metaobjects_action(self) -> None:
        total_selected, _visible_selected = self._selected_counts_for_actions_menu()
        if total_selected <= 0:
            return
        if total_selected > 1:
            self.open_bulk_metaobjects_dialog()
            return
        pid = self._get_single_selected_product_id()
        if pid is None:
            QMessageBox.warning(
                self,
                "Metaobjects",
                "Could not resolve the selected product.",
            )
            return
        self._open_product_metaobjects(int(pid))

    def _duplicate_selected_local_db(self) -> None:
        total_selected, _visible_selected = self._selected_counts_for_actions_menu()
        if total_selected <= 0:
            return
        if total_selected > 1:
            QMessageBox.information(
                self,
                "Duplicate",
                "Select exactly one product to duplicate.",
            )
            return

        src_pid = self._get_single_selected_product_id()
        if src_pid is None:
            QMessageBox.warning(
                self,
                "Duplicate",
                "Could not resolve the selected product.",
            )
            return

        old_title = "Untitled product"
        try:
            row = self.db.conn.execute(
                "SELECT title FROM products WHERE id=? LIMIT 1",
                (int(src_pid),),
            ).fetchone()
            if row:
                try:
                    old_title = str(row["title"] or "").strip() or old_title
                except Exception:
                    old_title = str(row[0] or "").strip() or old_title
        except Exception:
            pass

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Duplicate product")
        box.setText(
            "Create a local duplicate of this product in the database?\n\n"
            "This does NOT change Shopify until you upload changes."
        )
        btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        btn_duplicate = box.addButton("Duplicate", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() is not btn_duplicate:
            return

        try:
            new_pid = int(self.db.duplicate_product_local(int(src_pid)))
        except Exception as exc:
            QMessageBox.warning(self, "Duplicate", str(exc))
            return

        new_title = f"{old_title} (Copy)"
        try:
            row = self.db.conn.execute(
                "SELECT title FROM products WHERE id=? LIMIT 1",
                (int(new_pid),),
            ).fetchone()
            if row:
                try:
                    new_title = str(row["title"] or "").strip() or new_title
                except Exception:
                    new_title = str(row[0] or "").strip() or new_title
        except Exception:
            pass

        self.refresh()
        self.set_selected_product_ids([int(new_pid)])
        self._toast(f"Duplicated product: {old_title} -> {new_title}")

    def _open_details_dialog_for_product_id(self, product_id: int) -> None:
        if not self._config.allow_open_details:
            return
        row = self._fetch_product_updates_from_db(int(product_id))
        if not row:
            return
        from myshopmadeeasy.ui.product_details_dialog import ProductDetailsDialog

        try:
            self.opened_details.emit(int(product_id))
        except Exception:
            pass
        dlg = ProductDetailsDialog(self.db, row, self.client, self)
        dlg.product_changed.connect(self._on_product_changed_from_details)
        dlg.exec()

    def _create_new_product_local_db(self) -> None:
        try:
            new_id = int(self.db.create_empty_product_local())
        except Exception as exc:
            QMessageBox.warning(self, "New product", str(exc))
            return

        self.refresh()
        self.set_selected_product_ids([int(new_id)])
        self._toast("Created new local product draft.")
        if self._mode == "editor" and self._config.allow_open_details:
            self._open_details_dialog_for_product_id(int(new_id))

    def _open_manage_actions_menu(self) -> None:
        btn = getattr(self, "btn_manage_actions", None)
        menu = getattr(self, "manage_actions_menu", None)
        if btn is None or menu is None:
            return
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _open_sync_actions_menu(self) -> None:
        btn = getattr(self, "btn_sync_actions", None)
        menu = getattr(self, "sync_actions_menu", None)
        if btn is None or menu is None:
            return
        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _open_actions_menu(self) -> None:
        btn = getattr(self, "btn_actions", None)
        if btn is None:
            return

        total_selected, visible_selected = self._selected_counts_for_actions_menu()
        has_selection = bool(total_selected > 0)
        allow_mutation = self._mode == "editor"
        selected_enabled = bool(has_selection and allow_mutation)
        can_upload_all = bool(
            self._config.enable_upload_button
            and self.client is not None
            and callable(getattr(self, "on_upload_all_clicked", None))
        )

        menu = QMenu(self)

        hdr = menu.addAction(
            f"Selected: {int(total_selected)}  | Visible selected: {int(visible_selected)}"
        )
        hdr.setEnabled(False)
        menu.addSeparator()

        sec_selected = menu.addAction("Selected actions")
        sec_selected.setEnabled(False)

        if callable(getattr(self, "open_bulk_tags_dialog", None)):
            self._add_menu_action(
                menu,
                "Tags…",
                self.open_bulk_tags_dialog,
                enabled=selected_enabled,
            )
        if callable(getattr(self, "open_bulk_metafields_dialog", None)):
            self._add_menu_action(
                menu,
                "Metafields…",
                self.open_bulk_metafields_dialog,
                enabled=selected_enabled,
            )
        self._add_menu_action(
            menu,
            "Metaobjects…",
            self._open_selected_metaobjects_action,
            enabled=has_selection,
        )
        if callable(getattr(self, "open_bulk_options_dialog", None)):
            self._add_menu_action(
                menu,
                "Options…",
                self.open_bulk_options_dialog,
                enabled=selected_enabled,
            )
        self._add_menu_action(
            menu,
            "Duplicate (local DB)…",
            self._duplicate_selected_local_db,
            enabled=selected_enabled,
        )
        if callable(getattr(self, "_bulk_delete_selected_products_db", None)):
            self._add_menu_action(
                menu,
                "Delete…",
                self._bulk_delete_selected_products_db,
                enabled=selected_enabled,
                tooltip="Removes rows from local mirror only.",
            )
        menu.addSeparator()
        self._add_menu_action(
            menu,
            "Mark selected Pending",
            self._mark_selected_pending,
            enabled=selected_enabled,
            tooltip="Queue the selected products for the dashboard pending upload.",
        )
        self._add_menu_action(
            menu,
            "Mark selected Priority",
            self._mark_selected_priority,
            enabled=selected_enabled,
            tooltip="Queue the selected products for the dashboard priority upload.",
        )
        self._add_menu_action(
            menu,
            "Clear selected sync state",
            self._clear_selected_sync_state,
            enabled=selected_enabled,
            tooltip="Remove pending/priority/error queue state from the selected products.",
        )
        if can_upload_all:
            self._add_menu_action(
                menu,
                "Upload all pending changes…",
                self.on_upload_all_clicked,
                tooltip="Preview + apply all pending product changes to Shopify.",
            )

        menu.addSeparator()
        sec_workspace = menu.addAction("Workspace / View")
        sec_workspace.setEnabled(False)

        if self._config.enable_reload_from_shopify and callable(
            getattr(self, "on_incremental_sync_clicked", None)
        ):
            self._add_menu_action(
                menu,
                "Quick sync from Shopify",
                self.on_incremental_sync_clicked,
                tooltip="Only refresh products changed since the last sync. Faster, but not an exact mirror.",
            )
        if self._config.enable_reload_from_shopify and callable(
            getattr(self, "on_reload_clicked", None)
        ):
            self._add_menu_action(
                menu,
                "Full mirror sync from Shopify",
                self.on_reload_clicked,
                tooltip="Refresh the full local mirror from Shopify. Slower, but exact for products.",
            )
        if self._config.enable_saved_filters_button and callable(
            getattr(self, "on_saved_filters_clicked", None)
        ):
            self._add_menu_action(menu, "Saved filters…", self.on_saved_filters_clicked)
        if self._config.enable_columns_button and callable(
            getattr(self, "on_columns_clicked", None)
        ):
            self._add_menu_action(menu, "Columns…", self.on_columns_clicked)
        if callable(getattr(self, "open_index_manager", None)):
            self._add_menu_action(menu, "Index manager…", self.open_index_manager)
        if self._mode == "editor":
            self._add_menu_action(menu, "Make collection…", self.open_make_collection_dialog)
            self._add_menu_action(menu, "New product…", self._create_new_product_local_db)
        self._add_menu_action(menu, "Metaobjects…", self._open_global_metaobjects)
        if self._config.enable_collections_button and callable(
            getattr(self, "open_collections_dialog", None)
        ):
            self._add_menu_action(menu, "Collections…", self.open_collections_dialog)

        self._add_menu_action(menu, "DB Explorer…", self._open_db_explorer_action)
        self._add_menu_action(menu, "Settings…", self._open_settings_action)

        menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))

    def _show_apply_result_dialog(self, title: str, body: str) -> None:
        dlg = QDialog(self)
        dlg.setWindowTitle(str(title or "Apply result"))
        dlg.resize(960, 640)
        lay = QVBoxLayout(dlg)

        txt = QTextEdit(dlg)
        txt.setReadOnly(True)
        txt.setPlainText(str(body or ""))
        lay.addWidget(txt, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(dlg.accept)
        btns.addWidget(btn_close)
        lay.addLayout(btns)

        dlg.exec()

    def _build_apply_result_log(
        self,
        *,
        mode: str,
        apply_result,
        verify_errors: List[str],
        verify_products: int,
        verify_collections: int,
    ) -> str:
        lines: List[str] = []
        mode_label = "Bulk" if str(mode) == "bulk_v1" else "Standard"
        lines.append(f"Mode: {mode_label}")
        lines.append(
            f"Summary: {int(apply_result.ok_count)} succeeded, {int(apply_result.failed_count)} failed."
        )
        lines.append("")

        if int(apply_result.failed_count or 0) > 0:
            lines.append("Errors (first 50):")
            failed_rows = [r for r in (apply_result.op_results or []) if not bool(r.ok)]
            for r in failed_rows[:50]:
                lines.append(
                    f"- {r.op_type} [{r.target_gid}] {str(r.message or 'failed')}"
                )
            if len(failed_rows) > 50:
                lines.append(f"- ... {len(failed_rows) - 50} more")
            lines.append("")

        lines.append(
            f"VERIFY: products={int(verify_products)}, collections={int(verify_collections)}, errors={len(verify_errors)}"
        )
        if verify_errors:
            lines.append("VERIFY errors (first 50):")
            for err in verify_errors[:50]:
                lines.append(f"- {err}")
            if len(verify_errors) > 50:
                lines.append(f"- ... {len(verify_errors) - 50} more")

        if str(mode) == "bulk_v1":
            details = dict(getattr(apply_result, "details", {}) or {})
            bulk_safety = dict(details.get("bulk_v1_safety") or {})
            safety_lines = [str(x) for x in (bulk_safety.get("lines") or []) if str(x)]
            dropped_products_count = int(bulk_safety.get("dropped_products_count") or 0)
            skipped_products_count = int(bulk_safety.get("skipped_products_count") or 0)
            if safety_lines or dropped_products_count or skipped_products_count:
                lines.append("")
                lines.append("BULK V1 SAFETY")
                lines.append(
                    f"dropped_products_count={dropped_products_count}, skipped_products_count={skipped_products_count}"
                )
                for ln in safety_lines[:30]:
                    lines.append(f"- {ln}")
                if len(safety_lines) > 30:
                    lines.append(f"- ... {len(safety_lines) - 30} more")

        return "\n".join(lines).strip() + "\n"

    def on_upload_clicked(
        self,
        *,
        force_dry_run: bool | None = None,
        force_use_bulk: bool | None = None,
    ) -> None:
        if not self._config.enable_upload_button:
            return
        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("No products selected for upload.")
            return
        self._run_upload_plan(
            selection={"product_ids": product_ids},
            empty_message="No pending changes for the selected products.",
            force_dry_run=force_dry_run,
            force_use_bulk=force_use_bulk,
        )

    def on_upload_all_clicked(
        self,
        *,
        force_dry_run: bool | None = None,
        force_use_bulk: bool | None = None,
    ) -> None:
        if not self._config.enable_upload_button:
            return
        self._run_upload_plan(
            selection=None,
            empty_message="No pending changes to upload.",
            force_dry_run=force_dry_run,
            force_use_bulk=force_use_bulk,
        )

    def _run_upload_plan(
        self,
        *,
        selection: Dict[str, Any] | None,
        empty_message: str,
        force_dry_run: bool | None = None,
        force_use_bulk: bool | None = None,
    ) -> None:
        if not self._config.enable_upload_button:
            return
        engine = SyncEngine(db=self.db, client=self.client)
        plan = engine.plan_apply(scope="products", selection=selection)
        if plan.is_empty():
            self._toast(str(empty_message or "No pending changes to upload."))
            return

        selected_ids: List[int] = []
        if selection:
            for raw in (selection.get("product_ids") or []):
                try:
                    selected_ids.append(int(raw))
                except Exception:
                    continue
        self._schedule_bulk_eligibility_refresh(
            selected_ids=selected_ids,
            immediate=True,
        )
        self._update_bulk_checkbox_state()
        bulk_eligible = engine.is_bulk_v1_eligible(plan)
        use_bulk = (
            bool(force_use_bulk)
            if force_use_bulk is not None
            else bool(
                self.chk_use_bulk_when_eligible is not None
                and self.chk_use_bulk_when_eligible.isChecked()
            )
        )
        mode_will_run = "Bulk" if (bulk_eligible and use_bulk) else "Standard"
        preview_header = (
            f"Bulk eligible: {'yes' if bulk_eligible else 'no'}\n"
            f"Bulk selected: {'yes' if use_bulk else 'no'}\n"
            f"Mode that will run: {mode_will_run}\n"
        )
        preview_text = preview_header + "\n" + engine.render_apply_plan(plan)

        dry_default = bool(force_dry_run) if force_dry_run is not None else True
        dlg = SyncPreviewDialog(preview_text, self, dry_run_default=dry_default)
        dlg.setWindowTitle("Preview changes")
        dlg.btn_apply.setText("Apply")
        if force_dry_run is not None:
            dlg.chk_dry_run.setEnabled(False)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        dry_run = (
            bool(force_dry_run) if force_dry_run is not None else bool(dlg.is_dry_run())
        )
        apply_engine = engine
        if not dry_run:
            write_client = get_write_client_or_warn(self.db, self)
            if write_client is None:
                return
            log_shopify_write_operation(write_client, "apply_products")
            apply_engine = SyncEngine(db=self.db, client=write_client)

        try:
            apply_result = apply_engine.run_apply(plan, dry_run=dry_run, use_bulk=use_bulk)
        except Exception as e:
            err_msg = str(e or "")
            if "shop mismatch:" in err_msg.lower() or "not bound to a shop" in err_msg.lower():
                QMessageBox.critical(self, "Shop mismatch", err_msg)
            else:
                QMessageBox.critical(self, "Upload changes", err_msg)
            return

        details = dict(getattr(apply_result, "details", {}) or {})
        mode = str(
            details.get("mode")
            or ("bulk_v1" if (bulk_eligible and use_bulk) else "standard")
        )

        if dry_run:
            dry_mode = "Bulk" if mode == "bulk_v1" else "Standard"
            dry_lines = [
                f"DRY RUN ({dry_mode})",
                f"Mode: {dry_mode}",
                f"Bulk eligible: {'yes' if bulk_eligible else 'no'}",
                f"Bulk selected: {'yes' if use_bulk else 'no'}",
            ]
            bulk_note = str(details.get("bulk_note") or "").strip()
            if bulk_note:
                dry_lines.append(bulk_note)
            dry_lines.append("")
            dry_lines.append(preview_text)
            if mode == "bulk_v1":
                jsonl_preview = [
                    str(x)
                    for x in (details.get("bulk_v1_jsonl_preview") or [])
                    if str(x)
                ]
                if jsonl_preview:
                    dry_lines.append("")
                    dry_lines.append("Bulk JSONL preview (first lines):")
                    for ln in jsonl_preview[:20]:
                        dry_lines.append(ln)
            self._show_apply_result_dialog(
                "Dry-run result", "\n".join(dry_lines).strip() + "\n"
            )
            self._toast(
                f"Dry-run finished: {len(plan.operations)} operation(s) would run."
            )
            return

        verify_errors: List[str] = []
        verify_products = 0
        verify_collections = 0
        try:
            verify_result = apply_engine.run_verify(apply_result.verify_plan)
            verify_errors = list(verify_result.errors or [])
            verify_products = int(verify_result.products_verified or 0)
            verify_collections = int(verify_result.collections_verified or 0)
        except Exception as e:
            verify_errors = [str(e)]

        self._apply_effective_filters()
        self.refresh_override_cache()
        self.apply_grid_layout()

        result_body = self._build_apply_result_log(
            mode=mode,
            apply_result=apply_result,
            verify_errors=verify_errors,
            verify_products=verify_products,
            verify_collections=verify_collections,
        )
        self._show_apply_result_dialog("Apply result", result_body)

        mode_label = "Bulk" if mode == "bulk_v1" else "Standard"
        if verify_errors:
            self._toast(
                f"{mode_label} apply finished: {apply_result.ok_count} succeeded, "
                f"{apply_result.failed_count} failed. Verify errors: {len(verify_errors)}."
            )
        elif apply_result.failed_count:
            self._toast(
                f"{mode_label} apply finished: {apply_result.ok_count} succeeded, "
                f"{apply_result.failed_count} failed."
            )
        else:
            self._toast(
                f"{mode_label} apply finished: {apply_result.ok_count} succeeded."
            )

    # ---------------- status labels ----------------

    def _update_last_index_label(self) -> None:
        self._update_reload_button_tooltip()

    def set_bulk_status(self, mm: int | None, ss: int | None) -> None:
        if mm is None or ss is None:
            self._bulk_status_clock = None
            self._update_reload_button_tooltip()
            return
        self._bulk_status_clock = (int(mm), int(ss))
        self._update_reload_button_tooltip()

    def _parse_tags_input(self, raw: str) -> List[str]:
        raw = (raw or "").strip()
        if not raw:
            return []
        raw = raw.replace("\n", ",")
        parts = [t.strip() for t in raw.split(",") if t.strip()]
        # case-insensitive dedupe, preserve order
        out: List[str] = []
        seen = set()
        for t in parts:
            k = t.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(t)
        return out

    def _get_tags_for_products(self, product_ids: List[int]) -> Dict[int, List[str]]:
        """Read current tags per product (CSV in products.tags)."""
        if not product_ids:
            return {}
        q = ",".join("?" for _ in product_ids)
        rows = self.db.conn.execute(
            f"SELECT id, tags FROM products WHERE id IN ({q})",
            tuple(product_ids),
        ).fetchall()

        out: Dict[int, List[str]] = {}
        for r in rows:
            pid = int(r[0])
            csv = str(r[1] or "")
            parts = [t.strip() for t in csv.split(",") if t.strip()]
            # keep original casing but dedupe insensitive
            norm_seen = set()
            cleaned: List[str] = []
            for t in parts:
                k = t.lower()
                if k in norm_seen:
                    continue
                norm_seen.add(k)
                cleaned.append(t)
            out[pid] = cleaned
        return out

    def _write_tags_for_products(self, new_tags_by_pid: Dict[int, List[str]]) -> int:
        """DB-first write: update products.tags + mark changed for tags."""
        if not new_tags_by_pid:
            return 0

        changed = 0
        try:
            self.db.conn.execute("BEGIN")
            for pid, tags_list in new_tags_by_pid.items():
                csv = ",".join(tags_list)
                self.db.conn.execute(
                    "UPDATE products SET tags=?, updated_at=datetime('now') WHERE id=?",
                    (csv, int(pid)),
                )
                # mark changed flags (this commits; but OK inside txn—sqlite allows it; if you prefer, remove commit inside mark_cell_changed)
                self.db.mark_cell_changed(int(pid), "tags")
                changed += 1
            self.db.conn.commit()
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            raise

        return changed

    def _find_visible_column_index(self, name: str) -> int | None:
        try:
            cols = self.model.get_visible_columns()
            return cols.index(name) if name in cols else None
        except Exception:
            return None

    def _adjust_override_column_width(self) -> None:
        idx = self._find_visible_column_index("override")
        if idx is None:
            return
        try:
            self.table.setColumnWidth(int(idx), 92)
        except Exception:
            pass

    def open_bulk_tags_dialog(self) -> None:
        from myshopmadeeasy.ui.bulk_tags_dialog import BulkTagsDialog

        product_ids = self._selected_product_ids()
        if not product_ids:
            self._toast("Geen selectie: selecteer eerst één of meer producten.")
            return
        dlg = BulkTagsDialog(self.db, product_ids, self)
        dlg.exec()
        # Always refresh after dialog closes (accepted or closed)
        self._apply_effective_filters()
        self.apply_grid_layout()

    def open_collections_dialog(self) -> None:
        """Open collections overview."""
        try:
            from myshopmadeeasy.ui.collections_dialog import CollectionsDialog

            dlg = CollectionsDialog(self.client, self.db, self, thumb_ns=self._thumb_ns)
            dlg.exec()
        except Exception as e:
            try:
                QMessageBox.warning(self, "Collections", str(e))
            except Exception:
                pass

    def open_make_collection_dialog(self) -> None:
        if self.client is None:
            QMessageBox.information(
                self,
                "Make collection",
                "Shopify is not configured for this browser.",
            )
            return

        selected_gids = self.get_selected_product_gids_total()
        visible_gids = sorted(self._visible_gids_from_current_view())
        if not selected_gids and not visible_gids:
            QMessageBox.information(
                self,
                "Make collection",
                "There are no Shopify-backed products available in the current view.",
            )
            return

        try:
            from myshopmadeeasy.ui.create_collection_from_products_dialog import (
                CreateCollectionFromProductsDialog,
            )

            dlg = CreateCollectionFromProductsDialog(
                db=self.db,
                selected_product_gids=selected_gids,
                visible_product_gids=visible_gids,
                effective_filters=self._current_effective_filters(),
                opened_focus_entries=self._current_opened_focus_entries(),
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            if str(dlg.created_collection_gid or "").strip():
                self.collection_created.emit(str(dlg.created_collection_gid or "").strip())
                self._toast(
                    f"Collection created ({dlg.created_collection_type.title()}).",
                    ms=2500,
                )
        except Exception as e:
            try:
                QMessageBox.warning(self, "Make collection", str(e))
            except Exception:
                pass

    def open_index_manager(self) -> None:
        try:
            from myshopmadeeasy.ui.index_manager_dialog import IndexManagerDialog

            dlg = IndexManagerDialog(self.db, self)
            dlg.exec()
        except Exception as e:
            try:
                QMessageBox.warning(self, "Indexes", str(e))
            except Exception:
                pass

    def open_metaobjects_dialog(self) -> None:
        try:
            summary = self.db.rebuild_metaobject_reference_index()
            try:
                print(
                    json.dumps(
                        {
                            "event": "metaobjects_rebuild",
                            "metaobjects": summary.get("metaobjects"),
                            "references": summary.get("references"),
                        }
                    )
                )
            except Exception:
                pass
        except Exception:
            summary = None

        try:
            from myshopmadeeasy.ui.metaobjects_dialog import MetaobjectsDialog

            dlg = MetaobjectsDialog(self.db, self.client, self)
            dlg.exec()
        except Exception as e:
            try:
                QMessageBox.warning(self, "Metaobjects", str(e))
            except Exception:
                pass

    def _bulk_tags_add(self) -> None:
        pids = self._selected_product_ids()
        if not pids:
            self._toast("Geen selectie: selecteer eerst producten.")
            return

        raw, ok = QInputDialog.getMultiLineText(
            self,
            "Add tag(s)",
            "Tags (comma/newline separated):",
            "",
        )
        if not ok:
            return

        tags_to_add = self._parse_tags_input(raw)
        if not tags_to_add:
            self._toast("Geen tags ingevoerd.")
            return

        current = self._get_tags_for_products(pids)

        # preview counts
        adds = 0
        already = 0
        new_map: Dict[int, List[str]] = {}

        add_lc = {t.lower(): t for t in tags_to_add}  # prefer user casing
        for pid in pids:
            existing = current.get(pid, [])
            existing_lc = {t.lower() for t in existing}
            to_add_here = [add_lc[k] for k in add_lc.keys() if k not in existing_lc]
            if not to_add_here:
                already += 1
                new_map[pid] = existing
                continue
            adds += 1
            new_map[pid] = existing + to_add_here

        msg = (
            f"Add tag(s): {', '.join(tags_to_add)}\n\n"
            f"Selected products: {len(pids)}\n"
            f"Will add to: {adds}\n"
            f"Already had all tags: {already}\n\n"
            "DB-first: changes are stored locally. Use 'Upload changes' to push to Shopify.\n\n"
            "Proceed?"
        )
        if (
            QMessageBox.question(
                self,
                "Confirm",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        if not self._warn_if_rule_matches_selection("edit", pids):
            return

        try:
            changed = self._write_tags_for_products(new_map)
        except Exception as e:
            QMessageBox.critical(self, "Add tag(s)", str(e))
            return

        self._apply_effective_filters()
        self.apply_grid_layout()

        self._toast(f"Tags bijgewerkt voor {changed} product(en).")

    def _bulk_tags_remove(self) -> None:
        pids = self._selected_product_ids()
        if not pids:
            self._toast("Geen selectie: selecteer eerst producten.")
            return

        raw, ok = QInputDialog.getMultiLineText(
            self,
            "Remove tag(s)",
            "Tags to remove (comma/newline separated):",
            "",
        )
        if not ok:
            return

        tags_to_remove = self._parse_tags_input(raw)
        if not tags_to_remove:
            self._toast("Geen tags ingevoerd.")
            return

        rm = {t.lower() for t in tags_to_remove}
        current = self._get_tags_for_products(pids)

        affected = 0
        unaffected = 0
        new_map: Dict[int, List[str]] = {}

        for pid in pids:
            existing = current.get(pid, [])
            filtered = [t for t in existing if t.lower() not in rm]
            if filtered == existing:
                unaffected += 1
            else:
                affected += 1
            new_map[pid] = filtered

        msg = (
            f"Remove tag(s): {', '.join(tags_to_remove)}\n\n"
            f"Selected products: {len(pids)}\n"
            f"Will change: {affected}\n"
            f"No changes needed: {unaffected}\n\n"
            "DB-first. Proceed?"
        )
        if (
            QMessageBox.question(
                self,
                "Confirm",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        if not self._warn_if_rule_matches_selection("edit", pids):
            return

        try:
            changed = self._write_tags_for_products(new_map)
        except Exception as e:
            QMessageBox.critical(self, "Remove tag(s)", str(e))
            return

        self._apply_effective_filters()
        self.apply_grid_layout()

        self._toast(f"Tags bijgewerkt voor {changed} product(en).")

    def _bulk_tags_replace(self) -> None:
        pids = self._selected_product_ids()
        if not pids:
            self._toast("Geen selectie: selecteer eerst producten.")
            return

        old_raw, ok = QInputDialog.getMultiLineText(
            self,
            "Replace tags",
            "Old tag(s) to replace (comma/newline separated):",
            "",
        )
        if not ok:
            return
        new_raw, ok2 = QInputDialog.getMultiLineText(
            self,
            "Replace tags",
            "New tag(s) to add (comma/newline separated):",
            "",
        )
        if not ok2:
            return

        old_tags = self._parse_tags_input(old_raw)
        new_tags = self._parse_tags_input(new_raw)
        if not old_tags or not new_tags:
            self._toast("Vul zowel old als new tags in.")
            return

        old_set = {t.lower() for t in old_tags}
        new_lc = {t.lower(): t for t in new_tags}

        current = self._get_tags_for_products(pids)
        changed_products = 0
        new_map: Dict[int, List[str]] = {}

        for pid in pids:
            existing = current.get(pid, [])
            existing_lc = [t.lower() for t in existing]

            # remove old
            kept = [t for t in existing if t.lower() not in old_set]
            kept_lc = {t.lower() for t in kept}

            # add new
            to_add = [new_lc[k] for k in new_lc.keys() if k not in kept_lc]
            updated = kept + to_add

            if updated_lc := [t.lower() for t in updated]:
                pass

            if [t.lower() for t in updated] != existing_lc:
                changed_products += 1

            new_map[pid] = updated

        msg = (
            f"Replace tags:\n"
            f"  remove: {', '.join(old_tags)}\n"
            f"  add:    {', '.join(new_tags)}\n\n"
            f"Selected products: {len(pids)}\n"
            f"Will change: {changed_products}\n\n"
            "DB-first. Proceed?"
        )
        if (
            QMessageBox.question(
                self,
                "Confirm",
                msg,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return

        if not self._warn_if_rule_matches_selection("edit", pids):
            return

        try:
            changed = self._write_tags_for_products(new_map)
        except Exception as e:
            QMessageBox.critical(self, "Replace tags", str(e))
            return

        self._apply_effective_filters()
        self.apply_grid_layout()

        self._toast(f"Tags bijgewerkt voor {changed} product(en).")

    # ---------------- context menu for table and grid ----------------
    def _open_table_context_menu(self, pos) -> None:
        if not self._selected_product_ids():
            return

        menu = QMenu(self)

        act_mf = menu.addAction("Manage metafields (add, remove, edit)…")
        act_mf.triggered.connect(self.open_bulk_metafields_dialog)

        act_tags = menu.addAction("Manage tags (add, remove, rename)…")
        act_tags.triggered.connect(self.open_bulk_tags_dialog)

        act_opts = menu.addAction("Manage options (bulk)…")
        act_opts.triggered.connect(self.open_bulk_options_dialog)

        menu.addSeparator()
        act_del = menu.addAction("Delete selected products…")
        act_del.triggered.connect(self._bulk_delete_selected_products_db)
        act_undel = menu.addAction("Unmark for deletion")
        act_undel.setEnabled(
            self._safe_count_pending_delete_for_ids(self._selected_product_ids()) > 0
        )
        act_undel.triggered.connect(self._unmark_selected_products_deleted_db)

        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _open_grid_context_menu(self, pos) -> None:
        if not self._selected_product_ids():
            return

        menu = QMenu(self)

        act_mf = menu.addAction("Manage metafields (add, remove, edit)…")
        act_mf.triggered.connect(self.open_bulk_metafields_dialog)

        act_tags = menu.addAction("Manage tags (add, remove, rename)…")
        act_tags.triggered.connect(self.open_bulk_tags_dialog)

        act_opts = menu.addAction("Manage options (bulk)…")
        act_opts.triggered.connect(self.open_bulk_options_dialog)

        menu.addSeparator()
        act_del = menu.addAction("Delete selected products…")
        act_del.triggered.connect(self._bulk_delete_selected_products_db)
        act_undel = menu.addAction("Unmark for deletion")
        act_undel.setEnabled(
            self._safe_count_pending_delete_for_ids(self._selected_product_ids()) > 0
        )
        act_undel.triggered.connect(self._unmark_selected_products_deleted_db)

        menu.exec(self.grid.viewport().mapToGlobal(pos))
