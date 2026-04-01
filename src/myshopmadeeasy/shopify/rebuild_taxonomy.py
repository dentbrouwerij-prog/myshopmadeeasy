# src/prodlink/importers/rebuild_taxonomy.py
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path
from typing import Optional, Dict, Callable

from myshopmadeeasy.config import DB_PATH
from myshopmadeeasy.shopify.taxonomy import (
    clear_shopify_config_override,
    fetch_and_store_taxonomy_db,
    refresh_category_value_cache,
    refresh_category_allowed_values_from_taxonomy,
    ensure_shop_category_text_definitions_from_db,
    set_shopify_config_override_from_db,
)

# ---------------------------------------------------------------------
# Alleen afgeleide taxonomy-artifacts droppen/hermaken (veilig)
#  - shopify_taxonomy_nodes
#  - category_value_cache
#  - v_shopify_taxonomy_leafs
# NIET de basis-tabellen zoals category_attribute_meta/values droppen.
# ---------------------------------------------------------------------

_DERIVED_DDL_DROP = """
PRAGMA foreign_keys = OFF;
DROP VIEW  IF EXISTS v_shopify_taxonomy_leafs;
DROP TABLE IF EXISTS shopify_taxonomy_nodes;
DROP TABLE IF EXISTS category_value_cache;
PRAGMA foreign_keys = ON;
"""

_DERIVED_DDL_CREATE = """
PRAGMA foreign_keys = ON;

-- Shopify taxonomy nodes
CREATE TABLE IF NOT EXISTS shopify_taxonomy_nodes (
  id         TEXT PRIMARY KEY,                               -- gid://shopify/TaxonomyCategory/aa-...
  code       TEXT,
  name       TEXT NOT NULL,
  parent_id  TEXT REFERENCES shopify_taxonomy_nodes(id) ON DELETE CASCADE,
  level      INTEGER CHECK(level IS NULL OR level >= 0),
  path       TEXT,
  is_root    INTEGER DEFAULT 0 CHECK(is_root IN (0,1)),
  active     INTEGER DEFAULT 1 CHECK(active IN (0,1)),
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX        IF NOT EXISTS idx_stn_parent  ON shopify_taxonomy_nodes(parent_id);
CREATE INDEX        IF NOT EXISTS idx_stn_level   ON shopify_taxonomy_nodes(level);
CREATE UNIQUE INDEX IF NOT EXISTS uq_stn_path     ON shopify_taxonomy_nodes(path);
CREATE UNIQUE INDEX IF NOT EXISTS uq_stn_code     ON shopify_taxonomy_nodes(code) WHERE code IS NOT NULL;

-- Leaf view
CREATE VIEW v_shopify_taxonomy_leafs AS
SELECT n.*
FROM shopify_taxonomy_nodes n
LEFT JOIN shopify_taxonomy_nodes c
  ON c.parent_id = n.id AND COALESCE(c.active,1)=1
WHERE c.id IS NULL AND COALESCE(n.active,1)=1;

-- Per-category cache (name -> gid)
CREATE TABLE IF NOT EXISTS category_value_cache (
  category_gid   TEXT NOT NULL,
  attribute_name TEXT NOT NULL,
  value_name     TEXT NOT NULL,
  value_gid      TEXT NOT NULL,
  updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (category_gid, attribute_name, value_name)
);
CREATE INDEX IF NOT EXISTS idx_cvc_cat_attr ON category_value_cache(category_gid, attribute_name);
"""

def _emit(log: Optional[Callable[[Dict], None]], ev: Dict):
    if log:
        try:
            log(ev)
        except Exception:
            pass

# ---------------------------------------------------------------------
# Publieke helpers
# ---------------------------------------------------------------------

def rebuild_schema(conn: sqlite3.Connection, log: Optional[Callable[[Dict], None]] = None) -> None:
    """
    Drop & create alleen afgeleide taxonomy-objecten (nodes/cache/view).
    Basis-tabellen en user data blijven intact.
    """
    _emit(log, {"event": "schema_derived_drop_create_begin"})
    conn.executescript(_DERIVED_DDL_DROP + _DERIVED_DDL_CREATE)
    _emit(log, {"event": "schema_derived_ok"})

