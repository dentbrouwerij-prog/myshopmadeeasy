from __future__ import annotations
import os
import sqlite3
import sys
from pathlib import Path

APP_ID = "myshopmadeeasy"
SCHEMA_VERSION = 1
_LAST_SCHEMA_LOAD_METHOD = ""


class IncompatibleDatabaseError(RuntimeError):
    pass

def _ensure_tables_v1(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bulk_jobs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          shop_domain TEXT,
          job_type TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'new',
          started_at TEXT,
          finished_at TEXT,
          object_count INTEGER,
          file_size INTEGER,  
          url TEXT,
          partial_data_url TEXT,
          created_at_shopify TEXT,
          completed_at_shopify TEXT,  
          error TEXT,
          raw_json TEXT,
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_bulk_jobs_status ON bulk_jobs(status);
        CREATE INDEX IF NOT EXISTS idx_bulk_jobs_type   ON bulk_jobs(job_type);

        CREATE TABLE IF NOT EXISTS ui_filters (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          scope TEXT NOT NULL,
          name TEXT NOT NULL,
          definition_json TEXT NOT NULL,
          is_enabled INTEGER NOT NULL DEFAULT 0,
          sort_order INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          UNIQUE(scope, name)
        );
        CREATE INDEX IF NOT EXISTS idx_ui_filters_scope_enabled ON ui_filters(scope, is_enabled);
        """
    )

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(bulk_jobs);").fetchall()}
    if "object_count" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN object_count INTEGER;")
    if "file_size" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN file_size INTEGER;")
    if "url" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN url TEXT;")
    if "partial_data_url" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN partial_data_url TEXT;")
    if "created_at_shopify" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN created_at_shopify TEXT;")
    if "completed_at_shopify" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN completed_at_shopify TEXT;")

    if "bulk_operation_gid" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN bulk_operation_gid TEXT;")
    if "error_code" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN error_code TEXT;")

    # optioneel: als je ook error message/stack wilt scheiden
    if "error_message" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN error_message TEXT;")

    # optioneel: legacy naam als je die eerder had
    if "operation_gid" not in cols:
        conn.execute("ALTER TABLE bulk_jobs ADD COLUMN operation_gid TEXT;")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bulk_jobs_error_code ON bulk_jobs(error_code);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bulk_jobs_bulk_operation_gid ON bulk_jobs(bulk_operation_gid);")

    ui_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ui_filters);").fetchall()}
    if "is_warn_enabled" not in ui_cols:
        conn.execute(
            "ALTER TABLE ui_filters ADD COLUMN is_warn_enabled INTEGER NOT NULL DEFAULT 0;"
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ui_filters_scope_warn ON ui_filters(scope, is_warn_enabled);")
    conn.commit()

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS metaobjects (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          shopify_gid TEXT UNIQUE NOT NULL,
          type TEXT,
          handle TEXT,
          fields_json TEXT,
          raw_json TEXT,
          updated_at_shopify TEXT,
          changed INTEGER NOT NULL DEFAULT 0,
          changed_columns TEXT NOT NULL DEFAULT '',
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
        );
        CREATE INDEX IF NOT EXISTS idx_metaobjects_type ON metaobjects(type);
        CREATE INDEX IF NOT EXISTS idx_metaobjects_gid ON metaobjects(shopify_gid);

        CREATE TABLE IF NOT EXISTS metaobject_references (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          owner_type TEXT NOT NULL,
          owner_gid TEXT NOT NULL,
          owner_local_id INTEGER,
          namespace TEXT NOT NULL,
          key TEXT NOT NULL,
          is_list INTEGER NOT NULL DEFAULT 0,
          position INTEGER,
          metaobject_gid TEXT NOT NULL,
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          UNIQUE(owner_type, owner_gid, namespace, key, metaobject_gid)
        );
        CREATE INDEX IF NOT EXISTS idx_moref_owner ON metaobject_references(owner_type, owner_gid);
        CREATE INDEX IF NOT EXISTS idx_moref_meta ON metaobject_references(metaobject_gid);
        CREATE INDEX IF NOT EXISTS idx_moref_owner_local_id ON metaobject_references(owner_local_id);

        CREATE TABLE IF NOT EXISTS collection_metafields (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,

          shopify_gid TEXT,
          namespace TEXT NOT NULL COLLATE NOCASE,
          key TEXT NOT NULL COLLATE NOCASE,
          type TEXT,
          value TEXT,

          raw_json TEXT,
          extra_json TEXT,

          changed INTEGER NOT NULL DEFAULT 0,
          changed_columns TEXT NOT NULL DEFAULT '',
          created_at_shopify TEXT,
          updated_at_shopify TEXT,
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

          UNIQUE(collection_id, namespace, key)
        );
        CREATE INDEX IF NOT EXISTS idx_collection_metafields_collection_id ON collection_metafields(collection_id);
        CREATE INDEX IF NOT EXISTS idx_collection_metafields_ns_key ON collection_metafields(namespace, key);
        """
    )
    conn.commit()

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS collection_membership_ops (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          collection_gid TEXT NOT NULL,
          product_gid TEXT NOT NULL,
          op TEXT NOT NULL CHECK(op IN ('ADD','REMOVE')),
          status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','applied','error')),
          error TEXT,
          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
          UNIQUE(collection_gid, product_gid, op, status) ON CONFLICT REPLACE
        );
        CREATE INDEX IF NOT EXISTS idx_collection_membership_ops_status ON collection_membership_ops(status);
        CREATE INDEX IF NOT EXISTS idx_collection_membership_ops_collection ON collection_membership_ops(collection_gid);
        """
    )
    conn.commit()

def _validate_schema_v1(conn: sqlite3.Connection, path: Path | None = None) -> None:
    """Ensure an existing DB matches our expected v1 schema.

    If `path` is provided and the file exists but is 0 bytes, some file dialogs may have
    created an empty file upfront. In that case we treat it as a new DB and initialize
    schema_v1.
    """
    try:
        row = conn.execute(
            "SELECT app_id, schema_version FROM app_meta WHERE id=1"
        ).fetchone()
    except sqlite3.Error as e:
        # If app_meta is missing, the DB may be a fresh/empty sqlite database.
        # Note: a newly created sqlite file is often non-zero bytes due to the header,
        # so we detect emptiness by checking for absence of user tables.

        # Case 1: file dialog created a 0-byte placeholder
        if path is not None:
            try:
                if path.exists() and path.is_file() and path.stat().st_size == 0:
                    try:
                        _init_schema(conn)
                        return
                    except Exception as init_err:
                        raise IncompatibleDatabaseError(
                            f"Kon schema_v1 niet initialiseren op lege database (0 bytes): {init_err}"
                        ) from init_err
            except Exception:
                # ignore stat issues; continue to table_count check
                pass

        # Case 2: sqlite created an empty DB file (has header) but no user tables yet
        try:
            rowc = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchone()
            table_count = int(rowc[0] or 0) if rowc else 0
        except Exception as cnt_err:
            raise IncompatibleDatabaseError(
                f"Database lijkt geen myshopmadeeasy schema_v1 te bevatten (app_meta ontbreekt), en kon leegte niet vaststellen: {cnt_err}"
            ) from cnt_err

        if table_count == 0:
            try:
                _init_schema(conn)
                return
            except Exception as init_err:
                raise IncompatibleDatabaseError(
                    f"Kon schema_v1 niet initialiseren op lege database (geen tabellen): {init_err}"
                ) from init_err

        # Legacy/dev remediation: older schema_v1 databases may have `schema_info` but not `app_meta`.
        # If this looks like our DB (schema_info.schema_version == '1'), create/seed app_meta and continue.
        try:
            has_schema_info = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_info' LIMIT 1"
            ).fetchone() is not None
            if has_schema_info:
                sv = conn.execute(
                    "SELECT value FROM schema_info WHERE key='schema_version' LIMIT 1"
                ).fetchone()
                sv_val = str(sv[0]) if sv and sv[0] is not None else ""
                if sv_val.strip() == str(SCHEMA_VERSION):
                    conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS app_meta (
                          id INTEGER PRIMARY KEY,
                          app_id TEXT NOT NULL,
                          schema_version INTEGER NOT NULL,
                          created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
                          updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
                        );
                        """
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO app_meta (id, app_id, schema_version) VALUES (1, ?, ?)",
                        (APP_ID, SCHEMA_VERSION),
                    )
                    conn.commit()
                    # Retry validation select now that app_meta exists
                    row = conn.execute(
                        "SELECT app_id, schema_version FROM app_meta WHERE id=1"
                    ).fetchone()
                    if row:
                        # Continue below with normal checks
                        pass
        except Exception:
            pass

        if 'row' in locals() and row:
            # fall through to normal validation below
            pass
        else:
            # Original final raise commented out because replaced by above logic
            # raise IncompatibleDatabaseError(
            #     "Database lijkt geen myshopmadeeasy schema_v1 te bevatten (app_meta ontbreekt)."
            # ) from e
            raise IncompatibleDatabaseError(
                "Database lijkt geen myshopmadeeasy schema_v1 te bevatten (app_meta ontbreekt)."
            ) from e

    if not row:
        raise IncompatibleDatabaseError(
            "Database mist app_meta record (id=1)."
        )

    app_id = str(row[0] or "")
    schema_version = int(row[1] or 0)

    if app_id != APP_ID:
        raise IncompatibleDatabaseError(
            f"Database hoort bij '{app_id}', niet bij '{APP_ID}'."
        )

    if schema_version != SCHEMA_VERSION:
        raise IncompatibleDatabaseError(
            f"Database schema versie {schema_version} is niet compatibel met deze app (verwacht {SCHEMA_VERSION})."
        )

