from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from myshopmadeeasy.db.database import open_or_create_db
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.sync.bulk_ingest import (
    ingest_collections_metadata_jsonl,
    ingest_products_bulk_jsonl,
    ingest_variants_media_jsonl,
)


# Prefer canonical client.py, but fallback if your project still has shopify_client.py
from myshopmadeeasy.shopify.client import ShopifyClient  # type: ignore
from myshopmadeeasy.ui.error_reporting import classify_bulk_sync_error


DEFAULT_DB_PATH = Path.home() / "Documents" / "mq.sqlite"


def _resolve_credentials(db: ProductDatabase, args: argparse.Namespace) -> Dict[str, str]:
    """Resolve Shopify credentials with DB-first behavior for bound databases."""

    def _norm(value: str) -> str:
        return str(value or "").strip().lower().replace("https://", "").replace("http://", "").strip("/")

    arg_shop = str(args.shop_domain or "").strip()
    arg_token = str(args.admin_token or "").strip()
    arg_ver = str(args.api_version or "").strip()
    env_shop = str(os.environ.get("SHOPIFY_SHOP_DOMAIN") or "").strip()
    env_token = str(os.environ.get("SHOPIFY_ADMIN_TOKEN") or "").strip()
    env_ver = str(os.environ.get("SHOPIFY_API_VERSION") or "").strip()

    try:
        cfg = db.get_shopify_config() or {}
    except Exception:
        cfg = {}

    db_shop = str(cfg.get("shop_domain") or "").strip()
    db_token = str(cfg.get("access_token") or "").strip()
    db_ver = str(cfg.get("api_version") or "").strip()

    if db_shop:
        requested_shop = arg_shop or env_shop
        if requested_shop and _norm(requested_shop) != _norm(db_shop):
            raise RuntimeError(
                f"This database is bound to {db_shop}. Refusing to use credentials for {requested_shop}. "
                "Create a new DB or clear shopify_config."
            )
        shop_domain = db_shop
        admin_token = db_token
        api_version = db_ver or "2025-10"
    else:
        # Unbound DB: CLI > env > DB fallback.
        shop_domain = arg_shop or env_shop or db_shop
        admin_token = arg_token or env_token or db_token
        api_version = arg_ver or env_ver or db_ver or "2025-10"

    missing = [k for k, v in {
        "shop_domain": shop_domain,
        "admin_token": admin_token,
        "api_version": api_version,
    }.items() if not v]

    if missing:
        raise RuntimeError(
            "Missing Shopify credentials: " + ", ".join(missing)
            + ". For bound databases, configure credentials in shopify_config (Settings). "
            + "For unbound databases, you can provide CLI args or env vars "
            + "(SHOPIFY_SHOP_DOMAIN/SHOPIFY_ADMIN_TOKEN/SHOPIFY_API_VERSION)."
        )

    return {"shop_domain": shop_domain, "admin_token": admin_token, "api_version": api_version}


def _list_tables(conn) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r[0] for r in rows]


def _print_op(label: str, op: Dict[str, Any]) -> None:
    op_id = op.get("id")
    status = op.get("status")
    url = op.get("url")
    err = op.get("errorCode")
    print(f"[{label}] id={op_id} status={status} errorCode={err} url={'<present>' if url else '<missing>'}")

def _log_event(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}))