def bootstrap_from_shopify(
    conn: sqlite3.Connection,
    *,
    force_taxonomy: bool,
    cache_only_used: bool,
    max_categories: Optional[int],
    ensure_defs_on_shop: bool,
    log: Optional[Callable[[Dict], None]] = None,
) -> Dict[str, int]:
    """
    1) Shopify Taxonomy → shopify_taxonomy_nodes
    2) Per-category allowed values (choice lists) → category_value_cache
    3) Globale union → category_attribute_meta/values
    4) (optioneel) Definitions op de shop bijwerken
    """
    stats = {
        "taxonomy_nodes": 0,
        "cache_rows": 0,
        "defs": 0,
        "values_upserted": 0,
        "shop_defs_created": 0,
        "shop_defs_updated": 0,
    }

    # 1) taxonomy nodes
    _emit(log, {"event": "taxonomy_fetch"})
    tx = fetch_and_store_taxonomy_db(conn, max_age_days=30, force=force_taxonomy)
    stats["taxonomy_nodes"] = int(tx.get("nodes") or 0)
    _emit(log, {"event": "taxonomy_ok", "nodes": stats["taxonomy_nodes"], "updated": bool(tx.get("updated"))})

    # 2) per-category cache
    _emit(log, {"event": "cache_begin", "only_used": cache_only_used, "max": max_categories})
    cs = refresh_category_value_cache(
        conn,
        only_used_categories=cache_only_used,
        max_categories=max_categories,
        ensure_fresh=False,  # net opgehaald
        keys=None,           # alle choice lists
    )
    stats["cache_rows"] = int(cs.get("rows_upserted") or 0)
    _emit(log, {"event": "cache_ok", "rows": stats["cache_rows"], "visited": cs.get("visited_categories", 0)})

    # 3) global union → category_attribute_meta / category_attribute_values
    _emit(log, {"event": "union_begin"})
    us = refresh_category_allowed_values_from_taxonomy(
        conn,
        only_used_categories=cache_only_used,
        ensure_fresh=False,   # cache zojuist gevuld
        use_cache=True,
        combine="union",
        min_count=1,
    )
    stats["defs"] = int(us.get("defs") or 0)
    stats["values_upserted"] = int(us.get("values_upserted") or 0)
    _emit(log, {"event": "union_ok", "defs": stats["defs"], "values": stats["values_upserted"]})

    # 4) optioneel: definities op de shop (namespace='category')
    if ensure_defs_on_shop:
        _emit(log, {"event": "shop_defs_begin"})
        ds = ensure_shop_category_text_definitions_from_db(conn)
        stats["shop_defs_created"] = int(ds.get("created") or 0)
        stats["shop_defs_updated"] = int(ds.get("updated") or 0)
        _emit(log, {"event": "shop_defs_ok", **ds})

    _emit(log, {"event": "done", **stats})
    return stats

# ---------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Rebuild taxonomy (derived) and import fresh data from Shopify.")
    ap.add_argument("--db-path", default=str(DB_PATH), help="SQLite database file")
    ap.add_argument("--schema", action="store_true", help="Drop & create derived taxonomy tables/views")
    ap.add_argument("--force", action="store_true", help="Force refetch of Shopify taxonomy even if fresh")
    ap.add_argument("--only-used", action="store_true", help="Scan only categories present in products.shopify_category_id")
    ap.add_argument("--max-categories", type=int, default=None, help="Limit number of categories to scan for the cache")
    ap.add_argument("--ensure-shop-defs", action="store_true", help="Upsert `category.*` metafield definitions on the shop from DB")
    ap.add_argument("--quiet", action="store_true", help="Minimal console output")
    args = ap.parse_args()

    def _log(ev: Dict):
        if not args.quiet:
            print(ev)

    db_path = Path(args.db_path).expanduser()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON;")

    try:
        set_shopify_config_override_from_db(conn)
        if args.schema:
            rebuild_schema(conn, log=_log)
            conn.commit()

        stats = bootstrap_from_shopify(
            conn,
            force_taxonomy=args.force,
            cache_only_used=args.only_used,
            max_categories=args.max_categories,
            ensure_defs_on_shop=args.ensure_shop_defs,
            log=_log,
        )
        conn.commit()
        if not args.quiet:
            print("[rebuild] OK:", stats)
    finally:
        clear_shopify_config_override()
        try:
            conn.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()
