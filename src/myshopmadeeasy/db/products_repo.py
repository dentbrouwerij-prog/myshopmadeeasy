from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple
from myshopmadeeasy.db.query_profiler import QueryProfiler
from myshopmadeeasy.utils.cache_utils import remove_cached_image_urls

if TYPE_CHECKING:
    from myshopmadeeasy.shopify.client import ShopifyClient


SCHEMA_VERSION = 6
APP_ID = "myshopmadeeasy"
APP_VERSION = "0.1.0"  # mag later uit je package version komen
logger = logging.getLogger(__name__)


class IncompatibleDatabaseError(RuntimeError):
    pass


class ShopifyWriteBlocked(RuntimeError):
    pass


def _schema_hash(schema_sql: str) -> str:
    return hashlib.sha256(schema_sql.encode("utf-8")).hexdigest()


def _validate_app_meta(conn: sqlite3.Connection) -> None:
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='app_meta';"
    ).fetchone()
    if not table:
        raise IncompatibleDatabaseError(
            "Dit bestand is geen myshopmadeeasy database (app_meta ontbreekt)."
        )

    row = conn.execute(
        "SELECT app_id, schema_version FROM app_meta WHERE id=1;"
    ).fetchone()
    if not row:
        raise IncompatibleDatabaseError("Database mist app_meta header (id=1).")

    app_id, schema_version = str(row[0]), int(row[1])

    if app_id != APP_ID:
        raise IncompatibleDatabaseError(
            f"Database hoort bij '{app_id}', niet bij '{APP_ID}'."
        )

    # compat: sta oudere DBs toe voor migratie, maar niet te nieuw
    if schema_version > SCHEMA_VERSION:
        raise IncompatibleDatabaseError(
            f"Database schema versie {schema_version} is nieuwer dan deze app ondersteunt ({SCHEMA_VERSION})."
        )