def _count_table(conn, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def main(argv: Optional[list[str]] = None) -> None:
    p = argparse.ArgumentParser(description="Bootstrap bulk sync into local SQLite DB")
    p.add_argument("--db-path", default=str(DEFAULT_DB_PATH), help="SQLite database file")
    p.add_argument("--shop-domain", default="", help="Shopify shop domain, e.g. mystore.myshopify.com")
    p.add_argument("--admin-token", default="", help="Shopify Admin API access token")
    p.add_argument("--api-version", default="", help="Shopify Admin API version, e.g. 2025-01")
    p.add_argument("--batch-size", type=int, default=5000, help="Ingest batch size")
    args = p.parse_args(argv)

    db_path = Path(args.db_path).expanduser()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    print(f"[db] opening: {db_path}")
    conn = open_or_create_db(db_path)

    # sanity
    tables = _list_tables(conn)
    print(f"[db] tables ({len(tables)}): {tables}")
    if "products" not in tables:
        raise RuntimeError("DB init failed: table 'products' missing (schema not initialized).")

    db = ProductDatabase(conn)
    creds = _resolve_credentials(db, args)
    print(f"[shopify] shop={creds['shop_domain']} api_version={creds['api_version']}")

    client = ShopifyClient(
        shop_url=creds["shop_domain"],
        admin_token=creds["admin_token"],
        api_version=creds["api_version"],
    )

    # One consistent timestamp label across both ingests
    now = conn.execute("SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')").fetchone()[0]
    batch_size = int(args.batch_size)

    # 1) PRODUCTS bulk (products + variants + metafields + media + membership)
    _log_event("bulk_start", label="products")
    print("[run] products bulk…")
    op_products = client.run_bulk_products_index()
    _log_event(
        "bulk_complete",
        label="products",
        status=op_products.get("status"),
        errorCode=op_products.get("errorCode"),
        url_present=bool(op_products.get("url")),
    )
    _print_op("products", op_products)
    url_products = str(op_products.get("url") or "").strip()
    if not url_products:
        raise RuntimeError("Products bulk completed but URL missing")

    _log_event("ingest_start", label="products")
    print("[ingest] products JSONL…")
    ingest_products_bulk_jsonl(conn, url_products, job_mark_now=now, batch_size=batch_size)
    p_cnt_after = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    print(f"[ingest] products done, count: {p_cnt_after}")
    _log_event(
        "post_ingest_counts",
        label="products",
        counts={
            "products": _count_table(conn, "products"),
            "product_variants": _count_table(conn, "product_variants"),
            "product_metafields": _count_table(conn, "product_metafields"),
            "product_media": _count_table(conn, "product_media"),
            "collections": _count_table(conn, "collections"),
            "collection_products_cache": _count_table(conn, "collection_products_cache"),
        },
    )

    # 2) VARIANT MEDIA bulk (variant -> media links)
    _log_event("bulk_start", label="variant_media")
    print("[run] variant media bulk…")
    op_var_media = client.run_bulk_variants_media_index()
    _log_event(
        "bulk_complete",
        label="variant_media",
        status=op_var_media.get("status"),
        errorCode=op_var_media.get("errorCode"),
        url_present=bool(op_var_media.get("url")),
    )
    _print_op("variant_media", op_var_media)
    url_var_media = str(op_var_media.get("url") or "").strip()
    if not url_var_media:
        raise RuntimeError("Variant media bulk completed but URL missing")

    _log_event("ingest_start", label="variant_media")
    print("[ingest] variant media JSONL…")
    ingest_variants_media_jsonl(conn, url_var_media, job_mark_now=now, batch_size=batch_size)
    try:
        vm_cnt_after = _count_table(conn, "variant_media")
        print(f"[ingest] variant_media done, count: {vm_cnt_after}")
        _log_event(
            "post_ingest_counts",
            label="variant_media",
            counts={"variant_media": vm_cnt_after},
        )
    except Exception as e:
        print(f"[ingest] variant_media count failed: {e}")

    # 3) COLLECTIONS METADATA bulk (Option B)
    _log_event("bulk_start", label="collections_metadata")
    print("[run] collections metadata bulk…")
    op_cols = client.run_bulk_collections_metadata_index()
    _log_event(
        "bulk_complete",
        label="collections_metadata",
        status=op_cols.get("status"),
        errorCode=op_cols.get("errorCode"),
        url_present=bool(op_cols.get("url")),
    )
    _print_op("collections_metadata", op_cols)
    url_cols = str(op_cols.get("url") or "").strip()
    if not url_cols:
        raise RuntimeError("Collections metadata bulk completed but URL missing")

    _log_event("ingest_start", label="collections_metadata")
    print("[ingest] collections metadata JSONL…")
    ingest_collections_metadata_jsonl(conn, url_cols, job_mark_now=now, batch_size=batch_size)
    c_cnt_after = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
    print(f"[ingest] collections done, count: {c_cnt_after}")
    _log_event(
        "post_ingest_counts",
        label="collections_metadata",
        counts={
            "collections": _count_table(conn, "collections"),
            "collection_products_cache": _count_table(conn, "collection_products_cache"),
        },
    )

    # quick counts
    try:
        p_cnt = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
        c_cnt = conn.execute("SELECT COUNT(*) FROM collections").fetchone()[0]
        print(f"[done] products={p_cnt} collections={c_cnt}")
    except Exception as e:
        print(f"[done] ingest finished, count check failed: {e}")

    print("[done] bootstrap sync completed")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        info = classify_bulk_sync_error(e)
        print(f"[error] {info.get('title')}: {info.get('summary')}")
        print(f"[action] {info.get('action')}")
        print(f"[details] {info.get('details')}")
        raise SystemExit(1) from e