def _load_schema_sql_text() -> str:
    global _LAST_SCHEMA_LOAD_METHOD

    try:
        import importlib.resources as ir

        sql = ir.files("myshopmadeeasy.db").joinpath("schema_v1.sql").read_text(
            encoding="utf-8"
        )
        _LAST_SCHEMA_LOAD_METHOD = "importlib.resources"
        return sql
    except Exception:
        pass

    try:
        base = Path(getattr(sys, "_MEIPASS"))
        p = base / "myshopmadeeasy" / "db" / "schema_v1.sql"
        if p.exists():
            _LAST_SCHEMA_LOAD_METHOD = "pyinstaller_meipass"
            return p.read_text(encoding="utf-8")
    except Exception:
        pass

    p = Path(__file__).resolve().parent / "schema_v1.sql"
    if p.exists():
        _LAST_SCHEMA_LOAD_METHOD = "local_filesystem"
        return p.read_text(encoding="utf-8")

    raise FileNotFoundError(
        "schema_v1.sql not found (tried package resources, PyInstaller _MEIPASS, and local path). "
        "Ensure schema_v1.sql is bundled in myshopmadeeasy/db."
    )

def _init_schema(conn: sqlite3.Connection) -> None:
    schema_hint = Path(__file__).resolve().parent / "schema_v1.sql"
    try:
        sql = _load_schema_sql_text()
        if os.environ.get("MYSHOP_DB_DEBUG") == "1":
            print(f"[db] loaded schema_v1.sql via {_LAST_SCHEMA_LOAD_METHOD}")
        conn.executescript(sql)
        conn.commit()

        # Validate that app_meta exists after init; this should never fail if schema is correct.
        _validate_schema_v1(conn, None)

    except IncompatibleDatabaseError:
        # pass through our own errors
        raise
    except FileNotFoundError as e:
        raise IncompatibleDatabaseError(str(e)) from e
    except Exception as e:
        raise IncompatibleDatabaseError(
            f"Schema init faalde (schema hint: {schema_hint}): {e}"
        ) from e