class ProductDatabase:
    """Mirror DB: lossless opslag (raw_json) + genormaliseerde tabellen voor query/edit.

    - Producten worden lossless opgeslagen (raw_json) plus genormaliseerde kolommen voor query/edit.
    - Nested data (variants/images/metafields/options) kan per product worden opgehaald met resume via product_nested_sync.
    - Full reload ondersteunt true mirror (mark-and-sweep) via products.seen.
    """
    SHOP_BINDING_KEYS = {
        "bound_shop_domain": "shop_bound_domain",
        "bound_shop_gid": "shop_bound_gid",
        "bound_myshopify_domain": "shop_bound_myshopify_domain",
        "bound_at": "shop_bound_at",
    }
    SHOP_DATA_TABLES_TO_WIPE = [
        "variant_media",
        "variant_metafields",
        "product_variants",
        "product_media",
        "product_metafields",
        "collection_metafields",
        "collection_media",
        "collection_products_sync",
        "collection_products_cache",
        "collection_membership_ops",
        "metaobject_references",
        "metaobjects",
        "bulk_jobs",
        "product_nested_sync",
        "collections",
        "products",
    ]
    SYNC_STATE_NONE = "none"
    SYNC_STATE_PENDING = "pending"
    SYNC_STATE_PRIORITY = "priority"
    SYNC_STATE_ERROR = "error"
    VALID_SYNC_STATES = {
        SYNC_STATE_NONE,
        SYNC_STATE_PENDING,
        SYNC_STATE_PRIORITY,
        SYNC_STATE_ERROR,
    }

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._query_profiler = QueryProfiler(self.conn, slow_ms_threshold=50.0, max_rows=5000, max_entries=2000)
        self._pending_not_marked_warned: set[tuple[int, str]] = set()
        self._taxonomy_descendants_cache: Dict[str, set[str]] = {}
        self.ensure_product_index_registry()

    def close(self) -> None:
        self.conn.close()

    @property
    def query_profiler(self) -> QueryProfiler:
        return self._query_profiler

    def execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        q = str(sql or "")
        t0 = time.perf_counter()
        cur = self.conn.execute(q, params)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        try:
            rowcount = int(cur.rowcount) if int(cur.rowcount) >= 0 else 0
        except Exception:
            rowcount = 0

        try:
            low = q.lstrip().lower()
            if low.startswith("select") and elapsed_ms >= float(self._query_profiler.slow_ms_threshold):
                self._query_profiler.record(q, elapsed_ms, rowcount)
        except Exception:
            pass
        return cur

    def profiler_note(self, sql: str, elapsed_ms: float, rows: int = 0) -> None:
        try:
            self._query_profiler.record(str(sql or ""), float(elapsed_ms or 0.0), int(rows or 0))
        except Exception:
            pass

    def _product_image_urls_for_ids(self, product_ids: Sequence[int]) -> List[str]:
        ids: List[int] = []
        seen: set[int] = set()
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return []
        q = ",".join("?" for _ in ids)
        try:
            rows = self.conn.execute(
                f"""
                SELECT DISTINCT url
                FROM product_media
                WHERE product_id IN ({q})
                  AND COALESCE(url, '') <> ''
                """,
                tuple(ids),
            ).fetchall()
        except Exception:
            return []
        return [str(row[0] or "").strip() for row in rows if str(row[0] or "").strip()]

    def _invalidate_cached_product_images_by_ids(self, product_ids: Sequence[int]) -> int:
        urls = self._product_image_urls_for_ids(product_ids)
        if not urls:
            return 0
        try:
            return int(remove_cached_image_urls(urls))
        except Exception:
            return 0

    # ---------------- Shopify config ----------------

    def get_shopify_config(self) -> Optional[Dict[str, Any]]:
        row = self.execute("SELECT * FROM shopify_config WHERE id=1;").fetchone()
        return dict(row) if row else None

    def build_shopify_client_from_db(self) -> "ShopifyClient":
        cfg = self.get_shopify_config() or {}
        shop_domain = str(cfg.get("shop_domain") or "").strip()
        token = str(cfg.get("access_token") or "").strip()
        api_version = str(cfg.get("api_version") or "").strip() or "2025-10"
        if not shop_domain or not token:
            raise ShopifyWriteBlocked(
                "Shopify credentials are missing for this database. Open Settings -> Shopify credentials."
            )
        from myshopmadeeasy.shopify.client import ShopifyClient

        return ShopifyClient(
            shop_url=shop_domain,
            admin_token=token,
            api_version=api_version,
        )

    def get_db_shop_domain(self) -> str:
        cfg = self.get_shopify_config() or {}
        return self.normalize_shop_domain(str(cfg.get("shop_domain") or ""))

    @staticmethod
    def normalize_shop_domain(s: str) -> str:
        out = str(s or "").strip().lower()
        if out.startswith("https://"):
            out = out[8:]
        elif out.startswith("http://"):
            out = out[7:]
        out = out.strip().strip("/")
        return out

    def set_db_shop_domain(self, shop_domain: str) -> None:
        cfg = self.get_shopify_config() or {}
        self.set_shopify_config(
            shop_domain=self.normalize_shop_domain(str(shop_domain or "")),
            access_token=str(cfg.get("access_token") or "").strip(),
            api_version=str(cfg.get("api_version") or "").strip() or "2025-10",
            verified_shop_gid=str(cfg.get("verified_shop_gid") or "").strip() or None,
            verified_myshopify_domain=str(cfg.get("verified_myshopify_domain") or "").strip() or None,
            verified_at=str(cfg.get("verified_at") or "").strip() or None,
            commit=True,
        )

    def fetch_token_shop_domain(self, client: "ShopifyClient") -> str:
        try:
            identity = client.get_shop_identity()
        except Exception as e:
            raise ShopifyWriteBlocked(
                "Could not validate shop domain for this token. Check your Admin token and network access."
            ) from e
        token_shop = self._norm_domain(str(identity.get("myshopify_domain") or ""))
        if not token_shop:
            token_shop = self._norm_domain(str(identity.get("primary_domain") or ""))
        return token_shop

    def assert_db_shop_matches_token_shop(self, client: "ShopifyClient") -> str:
        db_shop = self.get_db_shop_domain()
        try:
            identity = client.get_shop_identity()
        except Exception as e:
            raise ShopifyWriteBlocked(
                "Could not validate shop domain for this token. Check your Admin token and network access."
            ) from e

        token_shop = self.normalize_shop_domain(str(identity.get("myshopify_domain") or ""))
        if not token_shop:
            token_shop = self.normalize_shop_domain(str(identity.get("primary_domain") or ""))
        if not token_shop:
            raise ShopifyWriteBlocked(
                "Could not validate shop domain for this token. Check your Admin token and network access."
            )
        token_gid = self.normalize_shop_domain(str(identity.get("shop_gid") or ""))
        primary_shop = self.normalize_shop_domain(str(identity.get("primary_domain") or ""))

        cfg = self.get_shopify_config() or {}
        verified_shop = self.normalize_shop_domain(
            str(cfg.get("verified_myshopify_domain") or "")
        )
        verified_gid = self.normalize_shop_domain(str(cfg.get("verified_shop_gid") or ""))
        binding = self.get_shop_binding() or {}
        bound_myshop = self.normalize_shop_domain(
            str(binding.get("bound_myshopify_domain") or "")
        )
        bound_gid = self.normalize_shop_domain(str(binding.get("bound_shop_gid") or ""))

        if not db_shop:
            self.set_db_shop_domain(token_shop)
            db_shop = token_shop
        elif db_shop != token_shop:
            trusted_same_shop = bool(
                (token_gid and (token_gid == verified_gid or token_gid == bound_gid))
                or (token_shop and (token_shop == verified_shop or token_shop == bound_myshop))
                or (primary_shop and db_shop == primary_shop)
            )
            if trusted_same_shop:
                self.set_db_shop_domain(token_shop)
                db_shop = token_shop
                try:
                    if binding:
                        self.set_shop_binding(
                            token_shop,
                            token_gid or str(binding.get("bound_shop_gid") or ""),
                            token_shop,
                            force=True,
                            commit=True,
                        )
                except Exception:
                    pass
            else:
                raise ShopifyWriteBlocked(
                    f"Shop mismatch: This token belongs to '{token_shop}' but this database is bound to '{db_shop}'. "
                    "To prevent cross-store writes, the operation was blocked. "
                    "Open Settings -> Shopify credentials and fix the domain/token, or create a new database for the other store."
                )

        if db_shop != token_shop:
            raise ShopifyWriteBlocked(
                f"Shop mismatch: This token belongs to '{token_shop}' but this database is bound to '{db_shop}'. "
                "To prevent cross-store writes, the operation was blocked. "
                "Open Settings -> Shopify credentials and fix the domain/token, or create a new database for the other store."
            )

        try:
            self.set_verified_shop_identity(
                shop_gid=str(identity.get("shop_gid") or "").strip(),
                myshopify_domain=token_shop,
                commit=True,
            )
        except Exception:
            pass
        return token_shop

    def ensure_db_bound_to_token_shop(self, client: "ShopifyClient") -> str:
        token_shop = self.assert_db_shop_matches_token_shop(client)
        expected_shop = self.get_db_shop_domain() or token_shop
        try:
            client.bind_expected_shop_domain(expected_shop)
        except Exception:
            pass
        return token_shop

    def set_shopify_config(
        self,
        *,
        shop_domain: str,
        access_token: str,
        api_version: str,
        verified_shop_gid: Optional[str] = None,
        verified_myshopify_domain: Optional[str] = None,
        verified_at: Optional[str] = None,
        commit: bool = True,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO shopify_config (
              id,
              shop_domain,
              access_token,
              api_version,
              verified_shop_gid,
              verified_myshopify_domain,
              verified_at,
              updated_at
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              shop_domain=excluded.shop_domain,
              access_token=excluded.access_token,
              api_version=excluded.api_version,
              verified_shop_gid=COALESCE(excluded.verified_shop_gid, shopify_config.verified_shop_gid),
              verified_myshopify_domain=COALESCE(excluded.verified_myshopify_domain, shopify_config.verified_myshopify_domain),
              verified_at=COALESCE(excluded.verified_at, shopify_config.verified_at),
              updated_at=excluded.updated_at;
            """,
            (
                shop_domain,
                access_token,
                api_version,
                verified_shop_gid,
                verified_myshopify_domain,
                verified_at,
                _utc_now(),
            ),
        )
        if commit:
            self.conn.commit()

    def _ensure_app_meta_binding_support(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_meta (
              id INTEGER PRIMARY KEY,
              app_id TEXT NOT NULL,
              schema_version INTEGER NOT NULL,
              meta_key TEXT,
              meta_value TEXT,
              created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
              updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
            )
            """
        )
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(app_meta);").fetchall()}
        if "meta_key" not in cols:
            self.conn.execute("ALTER TABLE app_meta ADD COLUMN meta_key TEXT;")
        if "meta_value" not in cols:
            self.conn.execute("ALTER TABLE app_meta ADD COLUMN meta_value TEXT;")
        self.conn.execute("DROP INDEX IF EXISTS uidx_app_meta_meta_key;")
        self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uidx_app_meta_meta_key ON app_meta(meta_key);")
        row = self.conn.execute("SELECT id FROM app_meta WHERE id=1 LIMIT 1;").fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO app_meta (id, app_id, schema_version, updated_at) VALUES (1, ?, ?, ?)",
                (APP_ID, 1, _utc_now()),
            )

    def _app_meta_header(self) -> tuple[str, int]:
        row = self.conn.execute(
            "SELECT app_id, schema_version FROM app_meta WHERE id=1 LIMIT 1;"
        ).fetchone()
        if row:
            try:
                return str(row[0] or APP_ID), int(row[1] or 1)
            except Exception:
                return APP_ID, 1
        return APP_ID, 1

    def _get_app_meta_value(self, key: str) -> str:
        row = self.conn.execute(
            "SELECT meta_value FROM app_meta WHERE meta_key=? LIMIT 1",
            (str(key or "").strip(),),
        ).fetchone()
        return str((row[0] if row else "") or "").strip()

    def _upsert_app_meta_value(self, key: str, value: str) -> None:
        app_id, schema_version = self._app_meta_header()
        self.conn.execute(
            """
            INSERT INTO app_meta (app_id, schema_version, meta_key, meta_value, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(meta_key) DO UPDATE SET
              meta_value=excluded.meta_value,
              updated_at=excluded.updated_at;
            """,
            (app_id, int(schema_version), str(key or "").strip(), str(value or "").strip(), _utc_now()),
        )

    @staticmethod
    def _norm_domain(value: Any) -> str:
        return ProductDatabase.normalize_shop_domain(str(value or ""))

    def get_shop_binding(self) -> Dict[str, str]:
        self._ensure_app_meta_binding_support()
        out = {
            "bound_shop_domain": self._get_app_meta_value(self.SHOP_BINDING_KEYS["bound_shop_domain"]),
            "bound_shop_gid": self._get_app_meta_value(self.SHOP_BINDING_KEYS["bound_shop_gid"]),
            "bound_myshopify_domain": self._get_app_meta_value(self.SHOP_BINDING_KEYS["bound_myshopify_domain"]),
            "bound_at": self._get_app_meta_value(self.SHOP_BINDING_KEYS["bound_at"]),
        }
        if not any(str(v or "").strip() for v in out.values()):
            return {}
        return out

    def set_shop_binding(
        self,
        bound_shop_domain: str,
        bound_shop_gid: str,
        bound_myshopify_domain: str,
        *,
        force: bool = False,
        commit: bool = True,
    ) -> None:
        self._ensure_app_meta_binding_support()
        current = self.get_shop_binding()
        if current and not force:
            return
        values = {
            self.SHOP_BINDING_KEYS["bound_shop_domain"]: str(bound_shop_domain or "").strip(),
            self.SHOP_BINDING_KEYS["bound_shop_gid"]: str(bound_shop_gid or "").strip(),
            self.SHOP_BINDING_KEYS["bound_myshopify_domain"]: str(bound_myshopify_domain or "").strip(),
            self.SHOP_BINDING_KEYS["bound_at"]: _utc_now(),
        }
        for k, v in values.items():
            self._upsert_app_meta_value(k, v)
        if commit:
            self.conn.commit()

    def clear_shop_binding_and_config(self, *, commit: bool = True) -> None:
        self._ensure_app_meta_binding_support()
        for meta_key in self.SHOP_BINDING_KEYS.values():
            self._upsert_app_meta_value(meta_key, "")
        if self._table_exists("shopify_config"):
            self.conn.execute("DELETE FROM shopify_config WHERE id=1")
        if commit:
            self.conn.commit()

    def set_verified_shop_identity(
        self,
        *,
        shop_gid: str,
        myshopify_domain: str,
        verified_at: Optional[str] = None,
        commit: bool = True,
    ) -> None:
        if not self._table_exists("shopify_config"):
            return
        when = str(verified_at or _utc_now())
        self.conn.execute(
            """
            UPDATE shopify_config
            SET verified_shop_gid=?,
                verified_myshopify_domain=?,
                verified_at=?,
                updated_at=?
            WHERE id=1
            """,
            (str(shop_gid or "").strip(), str(myshopify_domain or "").strip(), when, _utc_now()),
        )
        if commit:
            self.conn.commit()

    def _persist_verified_identity(self, client: "ShopifyClient", *, shop_gid: str, myshopify_domain: str) -> None:
        cfg = self.get_shopify_config() or {}
        self.set_shopify_config(
            shop_domain=str(cfg.get("shop_domain") or getattr(client, "shop_url", "") or "").strip(),
            access_token=str(cfg.get("access_token") or getattr(client, "admin_token", "") or "").strip(),
            api_version=str(cfg.get("api_version") or getattr(client, "api_version", "2025-10") or "2025-10").strip()
            or "2025-10",
            verified_shop_gid=str(shop_gid or "").strip() or None,
            verified_myshopify_domain=str(myshopify_domain or "").strip() or None,
            verified_at=_utc_now(),
            commit=True,
        )

    def count_products(self) -> int:
        if not self._table_exists("products"):
            return 0
        row = self.conn.execute("SELECT COUNT(*) FROM products").fetchone()
        return int(row[0] or 0) if row else 0

    def count_collections(self) -> int:
        if not self._table_exists("collections"):
            return 0
        if self._table_has_column("collections", "deleted"):
            row = self.conn.execute(
                "SELECT COUNT(*) FROM collections WHERE COALESCE(deleted, 0)=0"
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM collections").fetchone()
        return int(row[0] or 0) if row else 0

    def _normalize_sync_state(self, state: str | None) -> str:
        value = str(state or "").strip().lower()
        if value not in self.VALID_SYNC_STATES:
            return self.SYNC_STATE_NONE
        return value

    def _sync_state_scope_meta(self, scope: str) -> tuple[str, str, type]:
        scope_norm = str(scope or "").strip().lower()
        if scope_norm == "products":
            return "products", "id", int
        if scope_norm == "collections":
            return "collections", "shopify_gid", str
        raise ValueError(f"Unsupported sync-state scope: {scope}")

    def _normalize_sync_refs(self, caster: type, refs: Sequence[Any]) -> List[Any]:
        out: List[Any] = []
        seen: set[Any] = set()
        for raw in refs or []:
            try:
                value = caster(raw)
            except Exception:
                continue
            if caster is str:
                value = str(value).strip()
                if not value:
                    continue
            if value in seen:
                continue
            seen.add(value)
            out.append(value)
        return out

    def _set_sync_state_for_refs(self, scope: str, refs: Sequence[Any], state: str) -> int:
        table, id_col, caster = self._sync_state_scope_meta(scope)
        if not self._table_exists(table) or not self._table_has_column(table, "sync_state"):
            return 0
        values = self._normalize_sync_refs(caster, refs)
        if not values:
            return 0
        q = ",".join("?" for _ in values)
        cur = self.conn.execute(
            f"UPDATE {self._quote_ident(table)} "
            f"SET sync_state=?, updated_at=? WHERE {self._quote_ident(id_col)} IN ({q})",
            (self._normalize_sync_state(state), _utc_now(), *values),
        )
        self.conn.commit()
        return int(cur.rowcount or 0)

    def mark_items_pending(self, scope: str, refs: Sequence[Any]) -> int:
        return self._set_sync_state_for_refs(scope, refs, self.SYNC_STATE_PENDING)

    def mark_items_priority(self, scope: str, refs: Sequence[Any]) -> int:
        return self._set_sync_state_for_refs(scope, refs, self.SYNC_STATE_PRIORITY)

    def clear_sync_state(self, scope: str, refs: Sequence[Any]) -> int:
        return self._set_sync_state_for_refs(scope, refs, self.SYNC_STATE_NONE)

    def mark_items_error(self, scope: str, refs: Sequence[Any]) -> int:
        return self._set_sync_state_for_refs(scope, refs, self.SYNC_STATE_ERROR)

    def get_sync_state_counts(self) -> Dict[str, Dict[str, int]]:
        out = {
            "products": {"pending": 0, "priority": 0, "error": 0},
            "collections": {"pending": 0, "priority": 0, "error": 0},
        }
        for scope in ("products", "collections"):
            table, _id_col, _caster = self._sync_state_scope_meta(scope)
            if not self._table_exists(table) or not self._table_has_column(table, "sync_state"):
                continue
            rows = self.conn.execute(
                f"""
                SELECT lower(sync_state) AS sync_state, COUNT(*) AS cnt
                FROM {self._quote_ident(table)}
                WHERE lower(COALESCE(sync_state, 'none')) IN ('pending', 'priority', 'error')
                GROUP BY lower(sync_state)
                """
            ).fetchall()
            for row in rows:
                key = str((row["sync_state"] if isinstance(row, sqlite3.Row) else row[0]) or "").strip().lower()
                cnt = int((row["cnt"] if isinstance(row, sqlite3.Row) else row[1]) or 0)
                if key in out[scope]:
                    out[scope][key] = cnt
        return out

    def get_pending_counts(self) -> Dict[str, int]:
        counts = self.get_sync_state_counts()
        return {
            "products": int(counts["products"]["pending"]),
            "collections": int(counts["collections"]["pending"]),
        }

    def get_priority_counts(self) -> Dict[str, int]:
        counts = self.get_sync_state_counts()
        return {
            "products": int(counts["products"]["priority"]),
            "collections": int(counts["collections"]["priority"]),
        }

    def list_product_ids_by_sync_state(self, state: str) -> List[int]:
        if not self._table_exists("products") or not self._table_has_column("products", "sync_state"):
            return []
        rows = self.conn.execute(
            """
            SELECT id
            FROM products
            WHERE lower(COALESCE(sync_state, 'none'))=?
            ORDER BY id
            """,
            (self._normalize_sync_state(state),),
        ).fetchall()
        out: List[int] = []
        for row in rows:
            try:
                out.append(int(row[0]))
            except Exception:
                continue
        return out

    def list_collection_gids_by_sync_state(self, state: str) -> List[str]:
        if not self._table_exists("collections") or not self._table_has_column("collections", "sync_state"):
            return []
        rows = self.conn.execute(
            """
            SELECT shopify_gid
            FROM collections
            WHERE lower(COALESCE(sync_state, 'none'))=?
              AND COALESCE(shopify_gid, '') <> ''
            ORDER BY id
            """,
            (self._normalize_sync_state(state),),
        ).fetchall()
        out: List[str] = []
        seen: set[str] = set()
        for row in rows:
            gid = str(row[0] or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            out.append(gid)
        return out

    def _list_dynamic_pending_tables(self) -> List[str]:
        rows = self.conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type='table'
              AND (
                name LIKE 'pending_%'
                OR name LIKE '%_pending'
                OR name LIKE '%_pending_%'
              )
            """
        ).fetchall()
        out: List[str] = []
        seen: set[str] = set()
        for r in rows:
            name = str((r["name"] if isinstance(r, sqlite3.Row) else r[0]) or "").strip()
            if not name or name in seen or name == "ui_filters":
                continue
            seen.add(name)
            out.append(name)
        return out

    def count_pending_changes(self) -> int:
        total = 0
        changed_tables = [
            "products",
            "product_metafields",
            "product_media",
            "product_variants",
            "variant_metafields",
            "variant_media",
            "collections",
            "collection_metafields",
            "collection_media",
            "metaobjects",
        ]
        for table in changed_tables:
            if not self._table_exists(table) or not self._table_has_column(table, "changed"):
                continue
            row = self.conn.execute(
                f"SELECT COUNT(*) FROM {self._quote_ident(table)} WHERE changed=1"
            ).fetchone()
            total += int(row[0] or 0) if row else 0

        if self._table_exists("collection_membership_ops"):
            row = self.conn.execute(
                "SELECT COUNT(*) FROM collection_membership_ops WHERE status='new'"
            ).fetchone()
            total += int(row[0] or 0) if row else 0

        for table in self._list_dynamic_pending_tables():
            if table == "collection_membership_ops":
                continue
            row = self.conn.execute(
                f"SELECT COUNT(*) FROM {self._quote_ident(table)}"
            ).fetchone()
            total += int(row[0] or 0) if row else 0
        return total

    def get_local_data_counts(self) -> Dict[str, int]:
        return {
            "products_count": int(self.count_products()),
            "pending_count": int(self.count_pending_changes()),
        }

    def wipe_shop_data(self, *, commit: bool = True, manage_foreign_keys: bool = True) -> None:
        seen: set[str] = set()
        tables: List[str] = []
        for name in list(self.SHOP_DATA_TABLES_TO_WIPE) + self._list_dynamic_pending_tables():
            t = str(name or "").strip()
            if not t or t == "ui_filters" or t in seen:
                continue
            seen.add(t)
            tables.append(t)

        fk_enabled = 1
        if manage_foreign_keys:
            fk_row = self.conn.execute("PRAGMA foreign_keys;").fetchone()
            fk_enabled = int(fk_row[0] or 0) if fk_row else 1
            self.conn.execute("PRAGMA foreign_keys = OFF;")
        started_tx = False
        try:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN")
                started_tx = True
            for table in tables:
                if not self._table_exists(table):
                    continue
                self.conn.execute(f"DELETE FROM {self._quote_ident(table)}")
            if started_tx:
                self.conn.execute("COMMIT")
        except Exception:
            if started_tx:
                self.conn.execute("ROLLBACK")
            raise
        finally:
            if manage_foreign_keys:
                self.conn.execute(f"PRAGMA foreign_keys = {1 if fk_enabled else 0};")

        if commit:
            self.conn.commit()

    def rebind_shop_with_wipe(
        self,
        *,
        shop_domain: str,
        access_token: str,
        api_version: str,
        shop_gid: str,
        myshopify_domain: str,
    ) -> None:
        fk_row = self.conn.execute("PRAGMA foreign_keys;").fetchone()
        fk_enabled = int(fk_row[0] or 0) if fk_row else 1
        self.conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            self.conn.execute("BEGIN")
            self.wipe_shop_data(commit=False, manage_foreign_keys=False)
            verified_at = _utc_now()
            self.set_shopify_config(
                shop_domain=str(shop_domain or "").strip(),
                access_token=str(access_token or "").strip(),
                api_version=str(api_version or "").strip(),
                verified_shop_gid=str(shop_gid or "").strip(),
                verified_myshopify_domain=str(myshopify_domain or "").strip(),
                verified_at=verified_at,
                commit=False,
            )
            self.set_shop_binding(
                str(shop_domain or "").strip(),
                str(shop_gid or "").strip(),
                str(myshopify_domain or "").strip(),
                force=True,
                commit=False,
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise
        finally:
            self.conn.execute(f"PRAGMA foreign_keys = {1 if fk_enabled else 0};")
        self.conn.commit()

    def assert_shop_binding_matches_credentials(self, client: "ShopifyClient") -> None:
        if client is None:
            raise RuntimeError("Shopify client is not configured.")

        binding = self.get_shop_binding()
        counts = self.get_local_data_counts()
        products_count = int(counts.get("products_count") or 0)
        pending_count = int(counts.get("pending_count") or 0)

        if not binding:
            if products_count == 0 and pending_count == 0:
                identity = client.get_shop_identity()
                current_gid = str(identity.get("shop_gid") or "").strip()
                current_myshop = str(identity.get("myshopify_domain") or "").strip()
                cfg = self.get_shopify_config() or {}
                configured_domain = str(cfg.get("shop_domain") or "").strip()
                self.set_shop_binding(
                    configured_domain or current_myshop,
                    current_gid,
                    current_myshop,
                    force=False,
                    commit=True,
                )
                self._persist_verified_identity(
                    client,
                    shop_gid=current_gid,
                    myshopify_domain=current_myshop,
                )
                return
            raise RuntimeError(
                "This database contains data but is not bound to a shop. Open Settings and use Rebind (wipe) or create a new DB."
            )

        identity = client.get_shop_identity()
        current_gid = str(identity.get("shop_gid") or "").strip()
        current_myshop = str(identity.get("myshopify_domain") or "").strip()
        current_shop_url = str(getattr(client, "shop_url", "") or "").strip()

        bound_domain = str(binding.get("bound_shop_domain") or "").strip()
        bound_gid = str(binding.get("bound_shop_gid") or "").strip()
        bound_myshop = str(binding.get("bound_myshopify_domain") or "").strip()

        gid_matches = bool(bound_gid and current_gid and self._norm_domain(bound_gid) == self._norm_domain(current_gid))
        myshop_matches = bool(
            bound_myshop and current_myshop and self._norm_domain(bound_myshop) == self._norm_domain(current_myshop)
        )
        domain_matches = bool(
            bound_domain
            and (
                self._norm_domain(bound_domain) == self._norm_domain(current_myshop)
                or self._norm_domain(bound_domain) == self._norm_domain(current_shop_url)
            )
        )

        if not (gid_matches or myshop_matches or domain_matches):
            bound_display = bound_domain or bound_myshop or bound_gid or "(unknown bound shop)"
            current_display = current_myshop or current_shop_url or current_gid or "(unknown current shop)"
            raise RuntimeError(
                f"Shop mismatch: DB is bound to {bound_display}, but credentials belong to {current_display}. "
                "Use a different database or use Advanced Rebind (wipe)."
            )

        self._persist_verified_identity(
            client,
            shop_gid=current_gid,
            myshopify_domain=current_myshop,
        )

    def get_visible_product_columns(self) -> Optional[List[str]]:
        row = self.execute(
            "SELECT visible_product_columns FROM app_meta WHERE id=1;"
        ).fetchone()
        if not row:
            return None
        raw = row[0]
        if not raw:
            return None
        try:
            return json.loads(raw)
        except Exception:
            return None

    def set_visible_product_columns(self, columns: List[str]) -> None:
        self.conn.execute(
            "UPDATE app_meta SET visible_product_columns=? WHERE id=1;",
            (json.dumps(columns),),
        )
        self.conn.commit()

    # ---------------- UI saved filters ----------------

    def list_ui_filters(self, scope: str) -> List[Dict[str, Any]]:
        rows = self.execute(
            """
            SELECT id, scope, name, definition_json, is_enabled, is_warn_enabled, sort_order, updated_at
            FROM ui_filters
            WHERE scope=?
            ORDER BY sort_order ASC, name ASC, id ASC
            """,
            (scope,),
        ).fetchall()
        return [dict(r) for r in rows]

    def ensure_default_ui_filters(self) -> None:
        try:
            row = self.conn.execute(
                "SELECT COUNT(1) FROM ui_filters WHERE scope=?",
                ("products",),
            ).fetchone()
            if row and int(row[0] or 0) > 0:
                return
        except Exception:
            return

        def _definition_json(column: str, op: str, value: str) -> str:
            payload = {
                "schema_version": 1,
                "clauses": [
                    {
                        "column": column,
                        "op": op,
                        "value": value,
                        "case_sensitive": False,
                    }
                ],
            }
            return json.dumps(payload, ensure_ascii=False)

        defaults = [
            (
                "App-managed products",
                "body_html",
                "contains",
                "do not delete",
            ),
            (
                "App-managed products (product_type: hidden)",
                "product_type",
                "contains",
                "hidden",
            ),
            (
                "App-managed products (product_type: option)",
                "product_type",
                "contains",
                "option",
            ),
        ]

        now = _utc_now()
        cur = self.conn.cursor()
        for sort_order, (name, column, op, value) in enumerate(defaults, start=1):
            cur.execute(
                """
                INSERT INTO ui_filters (scope, name, definition_json, is_enabled, sort_order, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("products", name, _definition_json(column, op, value), 0, sort_order, now),
            )
        self.conn.commit()

    def upsert_ui_filter(
        self,
        *,
        scope: str,
        name: str,
        definition_json: str,
        is_enabled: bool,
        is_warn_enabled: bool = False,
        sort_order: int = 0,
    ) -> int:
        now = _utc_now()
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO ui_filters (scope, name, definition_json, is_enabled, is_warn_enabled, sort_order, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope, name) DO UPDATE SET
              definition_json=excluded.definition_json,
              is_enabled=excluded.is_enabled,
              is_warn_enabled=excluded.is_warn_enabled,
              sort_order=excluded.sort_order,
              updated_at=excluded.updated_at;
            """,
            (
                scope,
                name,
                definition_json,
                1 if is_enabled else 0,
                1 if is_warn_enabled else 0,
                int(sort_order),
                now,
            ),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT id FROM ui_filters WHERE scope=? AND name=? LIMIT 1",
            (scope, name),
        ).fetchone()
        return int(row[0]) if row else int(cur.lastrowid)

    def set_ui_filter_enabled(self, filter_id: int, enabled: bool) -> None:
        self.conn.execute(
            "UPDATE ui_filters SET is_enabled=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, _utc_now(), int(filter_id)),
        )
        self.conn.commit()

    # ---------------- metaobjects ----------------

    def _table_exists(self, name: str) -> bool:
        try:
            row = self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1;",
                (name,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    def _quote_ident(self, name: str) -> str:
        return '"' + str(name or "").replace('"', '""') + '"'

    def _table_columns(self, table: str) -> List[str]:
        t = str(table or "").strip()
        if not t or not self._table_exists(t):
            return []
        try:
            rows = self.conn.execute(f"PRAGMA table_info({self._quote_ident(t)})").fetchall()
        except Exception:
            return []
        out: List[str] = []
        for r in rows:
            try:
                out.append(str(r[1]))
            except Exception:
                continue
        return out

    def _table_has_column(self, table: str, column: str) -> bool:
        col = str(column or "").strip()
        if not col:
            return False
        return col in set(self._table_columns(table))

    # ---------------- managed products indexes ----------------

    def _validate_products_index_column(self, column: str) -> str:
        col = str(column or "").strip()
        if not col:
            raise ValueError("column is required")
        if (not col.replace("_", "").isalnum()) or col[0].isdigit():
            raise ValueError(f"invalid column name: {col}")
        try:
            rows = self.conn.execute("PRAGMA table_info(products)").fetchall()
            available = {str(r[1]) for r in rows}
        except Exception:
            available = set()
        if col not in available:
            raise ValueError(f"unknown products column: {col}")
        return col

    def ensure_product_index_registry(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS product_indexes (
                column_name TEXT PRIMARY KEY,
                index_name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT,
                updated_at TEXT
            )
            """
        )
        self.conn.commit()

    def ensure_index_exists(self, column: str) -> None:
        col = self._validate_products_index_column(column)
        index_name = f"idx_products_{col}"
        self.conn.execute(f'CREATE INDEX IF NOT EXISTS "{index_name}" ON products("{col}")')
        self.conn.commit()

    def set_index_enabled(self, column: str, enabled: bool) -> None:
        self.ensure_product_index_registry()
        col = self._validate_products_index_column(column)
        index_name = f"idx_products_{col}"
        now_row = self.conn.execute("SELECT datetime('now')").fetchone()
        now = str(now_row[0]) if now_row else _utc_now()
        self.conn.execute(
            """
            INSERT INTO product_indexes (column_name, index_name, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(column_name) DO UPDATE SET
                enabled=excluded.enabled,
                updated_at=excluded.updated_at
            """,
            (col, index_name, 1 if enabled else 0, now, now),
        )
        self.conn.commit()

    def get_product_indexes(self) -> List[Dict[str, Any]]:
        self.ensure_product_index_registry()
        rows = self.conn.execute(
            """
            SELECT column_name, index_name, enabled
            FROM product_indexes
            ORDER BY column_name
            """
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            if isinstance(r, sqlite3.Row):
                out.append(dict(r))
            else:
                out.append(
                    {
                        "column_name": r[0],
                        "index_name": r[1],
                        "enabled": r[2],
                    }
                )
        return out

    def cleanup_disabled_indexes(self) -> None:
        self.ensure_product_index_registry()
        rows = self.conn.execute(
            """
            SELECT column_name, index_name
            FROM product_indexes
            WHERE enabled = 0
            """
        ).fetchall()

        for r in rows:
            idx = str((r["index_name"] if isinstance(r, sqlite3.Row) else r[1]) or "").strip()
            if not idx:
                continue
            if (not idx.replace("_", "").isalnum()) or idx[0].isdigit():
                continue
            self.conn.execute(f'DROP INDEX IF EXISTS "{idx}"')

        self.conn.commit()

    def discover_metaobject_references(self) -> Dict[str, Any]:
        metaobject_gids: set[str] = set()
        reference_rows: List[Dict[str, Any]] = []

        def _normalize_gid(val: Any) -> str | None:
            s = str(val or "").strip().strip('"').strip("'")
            if not s:
                return None
            if "gid://shopify/Metaobject/" not in s:
                return None
            return s

        def _parse_value(value: Any, is_list: bool) -> List[str]:
            raw = str(value or "").strip()
            if not raw:
                return []

            gids: List[str] = []

            def _add(v: Any) -> None:
                gid = _normalize_gid(v)
                if gid:
                    gids.append(gid)

            if is_list or raw.startswith("["):
                if raw.startswith("["):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, list):
                            for item in parsed:
                                _add(item)
                            return gids
                    except Exception:
                        pass
                for part in raw.split(","):
                    _add(part)
                return gids

            # single value
            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        for item in parsed:
                            _add(item)
                        return gids
                except Exception:
                    pass
            if "," in raw:
                for part in raw.split(","):
                    _add(part)
                return gids
            _add(raw)
            return gids

        if self._table_exists("product_metafields") and self._table_exists("products"):
            rows = self.conn.execute(
                """
                SELECT pm.product_id, p.shopify_gid, pm.namespace, pm.key, pm.type, pm.value
                FROM product_metafields pm
                JOIN products p ON p.id = pm.product_id
                WHERE pm.type IN ('metaobject_reference','list.metaobject_reference')
                  AND pm.value LIKE '%gid://shopify/Metaobject/%'
                """
            ).fetchall()
            for r in rows:
                owner_local_id = int(r[0])
                owner_gid = str(r[1] or "")
                namespace = str(r[2] or "")
                key = str(r[3] or "")
                mtype = str(r[4] or "")
                value = r[5]
                if not owner_gid or not namespace or not key:
                    continue
                is_list = mtype == "list.metaobject_reference"
                gids = _parse_value(value, is_list)
                if not gids:
                    continue
                is_list_flag = 1 if (is_list or len(gids) > 1) else 0
                for idx, gid in enumerate(gids, start=1):
                    metaobject_gids.add(gid)
                    reference_rows.append({
                        "owner_type": "product",
                        "owner_gid": owner_gid,
                        "owner_local_id": owner_local_id,
                        "namespace": namespace,
                        "key": key,
                        "is_list": is_list_flag,
                        "position": idx if is_list_flag else None,
                        "metaobject_gid": gid,
                    })

        collection_table = None
        for name in ("collection_metafields", "collections_metafields"):
            if self._table_exists(name):
                collection_table = name
                break

        if collection_table and self._table_exists("collections"):
            cols = {
                str(c["name"]) for c in self.conn.execute(
                    f"PRAGMA table_info({collection_table});"
                ).fetchall()
            }
            owner_col = "collection_id" if "collection_id" in cols else None
            if owner_col:
                rows = self.conn.execute(
                    f"""
                    SELECT cm.{owner_col}, c.shopify_gid, cm.namespace, cm.key, cm.type, cm.value
                    FROM {collection_table} cm
                    JOIN collections c ON c.id = cm.{owner_col}
                    WHERE cm.type IN ('metaobject_reference','list.metaobject_reference')
                      AND cm.value LIKE '%gid://shopify/Metaobject/%'
                    """
                ).fetchall()
                for r in rows:
                    owner_local_id = int(r[0])
                    owner_gid = str(r[1] or "")
                    namespace = str(r[2] or "")
                    key = str(r[3] or "")
                    mtype = str(r[4] or "")
                    value = r[5]
                    if not owner_gid or not namespace or not key:
                        continue
                    is_list = mtype == "list.metaobject_reference"
                    gids = _parse_value(value, is_list)
                    if not gids:
                        continue
                    is_list_flag = 1 if (is_list or len(gids) > 1) else 0
                    for idx, gid in enumerate(gids, start=1):
                        metaobject_gids.add(gid)
                        reference_rows.append({
                            "owner_type": "collection",
                            "owner_gid": owner_gid,
                            "owner_local_id": owner_local_id,
                            "namespace": namespace,
                            "key": key,
                            "is_list": is_list_flag,
                            "position": idx if is_list_flag else None,
                            "metaobject_gid": gid,
                        })

        return {
            "metaobject_gids": metaobject_gids,
            "reference_rows": reference_rows,
        }

    def upsert_metaobjects_stub(self, gids: List[str]) -> int:
        gids = [g for g in gids if g]
        if not gids:
            return 0

        def _chunks(lst: List[str], size: int) -> Iterable[List[str]]:
            for i in range(0, len(lst), size):
                yield lst[i:i + size]

        before = 0
        for chunk in _chunks(gids, 900):
            before += int(
                (self.conn.execute(
                    f"SELECT COUNT(*) FROM metaobjects WHERE shopify_gid IN ({','.join('?' for _ in chunk)})",
                    tuple(chunk),
                ).fetchone() or [0])[0] or 0
            )

        self.conn.executemany(
            "INSERT OR IGNORE INTO metaobjects (shopify_gid) VALUES (?)",
            [(g,) for g in gids],
        )
        self.conn.commit()

        after = 0
        for chunk in _chunks(gids, 900):
            after += int(
                (self.conn.execute(
                    f"SELECT COUNT(*) FROM metaobjects WHERE shopify_gid IN ({','.join('?' for _ in chunk)})",
                    tuple(chunk),
                ).fetchone() or [0])[0] or 0
            )

        return max(0, after - before)

    def replace_metaobject_references(
        self,
        *,
        owner_type: str,
        owner_gid: str,
        namespace: str,
        key: str,
        rows: List[Dict[str, Any]],
    ) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            DELETE FROM metaobject_references
            WHERE owner_type=? AND owner_gid=? AND namespace=? AND key=?;
            """,
            (owner_type, owner_gid, namespace, key),
        )
        if rows:
            cur.executemany(
                """
                INSERT OR IGNORE INTO metaobject_references (
                  owner_type, owner_gid, owner_local_id, namespace, key,
                  is_list, position, metaobject_gid
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        r.get("owner_type"),
                        r.get("owner_gid"),
                        r.get("owner_local_id"),
                        r.get("namespace"),
                        r.get("key"),
                        int(r.get("is_list") or 0),
                        r.get("position"),
                        r.get("metaobject_gid"),
                    )
                    for r in rows
                ],
            )
        self.conn.commit()

    def rebuild_metaobject_reference_index(self) -> Dict[str, Any]:
        data = self.discover_metaobject_references()
        rows = data.get("reference_rows") or []
        metaobject_gids = list(data.get("metaobject_gids") or [])

        owner_types_to_clear: set[str] = set()
        if self._table_exists("product_metafields") and self._table_exists("products"):
            owner_types_to_clear.add("product")
        if (
            self._table_exists("collections")
            and (self._table_exists("collection_metafields") or self._table_exists("collections_metafields"))
        ):
            owner_types_to_clear.add("collection")

        cur = self.conn.cursor()
        for ot in owner_types_to_clear:
            cur.execute("DELETE FROM metaobject_references WHERE owner_type=?;", (ot,))

        if rows:
            cur.executemany(
                """
                INSERT OR IGNORE INTO metaobject_references (
                  owner_type, owner_gid, owner_local_id, namespace, key,
                  is_list, position, metaobject_gid
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        r.get("owner_type"),
                        r.get("owner_gid"),
                        r.get("owner_local_id"),
                        r.get("namespace"),
                        r.get("key"),
                        int(r.get("is_list") or 0),
                        r.get("position"),
                        r.get("metaobject_gid"),
                    )
                    for r in rows
                ],
            )
        self.conn.commit()

        self.upsert_metaobjects_stub(metaobject_gids)

        return {
            "metaobjects": len(metaobject_gids),
            "references": len(rows),
        }

    def rebuild_metaobject_reference_index_for_product(self, product_id: int) -> Dict[str, Any]:
        if not self._table_exists("product_metafields") or not self._table_exists("metaobject_references"):
            return {"metaobjects": 0, "references": 0}

        row = self.conn.execute(
            "SELECT shopify_gid FROM products WHERE id=? LIMIT 1",
            (int(product_id),),
        ).fetchone()
        owner_gid = str(row[0] or "") if row else ""
        if not owner_gid:
            return {"metaobjects": 0, "references": 0}

        def _normalize_gid(val: Any) -> str | None:
            s = str(val or "").strip().strip('"').strip("'")
            if not s:
                return None
            if "gid://shopify/Metaobject/" not in s:
                return None
            return s

        def _parse_value(value: Any, is_list: bool) -> List[str]:
            raw = str(value or "").strip()
            if not raw:
                return []

            gids: List[str] = []

            def _add(v: Any) -> None:
                gid = _normalize_gid(v)
                if gid:
                    gids.append(gid)

            if is_list or raw.startswith("["):
                if raw.startswith("["):
                    try:
                        parsed = json.loads(raw)
                        if isinstance(parsed, list):
                            for item in parsed:
                                _add(item)
                            return gids
                    except Exception:
                        pass
                for part in raw.split(","):
                    _add(part)
                return gids

            if raw.startswith("["):
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        for item in parsed:
                            _add(item)
                        return gids
                except Exception:
                    pass
            if "," in raw:
                for part in raw.split(","):
                    _add(part)
                return gids
            _add(raw)
            return gids

        rows = self.conn.execute(
            """
            SELECT namespace, key, type, value
            FROM product_metafields
            WHERE product_id=?
              AND lower(type) IN ('metaobject_reference','list.metaobject_reference')
            """,
            (int(product_id),),
        ).fetchall()

        reference_rows: List[Dict[str, Any]] = []
        metaobject_gids: set[str] = set()

        for r in rows:
            namespace = str(r[0] or "")
            key = str(r[1] or "")
            mtype = str(r[2] or "")
            value = r[3]
            if not namespace or not key:
                continue
            is_list = mtype.lower() == "list.metaobject_reference"
            gids = _parse_value(value, is_list)
            if not gids:
                continue
            is_list_flag = 1 if (is_list or len(gids) > 1) else 0
            for idx, gid in enumerate(gids, start=1):
                metaobject_gids.add(gid)
                reference_rows.append({
                    "owner_type": "product",
                    "owner_gid": owner_gid,
                    "owner_local_id": int(product_id),
                    "namespace": namespace,
                    "key": key,
                    "is_list": is_list_flag,
                    "position": idx if is_list_flag else None,
                    "metaobject_gid": gid,
                })

        cur = self.conn.cursor()
        cur.execute(
            "DELETE FROM metaobject_references WHERE owner_type='product' AND owner_local_id=?",
            (int(product_id),),
        )
        if reference_rows:
            cur.executemany(
                """
                INSERT OR IGNORE INTO metaobject_references (
                  owner_type, owner_gid, owner_local_id, namespace, key,
                  is_list, position, metaobject_gid
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        r.get("owner_type"),
                        r.get("owner_gid"),
                        r.get("owner_local_id"),
                        r.get("namespace"),
                        r.get("key"),
                        int(r.get("is_list") or 0),
                        r.get("position"),
                        r.get("metaobject_gid"),
                    )
                    for r in reference_rows
                ],
            )
        self.conn.commit()

        self.upsert_metaobjects_stub(list(metaobject_gids))

        return {
            "metaobjects": len(metaobject_gids),
            "references": len(reference_rows),
        }

    def list_collection_metaobject_refs(self, collection_id: int) -> List[Dict[str, Any]]:
        table_name = None
        for candidate in ("collection_metafields", "collections_metafields"):
            if self._table_exists(candidate):
                table_name = candidate
                break
        if not table_name:
            return []

        table_cols = set(self._table_columns(table_name))
        owner_col = "collection_id" if "collection_id" in table_cols else None
        if not owner_col:
            return []

        def _normalize_gid(value: Any) -> str | None:
            gid = str(value or "").strip().strip('"').strip("'")
            if not gid:
                return None
            if "gid://shopify/Metaobject/" not in gid:
                return None
            return gid

        def _parse_gid_list(value_raw: Any, *, treat_as_list: bool) -> List[str]:
            raw = str(value_raw or "").strip()
            if not raw:
                return []

            out: List[str] = []

            def _append(v: Any) -> None:
                gid = _normalize_gid(v)
                if gid:
                    out.append(gid)

            if treat_as_list:
                try:
                    parsed = json.loads(raw)
                except Exception:
                    parsed = None
                if isinstance(parsed, list):
                    for item in parsed:
                        _append(item)
                elif isinstance(parsed, str):
                    _append(parsed)
                else:
                    for part in raw.split(","):
                        _append(part)
            else:
                if raw.startswith("["):
                    try:
                        parsed = json.loads(raw)
                    except Exception:
                        parsed = None
                    if isinstance(parsed, list):
                        for item in parsed:
                            _append(item)
                    else:
                        _append(raw)
                else:
                    _append(raw)

            seen: set[str] = set()
            deduped: List[str] = []
            for gid in out:
                if gid in seen:
                    continue
                seen.add(gid)
                deduped.append(gid)
            return deduped

        rows = self.conn.execute(
            f"""
            SELECT namespace, key, type, value
            FROM {self._quote_ident(table_name)}
            WHERE {self._quote_ident(owner_col)}=?
            ORDER BY namespace, key
            """,
            (int(collection_id),),
        ).fetchall()

        out_rows: List[Dict[str, Any]] = []
        for row in rows:
            namespace = str(row[0] or "").strip()
            key = str(row[1] or "").strip()
            mtype = str(row[2] or "").strip()
            value_raw = row[3]
            if not namespace or not key:
                continue
            mtype_l = mtype.lower()
            if mtype_l not in {"metaobject_reference", "list.metaobject_reference"}:
                continue
            is_list = mtype_l == "list.metaobject_reference"
            gids = _parse_gid_list(value_raw, treat_as_list=is_list)
            out_rows.append(
                {
                    "namespace": namespace,
                    "key": key,
                    "type": mtype,
                    "value_raw": value_raw,
                    "metaobject_gids": gids,
                }
            )
        return out_rows

    def rebuild_metaobject_reference_index_for_collection(self, collection_id: int) -> Dict[str, Any]:
        if not self._table_exists("metaobject_references"):
            return {"metaobjects": 0, "references": 0}

        collection_row = None
        if self._table_exists("collections"):
            collection_row = self.conn.execute(
                "SELECT id, shopify_gid FROM collections WHERE id=? LIMIT 1",
                (int(collection_id),),
            ).fetchone()

        owner_gid = str((collection_row[1] if collection_row else "") or "").strip()
        refs = self.list_collection_metaobject_refs(int(collection_id))

        reference_rows: List[Dict[str, Any]] = []
        metaobject_gids: set[str] = set()
        for slot in refs:
            namespace = str(slot.get("namespace") or "").strip()
            key = str(slot.get("key") or "").strip()
            mtype = str(slot.get("type") or "")
            gids = [str(g or "").strip() for g in (slot.get("metaobject_gids") or []) if str(g or "").strip()]
            if not namespace or not key or not gids:
                continue
            is_list_flag = 1 if (mtype.lower() == "list.metaobject_reference" or len(gids) > 1) else 0
            for idx, gid in enumerate(gids, start=1):
                metaobject_gids.add(gid)
                reference_rows.append(
                    {
                        "owner_type": "collection",
                        "owner_gid": owner_gid,
                        "owner_local_id": int(collection_id),
                        "namespace": namespace,
                        "key": key,
                        "is_list": is_list_flag,
                        "position": idx if is_list_flag else None,
                        "metaobject_gid": gid,
                    }
                )

        cur = self.conn.cursor()
        ref_cols = set(self._table_columns("metaobject_references"))
        if "owner_local_id" in ref_cols:
            cur.execute(
                "DELETE FROM metaobject_references WHERE owner_type='collection' AND owner_local_id=?",
                (int(collection_id),),
            )
        elif owner_gid:
            cur.execute(
                "DELETE FROM metaobject_references WHERE owner_type='collection' AND owner_gid=?",
                (owner_gid,),
            )

        if reference_rows:
            cur.executemany(
                """
                INSERT OR IGNORE INTO metaobject_references (
                  owner_type, owner_gid, owner_local_id, namespace, key,
                  is_list, position, metaobject_gid
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                [
                    (
                        r.get("owner_type"),
                        r.get("owner_gid"),
                        r.get("owner_local_id"),
                        r.get("namespace"),
                        r.get("key"),
                        int(r.get("is_list") or 0),
                        r.get("position"),
                        r.get("metaobject_gid"),
                    )
                    for r in reference_rows
                ],
            )
        self.conn.commit()
        self.upsert_metaobjects_stub(list(metaobject_gids))

        return {
            "metaobjects": int(len(metaobject_gids)),
            "references": int(len(reference_rows)),
        }

    def upsert_collection_metafield(
        self,
        collection_id: int,
        namespace: str,
        key: str,
        mtype: str,
        value: str,
    ) -> None:
        table_name = None
        for candidate in ("collection_metafields", "collections_metafields"):
            if self._table_exists(candidate):
                table_name = candidate
                break
        if not table_name:
            raise RuntimeError("collection_metafields table is missing.")

        ns = str(namespace or "").strip()
        mkey = str(key or "").strip()
        if not ns or not mkey:
            raise ValueError("namespace and key are required.")

        now = _utc_now()
        payload = {
            "namespace": ns,
            "key": mkey,
            "type": str(mtype or ""),
            "value": str(value or ""),
        }
        raw = json.dumps(payload, ensure_ascii=False)
        table_cols = set(self._table_columns(table_name))

        insert_cols = ["collection_id", "namespace", "key", "type", "value"]
        insert_vals: List[Any] = [int(collection_id), ns, mkey, str(mtype or ""), str(value or "")]
        if "raw_json" in table_cols:
            insert_cols.append("raw_json")
            insert_vals.append(raw)
        if "changed" in table_cols:
            insert_cols.append("changed")
            insert_vals.append(1)
        if "changed_columns" in table_cols:
            insert_cols.append("changed_columns")
            insert_vals.append("value")
        if "created_at" in table_cols:
            insert_cols.append("created_at")
            insert_vals.append(now)
        if "updated_at" in table_cols:
            insert_cols.append("updated_at")
            insert_vals.append(now)

        update_parts = ["type=excluded.type", "value=excluded.value"]
        if "raw_json" in table_cols:
            update_parts.append("raw_json=excluded.raw_json")
        if "changed" in table_cols:
            update_parts.append("changed=1")
        if "changed_columns" in table_cols:
            update_parts.append("changed_columns='value'")
        if "updated_at" in table_cols:
            update_parts.append("updated_at=excluded.updated_at")

        qcols = ", ".join(self._quote_ident(c) for c in insert_cols)
        qvals = ", ".join("?" for _ in insert_cols)
        self.conn.execute(
            f"""
            INSERT INTO {self._quote_ident(table_name)} ({qcols})
            VALUES ({qvals})
            ON CONFLICT(collection_id, namespace, key) DO UPDATE SET
              {", ".join(update_parts)};
            """,
            tuple(insert_vals),
        )
        if self._table_exists("collections"):
            try:
                self.mark_collection_changed(int(collection_id), "metafields", commit=False)
            except Exception:
                pass
        self.conn.commit()

    def delete_collection_metafield(self, collection_id: int, namespace: str, key: str) -> None:
        table_name = None
        for candidate in ("collection_metafields", "collections_metafields"):
            if self._table_exists(candidate):
                table_name = candidate
                break
        if not table_name:
            raise RuntimeError("collection_metafields table is missing.")

        self.conn.execute(
            f"""
            DELETE FROM {self._quote_ident(table_name)}
            WHERE collection_id=? AND namespace=? AND key=?
            """,
            (int(collection_id), str(namespace or "").strip(), str(key or "").strip()),
        )
        if self._table_exists("collections"):
            self.mark_collection_changed(int(collection_id), "metafields", commit=False)
        self.conn.commit()

    def list_metaobjects(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
              m.id, m.shopify_gid, m.type, m.handle, m.updated_at_shopify, m.changed,
              COUNT(r.id) AS used_by
            FROM metaobjects m
            LEFT JOIN metaobject_references r ON r.metaobject_gid = m.shopify_gid
            GROUP BY m.id
            ORDER BY COALESCE(m.type,''), COALESCE(m.handle,''), m.id;
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def get_metaobject(self, gid: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM metaobjects WHERE shopify_gid=? LIMIT 1;",
            (gid,),
        ).fetchone()
        return dict(row) if row else None

    def get_metaobject_used_by(self, gid: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT
              r.owner_type, r.owner_gid, r.owner_local_id, r.namespace, r.key, r.position,
              p.title AS owner_title, p.handle AS owner_handle,
              c.title AS collection_title, c.handle AS collection_handle
            FROM metaobject_references r
            LEFT JOIN products p
              ON r.owner_type='product' AND p.id = r.owner_local_id
            LEFT JOIN collections c
              ON r.owner_type='collection' AND c.id = r.owner_local_id
            WHERE r.metaobject_gid=?
            ORDER BY r.owner_type, r.owner_gid, r.namespace, r.key, r.position;
            """,
            (gid,),
        ).fetchall()
        return [dict(r) for r in rows]

    def set_ui_filter_warn_enabled(self, filter_id: int, enabled: bool) -> None:
        self.conn.execute(
            "UPDATE ui_filters SET is_warn_enabled=?, updated_at=? WHERE id=?",
            (1 if enabled else 0, _utc_now(), int(filter_id)),
        )
        self.conn.commit()

    def delete_ui_filter(self, filter_id: int) -> None:
        self.conn.execute("DELETE FROM ui_filters WHERE id=?", (int(filter_id),))
        self.conn.commit()

    from typing import Optional, Dict, Any, List
    import json

    def get_last_bulk_job(self, job_type: str) -> Optional[Dict[str, Any]]:
        row = self.execute(
            """
            SELECT *
            FROM bulk_jobs
            WHERE job_type = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (job_type,),
        ).fetchone()
        return dict(row) if row else None

    def insert_bulk_job(self, job_type: str, *, shop_domain: str = "", bulk_operation_gid: str = "",
                        status: str = "CREATED") -> int:
        now = _utc_now()
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO bulk_jobs (job_type, shop_domain, bulk_operation_gid, status,
                                   started_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (job_type, shop_domain, bulk_operation_gid, status, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_bulk_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return

        # Accept common upstream naming variants, but persist ONLY our canonical columns.
        # Canonical: file_size (integer, bytes)
        if "file_size" not in fields:
            # Shopify BulkOperation uses fileSize; some code may pass file_size_bytes
            if "fileSize" in fields:
                fields["file_size"] = fields.get("fileSize")
            elif "file_size_bytes" in fields:
                fields["file_size"] = fields.get("file_size_bytes")

        if "partial_data_url" not in fields and "partialDataUrl" in fields:
            fields["partial_data_url"] = fields.get("partialDataUrl")

        if "object_count" not in fields and "objectCount" in fields:
            fields["object_count"] = fields.get("objectCount")

        allowed = {
            "bulk_operation_gid", "status", "error_code", "error_message",
            "object_count", "file_size", "url", "partial_data_url",
            "finished_at",
        }

        cols: list[str] = []
        vals: list[Any] = []
        for k, v in fields.items():
            if k in allowed:
                cols.append(f"{k}=?")
                vals.append(v)

        if not cols:
            return

        vals.append(job_id)
        self.conn.execute(
            f"UPDATE bulk_jobs SET {', '.join(cols)} WHERE id=?",
            tuple(vals),
        )
        self.conn.commit()

    def needs_bulk_index_products(self, stale_hours: int = 12) -> bool:
        # completeness check
        row = self.execute(
            """
            SELECT COUNT(*)
            FROM products
            WHERE COALESCE(metafields_index_status,'') != 'ok'
               OR COALESCE(variants_index_status,'') != 'ok'
               OR COALESCE(media_index_status,'') != 'ok'
            """
        ).fetchone()
        not_ok = int(row[0]) if row else 1
        if not_ok > 0:
            return True

        job = self.get_last_bulk_job("products")
        if not job:
            job = self.get_last_bulk_job("products_metafields_variants_media")
        finished_at = (job or {}).get("finished_at")
        return _is_stale(str(finished_at) if finished_at else None, stale_hours)

    def needs_bulk_index_collections(self, stale_hours: int = 12) -> bool:
        row = self.execute("SELECT COUNT(*) FROM collection_products_cache").fetchone()
        cached = int(row[0]) if row else 0
        if cached == 0:
            return True

        job = self.get_last_bulk_job("collections_metadata")
        if not job:
            job = self.get_last_bulk_job("collections_products")
        finished_at = (job or {}).get("finished_at")
        return _is_stale(str(finished_at) if finished_at else None, stale_hours)


    def mark_products_bulk_index_ok(self) -> None:
        now = _utc_now()
        self.conn.execute(
            """
            UPDATE products
            SET metafields_index_status='ok',
                variants_index_status='ok',
                media_index_status='ok',
                metafields_indexed_at=?,
                variants_indexed_at=?,
                media_indexed_at=?
            WHERE seen = 1
            """,
            (now, now, now),
        )
        self.conn.commit()

    def reset_collections_cache(self) -> None:
        self.conn.execute("DELETE FROM collection_products_cache")
        self.conn.execute("DELETE FROM collection_products_sync")
        self.conn.commit()

    def upsert_collection_product(self, collection_gid: str, product_gid: str, title: str = "", handle: str = "",
                                  vendor: str = "", product_type: str = "", status: str = "") -> None:
        self.conn.execute(
            """
            INSERT INTO collection_products_cache (collection_gid, product_gid, title, handle, vendor, product_type,
                                                   status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(collection_gid, product_gid) DO UPDATE SET title=excluded.title,
                                                                   handle=excluded.handle,
                                                                   vendor=excluded.vendor,
                                                                   product_type=excluded.product_type,
                                                                   status=excluded.status;
            """,
            (collection_gid, product_gid, title, handle, vendor, product_type, status),
        )

    def mark_collection_sync_complete(self, collection_gid: str, fetched_count: int,
                                      updated_at: Optional[str] = None) -> None:
        ts = updated_at or _utc_now()
        self.conn.execute(
            """
            INSERT INTO collection_products_sync (collection_gid, end_cursor, has_next_page, fetched_count, updated_at)
            VALUES (?, NULL, 0, ?, ?)
            ON CONFLICT(collection_gid) DO UPDATE SET end_cursor=NULL,
                                                      has_next_page=0,
                                                      fetched_count=excluded.fetched_count,
                                                      updated_at=excluded.updated_at;
            """,
            (collection_gid, int(fetched_count), ts),
        )
        self.conn.commit()

    # ---------------- Read APIs (voor ProductTableModel) ----------------
    def get_products_table_columns(self) -> List[str]:
        rows = self.execute("PRAGMA table_info(products)").fetchall()
        # PRAGMA table_info: (cid, name, type, notnull, dflt_value, pk)
        return [r[1] for r in rows]

    def fetch_products(
        self,
        columns: List[str],
        *,
        where_sql: str = "",
        params: tuple = (),
        limit: int | None = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch products with a dynamic column list.
        - Only allows columns that exist in products table (whitelist).
        - Always includes core columns needed by the UI/model.
        """
        table_cols = set(self.get_products_table_columns())

        core = ["id", "shopify_gid", "title", "changed", "changed_columns", "deleted"]
        requested = [c for c in columns if c in table_cols]

        # ensure core columns present
        select_cols: List[str] = []
        for c in core + requested:
            if c in table_cols and c not in select_cols:
                select_cols.append(c)

        # Always stable order; add a deterministic ORDER BY
        sql = f"SELECT {', '.join(select_cols)} FROM products"
        if where_sql.strip():
            sql += f" WHERE {where_sql}"
        sql += " ORDER BY id DESC"
        if limit is not None:
            try:
                lim = int(limit)
            except Exception:
                lim = 0
            if lim > 0:
                sql += f" LIMIT {lim}"

        rows = self.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def fetch_all_products(self) -> List[Dict[str, Any]]:
        # default minimal set (wordt in de UI vaak overschreven door fetch_products)
        cols = [
            "handle", "title", "body_html", "vendor", "product_type", "status", "tags",
            "seo_title", "seo_description", "template_suffix",
        ]
        return self.fetch_products(cols)

    def get_changed_products(self) -> List[Dict[str, Any]]:
        cols = [
            "handle", "title", "body_html", "vendor", "product_type", "status", "tags",
            "seo_title", "seo_description", "template_suffix",
        ]
        return self.fetch_products(cols, where_sql="changed=1")

    # ---------------- Write APIs (voor ProductTableModel) ----------------

    def update_cell(self, row_id: int, col_name: str, value: Any) -> None:
        if col_name not in {
            "title", "body_html", "vendor", "product_type", "status", "tags",
            "seo_title", "seo_description", "template_suffix",
        }:
            raise ValueError(f"Column not editable via update_cell: {col_name}")

        self.conn.execute(
            f"UPDATE products SET {col_name}=?, updated_at=? WHERE id=?;",
            (value, _utc_now(), row_id),
        )
        self.conn.execute(
            """
            UPDATE products
            SET
              changed=1,
              changed_columns=
                CASE
                  WHEN changed_columns IS NULL OR changed_columns=''
                    THEN ?
                  WHEN instr(',' || changed_columns || ',', ',' || ? || ',') > 0
                    THEN changed_columns
                  ELSE changed_columns || ',' || ?
                END
            WHERE id=?;
            """,
            (col_name, col_name, col_name, row_id),
        )
        self.conn.commit()

        try:
            check = self.conn.execute(
                "SELECT changed, changed_columns FROM products WHERE id=? LIMIT 1",
                (int(row_id),),
            ).fetchone()
            changed_ok = bool(check and int(check[0] or 0) == 1)
            cols_s = str(check[1] or "") if check else ""
            col_ok = str(col_name or "") in [c.strip() for c in cols_s.split(",") if c.strip()]
            if not (changed_ok and col_ok):
                key = (int(row_id), str(col_name))
                if key not in self._pending_not_marked_warned:
                    logger.debug(
                        json.dumps(
                            {
                                "event": "pending_not_marked",
                                "product_id": int(row_id),
                                "col": str(col_name),
                            },
                            ensure_ascii=False,
                        )
                    )
                    self._pending_not_marked_warned.add(key)
        except Exception:
            pass

    def mark_cell_changed(self, row_id: int, col_name: str) -> None:
        self.conn.execute(
            """
            UPDATE products
            SET
              changed=1,
              changed_columns=
                CASE
                  WHEN changed_columns IS NULL OR changed_columns=''
                    THEN ?
                  WHEN instr(',' || changed_columns || ',', ',' || ? || ',') > 0
                    THEN changed_columns
                  ELSE changed_columns || ',' || ?
                END
            WHERE id=?;
            """,
            (col_name, col_name, col_name, row_id),
        )
        self.conn.commit()

    def duplicate_product_local(self, product_id: int) -> int:
        """
        Duplicate one product as a local draft copy.

        - No Shopify writes are performed.
        - Creates a new product with changed=1/changed_columns='create'.
        - Copies related rows when tables exist (metafields/media/variants and
          variant metafields/media), resetting Shopify identity fields.
        """
        src_id = int(product_id)
        if src_id <= 0:
            raise ValueError("Invalid product id.")
        if not self._table_exists("products"):
            raise RuntimeError("products table is missing.")

        def _row_to_map(row: Any, cols: List[str]) -> Dict[str, Any]:
            if row is None:
                return {}
            if isinstance(row, sqlite3.Row):
                out: Dict[str, Any] = {}
                for c in cols:
                    try:
                        out[c] = row[c]
                    except Exception:
                        out[c] = None
                return out
            vals = list(row)
            return {c: (vals[i] if i < len(vals) else None) for i, c in enumerate(cols)}

        def _insert_row(table: str, table_cols: List[str], data: Dict[str, Any]) -> int:
            insert_cols = [c for c in table_cols if c != "id" and c in data]
            if not insert_cols:
                raise RuntimeError(f"No insertable columns for table: {table}")
            q_table = self._quote_ident(table)
            q_cols = ", ".join(self._quote_ident(c) for c in insert_cols)
            q_vals = ", ".join("?" for _ in insert_cols)
            values = tuple(data.get(c) for c in insert_cols)
            cur = self.conn.execute(
                f"INSERT INTO {q_table} ({q_cols}) VALUES ({q_vals})",
                values,
            )
            return int(cur.lastrowid)

        product_cols = self._table_columns("products")
        if not product_cols:
            raise RuntimeError("Could not inspect products columns.")
        q_product_cols = ", ".join(self._quote_ident(c) for c in product_cols)
        src_row_raw = self.conn.execute(
            f"SELECT {q_product_cols} FROM {self._quote_ident('products')} WHERE id=? LIMIT 1",
            (src_id,),
        ).fetchone()
        if not src_row_raw:
            raise ValueError(f"Product id {src_id} does not exist.")
        src_row = _row_to_map(src_row_raw, product_cols)

        original_title = str(src_row.get("title") or "").strip() or "Untitled product"
        new_title = f"{original_title} (Copy)"
        now = _utc_now()

        new_product: Dict[str, Any] = {}
        for col in product_cols:
            if col == "id":
                continue
            new_product[col] = src_row.get(col)
        if "shopify_gid" in product_cols:
            new_product["shopify_gid"] = None
        if "handle" in product_cols:
            new_product["handle"] = None
        if "status" in product_cols:
            new_product["status"] = "DRAFT"
        if "title" in product_cols:
            new_product["title"] = new_title
        if "changed" in product_cols:
            new_product["changed"] = 1
        if "changed_columns" in product_cols:
            new_product["changed_columns"] = "create"
        if "created_at" in product_cols:
            new_product["created_at"] = now
        if "updated_at" in product_cols:
            new_product["updated_at"] = now
        if "seen" in product_cols:
            new_product["seen"] = 1
        if "deleted" in product_cols:
            new_product["deleted"] = 0
        for col in ("created_at_shopify", "updated_at_shopify", "published_at_shopify"):
            if col in product_cols:
                new_product[col] = None

        self.conn.execute("BEGIN")
        try:
            new_product_id = _insert_row("products", product_cols, new_product)

            media_id_map: Dict[int, int] = {}
            variant_id_map: Dict[int, int] = {}

            if self._table_exists("product_metafields"):
                pm_cols = self._table_columns("product_metafields")
                if pm_cols and "product_id" in pm_cols:
                    q_cols = ", ".join(self._quote_ident(c) for c in pm_cols)
                    pm_rows = self.conn.execute(
                        f"SELECT {q_cols} FROM {self._quote_ident('product_metafields')} "
                        "WHERE product_id=? ORDER BY id",
                        (src_id,),
                    ).fetchall()
                    for row_raw in pm_rows:
                        row = _row_to_map(row_raw, pm_cols)
                        rec = {c: row.get(c) for c in pm_cols if c != "id"}
                        rec["product_id"] = new_product_id
                        if "shopify_gid" in pm_cols:
                            rec["shopify_gid"] = None
                        if "changed" in pm_cols:
                            rec["changed"] = 1
                        if "changed_columns" in pm_cols:
                            rec["changed_columns"] = "create"
                        if "created_at" in pm_cols:
                            rec["created_at"] = now
                        if "updated_at" in pm_cols:
                            rec["updated_at"] = now
                        for col in ("created_at_shopify", "updated_at_shopify"):
                            if col in pm_cols:
                                rec[col] = None
                        _insert_row("product_metafields", pm_cols, rec)

            if self._table_exists("product_media"):
                media_cols = self._table_columns("product_media")
                if media_cols and "product_id" in media_cols:
                    q_cols = ", ".join(self._quote_ident(c) for c in media_cols)
                    media_rows = self.conn.execute(
                        f"SELECT {q_cols} FROM {self._quote_ident('product_media')} "
                        "WHERE product_id=? ORDER BY id",
                        (src_id,),
                    ).fetchall()
                    for row_raw in media_rows:
                        row = _row_to_map(row_raw, media_cols)
                        old_media_id = row.get("id")
                        rec = {c: row.get(c) for c in media_cols if c != "id"}
                        rec["product_id"] = new_product_id
                        if "shopify_gid" in media_cols:
                            rec["shopify_gid"] = None
                        if "changed" in media_cols:
                            rec["changed"] = 1
                        if "changed_columns" in media_cols:
                            rec["changed_columns"] = "create"
                        if "created_at" in media_cols:
                            rec["created_at"] = now
                        if "updated_at" in media_cols:
                            rec["updated_at"] = now
                        for col in ("created_at_shopify", "updated_at_shopify"):
                            if col in media_cols:
                                rec[col] = None
                        new_media_id = _insert_row("product_media", media_cols, rec)
                        try:
                            media_id_map[int(old_media_id)] = int(new_media_id)
                        except Exception:
                            pass

            if self._table_exists("product_variants"):
                var_cols = self._table_columns("product_variants")
                if var_cols and "product_id" in var_cols:
                    q_cols = ", ".join(self._quote_ident(c) for c in var_cols)
                    var_rows = self.conn.execute(
                        f"SELECT {q_cols} FROM {self._quote_ident('product_variants')} "
                        "WHERE product_id=? ORDER BY id",
                        (src_id,),
                    ).fetchall()
                    for row_raw in var_rows:
                        row = _row_to_map(row_raw, var_cols)
                        old_variant_id = row.get("id")
                        rec = {c: row.get(c) for c in var_cols if c != "id"}
                        rec["product_id"] = new_product_id
                        if "shopify_gid" in var_cols:
                            rec["shopify_gid"] = None
                        if "inventory_item_gid" in var_cols:
                            rec["inventory_item_gid"] = None
                        if "changed" in var_cols:
                            rec["changed"] = 1
                        if "changed_columns" in var_cols:
                            rec["changed_columns"] = "create"
                        if "sync_state" in var_cols:
                            rec["sync_state"] = "new"
                        if "sync_error" in var_cols:
                            rec["sync_error"] = None
                        if "last_synced_at" in var_cols:
                            rec["last_synced_at"] = None
                        if "image_media_id" in var_cols:
                            try:
                                old_media_ref = int(row.get("image_media_id"))
                            except Exception:
                                old_media_ref = None
                            rec["image_media_id"] = (
                                media_id_map.get(old_media_ref) if old_media_ref else None
                            )
                        if "created_at" in var_cols:
                            rec["created_at"] = now
                        if "updated_at" in var_cols:
                            rec["updated_at"] = now
                        for col in ("created_at_shopify", "updated_at_shopify"):
                            if col in var_cols:
                                rec[col] = None
                        new_variant_id = _insert_row("product_variants", var_cols, rec)
                        try:
                            variant_id_map[int(old_variant_id)] = int(new_variant_id)
                        except Exception:
                            pass

            if self._table_exists("variant_metafields") and variant_id_map:
                vmf_cols = self._table_columns("variant_metafields")
                if vmf_cols and "variant_id" in vmf_cols:
                    q_cols = ", ".join(self._quote_ident(c) for c in vmf_cols)
                    vmf_rows: List[Any]
                    if "product_id" in vmf_cols:
                        vmf_rows = self.conn.execute(
                            f"SELECT {q_cols} FROM {self._quote_ident('variant_metafields')} "
                            "WHERE product_id=? ORDER BY id",
                            (src_id,),
                        ).fetchall()
                    else:
                        old_variant_ids = sorted(variant_id_map.keys())
                        q = ",".join("?" for _ in old_variant_ids)
                        vmf_rows = self.conn.execute(
                            f"SELECT {q_cols} FROM {self._quote_ident('variant_metafields')} "
                            f"WHERE variant_id IN ({q}) ORDER BY id",
                            tuple(old_variant_ids),
                        ).fetchall()
                    for row_raw in vmf_rows:
                        row = _row_to_map(row_raw, vmf_cols)
                        old_variant_id = row.get("variant_id")
                        try:
                            new_variant_id = variant_id_map.get(int(old_variant_id))
                        except Exception:
                            new_variant_id = None
                        if not new_variant_id:
                            continue
                        rec = {c: row.get(c) for c in vmf_cols if c != "id"}
                        rec["variant_id"] = int(new_variant_id)
                        if "product_id" in vmf_cols:
                            rec["product_id"] = new_product_id
                        if "shopify_gid" in vmf_cols:
                            rec["shopify_gid"] = None
                        if "changed" in vmf_cols:
                            rec["changed"] = 1
                        if "changed_columns" in vmf_cols:
                            rec["changed_columns"] = "create"
                        if "created_at" in vmf_cols:
                            rec["created_at"] = now
                        if "updated_at" in vmf_cols:
                            rec["updated_at"] = now
                        for col in ("created_at_shopify", "updated_at_shopify"):
                            if col in vmf_cols:
                                rec[col] = None
                        _insert_row("variant_metafields", vmf_cols, rec)

            if (
                self._table_exists("variant_media")
                and variant_id_map
                and media_id_map
            ):
                vmedia_cols = self._table_columns("variant_media")
                if (
                    vmedia_cols
                    and "variant_id" in vmedia_cols
                    and "media_id" in vmedia_cols
                ):
                    old_variant_ids = sorted(variant_id_map.keys())
                    q_cols = ", ".join(self._quote_ident(c) for c in vmedia_cols)
                    q = ",".join("?" for _ in old_variant_ids)
                    vmedia_rows = self.conn.execute(
                        f"SELECT {q_cols} FROM {self._quote_ident('variant_media')} "
                        f"WHERE variant_id IN ({q}) ORDER BY id",
                        tuple(old_variant_ids),
                    ).fetchall()
                    for row_raw in vmedia_rows:
                        row = _row_to_map(row_raw, vmedia_cols)
                        try:
                            old_variant_id = int(row.get("variant_id"))
                            old_media_id = int(row.get("media_id"))
                        except Exception:
                            continue
                        new_variant_id = variant_id_map.get(old_variant_id)
                        new_media_id = media_id_map.get(old_media_id)
                        if not new_variant_id or not new_media_id:
                            continue
                        rec = {c: row.get(c) for c in vmedia_cols if c != "id"}
                        rec["variant_id"] = int(new_variant_id)
                        rec["media_id"] = int(new_media_id)
                        if "changed" in vmedia_cols:
                            rec["changed"] = 1
                        if "changed_columns" in vmedia_cols:
                            rec["changed_columns"] = "create"
                        if "created_at" in vmedia_cols:
                            rec["created_at"] = now
                        if "updated_at" in vmedia_cols:
                            rec["updated_at"] = now
                        _insert_row("variant_media", vmedia_cols, rec)

            self.conn.commit()
            return int(new_product_id)
        except Exception:
            self.conn.rollback()
            raise

    def create_empty_product_local(self) -> int:
        """
        Create a new empty local product draft row.

        Returns:
            int: newly created local product id.
        """
        if not self._table_exists("products"):
            raise RuntimeError("products table is missing.")

        try:
            rows = self.conn.execute("PRAGMA table_info(products)").fetchall()
        except Exception as exc:
            raise RuntimeError(f"Could not inspect products table: {exc}") from exc

        if not rows:
            raise RuntimeError("products table has no columns.")

        col_info: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            name = str(r[1] or "")
            col_info[name] = {
                "type": str(r[2] or ""),
                "notnull": int(r[3] or 0),
                "default": r[4],
                "pk": int(r[5] or 0),
            }

        now = _utc_now()
        desired: Dict[str, Any] = {
            "shopify_gid": None,
            "handle": None,
            "status": "DRAFT",
            "title": "New product",
            "vendor": "",
            "product_type": "",
            "tags": "",
            "body_html": "",
            "tracks_inventory": 0,
            "changed": 1,
            "changed_columns": "create",
            "seen": 1,
            "deleted": 0,
            "created_at": now,
            "updated_at": now,
            "created_at_shopify": None,
            "updated_at_shopify": None,
            "published_at_shopify": None,
        }

        def _fallback_for_notnull(col_name: str, col_type: str) -> Any:
            key = str(col_name or "").strip().lower()
            typ = str(col_type or "").strip().upper()
            if key in {"tracks_inventory", "changed", "seen"}:
                return 1 if key in {"changed", "seen"} else 0
            if key == "deleted":
                return 0
            if key == "changed_columns":
                return "create"
            if key == "title":
                return "New product"
            if (
                "INT" in typ
                or "REAL" in typ
                or "FLOA" in typ
                or "DOUB" in typ
                or "NUM" in typ
                or "DEC" in typ
                or "BOOL" in typ
            ):
                return 0
            return ""

        cols_to_set: List[str] = []
        values: List[Any] = []
        for col, info in col_info.items():
            if int(info.get("pk") or 0) == 1 and str(col).lower() == "id":
                continue
            if col in desired:
                val = desired[col]
            else:
                val = None
            if val is None and int(info.get("notnull") or 0) == 1 and info.get("default") is None:
                val = _fallback_for_notnull(col, str(info.get("type") or ""))
            if val is None:
                continue
            cols_to_set.append(col)
            values.append(val)

        if not cols_to_set:
            raise RuntimeError("Could not build INSERT for products.")

        q_cols = ", ".join(self._quote_ident(c) for c in cols_to_set)
        q_vals = ", ".join("?" for _ in cols_to_set)

        self.conn.execute("BEGIN")
        try:
            cur = self.conn.execute(
                f"INSERT INTO {self._quote_ident('products')} ({q_cols}) VALUES ({q_vals})",
                tuple(values),
            )
            new_id = int(cur.lastrowid)
            self.conn.commit()
            return new_id
        except Exception:
            self.conn.rollback()
            raise

    def get_product_row(self, product_id: int) -> Dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM products WHERE id=? LIMIT 1",
            (int(product_id),),
        ).fetchone()
        return dict(row) if row else None

    def get_product_by_gid(self, product_gid: str) -> Dict[str, Any] | None:
        gid = str(product_gid or "").strip()
        if not gid:
            return None
        row = self.conn.execute(
            "SELECT * FROM products WHERE shopify_gid=? LIMIT 1",
            (gid,),
        ).fetchone()
        return dict(row) if row else None

    def attach_local_product_to_shopify(
        self,
        product_id: int,
        product_payload: Dict[str, Any],
        *,
        commit: bool = True,
    ) -> None:
        row = dict(product_payload or {})
        gid = str(row.get("id") or row.get("shopify_gid") or "").strip()
        if not gid:
            raise RuntimeError("Missing Shopify product id.")
        now = _utc_now()
        raw_json = json.dumps(row, ensure_ascii=False)
        self.conn.execute(
            """
            UPDATE products
            SET shopify_gid=?,
                handle=COALESCE(?, handle),
                title=COALESCE(?, title),
                status=COALESCE(?, status),
                raw_json=?,
                created_at_shopify=COALESCE(?, created_at_shopify),
                updated_at_shopify=COALESCE(?, updated_at_shopify),
                deleted=0,
                seen=1,
                updated_at=?
            WHERE id=?
            """,
            (
                gid,
                row.get("handle"),
                row.get("title"),
                row.get("status"),
                raw_json,
                row.get("createdAt") or row.get("created_at"),
                row.get("updatedAt") or row.get("updated_at"),
                now,
                int(product_id),
            ),
        )
        if commit:
            self.conn.commit()

    def purge_products_by_ids(self, product_ids: Sequence[int], *, commit: bool = True) -> int:
        ids: List[int] = []
        seen: set[int] = set()
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return 0
        self._invalidate_cached_product_images_by_ids(ids)
        q = ",".join("?" for _ in ids)
        cur = self.conn.execute(
            f"DELETE FROM products WHERE id IN ({q})",
            tuple(ids),
        )
        if commit:
            self.conn.commit()
        return int(cur.rowcount or 0)

    def mark_products_deleted_local(self, product_ids: Sequence[int], *, commit: bool = True) -> Dict[str, int]:
        ids: List[int] = []
        seen: set[int] = set()
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return {"marked_deleted": 0, "removed_local": 0}

        q = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT id, shopify_gid, changed_columns FROM products WHERE id IN ({q})",
            tuple(ids),
        ).fetchall()

        remote_backed: List[int] = []
        local_only: List[int] = []
        next_changed_by_id: Dict[int, str] = {}
        for row in rows:
            pid = int(row[0])
            gid = str(row[1] or "").strip()
            prev = str(row[2] or "")
            if gid:
                remote_backed.append(pid)
                next_changed_by_id[pid] = self._append_changed_column(prev, "delete")
            else:
                local_only.append(pid)

        marked_deleted = 0
        if remote_backed:
            now = _utc_now()
            self.conn.executemany(
                """
                UPDATE products
                SET deleted=1,
                    changed=1,
                    changed_columns=?,
                    updated_at=?
                WHERE id=?
                """,
                [(next_changed_by_id.get(pid, "delete"), now, pid) for pid in remote_backed],
            )
            marked_deleted = len(remote_backed)

        removed_local = 0
        if local_only:
            removed_local = self.purge_products_by_ids(local_only, commit=False)

        if commit:
            self.conn.commit()
        return {"marked_deleted": int(marked_deleted), "removed_local": int(removed_local)}

    def unmark_products_deleted_local(self, product_ids: Sequence[int], *, commit: bool = True) -> Dict[str, int]:
        ids: List[int] = []
        seen: set[int] = set()
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return {"unmarked_deleted": 0}

        q = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"""
            SELECT id, changed_columns, deleted
            FROM products
            WHERE id IN ({q})
            """,
            tuple(ids),
        ).fetchall()

        updates: List[tuple[int, str, str, int]] = []
        now = _utc_now()
        for row in rows:
            pid = int(row[0])
            prev = [c.strip() for c in str(row[1] or "").split(",") if c.strip()]
            was_deleted = int(row[2] or 0) == 1

            kept: List[str] = []
            seen_cols: set[str] = set()
            removed_delete = False
            for col in prev:
                key = col.lower()
                if key == "delete":
                    removed_delete = True
                    continue
                if key in seen_cols:
                    continue
                seen_cols.add(key)
                kept.append(col)

            if not was_deleted and not removed_delete:
                continue

            updates.append((0, ",".join(kept), now, pid))

        if updates:
            self.conn.executemany(
                """
                UPDATE products
                SET deleted=?,
                    changed=?,
                    changed_columns=?,
                    updated_at=?
                WHERE id=?
                """,
                [(0, 1 if changed_cols else 0, changed_cols, ts, pid) for _, changed_cols, ts, pid in updates],
            )

        if commit:
            self.conn.commit()
        return {"unmarked_deleted": int(len(updates))}

    def clear_changed_flags(self, row_ids: Sequence[int]) -> None:
        if not row_ids:
            return
        qmarks = ",".join("?" for _ in row_ids)
        self.conn.execute(
            f"UPDATE products SET changed=0, changed_columns='' WHERE id IN ({qmarks});",
            tuple(row_ids),
        )
        self.conn.commit()

    def clear_product_changed_columns(
        self,
        product_id: int,
        columns: Sequence[str],
        *,
        commit: bool = True,
    ) -> None:
        row = self.conn.execute(
            "SELECT changed_columns FROM products WHERE id=?",
            (int(product_id),),
        ).fetchone()
        prev = [c.strip() for c in str((row[0] if row else "") or "").split(",") if c.strip()]
        rm = {str(c or "").strip().lower() for c in (columns or []) if str(c or "").strip()}
        kept: List[str] = []
        seen: set[str] = set()
        for c in prev:
            key = c.lower()
            if key in rm or key in seen:
                continue
            seen.add(key)
            kept.append(c)
        next_csv = ",".join(kept)
        self.conn.execute(
            """
            UPDATE products
            SET changed=?,
                changed_columns=?,
                updated_at=?
            WHERE id=?
            """,
            (1 if kept else 0, next_csv, _utc_now(), int(product_id)),
        )
        if commit:
            self.conn.commit()

    def clear_product_changed_column(self, product_id: int, column: str, *, commit: bool = True) -> None:
        self.clear_product_changed_columns(int(product_id), [str(column or "")], commit=commit)

    def clear_changed_rows_by_ids(
        self,
        table: str,
        row_ids: Sequence[int],
        *,
        commit: bool = True,
    ) -> int:
        allowed = {"product_metafields", "product_variants", "product_media"}
        t = str(table or "").strip()
        if t not in allowed:
            raise ValueError(f"Unsupported table for changed-row clear: {t}")
        ids: List[int] = []
        seen: set[int] = set()
        for raw in row_ids or []:
            try:
                rid = int(raw)
            except Exception:
                continue
            if rid in seen:
                continue
            seen.add(rid)
            ids.append(rid)
        if not ids:
            return 0
        q = ",".join("?" for _ in ids)
        self.conn.execute(
            f"UPDATE {t} SET changed=0, changed_columns='', updated_at=? WHERE id IN ({q})",
            (_utc_now(), *ids),
        )
        if commit:
            self.conn.commit()
        return len(ids)

    def mark_product_changed_column(self, product_id: int, col: str, *, commit: bool = True) -> None:
        col_name = (col or "").strip() or "metafields"
        self.conn.execute(
            """
            UPDATE products
            SET
              changed=1,
              changed_columns=
                CASE
                  WHEN changed_columns IS NULL OR changed_columns=''
                    THEN ?
                  WHEN instr(',' || changed_columns || ',', ',' || ? || ',') > 0
                    THEN changed_columns
                  ELSE changed_columns || ',' || ?
                END,
              updated_at=?
            WHERE id=?;
            """,
            (col_name, col_name, col_name, _utc_now(), int(product_id)),
        )
        if commit:
            self.conn.commit()

    def upsert_product_metafield_value(
        self,
        product_id: int,
        *,
        namespace: str,
        key: str,
        mtype: str,
        value: str,
        raw_json: dict | None = None,
        commit: bool = True,
    ) -> None:
        if not self._table_exists("product_metafields"):
            raise RuntimeError("product_metafields table is missing.")
        ns = (namespace or "").strip()
        mkey = (key or "").strip()
        if not ns or not mkey:
            raise ValueError("namespace and key are required.")

        now = _utc_now()
        payload = raw_json if isinstance(raw_json, dict) else {
            "namespace": ns,
            "key": mkey,
            "type": str(mtype or ""),
            "value": str(value or ""),
        }
        raw = json.dumps(payload, ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO product_metafields (
              product_id, namespace, key, type, value, raw_json,
              changed, changed_columns, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 1, 'value', ?, ?)
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET
              type=excluded.type,
              value=excluded.value,
              raw_json=excluded.raw_json,
              changed=1,
              changed_columns='value',
              updated_at=excluded.updated_at;
            """,
            (int(product_id), ns, mkey, str(mtype or ""), str(value or ""), raw, now, now),
        )
        if commit:
            self.conn.commit()

    def delete_product_metafield(
        self,
        product_id: int,
        *,
        namespace: str,
        key: str,
        commit: bool = True,
    ) -> None:
        if not self._table_exists("product_metafields"):
            raise RuntimeError("product_metafields table is missing.")
        self.conn.execute(
            "DELETE FROM product_metafields WHERE product_id=? AND namespace=? AND key=?;",
            (int(product_id), str(namespace or "").strip(), str(key or "").strip()),
        )
        if commit:
            self.conn.commit()

    def get_product_metafield_value(self, product_id: int, namespace: str, key: str) -> Optional[str]:
        if not self._table_exists("product_metafields"):
            return None
        row = self.conn.execute(
            """
            SELECT value
            FROM product_metafields
            WHERE product_id=? AND namespace=? AND key=?
            ORDER BY id DESC
            LIMIT 1
            """,
            (int(product_id), str(namespace or "").strip(), str(key or "").strip()),
        ).fetchone()
        if not row:
            return None
        val = row[0]
        if val is None:
            return None
        return str(val)

    def bulk_upsert_product_metafield_values(
        self,
        product_ids: List[int],
        namespace: str,
        key: str,
        mtype: str,
        value: str,
    ) -> int:
        if not self._table_exists("product_metafields"):
            raise RuntimeError("product_metafields table is missing.")
        ns = str(namespace or "").strip()
        mkey = str(key or "").strip()
        if not ns or not mkey:
            raise ValueError("namespace and key are required.")

        seen: set[int] = set()
        ids: List[int] = []
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return 0

        now = _utc_now()
        val = str(value or "")
        mtype_s = str(mtype or "")
        try:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                """
                INSERT INTO product_metafields (
                  product_id, namespace, key, type, value, raw_json,
                  changed, changed_columns, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, 'value', ?, ?)
                ON CONFLICT(product_id, namespace, key) DO UPDATE SET
                  type=excluded.type,
                  value=excluded.value,
                  raw_json=excluded.raw_json,
                  changed=1,
                  changed_columns='value',
                  updated_at=excluded.updated_at;
                """,
                [
                    (
                        pid,
                        ns,
                        mkey,
                        mtype_s,
                        val,
                        json.dumps(
                            {
                                "namespace": ns,
                                "key": mkey,
                                "type": mtype_s,
                                "value": val,
                            },
                            ensure_ascii=False,
                        ),
                        now,
                        now,
                    )
                    for pid in ids
                ],
            )
            for pid in ids:
                self.mark_product_changed_column(pid, "metafields", commit=False)
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        return len(ids)

    def bulk_delete_product_metafield(
        self,
        product_ids: List[int],
        namespace: str,
        key: str,
    ) -> int:
        if not self._table_exists("product_metafields"):
            raise RuntimeError("product_metafields table is missing.")
        ns = str(namespace or "").strip()
        mkey = str(key or "").strip()
        if not ns or not mkey:
            raise ValueError("namespace and key are required.")

        seen: set[int] = set()
        ids: List[int] = []
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)
        if not ids:
            return 0

        deleted_total = 0
        try:
            self.conn.execute("BEGIN")
            for i in range(0, len(ids), 800):
                batch = ids[i:i + 800]
                if not batch:
                    continue
                q = ",".join("?" for _ in batch)
                cur = self.conn.execute(
                    f"""
                    DELETE FROM product_metafields
                    WHERE namespace=? AND key=? AND product_id IN ({q})
                    """,
                    (ns, mkey, *batch),
                )
                deleted_total += int(cur.rowcount or 0)
            for pid in ids:
                self.mark_product_changed_column(pid, "metafields", commit=False)
            self.conn.commit()
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass
            raise
        return deleted_total

    # ---------------- Collections change tracking ----------------

    def get_collection_by_id(self, collection_id: int) -> Dict[str, Any]:
        row = self.execute(
            "SELECT * FROM collections WHERE id=? LIMIT 1;",
            (int(collection_id),),
        ).fetchone()
        return dict(row) if row else {}

    def get_collection_by_gid(self, gid: str) -> Dict[str, Any] | None:
        value = str(gid or "").strip()
        if not value or not self._table_exists("collections"):
            return None
        row = self.execute(
            "SELECT * FROM collections WHERE shopify_gid=? LIMIT 1;",
            (value,),
        ).fetchone()
        return dict(row) if row else None

    @staticmethod
    def is_local_collection_gid(gid: str | None) -> bool:
        value = str(gid or "").strip()
        return value.startswith("local://collection/")

    def _new_local_collection_gid(self) -> str:
        seed = f"{time.time_ns()}::{self.count_collections()}".encode("utf-8")
        suffix = hashlib.sha1(seed).hexdigest()[:12]
        return f"local://collection/{suffix}"

    def create_local_collection_draft(
        self,
        *,
        title: str,
        handle: str | None = None,
        description_html: str = "",
        sort_order: str | None = None,
        rule_set: Dict[str, Any] | None = None,
        collection_type: str = "MANUAL",
        products_count: int | None = None,
        sync_state: str = "pending",
    ) -> Dict[str, Any]:
        if not self._table_exists("collections"):
            raise RuntimeError("collections table is missing.")

        title_value = str(title or "").strip()
        if not title_value:
            raise ValueError("title is required")

        gid = self._new_local_collection_gid()
        collection_type_norm = str(collection_type or "MANUAL").strip().upper()
        if collection_type_norm not in {"MANUAL", "SMART"}:
            collection_type_norm = "MANUAL"

        changed_columns = ["title"]
        handle_value = str(handle or "").strip() or None
        if handle_value:
            changed_columns.append("handle")
        description_value = str(description_html or "")
        if description_value:
            changed_columns.append("description_html")
        sort_order_value = str(sort_order or "").strip() or None
        if sort_order_value:
            changed_columns.append("sort_order")

        rule_set_json = None
        if isinstance(rule_set, dict) and rule_set:
            rule_set_json = json.dumps(rule_set, ensure_ascii=False)
            changed_columns.append("rule_set_json")

        now = _utc_now()
        cur = self.conn.execute(
            """
            INSERT INTO collections (
              shopify_gid,
              handle,
              title,
              description_html,
              sort_order,
              products_count,
              rule_set_json,
              collection_type,
              changed,
              changed_columns,
              sync_state,
              deleted,
              created_at,
              updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 0, ?, ?)
            """,
            (
                gid,
                handle_value,
                title_value,
                description_value,
                sort_order_value,
                int(products_count) if products_count is not None else None,
                rule_set_json,
                collection_type_norm,
                ",".join(changed_columns),
                self._normalize_sync_state(sync_state),
                now,
                now,
            ),
        )
        self.conn.commit()
        collection_id = int(cur.lastrowid or 0)
        return self.get_collection_by_id(collection_id) or {"id": collection_id, "shopify_gid": gid}

    def replace_collection_gid_refs(
        self,
        old_gid: str,
        new_gid: str,
        *,
        commit: bool = True,
    ) -> None:
        old_value = str(old_gid or "").strip()
        new_value = str(new_gid or "").strip()
        if not old_value or not new_value or old_value == new_value:
            return

        for table, column, where_extra in (
            ("collections", "shopify_gid", ""),
            ("collection_products_cache", "collection_gid", ""),
            ("collection_products_sync", "collection_gid", ""),
            ("collection_membership_ops", "collection_gid", ""),
        ):
            if not self._table_exists(table):
                continue
            sql = (
                f"UPDATE {self._quote_ident(table)} "
                f"SET {self._quote_ident(column)}=? "
                f"WHERE {self._quote_ident(column)}=?"
            )
            self.conn.execute(sql + where_extra, (new_value, old_value))

        if self._table_exists("metaobject_references"):
            self.conn.execute(
                """
                UPDATE metaobject_references
                SET owner_gid=?
                WHERE owner_type='collection' AND owner_gid=?
                """,
                (new_value, old_value),
            )

        if commit:
            self.conn.commit()

    def purge_local_collection(
        self,
        *,
        collection_id: int | None = None,
        collection_gid: str | None = None,
        commit: bool = True,
    ) -> None:
        gid = str(collection_gid or "").strip()
        cid = int(collection_id) if collection_id is not None else 0
        if cid <= 0 and gid:
            row = self.conn.execute(
                "SELECT id FROM collections WHERE shopify_gid=? LIMIT 1",
                (gid,),
            ).fetchone()
            if row is not None:
                cid = int(row[0] or 0)
        if not gid and cid > 0:
            row = self.conn.execute(
                "SELECT shopify_gid FROM collections WHERE id=? LIMIT 1",
                (cid,),
            ).fetchone()
            gid = str((row[0] if row else "") or "").strip()

        if self._table_exists("collections"):
            if cid > 0:
                self.conn.execute("DELETE FROM collections WHERE id=?", (cid,))
            elif gid:
                self.conn.execute("DELETE FROM collections WHERE shopify_gid=?", (gid,))

        for table, where_col, value in (
            ("collection_products_cache", "collection_gid", gid),
            ("collection_products_sync", "collection_gid", gid),
            ("collection_membership_ops", "collection_gid", gid),
        ):
            if value and self._table_exists(table):
                self.conn.execute(
                    f"DELETE FROM {self._quote_ident(table)} WHERE {self._quote_ident(where_col)}=?",
                    (value,),
                )

        if self._table_exists("collection_metafields") and cid > 0:
            self.conn.execute("DELETE FROM collection_metafields WHERE collection_id=?", (cid,))
        if self._table_exists("collections_metafields") and cid > 0:
            self.conn.execute("DELETE FROM collections_metafields WHERE collection_id=?", (cid,))
        if self._table_exists("metaobject_references"):
            if cid > 0:
                self.conn.execute(
                    "DELETE FROM metaobject_references WHERE owner_type='collection' AND owner_local_id=?",
                    (cid,),
                )
            if gid:
                self.conn.execute(
                    "DELETE FROM metaobject_references WHERE owner_type='collection' AND owner_gid=?",
                    (gid,),
                )

        if commit:
            self.conn.commit()

    def mark_collection_deleted(self, collection_gid: str, *, commit: bool = True) -> None:
        gid = str(collection_gid or "").strip()
        if not gid or not self._table_exists("collections"):
            return
        row = self.conn.execute(
            "SELECT id, changed_columns FROM collections WHERE shopify_gid=? LIMIT 1",
            (gid,),
        ).fetchone()
        if row is None:
            return
        collection_id = int(row[0] or 0)
        changed_columns = self._append_changed_column(str(row[1] or ""), "deleted")
        self.conn.execute(
            """
            UPDATE collections
            SET deleted=1,
                changed=1,
                changed_columns=?,
                sync_state='pending',
                updated_at=?
            WHERE id=?
            """,
            (changed_columns, _utc_now(), collection_id),
        )
        if commit:
            self.conn.commit()

    def _append_changed_column(self, prev_csv: str, col: str) -> str:
        prev = [c.strip() for c in (prev_csv or "").split(",") if c.strip()]
        seen = set()
        ordered: list[str] = []
        for existing in prev:
            key = existing.lower()
            if key in seen:
                continue
            seen.add(key)
            ordered.append(existing)

        new_col = (col or "").strip()
        if new_col:
            key = new_col.lower()
            if key not in seen:
                ordered.append(new_col)

        return ",".join(ordered)

    def mark_collection_changed(self, collection_id: int, column: str, *, commit: bool = True) -> None:
        row = self.conn.execute(
            "SELECT changed_columns FROM collections WHERE id=?;",
            (collection_id,),
        ).fetchone()
        prev_csv = str(row[0] or "") if row else ""
        next_csv = self._append_changed_column(prev_csv, column)

        self.conn.execute(
            """
            UPDATE collections
            SET changed=1, changed_columns=?, updated_at=datetime('now')
            WHERE id=?;
            """,
            (next_csv, collection_id),
        )
        if commit:
            self.conn.commit()

    def update_collection_cell(self, collection_id: int, column: str, value: Any) -> None:
        self.conn.execute(
            f"UPDATE collections SET {column}=? WHERE id=?;",
            (value, collection_id),
        )
        self.mark_collection_changed(collection_id, column)

    def update_collection_image_fields(
        self,
        collection_id: int,
        *,
        file_gid: str | None = None,
        image_url: str | None,
        image_json: str | None = None,
        updated_at_shopify: str | None = None,
    ) -> None:
        if not self._table_exists("collections"):
            return

        cols = set(self._table_columns("collections"))
        row_id = int(collection_id)
        file_gid_val = str(file_gid or "").strip() or None
        image_url_val = str(image_url or "").strip() or None

        assignments: List[str] = []
        params: List[Any] = []

        if "image_file_gid" in cols:
            assignments.append(f"{self._quote_ident('image_file_gid')}=?")
            params.append(file_gid_val)
        if "image_url" in cols:
            assignments.append(f"{self._quote_ident('image_url')}=?")
            params.append(image_url_val)
        if "image_alt_text" in cols:
            assignments.append(f"{self._quote_ident('image_alt_text')}=?")
            params.append(None)
        if "image_json" in cols:
            raw_json = str(image_json or "").strip()
            payload = raw_json if raw_json else (json.dumps({"url": image_url_val}, ensure_ascii=False) if image_url_val else None)
            assignments.append(f"{self._quote_ident('image_json')}=?")
            params.append(payload)
        if "updated_at_shopify" in cols:
            assignments.append(f"{self._quote_ident('updated_at_shopify')}=?")
            params.append(str(updated_at_shopify or "").strip() or None)
        if "updated_at" in cols:
            assignments.append(f"{self._quote_ident('updated_at')}=?")
            params.append(_utc_now())

        if assignments:
            sql = f"UPDATE collections SET {', '.join(assignments)} WHERE id=?"
            self.conn.execute(sql, (*params, row_id))

        self.conn.commit()

    def list_changed_collections(self) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM collections WHERE changed=1 AND deleted=0 ORDER BY id;"
        ).fetchall()
        return [dict(r) for r in rows]

    def clear_collection_changed(self, collection_id: int) -> None:
        self.conn.execute(
            "UPDATE collections SET changed=0, changed_columns='' WHERE id=?;",
            (collection_id,),
        )
        self.conn.commit()

    def clear_collection_changed_columns(
        self,
        collection_id: int,
        columns: Sequence[str],
        *,
        commit: bool = True,
    ) -> None:
        row = self.conn.execute(
            "SELECT changed_columns FROM collections WHERE id=?",
            (int(collection_id),),
        ).fetchone()
        prev = [c.strip() for c in str((row[0] if row else "") or "").split(",") if c.strip()]
        rm = {str(c or "").strip().lower() for c in (columns or []) if str(c or "").strip()}
        kept: List[str] = []
        seen: set[str] = set()
        for c in prev:
            key = c.lower()
            if key in rm or key in seen:
                continue
            seen.add(key)
            kept.append(c)
        next_csv = ",".join(kept)
        self.conn.execute(
            """
            UPDATE collections
            SET changed=?,
                changed_columns=?,
                updated_at=?
            WHERE id=?
            """,
            (1 if kept else 0, next_csv, _utc_now(), int(collection_id)),
        )
        if commit:
            self.conn.commit()

    def clear_collection_changed_column(self, collection_id: int, column: str, *, commit: bool = True) -> None:
        self.clear_collection_changed_columns(int(collection_id), [str(column or "")], commit=commit)

    def add_collection_membership_ops(
        self,
        collection_gid: str,
        product_gids: List[str],
        op: str,
        *,
        commit: bool = True,
    ) -> None:
        if not collection_gid or not product_gids:
            return
        op_norm = (op or "").strip().upper()
        if op_norm not in {"ADD", "REMOVE"}:
            raise ValueError("op must be 'ADD' or 'REMOVE'")

        rows = [(collection_gid, gid, op_norm) for gid in product_gids if gid]
        if not rows:
            return

        self.conn.executemany(
            """
            INSERT INTO collection_membership_ops (collection_gid, product_gid, op, status)
            VALUES (?, ?, ?, 'new')
            """,
            rows,
        )

        # Mark collection as changed (if it exists locally)
        try:
            row = self.conn.execute(
                "SELECT id FROM collections WHERE shopify_gid=? LIMIT 1",
                (collection_gid,),
            ).fetchone()
            if row:
                self.mark_collection_changed(int(row[0]), "membership", commit=False)
        except Exception:
            pass

        if commit:
            self.conn.commit()

    def remove_pending_collection_ops(
        self,
        collection_gid: str,
        product_gid: str,
        op: str,
        *,
        commit: bool = True,
    ) -> None:
        if not collection_gid or not product_gid:
            return
        op_norm = (op or "").strip().upper()
        if op_norm not in {"ADD", "REMOVE"}:
            return
        self.conn.execute(
            """
            DELETE FROM collection_membership_ops
             WHERE collection_gid=? AND product_gid=? AND op=? AND status='new'
            """,
            (collection_gid, product_gid, op_norm),
        )
        if commit:
            self.conn.commit()

    def list_collection_product_gids_from_cache(self, collection_gid: str) -> List[str]:
        if not collection_gid:
            return []
        rows = self.conn.execute(
            """
            SELECT product_gid
            FROM collection_products_cache
            WHERE collection_gid=?
            """,
            (collection_gid,),
        ).fetchall()
        return [str(r[0]) for r in rows if r and r[0]]

    def list_pending_collection_ops(self, collection_gid: str) -> Dict[str, set[str]]:
        pending = {"add": set(), "remove": set()}
        if not collection_gid:
            return pending
        rows = self.conn.execute(
            """
            SELECT product_gid, op
              FROM collection_membership_ops
             WHERE collection_gid=? AND status='new'
            """,
            (collection_gid,),
        ).fetchall()
        for gid, op in rows:
            gid_s = str(gid or "").strip()
            if not gid_s:
                continue
            op_norm = str(op or "").strip().upper()
            if op_norm == "ADD":
                pending["add"].add(gid_s)
            elif op_norm == "REMOVE":
                pending["remove"].add(gid_s)
        return pending

    def clear_pending_collection_ops(self, collection_gid: str) -> None:
        if not collection_gid:
            return
        self.conn.execute(
            """
            DELETE FROM collection_membership_ops
             WHERE collection_gid=? AND status='new'
            """,
            (collection_gid,),
        )
        self.conn.commit()

    def count_pending_collection_ops(self, collection_gid: str) -> Dict[str, int]:
        counts = {"add": 0, "remove": 0}
        if not collection_gid:
            return counts
        try:
            rows = self.conn.execute(
                """
                SELECT op, COUNT(*) AS cnt
                  FROM collection_membership_ops
                 WHERE collection_gid=? AND status='new'
                 GROUP BY op
                """,
                (collection_gid,),
            ).fetchall()
            for r in rows:
                op = str(r[0] or "").strip().upper()
                cnt = int(r[1] or 0)
                if op == "ADD":
                    counts["add"] = cnt
                elif op == "REMOVE":
                    counts["remove"] = cnt
        except Exception:
            return counts
        return counts

    def list_pending_collection_membership_ops(
        self,
        collection_gid: str | None = None,
    ) -> List[Dict[str, Any]]:
        if not self._table_exists("collection_membership_ops"):
            return []
        sql = """
            SELECT id, collection_gid, product_gid, op, status, error, created_at, updated_at
            FROM collection_membership_ops
            WHERE status='new'
        """
        params: List[Any] = []
        if collection_gid:
            sql += " AND collection_gid=?"
            params.append(str(collection_gid))
        sql += " ORDER BY collection_gid, op, id"
        try:
            rows = self.conn.execute(sql, tuple(params)).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def mark_collection_membership_ops_applied(
        self,
        op_ids: Sequence[int],
        *,
        delete_applied: bool = False,
        commit: bool = True,
    ) -> int:
        if not op_ids:
            return 0
        ids: List[int] = []
        seen: set[int] = set()
        for raw in op_ids:
            try:
                oid = int(raw)
            except Exception:
                continue
            if oid in seen:
                continue
            seen.add(oid)
            ids.append(oid)
        if not ids:
            return 0
        q = ",".join("?" for _ in ids)
        if delete_applied:
            cur = self.conn.execute(
                f"DELETE FROM collection_membership_ops WHERE id IN ({q})",
                tuple(ids),
            )
        else:
            cur = self.conn.execute(
                f"""
                UPDATE collection_membership_ops
                SET status='applied', error=NULL, updated_at=?
                WHERE id IN ({q})
                """,
                (_utc_now(), *ids),
            )
        if commit:
            self.conn.commit()
        return int(cur.rowcount or 0)

    def mark_collection_membership_ops_error(
        self,
        op_ids: Sequence[int],
        error: str,
        *,
        commit: bool = True,
    ) -> int:
        if not op_ids:
            return 0
        ids: List[int] = []
        seen: set[int] = set()
        for raw in op_ids:
            try:
                oid = int(raw)
            except Exception:
                continue
            if oid in seen:
                continue
            seen.add(oid)
            ids.append(oid)
        if not ids:
            return 0
        q = ",".join("?" for _ in ids)
        cur = self.conn.execute(
            f"""
            UPDATE collection_membership_ops
            SET status='error', error=?, updated_at=?
            WHERE id IN ({q})
            """,
            (str(error or ""), _utc_now(), *ids),
        )
        if commit:
            self.conn.commit()
        return int(cur.rowcount or 0)

    def upsert_collection_metadata_from_shopify(self, payload: Dict[str, Any], *, commit: bool = True) -> None:
        if not self._table_exists("collections"):
            return
        obj = payload if isinstance(payload, dict) else {}
        gid = str(obj.get("id") or obj.get("shopify_gid") or "").strip()
        if not gid:
            return
        img = obj.get("image") or {}
        if not isinstance(img, dict):
            img = {}
        rule_set = obj.get("ruleSet") or {}
        if not isinstance(rule_set, dict):
            rule_set = {}
        rules = rule_set.get("rules") if isinstance(rule_set.get("rules"), list) else []
        collection_type = "SMART" if any(isinstance(r, dict) for r in rules) else "MANUAL"
        products_count = obj.get("productsCount")
        if isinstance(products_count, dict):
            products_count = products_count.get("count")
        try:
            products_count = int(products_count) if products_count is not None else None
        except Exception:
            products_count = None
        now = _utc_now()
        raw_json = json.dumps(obj, ensure_ascii=False)
        self.conn.execute(
            """
            INSERT INTO collections (
              shopify_gid, handle, title,
              description_html, sort_order, products_count, rule_set_json,
              collection_type,
              image_url, image_alt_text, image_width, image_height, image_json,
              raw_json, updated_at_shopify, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shopify_gid) DO UPDATE SET
              handle=excluded.handle,
              title=excluded.title,
              description_html=excluded.description_html,
              sort_order=excluded.sort_order,
              products_count=excluded.products_count,
              rule_set_json=excluded.rule_set_json,
              collection_type=excluded.collection_type,
              image_url=excluded.image_url,
              image_alt_text=excluded.image_alt_text,
              image_width=excluded.image_width,
              image_height=excluded.image_height,
              image_json=excluded.image_json,
              raw_json=excluded.raw_json,
              updated_at_shopify=excluded.updated_at_shopify,
              updated_at=excluded.updated_at
            """,
            (
                gid,
                obj.get("handle"),
                obj.get("title"),
                obj.get("descriptionHtml"),
                obj.get("sortOrder"),
                products_count,
                json.dumps(rule_set, ensure_ascii=False) if rule_set else None,
                collection_type,
                img.get("url"),
                img.get("altText"),
                img.get("width"),
                img.get("height"),
                json.dumps(img, ensure_ascii=False) if img else None,
                raw_json,
                obj.get("updatedAt"),
                now,
            ),
        )
        if commit:
            self.conn.commit()

    def _collection_rule_set_from_row(self, row: Dict[str, Any] | None) -> Dict[str, Any]:
        rec = row or {}
        payloads: List[Any] = []

        if "raw_json" in rec:
            payloads.append(rec.get("raw_json"))
        for key in ("rule_set_json", "rules_json", "ruleset_json", "rule_set", "ruleset", "ruleSet"):
            if key in rec:
                payloads.append(rec.get(key))

        for raw in payloads:
            obj: Any = raw
            if isinstance(obj, str):
                try:
                    obj = json.loads(obj)
                except Exception:
                    continue
            if not isinstance(obj, dict):
                continue
            if isinstance(obj.get("ruleSet"), dict):
                return obj.get("ruleSet") or {}
            if isinstance(obj.get("rules"), list):
                return obj

        return {}

    @staticmethod
    def _summarize_collection_rules(rule_set: Dict[str, Any] | None, *, max_rules: int = 4) -> str:
        rs = rule_set if isinstance(rule_set, dict) else {}
        rules = rs.get("rules")
        if not isinstance(rules, list) or not rules:
            return "—"

        relation_map = {
            "EQUALS": "=",
            "NOT_EQUALS": "!=",
            "CONTAINS": "~",
            "NOT_CONTAINS": "!~",
            "STARTS_WITH": "^=",
            "ENDS_WITH": "$=",
            "GREATER_THAN": ">",
            "LESS_THAN": "<",
        }
        joiner = " OR " if bool(rs.get("appliedDisjunctively")) else " AND "

        parts: List[str] = []
        for rule in rules[: max(1, int(max_rules))]:
            if not isinstance(rule, dict):
                continue
            col = str(rule.get("column") or "").strip().upper()
            rel = str(rule.get("relation") or "").strip().upper()
            cond = str(rule.get("condition") or "").strip()
            if not (col and rel and cond):
                continue
            op = relation_map.get(rel, rel)
            parts.append(f"{col}{op}{cond}")

        if not parts:
            return f"{len(rules)} rule(s)"

        summary = joiner.join(parts)
        if len(rules) > len(parts):
            summary += " ..."
        return summary

    def get_collection_rules(self, collection_gid: str) -> List[Dict[str, Any]]:
        if not collection_gid:
            return []
        try:
            row = self.conn.execute(
                "SELECT * FROM collections WHERE shopify_gid=? LIMIT 1",
                (collection_gid,),
            ).fetchone()
        except Exception:
            row = None
        rec = dict(row) if row else {}
        rule_set = self._collection_rule_set_from_row(rec)
        rules = rule_set.get("rules") if isinstance(rule_set, dict) else []
        if not isinstance(rules, list):
            return []
        return [r for r in rules if isinstance(r, dict)]

    def is_collection_smart(self, collection_gid: str) -> bool:
        return bool(self.get_collection_rules(collection_gid))

    def get_collection_match_mode(self, collection_gid: str) -> str:
        if not collection_gid:
            return "ALL"
        try:
            row = self.conn.execute(
                "SELECT * FROM collections WHERE shopify_gid=? LIMIT 1",
                (collection_gid,),
            ).fetchone()
        except Exception:
            row = None
        rec = dict(row) if row else {}
        rule_set = self._collection_rule_set_from_row(rec)
        rules = rule_set.get("rules") if isinstance(rule_set, dict) else []
        if not isinstance(rules, list) or not rules:
            return "ALL"
        return "ANY" if bool(rule_set.get("appliedDisjunctively")) else "ALL"

    def list_collections_with_membership_stats(self) -> List[Dict[str, Any]]:
        rows_out: List[Dict[str, Any]] = []
        has_collections = self._table_exists("collections")
        has_cache = self._table_exists("collection_products_cache")
        has_sync = self._table_exists("collection_products_sync")

        if not has_collections:
            if not has_cache:
                return []
            sync_join = (
                "LEFT JOIN collection_products_sync s ON s.collection_gid = c.collection_gid"
                if has_sync
                else ""
            )
            sync_gid_select = "s.collection_gid AS sync_collection_gid" if has_sync else "NULL AS sync_collection_gid"
            sync_updated_select = "s.updated_at AS sync_updated_at" if has_sync else "NULL AS sync_updated_at"
            sync_fetched_select = "s.fetched_count AS sync_fetched_count" if has_sync else "NULL AS sync_fetched_count"
            rs = self.conn.execute(
                f"""
                SELECT
                  c.collection_gid AS shopify_gid,
                  COUNT(*) AS cached_products_count,
                  {sync_gid_select},
                  {sync_updated_select},
                  {sync_fetched_select}
                FROM collection_products_cache c
                {sync_join}
                GROUP BY c.collection_gid
                ORDER BY c.collection_gid COLLATE NOCASE
                """
            ).fetchall()
            for r in rs:
                gid = str(r["shopify_gid"] or "").strip()
                if not gid:
                    continue
                rows_out.append(
                    {
                        "id": None,
                        "shopify_gid": gid,
                        "title": gid,
                        "handle": "",
                        "image_url": "",
                        "collection_type": "UNKNOWN",
                        "match_mode": "UNKNOWN",
                        "rules_summary": "—",
                        "rules": [],
                        "rules_count": 0,
                        "products_count": None,
                        "cached_products_count": int(r["cached_products_count"] or 0),
                        "updated_at_shopify": None,
                        "updated_at": None,
                        "sync_updated_at": r["sync_updated_at"],
                        "sync_fetched_count": (
                            int(r["sync_fetched_count"]) if r["sync_fetched_count"] is not None else None
                        ),
                        "has_sync_marker": bool(r["sync_collection_gid"]),
                        "changed": 0,
                        "changed_columns": "",
                    }
                )
            return rows_out

        try:
            available = {str(r[1]) for r in self.conn.execute("PRAGMA table_info(collections)").fetchall()}
        except Exception:
            available = set()

        def _expr(col: str, alias: str | None = None, fallback: str = "NULL") -> str:
            if col in available:
                safe = col.replace('"', '""')
                return f'c."{safe}" AS {alias or col}'
            return f"{fallback} AS {alias or col}"

        raw_json_col = next((c for c in available if c.lower() in {"raw_json", "rawjson"}), None)
        rule_set_json_col = next((c for c in available if c.lower() in {"rule_set_json", "rules_json", "ruleset_json"}), None)
        rule_set_col = next((c for c in available if c.lower() in {"ruleset", "rule_set", "ruleset_value"}), None)

        raw_json_expr = _expr(raw_json_col, "raw_json") if raw_json_col else "NULL AS raw_json"
        rule_set_json_expr = _expr(rule_set_json_col, "rule_set_json") if rule_set_json_col else "NULL AS rule_set_json"
        rule_set_expr = _expr(rule_set_col, "rule_set_value") if rule_set_col else "NULL AS rule_set_value"

        cache_join = ""
        cache_select = "NULL AS cached_products_count"
        if has_cache:
            cache_join = """
            LEFT JOIN (
              SELECT collection_gid, COUNT(*) AS cnt
              FROM collection_products_cache
              GROUP BY collection_gid
            ) cc ON cc.collection_gid = c.shopify_gid
            """
            cache_select = "cc.cnt AS cached_products_count"

        sync_join = ""
        sync_updated_select = "NULL AS sync_updated_at"
        sync_fetched_select = "NULL AS sync_fetched_count"
        sync_marker_select = "0 AS has_sync_marker"
        if has_sync:
            sync_join = "LEFT JOIN collection_products_sync cs ON cs.collection_gid = c.shopify_gid"
            sync_updated_select = "cs.updated_at AS sync_updated_at"
            sync_fetched_select = "cs.fetched_count AS sync_fetched_count"
            sync_marker_select = "CASE WHEN cs.collection_gid IS NULL THEN 0 ELSE 1 END AS has_sync_marker"

        where_clause = "WHERE COALESCE(c.deleted, 0)=0" if "deleted" in available else ""

        sql = f"""
        SELECT
          {_expr('id', 'id', 'NULL')},
          {_expr('shopify_gid', 'shopify_gid', "''")},
          {_expr('title', 'title', "''")},
          {_expr('handle', 'handle', "''")},
          {_expr('image_url', 'image_url', "''")},
          {_expr('products_count', 'products_count', 'NULL')},
          {_expr('updated_at_shopify', 'updated_at_shopify', 'NULL')},
          {_expr('updated_at', 'updated_at', 'NULL')},
          {_expr('collection_type', 'collection_type', "''")},
          {_expr('changed', 'changed', '0')},
          {_expr('changed_columns', 'changed_columns', "''")},
          {raw_json_expr},
          {rule_set_json_expr},
          {rule_set_expr},
          {cache_select},
          {sync_updated_select},
          {sync_fetched_select},
          {sync_marker_select}
        FROM collections c
        {cache_join}
        {sync_join}
        {where_clause}
        ORDER BY COALESCE(c.title, c.shopify_gid, '') COLLATE NOCASE
        """
        try:
            rs = self.conn.execute(sql).fetchall()
        except Exception:
            rs = []

        for row in rs:
            rec = dict(row)
            gid = str(rec.get("shopify_gid") or "").strip()
            rule_set = self._collection_rule_set_from_row(rec)
            rules = rule_set.get("rules") if isinstance(rule_set, dict) else []
            if not isinstance(rules, list):
                rules = []

            col_type = str(rec.get("collection_type") or "").strip().upper()
            if col_type not in {"SMART", "MANUAL"}:
                col_type = "SMART" if rules else "MANUAL"

            if col_type == "SMART" and rules:
                match_mode = "ANY" if bool(rule_set.get("appliedDisjunctively")) else "ALL"
            elif col_type == "SMART":
                match_mode = "UNKNOWN"
            else:
                match_mode = "—"

            cached_count_raw = rec.get("cached_products_count")
            sync_fetched_raw = rec.get("sync_fetched_count")
            rows_out.append(
                {
                    "id": rec.get("id"),
                    "shopify_gid": gid,
                    "title": str(rec.get("title") or gid or "").strip(),
                    "handle": str(rec.get("handle") or "").strip(),
                    "image_url": str(rec.get("image_url") or "").strip(),
                    "collection_type": col_type,
                    "match_mode": match_mode,
                    "rules_summary": self._summarize_collection_rules(rule_set),
                    "rules": [r for r in rules if isinstance(r, dict)],
                    "rules_count": len([r for r in rules if isinstance(r, dict)]),
                    "products_count": (
                        int(rec.get("products_count"))
                        if rec.get("products_count") is not None
                        else None
                    ),
                    "cached_products_count": (
                        int(cached_count_raw) if cached_count_raw is not None else None
                    ),
                    "updated_at_shopify": rec.get("updated_at_shopify"),
                    "updated_at": rec.get("updated_at"),
                    "sync_updated_at": rec.get("sync_updated_at"),
                    "sync_fetched_count": (
                        int(sync_fetched_raw) if sync_fetched_raw is not None else None
                    ),
                    "has_sync_marker": bool(int(rec.get("has_sync_marker") or 0)),
                    "changed": int(rec.get("changed") or 0),
                    "changed_columns": str(rec.get("changed_columns") or ""),
                    "raw_json": rec.get("raw_json"),
                    "rule_set_json": rec.get("rule_set_json"),
                    "rule_set_value": rec.get("rule_set_value"),
                }
            )

        has_any_collection_rows = False
        try:
            probe = self.conn.execute("SELECT 1 FROM collections LIMIT 1").fetchone()
            has_any_collection_rows = probe is not None
        except Exception:
            has_any_collection_rows = False

        if rows_out or not has_cache or has_any_collection_rows:
            return rows_out

        # Collections table exists but currently has no metadata rows.
        # Surface cache-only entries so UI can still explain cache/sync state.
        sync_join = (
            "LEFT JOIN collection_products_sync s ON s.collection_gid = c.collection_gid"
            if has_sync
            else ""
        )
        sync_gid_select = "s.collection_gid AS sync_collection_gid" if has_sync else "NULL AS sync_collection_gid"
        sync_updated_select = "s.updated_at AS sync_updated_at" if has_sync else "NULL AS sync_updated_at"
        sync_fetched_select = "s.fetched_count AS sync_fetched_count" if has_sync else "NULL AS sync_fetched_count"
        rs_fallback = self.conn.execute(
            f"""
            SELECT
              c.collection_gid AS shopify_gid,
              COUNT(*) AS cached_products_count,
              {sync_gid_select},
              {sync_updated_select},
              {sync_fetched_select}
            FROM collection_products_cache c
            {sync_join}
            GROUP BY c.collection_gid
            ORDER BY c.collection_gid COLLATE NOCASE
            """
        ).fetchall()
        for r in rs_fallback:
            gid = str(r["shopify_gid"] or "").strip()
            if not gid:
                continue
            rows_out.append(
                {
                    "id": None,
                    "shopify_gid": gid,
                    "title": gid,
                    "handle": "",
                    "image_url": "",
                    "collection_type": "UNKNOWN",
                    "match_mode": "UNKNOWN",
                    "rules_summary": "—",
                    "rules": [],
                    "rules_count": 0,
                    "products_count": None,
                    "cached_products_count": int(r["cached_products_count"] or 0),
                    "updated_at_shopify": None,
                    "updated_at": None,
                    "sync_updated_at": r["sync_updated_at"],
                    "sync_fetched_count": (
                        int(r["sync_fetched_count"]) if r["sync_fetched_count"] is not None else None
                    ),
                    "has_sync_marker": bool(r["sync_collection_gid"]),
                    "changed": 0,
                    "changed_columns": "",
                }
            )

        return rows_out

    def has_collection_products_sync_marker(self, collection_gid: str) -> bool:
        gid = str(collection_gid or "").strip()
        if not gid or not self._table_exists("collection_products_sync"):
            return False
        row = self.conn.execute(
            "SELECT 1 FROM collection_products_sync WHERE collection_gid=? LIMIT 1",
            (gid,),
        ).fetchone()
        return row is not None

    def compute_membership_status(self, rec: Dict[str, Any], stale_hours: int) -> Dict[str, str]:
        stale_h = max(1, int(stale_hours or 24))
        gid = str((rec or {}).get("shopify_gid") or "").strip()
        has_marker = bool((rec or {}).get("has_sync_marker"))
        updated_at_raw = str((rec or {}).get("sync_updated_at") or "").strip()
        cached_raw = (rec or {}).get("cached_products_count")
        fetched_raw = (rec or {}).get("sync_fetched_count")

        try:
            cached_count = int(cached_raw) if cached_raw is not None else None
        except Exception:
            cached_count = None
        try:
            fetched_count = int(fetched_raw) if fetched_raw is not None else None
        except Exception:
            fetched_count = None

        parsed_dt: datetime | None = None
        if updated_at_raw:
            iso = updated_at_raw
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            try:
                parsed_dt = datetime.fromisoformat(iso)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
            except Exception:
                parsed_dt = None

        base = "This product list is a snapshot from last Bulk Sync."
        counts = (
            f"Cached products: {cached_count if cached_count is not None else '—'}"
            f" · Synced count: {fetched_count if fetched_count is not None else '—'}"
        )

        status: str
        tooltip: str
        if has_marker:
            if parsed_dt is None:
                status = "UNKNOWN"
                tooltip = (
                    f"{base}\nStatus: UNKNOWN (sync marker exists, but timestamp is missing).\n{counts}"
                )
            else:
                age_h = max(0.0, (datetime.now(timezone.utc) - parsed_dt).total_seconds() / 3600.0)
                if age_h > float(stale_h):
                    status = "STALE"
                    tooltip = (
                        f"{base}\nStatus: STALE (older than {stale_h}h).\n"
                        f"Last synced: {updated_at_raw}\n{counts}"
                    )
                else:
                    status = "OK"
                    tooltip = f"{base}\nStatus: OK.\nLast synced: {updated_at_raw}\n{counts}"
        else:
            if gid:
                status = "MISSING"
                tooltip = (
                    f"{base}\nStatus: MISSING (no sync marker found for this collection).\n"
                    "Run Bulk Sync to refresh membership metadata."
                )
            else:
                status = "UNKNOWN"
                tooltip = f"{base}\nStatus: UNKNOWN.\nCollection identifier is missing."

        return {"status": status, "tooltip": tooltip}

    def _bulk_stale_hours_from_settings(self) -> int:
        default_hours = 24
        try:
            from PyQt6.QtCore import QSettings

            s = QSettings("myshopmadeeasy", "myshopmadeeasy")
            raw = s.value("bulk/stale_hours", None)
            if raw in (None, ""):
                raw = s.value("bulk_stale_hours", default_hours)
            return max(1, min(int(raw), 24 * 30))
        except Exception:
            return int(default_hours)

    def parse_collection_rule_set(
        self, collection_row: Dict[str, Any]
    ) -> Tuple[bool, str, int, List[Dict[str, Any]]]:
        rec = dict(collection_row or {})
        rule_set = self._collection_rule_set_from_row(rec)
        rules_raw = rule_set.get("rules") if isinstance(rule_set, dict) else []
        rules: List[Dict[str, Any]] = [r for r in (rules_raw or []) if isinstance(r, dict)]
        is_smart = bool(rules)
        # Match mode semantics: only appliedDisjunctively drives ANY/ALL.
        match_mode = "ANY" if (is_smart and bool(rule_set.get("appliedDisjunctively"))) else ("ALL" if is_smart else "—")
        return is_smart, match_mode, int(len(rules)), rules

    @staticmethod
    def _smart_rule_text_matches(value: Any, relation: str, condition: Any) -> bool:
        left_raw = "" if value is None else str(value)
        right_raw = "" if condition is None else str(condition)
        left = left_raw.casefold()
        right = right_raw.casefold()
        rel = str(relation or "").strip().upper()

        if rel == "EQUALS":
            return left == right
        if rel == "NOT_EQUALS":
            return left != right
        if rel == "CONTAINS":
            return right in left
        if rel == "NOT_CONTAINS":
            return right not in left
        if rel == "STARTS_WITH":
            return left.startswith(right)
        if rel == "ENDS_WITH":
            return left.endswith(right)
        if rel in {"GREATER_THAN", "LESS_THAN"}:
            try:
                left_num = float(left_raw)
                right_num = float(right_raw)
            except Exception:
                if rel == "GREATER_THAN":
                    return left > right
                return left < right
            if rel == "GREATER_THAN":
                return left_num > right_num
            return left_num < right_num
        return False

    @classmethod
    def _smart_rule_numeric_matches(cls, value: Any, relation: str, condition: Any) -> bool:
        rel = str(relation or "").strip().upper()
        try:
            left_num = float(value)
            right_num = float(condition)
        except Exception:
            return cls._smart_rule_text_matches(value, rel, condition)

        if rel == "EQUALS":
            return left_num == right_num
        if rel == "NOT_EQUALS":
            return left_num != right_num
        if rel == "GREATER_THAN":
            return left_num > right_num
        if rel == "LESS_THAN":
            return left_num < right_num
        return cls._smart_rule_text_matches(value, rel, condition)

    @staticmethod
    def _smart_collection_eval_products_query_columns() -> List[str]:
        return ["id", "title", "vendor", "product_type", "category_gid", "tags", "deleted"]

    def _taxonomy_ancestors_including_self(self, category_gid: str) -> set[str]:
        gid = str(category_gid or "").strip()
        if not gid:
            return set()
        cached = self._taxonomy_descendants_cache.get(gid)
        if cached is not None:
            return set(cached)
        if not self._table_exists("shopify_taxonomy_nodes"):
            result = {gid}
            self._taxonomy_descendants_cache[gid] = result
            return set(result)
        try:
            rows = self.conn.execute(
                """
                WITH RECURSIVE lineage(id, parent_id) AS (
                  SELECT id, parent_id
                  FROM shopify_taxonomy_nodes
                  WHERE id = ?
                  UNION ALL
                  SELECT parent.id, parent.parent_id
                  FROM shopify_taxonomy_nodes parent
                  JOIN lineage child ON child.parent_id = parent.id
                )
                SELECT id FROM lineage
                """,
                (gid,),
            ).fetchall()
            result = {
                str(row[0] or "").strip()
                for row in rows
                if row and str(row[0] or "").strip()
            }
        except Exception:
            result = {gid}
        if not result:
            result = {gid}
        self._taxonomy_descendants_cache[gid] = set(result)
        return set(result)

    @staticmethod
    def _smart_rule_metafield_target(rule: Dict[str, Any]) -> tuple[str, str]:
        meta = rule.get("conditionObjectMeta")
        if isinstance(meta, dict):
            namespace = str(meta.get("namespace") or "").strip().lower()
            key = str(meta.get("key") or "").strip()
            if namespace and key:
                return namespace, key
        condition_object = rule.get("conditionObject")
        if isinstance(condition_object, dict):
            definition = condition_object.get("metafieldDefinition")
            if isinstance(definition, dict):
                namespace = str(definition.get("namespace") or "").strip().lower()
                key = str(definition.get("key") or "").strip()
                if namespace and key:
                    return namespace, key
        namespace = str(rule.get("metafield_namespace") or "").strip().lower()
        key = str(rule.get("metafield_key") or "").strip()
        if namespace and key:
            return namespace, key
        return "", ""

    def _load_products_for_smart_collection_eval(self) -> List[Dict[str, Any]]:
        if not self._table_exists("products"):
            return []

        product_cols = set(self._table_columns("products"))
        select_cols = [
            col
            for col in self._smart_collection_eval_products_query_columns()
            if col in product_cols
        ]
        if "id" not in select_cols:
            return []

        sql = f"SELECT {', '.join(self._quote_ident(c) for c in select_cols)} FROM products"
        try:
            rows = self.conn.execute(sql).fetchall()
        except Exception:
            return []

        products: List[Dict[str, Any]] = []
        by_id: Dict[int, Dict[str, Any]] = {}
        for row in rows:
            rec = dict(row)
            try:
                product_id = int(rec.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            try:
                if int(rec.get("deleted") or 0) == 1:
                    continue
            except Exception:
                pass

            tags_raw = str(rec.get("tags") or "")
            tags = {
                part.strip().casefold()
                for part in tags_raw.split(",")
                if part and part.strip()
            }
            out = {
                "id": product_id,
                "title": str(rec.get("title") or ""),
                "vendor": str(rec.get("vendor") or ""),
                "product_type": str(rec.get("product_type") or ""),
                "category_gid": str(rec.get("category_gid") or "").strip(),
                "category_ancestors": set(),
                "tags_set": tags,
                "product_metafield_values": {},
                "variant_metafield_values": {},
                "variant_title_values": [],
                "variant_price_values": [],
                "variant_compare_at_price_values": [],
                "variant_weight_values": [],
                "variant_inventory_values": [],
                "variant_price_reduced_flags": [],
            }
            if out["category_gid"]:
                out["category_ancestors"] = self._taxonomy_ancestors_including_self(out["category_gid"])
            products.append(out)
            by_id[product_id] = out

        if self._table_exists("product_metafields"):
            try:
                metafield_rows = self.conn.execute(
                    """
                    SELECT product_id, namespace, key, value
                    FROM product_metafields
                    """
                ).fetchall()
            except Exception:
                metafield_rows = []
            for row in metafield_rows:
                try:
                    product_id = int(row[0] or 0)
                except Exception:
                    continue
                product = by_id.get(product_id)
                if product is None:
                    continue
                namespace = str(row[1] or "").strip().lower()
                key = str(row[2] or "").strip()
                if not namespace or not key:
                    continue
                bucket = product.get("product_metafield_values")
                if not isinstance(bucket, dict):
                    bucket = {}
                    product["product_metafield_values"] = bucket
                bucket.setdefault((namespace, key), []).append(row[3])

        if not products or not self._table_exists("product_variants"):
            return products

        variant_cols = set(self._table_columns("product_variants"))
        wanted_variant_cols = [
            col
            for col in (
                "id",
                "product_id",
                "title",
                "price",
                "compare_at_price",
                "weight",
                "inventory_quantity",
            )
            if col in variant_cols
        ]
        if "product_id" not in wanted_variant_cols:
            return products

        variant_sql = (
            f"SELECT {', '.join(self._quote_ident(c) for c in wanted_variant_cols)} "
            "FROM product_variants"
        )
        try:
            variant_rows = self.conn.execute(variant_sql).fetchall()
        except Exception:
            return products

        for row in variant_rows:
            rec = dict(row)
            try:
                variant_id = int(rec.get("id") or 0)
            except Exception:
                variant_id = 0
            try:
                product_id = int(rec.get("product_id") or 0)
            except Exception:
                continue
            product = by_id.get(product_id)
            if product is None:
                continue
            if variant_id > 0:
                bucket = product.get("variant_metafield_values")
                if not isinstance(bucket, dict):
                    bucket = {}
                    product["variant_metafield_values"] = bucket
                bucket.setdefault("__variant_ids__", []).append(variant_id)
            if "title" in rec and rec.get("title") not in (None, ""):
                product["variant_title_values"].append(rec.get("title"))
            if "price" in rec and rec.get("price") not in (None, ""):
                product["variant_price_values"].append(rec.get("price"))
            if "compare_at_price" in rec and rec.get("compare_at_price") not in (None, ""):
                product["variant_compare_at_price_values"].append(rec.get("compare_at_price"))
                product["variant_price_reduced_flags"].append(True)
            else:
                product["variant_price_reduced_flags"].append(False)
            if "weight" in rec and rec.get("weight") not in (None, ""):
                product["variant_weight_values"].append(rec.get("weight"))
            if "inventory_quantity" in rec and rec.get("inventory_quantity") is not None:
                product["variant_inventory_values"].append(rec.get("inventory_quantity"))

        if self._table_exists("variant_metafields"):
            variant_id_to_product_id: Dict[int, int] = {}
            for product in products:
                bucket = product.get("variant_metafield_values")
                if not isinstance(bucket, dict):
                    continue
                for raw_variant_id in bucket.get("__variant_ids__", []):
                    try:
                        variant_id = int(raw_variant_id or 0)
                    except Exception:
                        continue
                    if variant_id > 0:
                        variant_id_to_product_id[variant_id] = int(product.get("id") or 0)
            try:
                variant_metafield_rows = self.conn.execute(
                    """
                    SELECT variant_id, namespace, key, value
                    FROM variant_metafields
                    """
                ).fetchall()
            except Exception:
                variant_metafield_rows = []
            for row in variant_metafield_rows:
                try:
                    variant_id = int(row[0] or 0)
                except Exception:
                    continue
                product_id = variant_id_to_product_id.get(variant_id)
                if not product_id:
                    continue
                product = by_id.get(product_id)
                if product is None:
                    continue
                namespace = str(row[1] or "").strip().lower()
                key = str(row[2] or "").strip()
                if not namespace or not key:
                    continue
                bucket = product.get("variant_metafield_values")
                if not isinstance(bucket, dict):
                    bucket = {}
                    product["variant_metafield_values"] = bucket
                bucket.setdefault((namespace, key), []).append(row[3])
            for product in products:
                bucket = product.get("variant_metafield_values")
                if isinstance(bucket, dict):
                    bucket.pop("__variant_ids__", None)

        return products

    @classmethod
    def _smart_collection_rule_matches_product(cls, product: Dict[str, Any], rule: Dict[str, Any]) -> bool:
        column = str(rule.get("column") or "").strip().upper()
        relation = str(rule.get("relation") or "").strip().upper()
        condition = str(rule.get("condition") or "")
        if not (column and relation):
            return False

        if column == "TITLE":
            return cls._smart_rule_text_matches(product.get("title"), relation, condition)
        if column == "TYPE":
            return cls._smart_rule_text_matches(product.get("product_type"), relation, condition)
        if column == "VENDOR":
            return cls._smart_rule_text_matches(product.get("vendor"), relation, condition)
        if column in {"PRODUCT_CATEGORY_ID", "PRODUCT_TAXONOMY_NODE_ID"}:
            return cls._smart_rule_text_matches(product.get("category_gid"), relation, condition)
        if column == "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS":
            category_gid = str(product.get("category_gid") or "").strip()
            descendants = product.get("category_ancestors")
            if not category_gid:
                return False
            if not isinstance(descendants, set):
                descendants = {category_gid}
            if relation == "EQUALS":
                return str(condition or "").strip() in descendants
            if relation == "NOT_EQUALS":
                return str(condition or "").strip() not in descendants
            return False
        if column == "IS_PRICE_REDUCED":
            flags = product.get("variant_price_reduced_flags")
            if not isinstance(flags, list) or not flags:
                return False
            if relation == "IS_SET":
                return any(bool(flag) for flag in flags)
            if relation == "IS_NOT_SET":
                return any(not bool(flag) for flag in flags)
            return False
        if column == "TAG":
            tag = condition.strip().casefold()
            if not tag:
                return False
            tags = product.get("tags_set")
            if not isinstance(tags, set):
                tags = set()
            if relation == "EQUALS":
                return tag in tags
            if relation == "NOT_EQUALS":
                return tag not in tags
            return False

        variant_field_map = {
            "VARIANT_TITLE": "variant_title_values",
            "VARIANT_PRICE": "variant_price_values",
            "VARIANT_COMPARE_AT_PRICE": "variant_compare_at_price_values",
            "VARIANT_WEIGHT": "variant_weight_values",
            "VARIANT_INVENTORY": "variant_inventory_values",
        }
        field_name = variant_field_map.get(column)
        if field_name:
            values = product.get(field_name)
            if not isinstance(values, list) or not values:
                return False
            if column == "VARIANT_TITLE":
                return any(cls._smart_rule_text_matches(value, relation, condition) for value in values)
            return any(cls._smart_rule_numeric_matches(value, relation, condition) for value in values)

        if column in {"PRODUCT_METAFIELD_DEFINITION", "VARIANT_METAFIELD_DEFINITION"}:
            namespace, key = cls._smart_rule_metafield_target(rule)
            if not namespace or not key:
                return False
            bucket_name = "product_metafield_values" if column == "PRODUCT_METAFIELD_DEFINITION" else "variant_metafield_values"
            bucket = product.get(bucket_name)
            if not isinstance(bucket, dict):
                return False
            values = bucket.get((namespace, key)) or []
            if relation == "IS_SET":
                return any(str(value or "").strip() != "" for value in values)
            if relation == "IS_NOT_SET":
                return not any(str(value or "").strip() != "" for value in values)
            if not values:
                return False
            return any(cls._smart_rule_numeric_matches(value, relation, condition) for value in values)

        return False

    @classmethod
    def _smart_collection_rules_match_product(
        cls,
        product: Dict[str, Any],
        *,
        rules: Sequence[Dict[str, Any]],
        match_mode: str,
    ) -> bool:
        compiled_rules = [r for r in (rules or []) if isinstance(r, dict)]
        if not compiled_rules:
            return False
        mode = str(match_mode or "ALL").strip().upper()
        if mode == "ANY":
            return any(cls._smart_collection_rule_matches_product(product, rule) for rule in compiled_rules)
        return all(cls._smart_collection_rule_matches_product(product, rule) for rule in compiled_rules)

    def count_products_matching_rule_set(
        self,
        rule_set: Dict[str, Any] | None,
        *,
        products: Sequence[Dict[str, Any]] | None = None,
    ) -> int:
        return len(self.get_products_matching_rule_set(rule_set, products=products))

    def get_products_matching_rule_set(
        self,
        rule_set: Dict[str, Any] | None,
        *,
        products: Sequence[Dict[str, Any]] | None = None,
    ) -> List[Dict[str, Any]]:
        rs = rule_set if isinstance(rule_set, dict) else {}
        rules = [r for r in (rs.get("rules") or []) if isinstance(r, dict)]
        if not rules:
            return []

        loaded_products = list(products) if products is not None else self._load_products_for_smart_collection_eval()
        if not loaded_products:
            return []

        match_mode = "ANY" if bool(rs.get("appliedDisjunctively")) else "ALL"
        matched_products: List[Dict[str, Any]] = []
        for product in loaded_products:
            if self._smart_collection_rules_match_product(
                product,
                rules=rules,
                match_mode=match_mode,
            ):
                matched_products.append(dict(product))
        return matched_products

    def get_product_ids_matching_rule_set(
        self,
        rule_set: Dict[str, Any] | None,
        *,
        products: Sequence[Dict[str, Any]] | None = None,
    ) -> List[int]:
        matched_products = self.get_products_matching_rule_set(
            rule_set,
            products=products,
        )
        matched_ids: List[int] = []
        for product in matched_products:
            try:
                product_id = int(product.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                matched_ids.append(product_id)
        return matched_ids

    def get_local_smart_collection_match_count(self, collection_gid: str) -> int | None:
        gid = str(collection_gid or "").strip()
        if not gid:
            return None
        rec = self.get_collection_by_gid(gid)
        if not rec:
            return None
        rule_set = self._collection_rule_set_from_row(dict(rec))
        rules = [r for r in (rule_set.get("rules") or []) if isinstance(r, dict)]
        if not rules:
            return None
        return self.count_products_matching_rule_set(rule_set)

    def compute_smart_collection_rule_match_counts(
        self,
        collection_rows: Sequence[Dict[str, Any]],
    ) -> Dict[str, int]:
        prepared: List[Tuple[str, str, List[Dict[str, Any]]]] = []
        for rec_in in collection_rows or []:
            rec = dict(rec_in or {})
            gid = str(rec.get("shopify_gid") or "").strip()
            if not gid:
                continue

            existing_rules = [r for r in (rec.get("rules") or []) if isinstance(r, dict)]
            if existing_rules:
                rules = existing_rules
                match_mode = str(rec.get("match_mode") or "ALL").strip().upper()
                if match_mode not in {"ALL", "ANY"}:
                    match_mode = "ALL"
            else:
                rule_set = self._collection_rule_set_from_row(rec)
                rules = [r for r in (rule_set.get("rules") or []) if isinstance(r, dict)]
                match_mode = "ANY" if bool(rule_set.get("appliedDisjunctively")) else "ALL"

            if not rules:
                continue
            prepared.append((gid, match_mode, rules))

        if not prepared:
            return {}

        products = self._load_products_for_smart_collection_eval()
        if not products:
            return {gid: 0 for gid, _mode, _rules in prepared}

        counts: Dict[str, int] = {gid: 0 for gid, _mode, _rules in prepared}
        for product in products:
            for gid, match_mode, rules in prepared:
                if self._smart_collection_rules_match_product(product, rules=rules, match_mode=match_mode):
                    counts[gid] = int(counts.get(gid, 0)) + 1
        return counts

    def _collection_sync_status_from_row(self, rec: Dict[str, Any], stale_hours: int) -> Dict[str, Any]:
        stale_h = max(1, int(stale_hours or 24))
        has_sync = self._table_exists("collection_products_sync")
        has_cache = self._table_exists("collection_products_cache")
        has_collections = self._table_exists("collections")
        has_bulk_jobs = self._table_exists("bulk_jobs")

        if not (has_sync or has_cache or has_collections):
            return {
                "sync_status": "UNKNOWN",
                "sync_tooltip": "Sync status is unavailable for this database.",
            }

        sync_updated_at = str(rec.get("sync_updated_at") or "").strip()
        if sync_updated_at:
            dt = _parse_iso_utc(sync_updated_at)
            if dt is None:
                return {
                    "sync_status": "STALE",
                    "sync_tooltip": "Sync marker exists, but timestamp is invalid. Run Bulk Sync to refresh.",
                }
            age_h = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
            if age_h <= float(stale_h):
                return {
                    "sync_status": "OK",
                    "sync_tooltip": f"Collection metadata is up to date (last sync: {sync_updated_at}).",
                }
            return {
                "sync_status": "STALE",
                "sync_tooltip": (
                    f"Collection metadata is stale (last sync: {sync_updated_at}, older than {stale_h}h)."
                ),
            }

        gid = str(rec.get("shopify_gid") or "").strip()
        cached_count = rec.get("cached_products_count")
        try:
            has_cache_data = bool((cached_count is not None and int(cached_count or 0) > 0))
        except Exception:
            has_cache_data = False
        has_collection_row = bool(rec.get("id") is not None)
        if (has_cache and has_cache_data) or (has_collections and has_collection_row):
            return {
                "sync_status": "MISSING",
                "sync_tooltip": "Collection exists, but no sync marker was found. Run Bulk Sync to rebuild sync state.",
            }

        if has_bulk_jobs:
            try:
                row = self.conn.execute(
                    """
                    SELECT finished_at
                    FROM bulk_jobs
                    WHERE job_type='collections_metadata'
                      AND status='COMPLETED'
                    ORDER BY id DESC
                    LIMIT 1
                    """
                ).fetchone()
            except Exception:
                row = None
            last_bulk = str((row[0] if row else "") or "").strip()
            if last_bulk:
                return {
                    "sync_status": "MISSING",
                    "sync_tooltip": (
                        f"No collection sync marker found for this row (last collections sync: {last_bulk})."
                    ),
                }

        return {
            "sync_status": "UNKNOWN",
            "sync_tooltip": "Not enough data to determine collection sync state.",
        }

    def get_collection_sync_status(self, collection_gid: str) -> Dict[str, Any]:
        gid = str(collection_gid or "").strip()
        if not gid:
            return {
                "sync_status": "UNKNOWN",
                "sync_tooltip": "Collection identifier is missing.",
            }

        stale_hours = self._bulk_stale_hours_from_settings()
        rec: Dict[str, Any] = {
            "shopify_gid": gid,
            "id": None,
            "sync_updated_at": None,
            "cached_products_count": None,
        }
        try:
            rows = self.list_collections_with_membership_stats()
            for row in rows:
                if str((row or {}).get("shopify_gid") or "").strip() == gid:
                    rec = dict(row)
                    break
        except Exception:
            pass
        return self._collection_sync_status_from_row(rec, stale_hours)

    def list_collections(self, *, search: str = "", limit: int = 2000) -> List[Dict[str, Any]]:
        try:
            stale_hours = self._bulk_stale_hours_from_settings()
        except Exception:
            stale_hours = 24

        try:
            rows = self.list_collections_with_membership_stats()
        except Exception:
            rows = []

        needle = str(search or "").strip().lower()
        max_rows = max(1, int(limit or 2000))
        out: List[Dict[str, Any]] = []
        for rec_in in rows:
            rec = dict(rec_in or {})
            title = str(rec.get("title") or "").strip()
            handle = str(rec.get("handle") or "").strip()
            if needle and needle not in title.lower() and needle not in handle.lower():
                continue

            existing_rules = [r for r in (rec.get("rules") or []) if isinstance(r, dict)]
            if existing_rules:
                is_smart = True
                rules = existing_rules
                rules_count = int(len(existing_rules))
                mode_hint = str(rec.get("match_mode") or "").strip().upper()
                match_mode = mode_hint if mode_hint in {"ALL", "ANY"} else "ALL"
            else:
                is_smart, match_mode, rules_count, rules = self.parse_collection_rule_set(rec)
            sync_meta = self._collection_sync_status_from_row(rec, stale_hours)
            row_out: Dict[str, Any] = {
                "id": rec.get("id"),
                "shopify_gid": str(rec.get("shopify_gid") or "").strip(),
                "title": title,
                "handle": handle,
                "updated_at_shopify": rec.get("updated_at_shopify"),
                "updated_at": rec.get("updated_at"),
                "raw_json": rec.get("raw_json"),
                "rule_set_json": rec.get("rule_set_json"),
                "type": "SMART" if is_smart else "MANUAL",
                "sync_state": self._normalize_sync_state(rec.get("sync_state")),
                "match_mode": match_mode,
                "rules_count": int(rules_count),
                "rules": rules,
                "products_count": rec.get("products_count"),
                "cached_products_count": rec.get("cached_products_count"),
                "sync_status": str(sync_meta.get("sync_status") or "UNKNOWN"),
                "sync_tooltip": str(sync_meta.get("sync_tooltip") or "Sync status unknown."),
            }
            out.append(row_out)
            if len(out) >= max_rows:
                break
        return out

    def set_collection_metafield_changed(
        self,
        metafield_id: int,
        columns_csv: str = "value",
    ) -> None:
        if not self._table_exists("collection_metafields"):
            return
        normalized = ""
        for part in (columns_csv or "").split(","):
            normalized = self._append_changed_column(normalized, part)

        self.conn.execute(
            """
            UPDATE collection_metafields
            SET changed=1, changed_columns=?, updated_at=datetime('now')
            WHERE id=?;
            """,
            (normalized, metafield_id),
        )
        self.conn.commit()

    def list_changed_collection_metafields(
        self,
        collection_id: int | None = None,
    ) -> List[Dict[str, Any]]:
        if not self._table_exists("collection_metafields"):
            return []
        sql = "SELECT * FROM collection_metafields WHERE changed=1"
        params: list[Any] = []
        if collection_id is not None:
            sql += " AND collection_id=?"
            params.append(collection_id)
        sql += " ORDER BY collection_id, namespace, key;"
        rows = self.conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]

    def clear_changed_collection_metafields(self, collection_id: int) -> None:
        if not self._table_exists("collection_metafields"):
            return
        self.conn.execute(
            "UPDATE collection_metafields SET changed=0, changed_columns='' WHERE collection_id=?;",
            (collection_id,),
        )
        self.conn.commit()

    # ---------------- Nested Sync helpers ----------------



    def get_nested_sync(self, product_gid: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM product_nested_sync WHERE product_gid=?;",
            (product_gid,),
        ).fetchone()
        if not row:
            return {
                "product_gid": product_gid,
                "variants_cursor": None,
                "images_cursor": None,
                "metafields_cursor": None,
                "variants_done": 0,
                "images_done": 0,
                "metafields_done": 0,
                "last_error": None,
            }
        return dict(row)

    def upsert_nested_sync(
        self,
        product_gid: str,
        *,
        variants_cursor: Optional[str] = None,
        images_cursor: Optional[str] = None,
        metafields_cursor: Optional[str] = None,
        variants_done: Optional[int] = None,
        images_done: Optional[int] = None,
        metafields_done: Optional[int] = None,
        last_error: Optional[str] = None,
    ) -> None:
        existing = self.get_nested_sync(product_gid)
        now = _utc_now()

        vc = variants_cursor if variants_cursor is not None else existing.get("variants_cursor")
        ic = images_cursor if images_cursor is not None else existing.get("images_cursor")
        mc = metafields_cursor if metafields_cursor is not None else existing.get("metafields_cursor")

        vd = int(variants_done) if variants_done is not None else int(existing.get("variants_done") or 0)
        idn = int(images_done) if images_done is not None else int(existing.get("images_done") or 0)
        md = int(metafields_done) if metafields_done is not None else int(existing.get("metafields_done") or 0)

        le = last_error if last_error is not None else existing.get("last_error")

        self.conn.execute(
            """
            INSERT INTO product_nested_sync (
              product_gid, variants_cursor, images_cursor, metafields_cursor,
              variants_done, images_done, metafields_done,
              last_error, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_gid) DO UPDATE SET
              variants_cursor=excluded.variants_cursor,
              images_cursor=excluded.images_cursor,
              metafields_cursor=excluded.metafields_cursor,
              variants_done=excluded.variants_done,
              images_done=excluded.images_done,
              metafields_done=excluded.metafields_done,
              last_error=excluded.last_error,
              updated_at=excluded.updated_at;
            """,
            (product_gid, vc, ic, mc, vd, idn, md, le, now),
        )
        self.conn.commit()

    def clear_nested_error(self, product_gid: str) -> None:
        self.upsert_nested_sync(product_gid, last_error=None)

    # ---------------- Collections cache helpers ----------------
    def get_collection_products_sync(self, collection_gid: str) -> Dict[str, Any]:
        row = self.conn.execute(
            """
            SELECT collection_gid, end_cursor, has_next_page, fetched_count, updated_at
            FROM collection_products_sync
            WHERE collection_gid = ?
            """,
            (collection_gid,),
        ).fetchone()

        if not row:
            return {
                "collection_gid": collection_gid,
                "end_cursor": None,
                "has_next_page": 0,
                "fetched_count": 0,
                "updated_at": None,
            }

        # row_factory = sqlite3.Row -> dict(row) works
        return dict(row)

    # ProductDatabase

    def get_cached_collection_products(self, collection_gid: str) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT product_gid, title, handle, vendor, product_type, status
            FROM collection_products_cache
            WHERE collection_gid = ?
            ORDER BY title
            """,
            (collection_gid,),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_collection_products_from_cache(self, collection_gid: str) -> List[Dict[str, Any]]:
        if not collection_gid:
            return []
        try:
            rows = self.conn.execute(
                """
                SELECT
                  p.id AS product_id,
                  cpc.product_gid AS product_gid,
                  COALESCE(p.title, cpc.title) AS title,
                  COALESCE(p.handle, cpc.handle) AS handle,
                  COALESCE(p.vendor, cpc.vendor) AS vendor,
                  COALESCE(p.status, cpc.status) AS status
                FROM collection_products_cache cpc
                LEFT JOIN products p
                  ON p.shopify_gid = cpc.product_gid
                WHERE cpc.collection_gid = ?
                ORDER BY COALESCE(p.title, cpc.title) COLLATE NOCASE
                """,
                (collection_gid,),
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def clear_collection_products_cache(self, collection_gid: str) -> None:
        self.conn.execute(
            "DELETE FROM collection_products_cache WHERE collection_gid=?",
            (collection_gid,),
        )
        self.conn.execute(
            "DELETE FROM collection_products_sync WHERE collection_gid=?",
            (collection_gid,),
        )
        self.conn.commit()

    def upsert_collection_products_page(
            self,
            collection_gid: str,
            products: List[Dict[str, Any]],
            *,
            end_cursor: Optional[str],
            has_next_page: bool,
    ) -> None:
        now = _utc_now()

        for p in products:
            pid = p.get("id")
            if not pid:
                continue

            self.conn.execute(
                """
                INSERT INTO collection_products_cache
                (collection_gid, product_gid, title, handle, vendor, product_type, status)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(collection_gid, product_gid) DO UPDATE SET title=excluded.title,
                                                                       handle=excluded.handle,
                                                                       vendor=excluded.vendor,
                                                                       product_type=excluded.product_type,
                                                                       status=excluded.status;
                """,
                (
                    collection_gid,
                    str(pid),
                    p.get("title"),
                    p.get("handle"),
                    p.get("vendor"),
                    p.get("productType"),
                    p.get("status"),
                ),
            )

        # recompute fetched_count
        row = self.conn.execute(
            "SELECT COUNT(*) FROM collection_products_cache WHERE collection_gid=?",
            (collection_gid,),
        ).fetchone()
        fetched_count = int(row[0]) if row else 0

        self.conn.execute(
            """
            INSERT INTO collection_products_sync
                (collection_gid, end_cursor, has_next_page, fetched_count, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(collection_gid) DO UPDATE SET end_cursor=excluded.end_cursor,
                                                      has_next_page=excluded.has_next_page,
                                                      fetched_count=excluded.fetched_count,
                                                      updated_at=excluded.updated_at;
            """,
            (collection_gid, end_cursor, 1 if has_next_page else 0, fetched_count, now),
        )

        self.conn.commit()

    def cleanup_collection_product_cache(self, *, older_than_days: int = 30) -> int:
        """
        Verwijder collection → product cache records die ouder zijn dan N dagen.

        Dit ruimt:
        - collection_products_sync (status + cursor)
        - bijbehorende collection_products_cache entries

        Returns: aantal verwijderde collection sync records.
        """
        if older_than_days <= 0:
            return 0

        cutoff = datetime.now(timezone.utc).timestamp() - (older_than_days * 86400)
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()

        # Welke collections zijn oud?
        rows = self.conn.execute(
            """
            SELECT collection_gid
            FROM collection_products_sync
            WHERE updated_at < ?
            """,
            (cutoff_iso,),
        ).fetchall()

        if not rows:
            return 0

        gids = [r[0] for r in rows if r and r[0]]
        if not gids:
            return 0

        qmarks = ",".join("?" for _ in gids)

        # Verwijder eerst product-cache
        self.conn.execute(
            f"""
            DELETE FROM collection_products_cache
             WHERE collection_gid IN ({qmarks})
            """,
            gids,
        )

        # Verwijder sync-status
        self.conn.execute(
            f"""
            DELETE FROM collection_products_sync
             WHERE collection_gid IN ({qmarks})
            """,
            gids,
        )

        self.conn.commit()
        return len(gids)

    # ---------------- Related entity helpers (variants/images/metafields/options) ----------------

    def _mark_entity_changed(self, table: str, row_id: int, col_name: str) -> None:
        """Set changed=1 and append col_name to changed_columns for a row in a related table."""
        self.conn.execute(
            f"""
            UPDATE {table}
            SET
              changed=1,
              changed_columns=
                CASE
                  WHEN changed_columns IS NULL OR changed_columns='' THEN ?
                  WHEN instr(',' || changed_columns || ',', ',' || ? || ',') > 0 THEN changed_columns
                  ELSE changed_columns || ',' || ?
                END,
              updated_at=?
            WHERE id=?;
            """,
            (col_name, col_name, col_name, _utc_now(), row_id),
        )

    def fetch_variants(self, product_id: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM product_variants WHERE product_id=? ORDER BY id;",
            (product_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def fetch_images(self, product_id: int) -> List[Dict[str, Any]]:
        """Backward-compatible: return image media rows from product_media."""
        rows = self.conn.execute(
            """
            SELECT *
            FROM product_media
            WHERE product_id=?
              AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
            ORDER BY COALESCE(position, 0), id;
            """,
            (product_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def fetch_metafields(self, product_id: int) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM product_metafields WHERE product_id=? ORDER BY namespace, key;",
            (product_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def fetch_options(self, product_id: int) -> List[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT option1_name, option1_values_json, option2_name, option2_values_json, option3_name, option3_values_json FROM products WHERE id=?;",
            (product_id,),
        ).fetchone()
        if not row:
            return []
        
        out = []
        for i in range(1, 4):
            name = row[f"option{i}_name"]
            vals_json = row[f"option{i}_values_json"]
            if name:
                out.append({
                    "position": i,
                    "name": name,
                    "values_json": vals_json
                })
        return out

    def count_variants(self, product_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM product_variants WHERE product_id=?;",
            (product_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_images(self, product_id: int) -> int:
        row = self.conn.execute(
            """
            SELECT COUNT(*)
            FROM product_media
            WHERE product_id=?
              AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
            """,
            (product_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_metafields(self, product_id: int) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) FROM product_metafields WHERE product_id=?;",
            (product_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def count_options(self, product_id: int) -> int:
        row = self.conn.execute(
            "SELECT (CASE WHEN option1_name IS NOT NULL THEN 1 ELSE 0 END) + "
            "       (CASE WHEN option2_name IS NOT NULL THEN 1 ELSE 0 END) + "
            "       (CASE WHEN option3_name IS NOT NULL THEN 1 ELSE 0 END) "
            "FROM products WHERE id=?;",
            (product_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def update_variant_cell(self, row_id: int, col_name: str, value: Any) -> None:
        if col_name not in {"sku", "barcode", "price", "compare_at_price"}:
            raise ValueError(f"Variant column not editable: {col_name}")
        self.conn.execute(
            f"UPDATE product_variants SET {col_name}=?, updated_at=? WHERE id=?;",
            (value, _utc_now(), row_id),
        )
        self._mark_entity_changed("product_variants", row_id, col_name)
        self.conn.commit()

    def update_image_cell(self, row_id: int, col_name: str, value: Any) -> None:
        if col_name not in {"alt_text", "position"}:
            raise ValueError(f"Image column not editable: {col_name}")
        self.conn.execute(
            f"UPDATE product_media SET {col_name}=?, updated_at=? WHERE id=?;",
            (value, _utc_now(), row_id),
        )
        self._mark_entity_changed("product_media", row_id, col_name)
        self.conn.commit()

    def update_metafield_cell(self, row_id: int, col_name: str, value: Any) -> None:
        if col_name not in {"value"}:
            raise ValueError(f"Metafield column not editable: {col_name}")
        self.conn.execute(
            f"UPDATE product_metafields SET {col_name}=?, updated_at=? WHERE id=?;",
            (value, _utc_now(), row_id),
        )
        self._mark_entity_changed("product_metafields", row_id, col_name)
        self.conn.commit()




    # ---------------- Full reload / baseline reset ----------------

    def reset_after_full_reload(self) -> None:
        """Na een full reload-from-Shopify is de DB de nieuwe baseline.

        - Reset product-level changed flags.
        - Reset nested-sync (details_loaded) zodat alles weer 'niet geladen' is.
        - Schoon nested-sync records op zonder bijbehorend product.
        """
        now = _utc_now()
        self.conn.execute("UPDATE products SET changed=0, changed_columns=''")

        try:
            self.conn.execute(
                """
                UPDATE product_nested_sync
                SET variants_cursor=NULL,
                    images_cursor=NULL,
                    metafields_cursor=NULL,
                    variants_done=0,
                    images_done=0,
                    metafields_done=0,
                    last_error=NULL,
                    updated_at=?
                """,
                (now,),
            )
            self.conn.execute(
                """
                DELETE FROM product_nested_sync
                WHERE product_gid NOT IN (SELECT shopify_gid FROM products)
                """
            )
        except sqlite3.OperationalError:
            pass

        self.conn.commit()

    def begin_full_reload(self) -> None:
        """Prepare DB for a full Shopify mirror reload (mark-and-sweep)."""
        self.conn.execute("UPDATE products SET seen=0")
        self.conn.commit()

    def finalize_full_reload(self) -> int:
        """Delete products not present in the last reload. Returns count deleted."""
        row = self.conn.execute(
            "SELECT COUNT(*) FROM products WHERE seen=0"
        ).fetchone()
        deleted = int(row[0]) if row else 0
        stale_ids = [
            int(row[0])
            for row in (self.conn.execute("SELECT id FROM products WHERE seen=0").fetchall() or [])
            if row and row[0] is not None
        ]
        if stale_ids:
            self._invalidate_cached_product_images_by_ids(stale_ids)

        self.conn.execute("DELETE FROM products WHERE seen=0")

        try:
            self.conn.execute(
                """
                DELETE FROM product_nested_sync
                WHERE product_gid NOT IN (SELECT shopify_gid FROM products)
                """
            )
        except sqlite3.OperationalError:
            pass

        self.conn.commit()
        return deleted

    # ---------------- Mirror: upsert from Shopify ----------------

    def upsert_products(self, products: Iterable[Dict[str, Any]]) -> None:
        cur = self.conn.cursor()
        now = _utc_now()

        for p in products:
            gid = p.get("id") or p.get("admin_graphql_api_id") or p.get("shopify_gid")
            if not gid:
                continue

            handle = p.get("handle")
            title = p.get("title")

            body_html = (
                p.get("bodyHtml")
                if "bodyHtml" in p
                else p.get("descriptionHtml")
                if "descriptionHtml" in p
                else p.get("body_html")
                or ""
            )

            vendor = p.get("vendor")
            product_type = (
                p.get("productType")
                if "productType" in p
                else p.get("product_type")
                or ""
            )
            status = p.get("status")
            tags = _normalize_tags(p.get("tags"))

            created_at_shopify = p.get("createdAt") or p.get("created_at")
            updated_at_shopify = p.get("updatedAt") or p.get("updated_at_shopify") or p.get("updated_at")
            published_at_shopify = p.get("publishedAt") or p.get("published_at")
            description = p.get("description")

            seo = p.get("seo") or {}
            seo_title = seo.get("title")
            seo_description = seo.get("description")
            template_suffix = p.get("templateSuffix")

            category = None
            category_gid = None
            if isinstance(p.get("category"), str):
                category = p.get("category")
            elif isinstance(p.get("productCategory"), dict):
                pc = p.get("productCategory") or {}
                node = pc.get("productTaxonomyNode") or {}
                category_gid = node.get("id")
                category = node.get("fullName") or node.get("name")

            featured_media_json = (
                json.dumps(p.get("featuredMedia"), ensure_ascii=False)
                if p.get("featuredMedia") is not None
                else None
            )
            media_json = (
                json.dumps(p.get("media"), ensure_ascii=False)
                if p.get("media") is not None
                else None
            )
            price_range_v2_json = (
                json.dumps(p.get("priceRangeV2"), ensure_ascii=False)
                if p.get("priceRangeV2") is not None
                else None
            )

            total_inventory = p.get("totalInventory")
            tracks_inventory_present = ("tracksInventory" in p) or ("tracks_inventory" in p)
            if "tracksInventory" in p:
                tracks_inventory = p.get("tracksInventory")
            elif "tracks_inventory" in p:
                tracks_inventory = p.get("tracks_inventory")
            else:
                tracks_inventory = None

            online_store_url = p.get("onlineStoreUrl")
            online_store_preview_url = p.get("onlineStorePreviewUrl")

            def _to_int_bool(val: Any) -> int:
                if val is None:
                    return 0
                if isinstance(val, bool):
                    return 1 if val else 0
                if isinstance(val, (int, float)):
                    return 1 if val else 0
                s = str(val).strip().lower()
                if s in {"true", "1", "yes", "y"}:
                    return 1
                if s in {"false", "0", "no", "n"}:
                    return 0
                return 1 if bool(val) else 0

            tracks_inventory_i = _to_int_bool(tracks_inventory) if tracks_inventory_present else None
            total_inventory_i = int(total_inventory) if isinstance(total_inventory, int) else None

            raw_json = json.dumps(p, ensure_ascii=False)

            cur.execute(
                """
                INSERT INTO products (
                  shopify_gid, handle, title, body_html, vendor, product_type, status, tags,
                  seo_title, seo_description, template_suffix,
                  created_at_shopify, updated_at_shopify, published_at_shopify, description, category, category_gid,
                  featured_media_json, media_json, price_range_v2_json,
                  total_inventory, tracks_inventory,
                  online_store_url, online_store_preview_url,
                  seen,
                  raw_json, changed, changed_columns, deleted, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shopify_gid) DO UPDATE SET
                  handle=excluded.handle,
                  title=excluded.title,
                  body_html=excluded.body_html,
                  vendor=excluded.vendor,
                  product_type=excluded.product_type,
                  status=excluded.status,
                  tags=excluded.tags,
                  seo_title=excluded.seo_title,
                  seo_description=excluded.seo_description,
                  template_suffix=excluded.template_suffix,
                  created_at_shopify=excluded.created_at_shopify,
                  updated_at_shopify=excluded.updated_at_shopify,
                  published_at_shopify=excluded.published_at_shopify,
                  description=excluded.description,
                  category=excluded.category,
                  category_gid=excluded.category_gid,
                  featured_media_json=excluded.featured_media_json,
                  media_json=excluded.media_json,
                  price_range_v2_json=excluded.price_range_v2_json,
                  total_inventory=excluded.total_inventory,
                  tracks_inventory=CASE WHEN ?=1 THEN excluded.tracks_inventory ELSE products.tracks_inventory END,
                  online_store_url=excluded.online_store_url,
                  online_store_preview_url=excluded.online_store_preview_url,
                  seen=1,
                  raw_json=excluded.raw_json,
                  changed=0,
                  changed_columns='',
                  deleted=0,
                  updated_at=excluded.updated_at;
                """,
                (
                    gid, handle, title, body_html, vendor, product_type, status, tags,
                    seo_title, seo_description, template_suffix,
                    created_at_shopify, updated_at_shopify, published_at_shopify, description, category, category_gid,
                    featured_media_json, media_json, price_range_v2_json,
                    total_inventory_i, tracks_inventory_i,
                    online_store_url, online_store_preview_url,
                    1,
                    raw_json, 0, "", 0, now, now,
                    1 if tracks_inventory_present else 0,
                ),
            )

            prod_row = cur.execute(
                "SELECT id FROM products WHERE shopify_gid=?;",
                (gid,),
            ).fetchone()
            if not prod_row:
                continue
            product_id = int(prod_row[0])

            variants = p.get("variants") or p.get("variants", {}).get("edges")
            _upsert_variants(cur, product_id, variants, now)

            options = p.get("options") or p.get("options", {}).get("edges")
            _upsert_options(cur, product_id, options, now)

            images = p.get("images") or p.get("images", {}).get("edges")
            _upsert_images(cur, product_id, images, now)

            metafields = p.get("metafields") or p.get("metafields", {}).get("edges")
            _upsert_product_metafields(cur, product_id, metafields, now)

        self.conn.commit()


# ---------------- helpers ----------------

def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()

def _parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        s = ts.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s)
    except Exception:
        return None

def _is_stale(finished_at: str | None, stale_hours: int) -> bool:
    dt = _parse_iso_utc(finished_at)
    if not dt:
        return True
    now = datetime.now(timezone.utc)
    return dt < (now - timedelta(hours=int(stale_hours)))

def _normalize_tags(tags_val: Any) -> str:
    if tags_val is None:
        return ""
    if isinstance(tags_val, str):
        return tags_val
    if isinstance(tags_val, list):
        return ",".join(str(t).strip() for t in tags_val if str(t).strip())
    return str(tags_val)


def _edges_to_nodes(maybe_edges: Any) -> List[Dict[str, Any]]:
    if not maybe_edges:
        return []
    if isinstance(maybe_edges, dict) and "edges" in maybe_edges:
        out = []
        for e in maybe_edges.get("edges") or []:
            n = e.get("node")
            if isinstance(n, dict):
                out.append(n)
        return out
    if isinstance(maybe_edges, list):
        if maybe_edges and isinstance(maybe_edges[0], dict) and "node" in maybe_edges[0]:
            return [e["node"] for e in maybe_edges if isinstance(e, dict) and isinstance(e.get("node"), dict)]
        return [x for x in maybe_edges if isinstance(x, dict)]
    return []


def _upsert_variants(cur: sqlite3.Cursor, product_id: int, variants_any: Any, now: str) -> None:
    for v in _edges_to_nodes(variants_any):
        gid = v.get("id") or v.get("admin_graphql_api_id") or v.get("shopify_gid")
        if not gid:
            continue
        title = v.get("title")
        sku = v.get("sku")
        barcode = v.get("barcode")
        price = v.get("price")
        compare_at = v.get("compareAtPrice") if "compareAtPrice" in v else v.get("compare_at_price")
        raw = json.dumps(v, ensure_ascii=False)

        cur.execute(
            """
            INSERT INTO product_variants (
              shopify_gid, product_id, title, sku, barcode, price, compare_at_price,
              raw_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(shopify_gid) DO UPDATE SET
              product_id=excluded.product_id,
              title=excluded.title,
              sku=excluded.sku,
              barcode=excluded.barcode,
              price=excluded.price,
              compare_at_price=excluded.compare_at_price,
              raw_json=excluded.raw_json,
              updated_at=excluded.updated_at;
            """,
            (gid, product_id, title, sku, barcode, price, compare_at, raw, now, now),
        )


def _upsert_options(cur: sqlite3.Cursor, product_id: int, options_any: Any, now: str) -> None:
    nodes = _edges_to_nodes(options_any)
    
    # Filter out Shopify's default "Title" option if it's the only one
    is_default_only = (
        len(nodes) == 1 and 
        nodes[0].get("name") == "Title" and 
        nodes[0].get("values") == ["Default Title"]
    )
    
    if is_default_only:
        nodes = []

    opt_fields = {}
    for i in range(1, 4):
        if i <= len(nodes):
            o = nodes[i-1]
            opt_fields[f"option{i}_name"] = o.get("name")
            opt_fields[f"option{i}_values_json"] = json.dumps(o.get("values") or [], ensure_ascii=False)
        else:
            opt_fields[f"option{i}_name"] = None
            opt_fields[f"option{i}_values_json"] = None

    cur.execute(
        """
        UPDATE products SET
            option1_name=?, option1_values_json=?,
            option2_name=?, option2_values_json=?,
            option3_name=?, option3_values_json=?,
            updated_at=?
        WHERE id=?;
        """,
        (
            opt_fields["option1_name"], opt_fields["option1_values_json"],
            opt_fields["option2_name"], opt_fields["option2_values_json"],
            opt_fields["option3_name"], opt_fields["option3_values_json"],
            now, product_id
        )
    )


def _upsert_images(cur: sqlite3.Cursor, product_id: int, images_any: Any, now: str) -> None:
    """Upsert Shopify product images into product_media as MediaImage rows."""
    for im in _edges_to_nodes(images_any):
        gid = im.get("id")
        url = im.get("url") or im.get("src")
        alt = im.get("altText") if "altText" in im else im.get("alt")
        position = im.get("position")
        raw = json.dumps(im, ensure_ascii=False)

        if not gid or not url:
            # We require a stable gid for ON CONFLICT; skip incomplete rows.
            continue

        cur.execute(
            """
            INSERT INTO product_media (
              product_id, shopify_gid, media_type, url, alt_text, position,
              raw_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_id, shopify_gid) DO UPDATE SET
              media_type=excluded.media_type,
              url=excluded.url,
              alt_text=excluded.alt_text,
              position=excluded.position,
              raw_json=excluded.raw_json,
              updated_at=excluded.updated_at;
            """,
            (product_id, gid, "MediaImage", url, alt, position, raw, now, now),
        )


def _upsert_product_metafields(cur: sqlite3.Cursor, product_id: int, metafields_any: Any, now: str) -> None:
    for m in _edges_to_nodes(metafields_any):
        gid = m.get("id")
        namespace = m.get("namespace")
        key = m.get("key")
        mtype = m.get("type")
        value = m.get("value")
        raw = json.dumps(m, ensure_ascii=False)

        if not namespace or not key:
            continue

        cur.execute(
            """
            INSERT INTO product_metafields (
              product_id, shopify_gid, namespace, key, type, value, raw_json, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(product_id, namespace, key) DO UPDATE SET
              shopify_gid=excluded.shopify_gid,
              type=excluded.type,
              value=excluded.value,
              raw_json=excluded.raw_json,
              updated_at=excluded.updated_at;
            """,
            (product_id, gid, namespace, key, mtype, value, raw, now, now),
        )