def open_or_create_db(path: Path) -> sqlite3.Connection:
    print(f"[db] open_or_create_db CALLED path={path}")
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row

    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA busy_timeout = 5000;")

    rowc = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchone()
    table_count = int(rowc[0] or 0) if rowc else 0

    if table_count == 0:
        # Truly empty sqlite DB (even if non-zero bytes due to header)
        _init_schema(conn)
    else:
        _validate_schema_v1(conn, path)

    # Always ensure newly introduced v1 tables exist (dev forward-compat).
    # Safe: CREATE TABLE IF NOT EXISTS only.
    _ensure_tables_v1(conn)
    _ensure_app_meta_kv_support(conn)
    _ensure_shopify_config_verified_columns(conn)

    # Ensure products table has the new option columns
    _ensure_products_columns_v1(conn)
    ensure_taxonomy_support_objects(conn)
    _ensure_products_tracks_inventory_not_null(conn)
    _ensure_collection_tracking_columns_v1(conn)
    _ensure_query_profiler_tables(conn)

    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (str(name or "").strip(),),
    ).fetchone()
    return row is not None


def _ensure_app_meta_kv_support(conn: sqlite3.Connection) -> None:
    conn.execute(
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

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(app_meta);").fetchall()}
    if "meta_key" not in cols:
        conn.execute("ALTER TABLE app_meta ADD COLUMN meta_key TEXT;")
    if "meta_value" not in cols:
        conn.execute("ALTER TABLE app_meta ADD COLUMN meta_value TEXT;")

    row = conn.execute("SELECT id FROM app_meta WHERE id=1 LIMIT 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO app_meta (id, app_id, schema_version) VALUES (1, ?, ?)",
            (APP_ID, SCHEMA_VERSION),
        )

    conn.execute("DROP INDEX IF EXISTS uidx_app_meta_meta_key;")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS uidx_app_meta_meta_key ON app_meta(meta_key);")
    conn.commit()


def _ensure_shopify_config_verified_columns(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "shopify_config"):
        return
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(shopify_config);").fetchall()}
    changed = False
    if "verified_shop_gid" not in cols:
        conn.execute("ALTER TABLE shopify_config ADD COLUMN verified_shop_gid TEXT;")
        changed = True
    if "verified_myshopify_domain" not in cols:
        conn.execute("ALTER TABLE shopify_config ADD COLUMN verified_myshopify_domain TEXT;")
        changed = True
    if "verified_at" not in cols:
        conn.execute("ALTER TABLE shopify_config ADD COLUMN verified_at TEXT;")
        changed = True
    if changed:
        conn.commit()

def _ensure_products_columns_v1(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(products);").fetchall()}
    if not cols:
        return

    new_cols = [
        ("option1_name", "TEXT"),
        ("option1_values_json", "TEXT"),
        ("option2_name", "TEXT"),
        ("option2_values_json", "TEXT"),
        ("option3_name", "TEXT"),
        ("option3_values_json", "TEXT"),
        ("updated_at_shopify", "TEXT"),
        ("category_gid", "TEXT"),
        ("sync_state", "TEXT NOT NULL DEFAULT 'none'"),
    ]

    added = False
    for col_name, col_type in new_cols:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE products ADD COLUMN {col_name} {col_type};")
            added = True

    if added:
        conn.commit()

    if "sync_state" in {r["name"] for r in conn.execute("PRAGMA table_info(products);").fetchall()}:
        conn.execute(
            """
            UPDATE products
            SET sync_state='none'
            WHERE sync_state IS NULL
               OR trim(sync_state)=''
               OR lower(sync_state) NOT IN ('none','pending','priority','error')
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_products_sync_state ON products(sync_state);")
        conn.commit()


def _ensure_products_tracks_inventory_not_null(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(products);").fetchall()}
    if not cols or "tracks_inventory" not in cols:
        return
    conn.execute("UPDATE products SET tracks_inventory=0 WHERE tracks_inventory IS NULL;")
    conn.commit()


def ensure_taxonomy_support_objects(conn: sqlite3.Connection) -> None:
    """Ensure the local Shopify taxonomy support tables/views exist."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS shopify_taxonomy_roots (
          id TEXT PRIMARY KEY,
          name TEXT NOT NULL,
          code TEXT,
          active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
          fetched_at TEXT,
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_taxonomy_roots_name ON shopify_taxonomy_roots(name);
        CREATE INDEX IF NOT EXISTS idx_taxonomy_roots_active ON shopify_taxonomy_roots(active);

        CREATE TABLE IF NOT EXISTS shopify_taxonomy_nodes (
          id TEXT PRIMARY KEY,
          code TEXT,
          name TEXT NOT NULL,
          parent_id TEXT REFERENCES shopify_taxonomy_nodes(id) ON DELETE CASCADE,
          level INTEGER CHECK(level IS NULL OR level >= 0),
          path TEXT,
          is_root INTEGER NOT NULL DEFAULT 0 CHECK(is_root IN (0,1)),
          active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
          created_at TEXT NOT NULL DEFAULT (datetime('now')),
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS idx_stn_parent ON shopify_taxonomy_nodes(parent_id);
        CREATE INDEX IF NOT EXISTS idx_stn_level ON shopify_taxonomy_nodes(level);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_stn_path ON shopify_taxonomy_nodes(path);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_stn_code ON shopify_taxonomy_nodes(code) WHERE code IS NOT NULL;

        CREATE TABLE IF NOT EXISTS category_attribute_meta (
          attr_key TEXT PRIMARY KEY,
          type TEXT,
          enabled_in_db INTEGER NOT NULL DEFAULT 1 CHECK(enabled_in_db IN (0,1)),
          write_empty_db INTEGER NOT NULL DEFAULT 0 CHECK(write_empty_db IN (0,1)),
          push_to_shop INTEGER NOT NULL DEFAULT 1 CHECK(push_to_shop IN (0,1)),
          write_empty_shop INTEGER NOT NULL DEFAULT 0 CHECK(write_empty_shop IN (0,1)),
          updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS category_attribute_values (
          attr_key TEXT NOT NULL,
          value TEXT NOT NULL,
          sort_order INTEGER NOT NULL DEFAULT 0,
          is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
          updated_at TEXT NOT NULL DEFAULT (datetime('now')),
          PRIMARY KEY (attr_key, value)
        );
        CREATE INDEX IF NOT EXISTS idx_cav_attr ON category_attribute_values(attr_key);

        CREATE TABLE IF NOT EXISTS category_value_cache (
          category_gid TEXT NOT NULL,
          attribute_name TEXT NOT NULL,
          value_name TEXT NOT NULL,
          value_gid TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT (datetime('now')),
          PRIMARY KEY (category_gid, attribute_name, value_name)
        );
        CREATE INDEX IF NOT EXISTS idx_cvc_cat_attr ON category_value_cache(category_gid, attribute_name);

        CREATE TABLE IF NOT EXISTS category_value_alias (
          attr_key TEXT NOT NULL,
          alias_name TEXT NOT NULL,
          canon_name TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT (datetime('now')),
          PRIMARY KEY (attr_key, alias_name)
        );

        CREATE TABLE IF NOT EXISTS category_value_alias_cat (
          category_gid TEXT NOT NULL,
          attr_key TEXT NOT NULL,
          alias_name TEXT NOT NULL,
          canon_name TEXT NOT NULL,
          updated_at TEXT NOT NULL DEFAULT (datetime('now')),
          PRIMARY KEY (category_gid, attr_key, alias_name)
        );
        """
    )

    root_cols = {r["name"] for r in conn.execute("PRAGMA table_info(shopify_taxonomy_roots);").fetchall()}
    for col_name, col_type in (
        ("code", "TEXT"),
        ("active", "INTEGER NOT NULL DEFAULT 1"),
        ("fetched_at", "TEXT"),
        ("created_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
        ("updated_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
    ):
        if col_name not in root_cols:
            conn.execute(f"ALTER TABLE shopify_taxonomy_roots ADD COLUMN {col_name} {col_type};")

    node_cols = {r["name"] for r in conn.execute("PRAGMA table_info(shopify_taxonomy_nodes);").fetchall()}
    for col_name, col_type in (
        ("code", "TEXT"),
        ("parent_id", "TEXT"),
        ("level", "INTEGER"),
        ("path", "TEXT"),
        ("is_root", "INTEGER NOT NULL DEFAULT 0"),
        ("active", "INTEGER NOT NULL DEFAULT 1"),
        ("created_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
        ("updated_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
    ):
        if col_name not in node_cols:
            conn.execute(f"ALTER TABLE shopify_taxonomy_nodes ADD COLUMN {col_name} {col_type};")

    meta_cols = {r["name"] for r in conn.execute("PRAGMA table_info(category_attribute_meta);").fetchall()}
    for col_name, col_type in (
        ("type", "TEXT"),
        ("enabled_in_db", "INTEGER NOT NULL DEFAULT 1"),
        ("write_empty_db", "INTEGER NOT NULL DEFAULT 0"),
        ("push_to_shop", "INTEGER NOT NULL DEFAULT 1"),
        ("write_empty_shop", "INTEGER NOT NULL DEFAULT 0"),
        ("updated_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
    ):
        if col_name not in meta_cols:
            conn.execute(f"ALTER TABLE category_attribute_meta ADD COLUMN {col_name} {col_type};")

    value_cols = {r["name"] for r in conn.execute("PRAGMA table_info(category_attribute_values);").fetchall()}
    for col_name, col_type in (
        ("sort_order", "INTEGER NOT NULL DEFAULT 0"),
        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
        ("updated_at", "TEXT NOT NULL DEFAULT (datetime('now'))"),
    ):
        if col_name not in value_cols:
            conn.execute(f"ALTER TABLE category_attribute_values ADD COLUMN {col_name} {col_type};")

    conn.execute("DROP VIEW IF EXISTS v_shopify_taxonomy_leafs;")
    conn.execute(
        """
        CREATE VIEW v_shopify_taxonomy_leafs AS
        SELECT n.*
          FROM shopify_taxonomy_nodes n
          LEFT JOIN shopify_taxonomy_nodes c
            ON c.parent_id = n.id
           AND COALESCE(c.active, 1) = 1
         WHERE c.id IS NULL
           AND COALESCE(n.active, 1) = 1
        """
    )
    conn.commit()


def _ensure_collection_tracking_columns_v1(conn: sqlite3.Connection) -> None:
    def _table_exists(name: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (name,),
        ).fetchone()
        return row is not None

    def _ensure_columns(table: str, columns: list[tuple[str, str]]) -> None:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}
        if not cols:
            return
        for col_name, col_type in columns:
            if col_name not in cols:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type};")
                except Exception:
                    pass

    if _table_exists("collections"):
        _ensure_columns(
            "collections",
            [
                ("description_html", "TEXT"),
                ("sort_order", "TEXT"),
                ("products_count", "INTEGER"),
                ("rule_set_json", "TEXT"),
                ("image_width", "INTEGER"),
                ("image_height", "INTEGER"),
                ("created_at_shopify", "TEXT"),
                ("updated_at_shopify", "TEXT"),
                ("collection_type", "TEXT"),
                ("changed", "INTEGER NOT NULL DEFAULT 0"),
                ("changed_columns", "TEXT NOT NULL DEFAULT ''"),
                ("sync_state", "TEXT NOT NULL DEFAULT 'none'"),
                ("deleted", "INTEGER NOT NULL DEFAULT 0"),
                ("image_file_gid", "TEXT"),
            ],
        )
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_collections_changed ON collections(changed);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_collections_deleted ON collections(deleted);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_collections_sync_state ON collections(sync_state);")
        except Exception:
            pass
        try:
            conn.execute(
                """
                UPDATE collections
                SET sync_state='none'
                WHERE sync_state IS NULL
                   OR trim(sync_state)=''
                   OR lower(sync_state) NOT IN ('none','pending','priority','error')
                """
            )
        except Exception:
            pass

    if _table_exists("collection_metafields"):
        _ensure_columns(
            "collection_metafields",
            [
                ("changed", "INTEGER NOT NULL DEFAULT 0"),
                ("changed_columns", "TEXT NOT NULL DEFAULT ''"),
            ],
        )
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collection_metafields_changed ON collection_metafields(changed);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collection_metafields_collection_id ON collection_metafields(collection_id);"
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uidx_collection_metafields_cid_ns_key "
                "ON collection_metafields(collection_id, namespace, key);"
            )
        except Exception:
            pass

    if _table_exists("collection_media"):
        _ensure_columns(
            "collection_media",
            [
                ("changed", "INTEGER NOT NULL DEFAULT 0"),
                ("changed_columns", "TEXT NOT NULL DEFAULT ''"),
                ("deleted", "INTEGER NOT NULL DEFAULT 0"),
            ],
        )
        try:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_collection_media_changed ON collection_media(changed);"
            )
        except Exception:
            pass

    conn.commit()


def _ensure_query_profiler_tables(conn: sqlite3.Connection) -> None:
    has_query_log = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='query_log' LIMIT 1"
    ).fetchone() is not None
    if not has_query_log:
        conn.execute(
            """
            CREATE TABLE query_log (
              id INTEGER PRIMARY KEY,
              scope TEXT NOT NULL DEFAULT 'db',
              fingerprint TEXT NOT NULL,
              sample_sql TEXT NOT NULL,
              normalized_sql TEXT NOT NULL,
              first_seen TEXT NOT NULL,
              last_seen TEXT NOT NULL,
              exec_count INTEGER NOT NULL DEFAULT 0,
              total_ms REAL NOT NULL DEFAULT 0,
              max_ms REAL NOT NULL DEFAULT 0,
              avg_ms REAL NOT NULL DEFAULT 0,
              total_rows INTEGER NOT NULL DEFAULT 0,
              last_rows INTEGER NOT NULL DEFAULT 0,
              last_plan_json TEXT NULL,
              notes TEXT NULL
            )
            """
        )

    has_index_registry = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_registry' LIMIT 1"
    ).fetchone() is not None
    if not has_index_registry:
        conn.execute(
            """
            CREATE TABLE index_registry (
              id INTEGER PRIMARY KEY,
              table_name TEXT NOT NULL,
              index_name TEXT NOT NULL UNIQUE,
              ddl TEXT NOT NULL,
              created_at TEXT NOT NULL,
              source TEXT NOT NULL DEFAULT 'manual',
              enabled INTEGER NOT NULL DEFAULT 1,
              notes TEXT NULL
            )
            """
        )

    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_query_log_last_seen ON query_log(last_seen);
        CREATE INDEX IF NOT EXISTS idx_query_log_fingerprint ON query_log(fingerprint);
        CREATE INDEX IF NOT EXISTS idx_index_registry_table ON index_registry(table_name);
        """
    )
    conn.commit()
