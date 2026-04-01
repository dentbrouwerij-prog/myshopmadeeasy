from __future__ import annotations

import json
from collections import Counter
import requests
import sqlite3
from datetime import datetime, timezone
from typing import Dict, Any, List, Iterable, Set
from collections.abc import Callable
from myshopmadeeasy.utils.cache_utils import remove_cached_image_urls

# -------------------------
# helpers
# -------------------------

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _chunks(lst: List[tuple], size: int):
    for i in range(0, len(lst), size):
        yield lst[i:i + size]


def _iter_jsonl_objects(
    url: str,
    cancel_cb: Callable[[], bool] | None = None,
    every_n_lines_cb: Callable[[int], None] | None = None,
    every_n_lines: int = 250,
):
    with requests.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        line_no = 0
        for raw_line in r.iter_lines(decode_unicode=True):
            line_no += 1
            if (line_no % every_n_lines) == 0:
                _check_cancel(cancel_cb)
                if every_n_lines_cb is not None:
                    try:
                        every_n_lines_cb(line_no)
                    except Exception:
                        pass
            if not raw_line:
                continue
            obj = json.loads(raw_line)
            typename = obj.get("__typename")
            gid = str(obj.get("id") or "")
            parent = obj.get("__parentId")
            yield line_no, typename, gid, parent, obj


# -------------------------
# cancellation helpers
# -------------------------
class BulkIngestCancelled(RuntimeError):
    pass


def _check_cancel(cancel_cb: Callable[[], bool] | None) -> None:
    if cancel_cb is not None:
        try:
            if bool(cancel_cb()):
                raise BulkIngestCancelled("cancelled")
        except BulkIngestCancelled:
            raise
        except Exception:
            # If cancel callback itself fails, ignore and continue.
            return


def _collection_type_from_obj(obj: Dict[str, Any]) -> str:
    rule_set = obj.get("ruleSet") or {}
    if isinstance(rule_set, dict):
        rules = rule_set.get("rules")
        if isinstance(rules, list) and any(isinstance(r, dict) for r in rules):
            return "SMART"
    return "MANUAL"


def _collection_products_count(obj: Dict[str, Any]) -> int | None:
    raw = obj.get("productsCount")
    if isinstance(raw, dict):
        raw = raw.get("count")
    try:
        return int(raw)
    except Exception:
        return None


def _collection_rule_set_json(obj: Dict[str, Any]) -> str | None:
    rule_set = obj.get("ruleSet")
    if not isinstance(rule_set, dict):
        return None
    try:
        return json.dumps(rule_set, ensure_ascii=False)
    except Exception:
        return None


# -------------------------
# main ingest
# -------------------------

def ingest_products_bulk_jsonl(
    conn: sqlite3.Connection,
    url: str,
    *,
    job_mark_now: str | None = None,
    batch_size: int = 5000,
    mirror_mode: str = "full",
    cancel_cb: Callable[[], bool] | None = None,
    progress_cb: Callable[[Dict[str, Any]], None] | None = None,
) -> None:
    """
    Ingest Shopify Bulk Operation JSONL for:
    - products
    - product_variants
    - product_metafields
    - product_media (all media types)
    - collections (metadata or membership)

    Assumptions:
    - JSONL follows Shopify bulk format with __typename and __parentId
    - conn is a live sqlite3 connection (same thread)
    - performs a 'true mirror sweep' for products (marking unseen products as deleted)
    """

    if not job_mark_now:
        job_mark_now = utc_now()

    cur = conn.cursor()

    mirror_mode_norm = str(mirror_mode or "full").strip().lower()
    full_mirror = mirror_mode_norm != "incremental"

    if full_mirror:
        # True mirror sweep: every local product row must be replaced by Shopify state.
        try:
            cur.execute("UPDATE products SET seen=0, changed=0, changed_columns='', deleted=0")
        except Exception:
            # products table may not exist yet
            pass
        for table in ("product_metafields", "product_media", "product_variants"):
            try:
                cur.execute(f"UPDATE {table} SET changed=0, changed_columns=''")
            except Exception:
                pass

        # True mirror for collection membership cache (rebuilt from bulk)
        try:
            cur.execute("DELETE FROM collection_products_cache")
            cur.execute("DELETE FROM collection_products_sync")
        except Exception:
            # collection tables may not exist yet
            pass

    # True mirror for normalized variant selected options (re-built from bulk)
    try:
        # Tables product_options and product_variant_selected_options have been removed.
        # This is a cumulative migration step for developer comfort.
        cur.execute("DROP TABLE IF EXISTS product_options")
        cur.execute("DROP TABLE IF EXISTS product_variant_selected_options")
    except Exception:
        pass

    try:
        conn.commit()
    except Exception:
        pass
    _check_cancel(cancel_cb)

    # -------------------------
    # SQL (executemany-ready)
    # -------------------------
    SQL_UPSERT_PRODUCT = """
                         INSERT INTO products (shopify_gid, \
                                               handle, \
                                               title, \
                                               vendor, \
                                               product_type, \
                                               status, \
                                               tags, \
                                               body_html, \
                                               description, \
                                               seo_title, \
                                               seo_description, \
                                               template_suffix, \
                                               created_at_shopify, \
                                               updated_at_shopify, \
                                               published_at_shopify, \
                                               category, \
                                               featured_media_json, \
                                               media_json, \
                                               price_range_v2_json, \
                                               option1_name, \
                                               option1_values_json, \
                                               option2_name, \
                                               option2_values_json, \
                                               option3_name, \
                                               option3_values_json, \
                                               total_inventory, \
                                               tracks_inventory, \
                                               online_store_url, \
                                               online_store_preview_url, \
                                               raw_json, \
                                               changed, \
                                               changed_columns, \
                                               deleted, \
                                               created_at, \
                                               updated_at, \
                                               seen)
                          VALUES (?, ?, ?, ?, ?, ?, ?, \
                                  ?, ?, \
                                  ?, ?, ?, \
                                  ?, ?, ?, \
                                  ?, \
                                  ?, ?, ?, \
                                  ?, ?, ?, ?, ?, ?, \
                                  ?, ?, \
                                  ?, ?, \
                                  ?, \
                                  ?, ?, ?, \
                                  ?, ?, \
                                  1)
                          ON CONFLICT(shopify_gid) DO UPDATE SET handle                   = excluded.handle,
                                                                 title                    = excluded.title,
                                                                 vendor                   = excluded.vendor,
                                                                 product_type             = excluded.product_type,
                                                                 status                   = excluded.status,
                                                                 tags                     = excluded.tags,

                                                                 body_html                = excluded.body_html,
                                                                 description              = excluded.description,

                                                                 seo_title                = excluded.seo_title,
                                                                 seo_description          = excluded.seo_description,
                                                                 template_suffix          = excluded.template_suffix,

                                                                 created_at_shopify       = excluded.created_at_shopify,
                                                                 updated_at_shopify       = excluded.updated_at_shopify,
                                                                 published_at_shopify     = excluded.published_at_shopify,

                                                                 category                 = excluded.category,

                                                                 featured_media_json      = excluded.featured_media_json,
                                                                 media_json               = excluded.media_json,
                                                                 price_range_v2_json      = excluded.price_range_v2_json,

                                                                 option1_name             = excluded.option1_name,
                                                                 option1_values_json      = excluded.option1_values_json,
                                                                 option2_name             = excluded.option2_name,
                                                                 option2_values_json      = excluded.option2_values_json,
                                                                 option3_name             = excluded.option3_name,
                                                                 option3_values_json      = excluded.option3_values_json,

                                                                 total_inventory          = excluded.total_inventory,
                                                                tracks_inventory         = excluded.tracks_inventory,

                                                                online_store_url         = excluded.online_store_url,
                                                                online_store_preview_url = excluded.online_store_preview_url,

                                                                raw_json                 = excluded.raw_json,
                                                                changed                  = 0,
                                                                changed_columns          = '',
                                                                deleted                  = 0,
                                                                updated_at               = excluded.updated_at,
                                                                seen                     = 1 \
                         """

    variant_columns = None
    try:
        cols = conn.execute("PRAGMA table_info(product_variants)").fetchall()
        if cols:
            variant_columns = {str(c[1]) for c in cols if c and len(c) > 1}
    except Exception:
        variant_columns = None

    optional_variant_cols = (
        "inventory_item_gid",
        "inventory_tracked",
        "requires_shipping",
        "weight",
        "weight_unit",
    )
    missing_variant_cols = []
    if variant_columns:
        missing_variant_cols = [c for c in optional_variant_cols if c not in variant_columns]
        if missing_variant_cols:
            print(json.dumps({
                "event": "bulk_variant_missing_columns",
                "missing_columns": missing_variant_cols,
            }))

    variant_columns_list = [
        "shopify_gid",
        "product_id",
        "inventory_item_gid",
        "created_at_shopify",
        "updated_at_shopify",
        "title",
        "position",
        "sku",
        "barcode",
        "price",
        "compare_at_price",
        "taxable",
        "requires_shipping",
        "weight",
        "weight_unit",
        "inventory_policy",
        "inventory_tracked",
        "available_for_sale",
        "option1",
        "option2",
        "option3",
        "raw_json",
        "created_at",
        "updated_at",
    ]
    if variant_columns:
        variant_columns_list = [
            c for c in variant_columns_list
            if c in variant_columns or c in ("shopify_gid", "product_id")
        ]

    SQL_UPSERT_VARIANT = f"""
        INSERT OR REPLACE INTO product_variants (
          {", ".join(variant_columns_list)}
        )
        VALUES ({", ".join(["?"] * len(variant_columns_list))})
        """

    SQL_UPSERT_METAFIELD = """
    INSERT INTO product_metafields (
      product_id, shopify_gid,
      namespace, key, type, value,
      raw_json, changed, changed_columns, created_at, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
    ON CONFLICT(product_id, namespace, key) DO UPDATE SET
      type=excluded.type,
      value=excluded.value,
      raw_json=excluded.raw_json,
      changed=0,
      changed_columns='',
      updated_at=excluded.updated_at
    """

    # Canonical: ingest ALL media into product_media
    SQL_UPSERT_MEDIA = """
        INSERT INTO product_media (
          product_id, shopify_gid,
          media_type, url, alt_text,
          position, preview_image_url, sources_json,
          raw_json, changed, changed_columns, created_at, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?)
        ON CONFLICT(product_id, shopify_gid) DO UPDATE SET
          media_type=excluded.media_type,
          url=excluded.url,
          alt_text=excluded.alt_text,
          position=excluded.position,
          preview_image_url=excluded.preview_image_url,
          sources_json=excluded.sources_json,
          raw_json=excluded.raw_json,
          changed=0,
          changed_columns='',
          updated_at=excluded.updated_at
    """

    SQL_UPSERT_COLLECTION_PRODUCT = """
                                   INSERT INTO collection_products_cache (collection_gid, product_gid, title, handle, \
                                                                          vendor, product_type, status)
                                   VALUES (?, ?, ?, ?, ?, ?, ?)
                                   ON CONFLICT(collection_gid, product_gid) DO UPDATE SET 
                                      title=excluded.title,
                                      handle=excluded.handle,
                                      vendor=excluded.vendor,
                                      product_type=excluded.product_type,
                                      status=excluded.status \
                                   """

    SQL_UPSERT_COLLECTION = """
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
    """

    # -------------------------
    # in-memory buffers
    # -------------------------

    product_rows: List[tuple] = []
    variant_rows: List[tuple] = []
    pending_variant_rows: List[tuple] = []
    metafield_rows: List[tuple] = []
    media_rows: List[tuple] = []
    pending_media_rows: List[tuple] = []
    collection_membership_rows: List[tuple] = []
    collection_metadata_rows: List[tuple] = []
    product_info: Dict[str, Dict[str, str]] = {}
    media_position_by_product: Dict[str, int] = {}
    product_gids_seen: Set[str] = set()

    # Cache product_gid -> product_id
    product_id_cache: Dict[str, int] = {}

    # -------------------------
    # stream JSONL
    # -------------------------
    type_counts: Counter[str] = Counter()
    recent_titles: List[str] = []
    try:
        for line_no, typename, gid, parent, obj in _iter_jsonl_objects(url, cancel_cb):
            type_counts[str(typename or "<missing>")] += 1

            # -------------------------
            # PRODUCT
            # -------------------------
            if typename == "Product":
                if gid:
                    product_gids_seen.add(str(gid))
                title = str(obj.get("title") or "").strip()
                if title:
                    recent_titles.append(title)
                    if len(recent_titles) > 50:
                        recent_titles = recent_titles[-50:]
                product_info[gid] = {
                    "title": str(obj.get("title") or ""),
                    "handle": str(obj.get("handle") or ""),
                    "vendor": str(obj.get("vendor") or ""),
                    "product_type": str(obj.get("productType") or ""),
                    "status": str(obj.get("status") or ""),
                }
                seo = obj.get("seo") or {}
                category = None
                pc = obj.get("productCategory") or {}
                node = (pc.get("productTaxonomyNode") or {}) if isinstance(pc, dict) else {}
                category = node.get("fullName") or node.get("name")

                featured_media_json = None
                if obj.get("featuredMedia") is not None:
                    featured_media_json = json.dumps(obj.get("featuredMedia"), ensure_ascii=False)

                media_json = None
                if obj.get("media") is not None:
                    media_json = json.dumps(obj.get("media"), ensure_ascii=False)

                price_range_json = None
                if obj.get("priceRangeV2") is not None:
                    price_range_json = json.dumps(obj.get("priceRangeV2"), ensure_ascii=False)

                # -------------------------
                # OPTIONS (flattened)
                # -------------------------
                opts = obj.get("options")
                opt1_name, opt1_values_json = None, None
                opt2_name, opt2_values_json = None, None
                opt3_name, opt3_values_json = None, None

                if isinstance(opts, list):
                    # Filter out Shopify's default "Title" option if it's the only one and has "Default Title"
                    is_default_only = (
                        len(opts) == 1 and
                        opts[0].get("name") == "Title" and
                        opts[0].get("values") == ["Default Title"]
                    )

                    if not is_default_only:
                        for i, opt in enumerate(opts):
                            if i == 0:
                                opt1_name = opt.get("name")
                                opt1_values_json = json.dumps(opt.get("values") or [], ensure_ascii=False)
                            elif i == 1:
                                opt2_name = opt.get("name")
                                opt2_values_json = json.dumps(opt.get("values") or [], ensure_ascii=False)
                            elif i == 2:
                                opt3_name = opt.get("name")
                                opt3_values_json = json.dumps(opt.get("values") or [], ensure_ascii=False)

                product_rows.append(
                    (
                        gid,
                        obj.get("handle"),
                        obj.get("title"),
                        obj.get("vendor"),
                        obj.get("productType"),
                        obj.get("status"),
                        ",".join(obj.get("tags") or []),
                        obj.get("descriptionHtml"),
                        obj.get("description"),
                        seo.get("title"),
                        seo.get("description"),
                        obj.get("templateSuffix"),
                        obj.get("createdAt"),
                        obj.get("updatedAt"),
                        obj.get("publishedAt"),
                        category,
                        featured_media_json,
                        media_json,
                        price_range_json,
                        opt1_name,
                        opt1_values_json,
                        opt2_name,
                        opt2_values_json,
                        opt3_name,
                        opt3_values_json,
                        obj.get("totalInventory"),
                        1 if obj.get("tracksInventory") else 0,
                        obj.get("onlineStoreUrl"),
                        obj.get("onlineStorePreviewUrl"),
                        json.dumps(obj, ensure_ascii=False),
                        0,
                        "",
                        0,
                        job_mark_now,
                        job_mark_now,
                    )
                )

            # -------------------------
            # VARIANT
            # -------------------------
            elif typename == "ProductVariant" and parent:
                sel = obj.get("selectedOptions")
                opt1, opt2, opt3 = "", "", ""
                if isinstance(sel, list):
                    # Shopify bulk variant data usually has options in order
                    if len(sel) >= 1: opt1 = str(sel[0].get("value") or "")
                    if len(sel) >= 2: opt2 = str(sel[1].get("value") or "")
                    if len(sel) >= 3: opt3 = str(sel[2].get("value") or "")

                available_for_sale = obj.get("availableForSale")
                if available_for_sale is not None:
                    available_for_sale = 1 if available_for_sale else 0

                taxable = obj.get("taxable")
                if taxable is not None:
                    taxable = 1 if taxable else 0

                inventory_item = obj.get("inventoryItem")
                inventory_item_gid = None
                inventory_tracked = None
                requires_shipping = None
                weight_value = None
                weight_unit = None
                if isinstance(inventory_item, dict):
                    inventory_item_gid = inventory_item.get("id")
                    if inventory_item.get("tracked") is not None:
                        inventory_tracked = 1 if inventory_item.get("tracked") else 0
                    if inventory_item.get("requiresShipping") is not None:
                        requires_shipping = 1 if inventory_item.get("requiresShipping") else 0
                    measurement = inventory_item.get("measurement") or {}
                    if isinstance(measurement, dict):
                        weight = measurement.get("weight") or {}
                        if isinstance(weight, dict):
                            weight_value = weight.get("value")
                            weight_unit = weight.get("unit")

                variant_value_map = {
                    "shopify_gid": gid,
                    "product_id": parent,  # temp, resolve later
                    "inventory_item_gid": inventory_item_gid,
                    "created_at_shopify": obj.get("createdAt"),
                    "updated_at_shopify": obj.get("updatedAt"),
                    "title": obj.get("title"),
                    "position": obj.get("position"),
                    "sku": obj.get("sku"),
                    "barcode": obj.get("barcode"),
                    "price": obj.get("price"),
                    "compare_at_price": obj.get("compareAtPrice"),
                    "taxable": taxable,
                    "requires_shipping": requires_shipping,
                    "weight": weight_value,
                    "weight_unit": weight_unit,
                    "inventory_policy": obj.get("inventoryPolicy"),
                    "inventory_tracked": inventory_tracked,
                    "available_for_sale": available_for_sale,
                    "option1": opt1,
                    "option2": opt2,
                    "option3": opt3,
                    "raw_json": json.dumps(obj, ensure_ascii=False),
                    "created_at": job_mark_now,
                    "updated_at": job_mark_now,
                }

                variant_rows.append(tuple(
                    variant_value_map.get(c) for c in variant_columns_list
                ))

            # -------------------------
            # METAFIELD
            # -------------------------
            elif typename == "Metafield" and parent:
                metafield_rows.append((
                    parent,  # product_gid temp
                    gid,
                    obj.get("namespace"),
                    obj.get("key"),
                    obj.get("type"),
                    obj.get("value"),
                    json.dumps(obj, ensure_ascii=False),
                    job_mark_now,
                    job_mark_now,
                ))

            # -------------------------
            # MEDIA (ALL TYPES)
            # -------------------------
            elif typename == "MediaImage" and parent:
                if not str(parent).startswith("gid://shopify/Product/"):
                    continue
                image = obj.get("image") or {}
                media_url = image.get("url")
                alt_text = image.get("altText")
                next_position = media_position_by_product.get(parent, 0) + 1
                media_position_by_product[parent] = next_position
                position = obj.get("position") or next_position
                preview_image_url = image.get("url") or image.get("originalSrc")
                sources_json = None

                media_rows.append((
                    parent,          # product_gid temp
                    gid,             # shopify_gid
                    "MediaImage",    # media_type
                    media_url,       # url
                    alt_text,        # alt_text
                    position,        # position
                    preview_image_url,
                    sources_json,
                    json.dumps(obj, ensure_ascii=False),
                    job_mark_now,
                    job_mark_now,
                ))

            elif typename in ("Video", "ExternalVideo", "Model3d") and parent:
                if not str(parent).startswith("gid://shopify/Product/"):
                    continue
                media_gid = gid
                media_type = typename
                alt_text = obj.get("alt") or obj.get("altText")
                next_position = media_position_by_product.get(parent, 0) + 1
                media_position_by_product[parent] = next_position
                position = obj.get("position") or next_position

                # preview image
                preview = obj.get("preview") or {}
                preview_image_url = None
                if isinstance(preview, dict):
                    preview_image = preview.get("image") or {}
                    if isinstance(preview_image, dict):
                        preview_image_url = preview_image.get("url") or preview_image.get("originalSrc")
                if not preview_image_url:
                    preview = obj.get("previewImage") or {}
                    if isinstance(preview, dict):
                        preview_image_url = preview.get("url") or preview.get("originalSrc")

                # sources_json
                sources_json = None
                sources = obj.get("sources")
                if isinstance(sources, list):
                    sources_json = json.dumps(sources, ensure_ascii=False)

                media_url = None
                if typename == "ExternalVideo":
                    media_url = obj.get("embeddedUrl")
                else:
                    if isinstance(sources, list) and sources:
                        s0 = sources[0]
                        if isinstance(s0, dict):
                            media_url = s0.get("url")

                media_rows.append((
                    parent,        # product_gid temp
                    media_gid,
                    media_type,
                    media_url,
                    alt_text,
                    position,
                    preview_image_url,
                    sources_json,
                    json.dumps(obj, ensure_ascii=False),
                    job_mark_now,
                    job_mark_now,
                ))

            # -------------------------
            # COLLECTION membership (parent=product_gid) OR metadata (no parent)
            # -------------------------
            elif typename == "Collection":
                if parent:
                    # Membership (from products bulk)
                    product_gid = str(parent)
                    collection_gid = gid

                    p = product_info.get(product_gid)
                    if not p:
                        rowp = conn.execute(
                            "SELECT title, handle, vendor, product_type, status FROM products WHERE shopify_gid=? LIMIT 1",
                            (product_gid,),
                        ).fetchone()
                        p = {
                            "title": str(rowp[0] or "") if rowp else "",
                            "handle": str(rowp[1] or "") if rowp else "",
                            "vendor": str(rowp[2] or "") if rowp else "",
                            "product_type": str(rowp[3] or "") if rowp else "",
                            "status": str(rowp[4] or "") if rowp else "",
                        }

                    collection_membership_rows.append((
                        collection_gid,
                        product_gid,
                        p["title"],
                        p["handle"],
                        p["vendor"],
                        p["product_type"],
                        p["status"],
                    ))
                else:
                    # Metadata (from collections bulk)
                    img = obj.get("image") or {}
                    collection_metadata_rows.append((
                        gid,
                        obj.get("handle"),
                        obj.get("title"),
                        obj.get("descriptionHtml"),
                        obj.get("sortOrder"),
                        _collection_products_count(obj),
                        _collection_rule_set_json(obj),
                        _collection_type_from_obj(obj),
                        img.get("url"),
                        img.get("altText"),
                        img.get("width"),
                        img.get("height"),
                        json.dumps(img, ensure_ascii=False) if img else None,
                        json.dumps(obj, ensure_ascii=False),
                        obj.get("updatedAt"),
                        job_mark_now,
                    ))

            if (line_no % 250) == 0 and progress_cb is not None:
                try:
                    progress_cb({
                        "lines": line_no,
                        "counts": dict(type_counts),
                        "last_titles": list(recent_titles),
                    })
                except Exception:
                    pass

            # -------------------------
            # flush batches
            # -------------------------
            if full_mirror and len(product_rows) >= batch_size:
                _check_cancel(cancel_cb)
                _flush_products(conn, cur, SQL_UPSERT_PRODUCT, product_rows, product_id_cache)
                product_rows.clear()
                if pending_variant_rows:
                    pending_variant_rows = _flush_variants(
                        conn, cur, SQL_UPSERT_VARIANT, pending_variant_rows, product_id_cache
                    )
                if pending_media_rows:
                    pending_media_rows = _flush_media(
                        conn, cur, SQL_UPSERT_MEDIA, pending_media_rows, product_id_cache
                    )

            if full_mirror and len(variant_rows) >= batch_size:
                _check_cancel(cancel_cb)
                pending_variant_rows.extend(
                    _flush_variants(conn, cur, SQL_UPSERT_VARIANT, variant_rows, product_id_cache)
                )
                variant_rows.clear()

            if full_mirror and len(metafield_rows) >= batch_size:
                _check_cancel(cancel_cb)
                _flush_metafields(conn, cur, SQL_UPSERT_METAFIELD, metafield_rows, product_id_cache)
                metafield_rows.clear()

            if full_mirror and len(media_rows) >= batch_size:
                _check_cancel(cancel_cb)
                pending_media_rows.extend(
                    _flush_media(conn, cur, SQL_UPSERT_MEDIA, media_rows, product_id_cache)
                )
                media_rows.clear()

            if full_mirror and len(collection_membership_rows) >= batch_size:
                _check_cancel(cancel_cb)
                cur.executemany(SQL_UPSERT_COLLECTION_PRODUCT, collection_membership_rows)
                conn.commit()
                collection_membership_rows.clear()

            if len(collection_metadata_rows) >= batch_size:
                _check_cancel(cancel_cb)
                cur.executemany(SQL_UPSERT_COLLECTION, collection_metadata_rows)
                conn.commit()
                collection_metadata_rows.clear()

        if not full_mirror and product_gids_seen:
            _ensure_product_ids_in_cache(conn, product_id_cache, sorted(product_gids_seen))
            product_ids_seen = sorted(
                {
                    int(product_id_cache.get(str(product_gid)) or 0)
                    for product_gid in product_gids_seen
                    if int(product_id_cache.get(str(product_gid)) or 0) > 0
                }
            )
            if product_ids_seen:
                for chunk in _chunks(product_ids_seen, 900):
                    q = ",".join("?" for _ in chunk)
                    for table in ("product_variants", "product_media", "product_metafields"):
                        try:
                            cur.execute(f"DELETE FROM {table} WHERE product_id IN ({q})", tuple(chunk))
                        except Exception:
                            pass
                for chunk in _chunks(sorted(product_gids_seen), 900):
                    q = ",".join("?" for _ in chunk)
                    affected_collection_gids: List[str] = []
                    try:
                        rows = conn.execute(
                            f"SELECT DISTINCT collection_gid FROM collection_products_cache WHERE product_gid IN ({q})",
                            tuple(chunk),
                        ).fetchall()
                        affected_collection_gids = [str(row[0]) for row in rows if row and row[0]]
                    except Exception:
                        affected_collection_gids = []
                    try:
                        cur.execute(f"DELETE FROM collection_products_cache WHERE product_gid IN ({q})", tuple(chunk))
                    except Exception:
                        pass
                    if affected_collection_gids:
                        try:
                            cq = ",".join("?" for _ in affected_collection_gids)
                            cur.execute(
                                f"DELETE FROM collection_products_sync WHERE collection_gid IN ({cq})",
                                tuple(affected_collection_gids),
                            )
                        except Exception:
                            pass
                conn.commit()

        # final flush
        _check_cancel(cancel_cb)
        _flush_products(conn, cur, SQL_UPSERT_PRODUCT, product_rows, product_id_cache)
        if pending_variant_rows:
            pending_variant_rows = _flush_variants(
                conn, cur, SQL_UPSERT_VARIANT, pending_variant_rows, product_id_cache
            )
        if pending_media_rows:
            pending_media_rows = _flush_media(
                conn, cur, SQL_UPSERT_MEDIA, pending_media_rows, product_id_cache
            )
        _check_cancel(cancel_cb)
        pending_variant_rows.extend(
            _flush_variants(conn, cur, SQL_UPSERT_VARIANT, variant_rows, product_id_cache)
        )
        _check_cancel(cancel_cb)
        _flush_metafields(conn, cur, SQL_UPSERT_METAFIELD, metafield_rows, product_id_cache)
        _check_cancel(cancel_cb)
        pending_media_rows.extend(
            _flush_media(conn, cur, SQL_UPSERT_MEDIA, media_rows, product_id_cache)
        )

        if collection_membership_rows:
            _check_cancel(cancel_cb)
            cur.executemany(SQL_UPSERT_COLLECTION_PRODUCT, collection_membership_rows)
            conn.commit()
            collection_membership_rows.clear()

        if collection_metadata_rows:
            _check_cancel(cancel_cb)
            cur.executemany(SQL_UPSERT_COLLECTION, collection_metadata_rows)
            conn.commit()
            collection_metadata_rows.clear()

        # Retry unresolved variants/media a few times to avoid drops on small batch sizes
        for _ in range(3):
            if product_rows:
                _flush_products(conn, cur, SQL_UPSERT_PRODUCT, product_rows, product_id_cache)
                product_rows.clear()
            if pending_variant_rows:
                pending_variant_rows = _flush_variants(
                    conn, cur, SQL_UPSERT_VARIANT, pending_variant_rows, product_id_cache
                )
            if pending_media_rows:
                pending_media_rows = _flush_media(
                    conn, cur, SQL_UPSERT_MEDIA, pending_media_rows, product_id_cache
                )
            if not pending_variant_rows and not pending_media_rows:
                break

        try:
            print(json.dumps({
                "event": "bulk_pending_unresolved",
                "pending_variants": len(pending_variant_rows),
                "pending_media": len(pending_media_rows),
            }))
        except Exception:
            pass

        conn.commit()

    except BulkIngestCancelled:
        conn.commit()
        raise

    _check_cancel(cancel_cb)

    if full_mirror:
        # True mirror sweep: delete products no longer present in Shopify
        try:
            stale_urls = [
                str(row[0] or "").strip()
                for row in (
                    cur.execute(
                        """
                        SELECT DISTINCT pm.url
                        FROM product_media pm
                        JOIN products p ON p.id = pm.product_id
                        WHERE p.seen=0
                          AND COALESCE(pm.url, '') <> ''
                        """
                    ).fetchall()
                    or []
                )
                if str(row[0] or "").strip()
            ]
            if stale_urls:
                try:
                    remove_cached_image_urls(stale_urls)
                except Exception:
                    pass
            cur.execute("DELETE FROM products WHERE seen=0")
        except Exception:
            pass

    _check_cancel(cancel_cb)

    # Mark bulk index status OK for everything we saw in this run
    try:
        if full_mirror:
            cur.execute(
                """
                UPDATE products
                SET metafields_index_status = 'ok',
                    variants_index_status   = 'ok',
                    media_index_status      = 'ok',
                    metafields_indexed_at   = ?,
                    variants_indexed_at     = ?,
                    media_indexed_at        = ?
                WHERE seen = 1;
                """,
                (job_mark_now, job_mark_now, job_mark_now),
            )
        elif product_gids_seen:
            for chunk in _chunks(sorted(product_gids_seen), 900):
                q = ",".join("?" for _ in chunk)
                cur.execute(
                    f"""
                    UPDATE products
                    SET metafields_index_status = 'ok',
                        variants_index_status   = 'ok',
                        media_index_status      = 'ok',
                        metafields_indexed_at   = ?,
                        variants_indexed_at     = ?,
                        media_indexed_at        = ?
                    WHERE shopify_gid IN ({q});
                    """,
                    (job_mark_now, job_mark_now, job_mark_now, *chunk),
                )
    except Exception:
        pass

    try:
        conn.commit()
    except Exception:
        pass

    print(json.dumps({
        "event": "bulk_jsonl_typename_counts",
        "expect_products": True,
        "counts": dict(type_counts),
    }))

    try:
        total_variants = int((conn.execute("SELECT COUNT(*) FROM product_variants").fetchone() or [0])[0] or 0)
        fields = [
            "created_at_shopify",
            "updated_at_shopify",
            "position",
            "inventory_policy",
            "available_for_sale",
            "requires_shipping",
            "taxable",
            "weight",
            "weight_unit",
            "inventory_item_gid",
            "inventory_tracked",
        ]
        nulls = {f: 0 for f in fields}
        rates = {f: None for f in fields}
        if total_variants > 0:
            row = conn.execute(
                """
                SELECT
                  SUM(CASE WHEN created_at_shopify IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN updated_at_shopify IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN position IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN inventory_policy IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN available_for_sale IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN requires_shipping IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN taxable IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN weight IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN weight_unit IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN inventory_item_gid IS NULL THEN 1 ELSE 0 END),
                  SUM(CASE WHEN inventory_tracked IS NULL THEN 1 ELSE 0 END)
                FROM product_variants
                """
            ).fetchone()
            if row:
                nulls = {f: int(row[i] or 0) for i, f in enumerate(fields)}
                rates = {f: (nulls[f] / total_variants) for f in fields}

        print(json.dumps({
            "event": "bulk_variant_null_rates",
            "total": total_variants,
            "nulls": nulls,
            "null_rate": rates,
        }))
    except Exception:
        pass
    try:
        total_media = int((conn.execute("SELECT COUNT(*) FROM product_media").fetchone() or [0])[0] or 0)
        missing_preview = int((
            conn.execute("SELECT COUNT(*) FROM product_media WHERE preview_image_url IS NULL").fetchone()
            or [0]
        )[0] or 0)
        print(json.dumps({
            "event": "bulk_media_preview_image_nulls",
            "total": total_media,
            "preview_image_url_nulls": missing_preview,
        }))
    except Exception:
        pass

    # Rebuild collection_products_sync markers (complete cache)
    try:
        cur.execute("DELETE FROM collection_products_sync")
        rows = conn.execute(
            "SELECT collection_gid, COUNT(*) FROM collection_products_cache GROUP BY collection_gid"
        ).fetchall()
        ts = utc_now()
        for cg, cnt in rows:
            conn.execute(
                """
                INSERT INTO collection_products_sync (collection_gid, end_cursor, has_next_page, fetched_count, updated_at)
                VALUES (?, NULL, 0, ?, ?)
                ON CONFLICT(collection_gid) DO UPDATE SET 
                  end_cursor=NULL,
                  has_next_page=0,
                  fetched_count=excluded.fetched_count,
                  updated_at=excluded.updated_at
                """,
                (str(cg), int(cnt), ts),
            )
    except Exception:
        pass

    try:
        conn.commit()
    except Exception:
        pass


def ingest_variants_media_jsonl(
    conn: sqlite3.Connection,
    url: str,
    *,
    job_mark_now: str | None = None,
    batch_size: int = 5000,
    cancel_cb: Callable[[], bool] | None = None,
    progress_cb: Callable[[Dict[str, Any]], None] | None = None,
) -> None:
    """
    Ingest Shopify Bulk Operation JSONL for variant -> media links only.
    """
    if not job_mark_now:
        job_mark_now = utc_now()

    cur = conn.cursor()

    variant_media_available = False
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='variant_media'"
        ).fetchone()
        if row:
            variant_media_available = True
            try:
                cur.execute("DELETE FROM variant_media")
            except Exception:
                pass
    except Exception:
        variant_media_available = False

    if not variant_media_available:
        try:
            print(json.dumps({
                "event": "variant_media_table_missing",
            }))
        except Exception:
            pass
        return

    variant_media_cols: Set[str] = set()
    try:
        cols = conn.execute("PRAGMA table_info(variant_media)").fetchall()
        variant_media_cols = {str(c[1]) for c in cols if c and len(c) > 1}
    except Exception:
        variant_media_cols = set()

    variant_media_has_role = "role" in variant_media_cols
    variant_media_has_pos = "position" in variant_media_cols
    variant_media_has_created = "created_at" in variant_media_cols
    variant_media_has_updated = "updated_at" in variant_media_cols

    try:
        conn.commit()
    except Exception:
        pass

    type_counts: Counter[str] = Counter()
    variant_gids_seen: Set[str] = set()
    variant_media_link_rows: List[tuple] = []
    position_by_variant: Dict[str, int] = {}

    try:
        for line_no, typename, gid, parent, _obj in _iter_jsonl_objects(url, cancel_cb):
            type_counts[str(typename or "<missing>")] += 1

            if typename == "ProductVariant" and not parent:
                if gid:
                    variant_gids_seen.add(str(gid))
            elif typename in ("MediaImage", "Video", "ExternalVideo", "Model3d") and parent:
                parent_gid = str(parent)
                next_position = position_by_variant.get(parent_gid, 0) + 1
                position_by_variant[parent_gid] = next_position
                variant_media_link_rows.append((parent_gid, str(gid), next_position))

            if (line_no % 250) == 0 and progress_cb is not None:
                try:
                    progress_cb({
                        "lines": line_no,
                        "counts": dict(type_counts),
                    })
                except Exception:
                    pass
    except BulkIngestCancelled:
        conn.commit()
        raise

    _check_cancel(cancel_cb)

    variant_gids = sorted({r[0] for r in variant_media_link_rows if r and r[0]})
    media_gids = sorted({r[1] for r in variant_media_link_rows if r and r[1]})

    variant_id_map: Dict[str, int] = {}
    media_id_map: Dict[str, int] = {}

    if variant_gids:
        for chunk in _chunks(list(variant_gids), 900):
            q = f"SELECT id, shopify_gid FROM product_variants WHERE shopify_gid IN ({','.join('?' for _ in chunk)})"
            for vid, vgid in conn.execute(q, tuple(chunk)):
                if vgid is not None:
                    variant_id_map[str(vgid)] = int(vid)

    if media_gids:
        for chunk in _chunks(list(media_gids), 900):
            q = f"SELECT id, shopify_gid FROM product_media WHERE shopify_gid IN ({','.join('?' for _ in chunk)})"
            for mid, mgid in conn.execute(q, tuple(chunk)):
                if mgid is not None:
                    media_id_map[str(mgid)] = int(mid)

    inserted_links = 0
    unresolved_variants: Set[str] = set()
    unresolved_media: Set[str] = set()
    seen_links: Set[tuple[int, int]] = set()

    col_list = ["variant_id", "media_id"]
    if variant_media_has_role:
        col_list.append("role")
    if variant_media_has_pos:
        col_list.append("position")
    if variant_media_has_created:
        col_list.append("created_at")
    if variant_media_has_updated:
        col_list.append("updated_at")

    placeholders = ", ".join(["?"] * len(col_list))
    sql = f"INSERT INTO variant_media ({', '.join(col_list)}) VALUES ({placeholders})"
    if variant_media_has_pos or variant_media_has_updated:
        set_parts = []
        if variant_media_has_pos:
            set_parts.append("position=excluded.position")
        if variant_media_has_updated:
            set_parts.append("updated_at=excluded.updated_at")
        if set_parts:
            sql += " ON CONFLICT(variant_id, media_id) DO UPDATE SET " + ", ".join(set_parts)
        else:
            sql += " ON CONFLICT(variant_id, media_id) DO NOTHING"
    else:
        sql += " ON CONFLICT(variant_id, media_id) DO NOTHING"

    def _insert_rows(rows: List[tuple]) -> None:
        nonlocal inserted_links
        if not rows:
            return
        try:
            conn.executemany(sql, rows)
            conn.commit()
            inserted_links += len(rows)
        except sqlite3.Error:
            sql_plain = f"INSERT INTO variant_media ({', '.join(col_list)}) VALUES ({placeholders})"
            try:
                conn.executemany(sql_plain, rows)
                conn.commit()
                inserted_links += len(rows)
            except sqlite3.Error:
                pass

    ts = job_mark_now
    batch_rows: List[tuple] = []
    for variant_gid, media_gid, position in variant_media_link_rows:
        vid = variant_id_map.get(str(variant_gid))
        mid = media_id_map.get(str(media_gid))
        if not vid:
            unresolved_variants.add(str(variant_gid))
        if not mid:
            unresolved_media.add(str(media_gid))
        if not vid or not mid:
            continue
        key = (vid, mid)
        if key in seen_links:
            continue
        seen_links.add(key)

        vals: List[Any] = [vid, mid]
        if variant_media_has_role:
            vals.append(None)
        if variant_media_has_pos:
            vals.append(position)
        if variant_media_has_created:
            vals.append(ts)
        if variant_media_has_updated:
            vals.append(ts)
        batch_rows.append(tuple(vals))

        if len(batch_rows) >= batch_size:
            _insert_rows(batch_rows)
            batch_rows = []

    if batch_rows:
        _insert_rows(batch_rows)

    try:
        print(json.dumps({
            "event": "bulk_variant_media_summary",
            "inserted_links": int(inserted_links),
            "unresolved_variants": len(unresolved_variants),
            "unresolved_media": len(unresolved_media),
        }))
    except Exception:
        pass


def ingest_collections_metadata_jsonl(
    conn: sqlite3.Connection,
    url: str,
    *,
    job_mark_now: str | None = None,
    batch_size: int = 5000,
    cancel_cb: Callable[[], bool] | None = None,
    progress_cb: Callable[[Dict[str, Any]], None] | None = None,
) -> None:
    """
    Ingest Shopify Bulk Operation JSONL for collections metadata only.
    """
    if not job_mark_now:
        job_mark_now = utc_now()

    cur = conn.cursor()

    collection_metafields_available = False
    try:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='collection_metafields'"
        ).fetchone()
        if row:
            collection_metafields_available = True
            try:
                cur.execute("DELETE FROM collection_metafields")
            except Exception:
                pass
    except Exception:
        collection_metafields_available = False

    SQL_UPSERT_COLLECTION = """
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
    """

    collection_metadata_rows: List[tuple] = []
    metafield_rows: List[tuple] = []
    pending_metafield_rows: List[tuple] = []
    collection_id_cache: Dict[str, int] = {}
    type_counts: Counter[str] = Counter()
    recent_titles: List[str] = []

    SQL_UPSERT_COLLECTION_METAFIELD = """
    INSERT INTO collection_metafields (
      collection_id, shopify_gid,
      namespace, key, type, value,
      raw_json, created_at, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT(collection_id, namespace, key) DO UPDATE SET
      type=excluded.type,
      value=excluded.value,
      raw_json=excluded.raw_json,
      updated_at=excluded.updated_at
    """

    try:
        for line_no, typename, gid, parent, obj in _iter_jsonl_objects(url, cancel_cb):
            type_counts[str(typename or "<missing>")] += 1

            if typename == "Collection" and not parent:
                img = obj.get("image") or {}
                collection_metadata_rows.append((
                    gid,
                    obj.get("handle"),
                    obj.get("title"),
                    obj.get("descriptionHtml"),
                    obj.get("sortOrder"),
                    _collection_products_count(obj),
                    _collection_rule_set_json(obj),
                    _collection_type_from_obj(obj),
                    img.get("url"),
                    img.get("altText"),
                    img.get("width"),
                    img.get("height"),
                    json.dumps(img, ensure_ascii=False) if img else None,
                    json.dumps(obj, ensure_ascii=False),
                    obj.get("updatedAt"),
                    job_mark_now,
                ))

            elif typename == "Metafield" and parent and collection_metafields_available:
                collection_gid = str(parent)
                namespace = obj.get("namespace")
                key = obj.get("key")
                if not collection_gid or not namespace or not key:
                    continue
                collection_id = collection_id_cache.get(collection_gid)
                if collection_id is None:
                    try:
                        row = conn.execute(
                            "SELECT id FROM collections WHERE shopify_gid=? LIMIT 1",
                            (collection_gid,),
                        ).fetchone()
                        if row:
                            collection_id = int(row[0])
                            collection_id_cache[collection_gid] = collection_id
                    except Exception:
                        collection_id = None
                if collection_id is None:
                    pending_metafield_rows.append((collection_gid, obj))
                else:
                    metafield_rows.append((
                        collection_id,
                        gid,
                        namespace,
                        key,
                        obj.get("type"),
                        obj.get("value"),
                        json.dumps(obj, ensure_ascii=False),
                        job_mark_now,
                        job_mark_now,
                    ))

            if (line_no % 250) == 0 and progress_cb is not None:
                try:
                    progress_cb({
                        "lines": line_no,
                        "counts": dict(type_counts),
                        "last_titles": list(recent_titles),
                    })
                except Exception:
                    pass

            if len(collection_metadata_rows) >= batch_size:
                _check_cancel(cancel_cb)
                gids = [str(r[0]) for r in collection_metadata_rows if r and r[0]]
                cur.executemany(SQL_UPSERT_COLLECTION, collection_metadata_rows)
                conn.commit()
                if gids:
                    for chunk in _chunks(gids, 900):
                        q = f"SELECT id, shopify_gid FROM collections WHERE shopify_gid IN ({','.join('?' for _ in chunk)})"
                        for cid, cgid in conn.execute(q, tuple(chunk)):
                            if cgid is not None:
                                collection_id_cache[str(cgid)] = int(cid)
                collection_metadata_rows.clear()

            if collection_metafields_available and len(metafield_rows) >= batch_size:
                _check_cancel(cancel_cb)
                cur.executemany(SQL_UPSERT_COLLECTION_METAFIELD, metafield_rows)
                conn.commit()
                metafield_rows.clear()

        if collection_metadata_rows:
            _check_cancel(cancel_cb)
            gids = [str(r[0]) for r in collection_metadata_rows if r and r[0]]
            cur.executemany(SQL_UPSERT_COLLECTION, collection_metadata_rows)
            conn.commit()
            if gids:
                for chunk in _chunks(gids, 900):
                    q = f"SELECT id, shopify_gid FROM collections WHERE shopify_gid IN ({','.join('?' for _ in chunk)})"
                    for cid, cgid in conn.execute(q, tuple(chunk)):
                        if cgid is not None:
                            collection_id_cache[str(cgid)] = int(cid)
            collection_metadata_rows.clear()

        if pending_metafield_rows and collection_metafields_available:
            resolved: List[tuple] = []
            for collection_gid, obj in pending_metafield_rows:
                namespace = obj.get("namespace")
                key = obj.get("key")
                if not collection_gid or not namespace or not key:
                    continue
                collection_id = collection_id_cache.get(collection_gid)
                if collection_id is None:
                    try:
                        row = conn.execute(
                            "SELECT id FROM collections WHERE shopify_gid=? LIMIT 1",
                            (collection_gid,),
                        ).fetchone()
                        if row:
                            collection_id = int(row[0])
                            collection_id_cache[collection_gid] = collection_id
                    except Exception:
                        collection_id = None
                if collection_id is None:
                    continue
                resolved.append((
                    collection_id,
                    obj.get("id"),
                    namespace,
                    key,
                    obj.get("type"),
                    obj.get("value"),
                    json.dumps(obj, ensure_ascii=False),
                    job_mark_now,
                    job_mark_now,
                ))
            if resolved:
                cur.executemany(SQL_UPSERT_COLLECTION_METAFIELD, resolved)
                conn.commit()

        if collection_metafields_available and metafield_rows:
            _check_cancel(cancel_cb)
            cur.executemany(SQL_UPSERT_COLLECTION_METAFIELD, metafield_rows)
            conn.commit()
            metafield_rows.clear()

        conn.commit()

    except BulkIngestCancelled:
        conn.commit()
        raise

    _check_cancel(cancel_cb)

    print(json.dumps({
        "event": "bulk_jsonl_typename_counts",
        "expect_products": False,
        "counts": dict(type_counts),
    }))

    try:
        conn.commit()
    except Exception:
        pass

    try:
        collections_cnt = int((conn.execute("SELECT COUNT(*) FROM collections").fetchone() or [0])[0] or 0)
        collection_metafields_cnt = None
        if collection_metafields_available:
            collection_metafields_cnt = int(
                (conn.execute("SELECT COUNT(*) FROM collection_metafields").fetchone() or [0])[0] or 0
            )
        print(json.dumps({
            "event": "post_ingest_counts",
            "label": "collections_metadata",
            "counts": {
                "collections": collections_cnt,
                "collection_metafields": collection_metafields_cnt,
            },
        }))
    except Exception:
        pass


def ingest_bulk_jsonl(
    conn: sqlite3.Connection,
    url: str,
    *,
    job_mark_now: str | None = None,
    batch_size: int = 5000,
    cancel_cb: Callable[[], bool] | None = None,
    progress_cb: Callable[[Dict[str, Any]], None] | None = None,
    expect_products: bool = True,
) -> None:
    """Deprecated: use ingest_products_bulk_jsonl."""
    if expect_products:
        ingest_products_bulk_jsonl(
            conn,
            url,
            job_mark_now=job_mark_now,
            batch_size=batch_size,
            cancel_cb=cancel_cb,
            progress_cb=progress_cb,
        )
        return

    ingest_collections_metadata_jsonl(
        conn,
        url,
        job_mark_now=job_mark_now,
        batch_size=batch_size,
        cancel_cb=cancel_cb,
        progress_cb=progress_cb,
    )


# -------------------------
# flush helpers
# -------------------------
def _ensure_product_ids_in_cache(
    conn: sqlite3.Connection,
    cache: Dict[str, int],
    product_gids: Iterable[str],
) -> None:
    """Bulk JSONL ordering is not guaranteed; children can arrive before Product rows.
    Resolve missing product_gids by querying the products table.
    """
    missing: List[str] = []
    seen: Set[str] = set()

    for g in product_gids:
        sg = str(g or "")
        if not sg or sg in seen:
            continue
        seen.add(sg)
        if sg not in cache:
            missing.append(sg)

    if not missing:
        return

    # avoid sqlite parameter limits
    for chunk in _chunks([(m,) for m in missing], 900):
        gids = [x[0] for x in chunk]
        q = f"SELECT id, shopify_gid FROM products WHERE shopify_gid IN ({','.join('?' for _ in gids)})"
        for pid, gid in conn.execute(q, tuple(gids)):
            if gid is not None:
                cache[str(gid)] = int(pid)


def _flush_products(conn, cur, sql, rows, cache):
    if not rows:
        return
    cur.executemany(sql, rows)
    conn.commit()
    _ensure_product_ids_in_cache(conn, cache, [r[0] for r in rows])


def _flush_variants(conn, cur, sql, rows, cache):
    if not rows:
        return []

    _ensure_product_ids_in_cache(conn, cache, [r[1] for r in rows])

    out = []
    still_pending = []
    for r in rows:
        gid, product_gid, *rest = r
        pid = cache.get(str(product_gid))
        if not pid:
            still_pending.append(r)
            continue
        out.append((gid, pid, *rest))
    if out:
        cur.executemany(sql, out)
        conn.commit()
    return still_pending


def _flush_metafields(conn, cur, sql, rows, cache):
    if not rows:
        return
    _ensure_product_ids_in_cache(conn, cache, [r[0] for r in rows])
    out = []
    for r in rows:
        product_gid, *rest = r
        pid = cache.get(str(product_gid))
        if not pid:
            continue
        out.append((pid, *rest))
    if out:
        cur.executemany(sql, out)
        conn.commit()


def _flush_media(conn, cur, sql, rows, cache):
    if not rows:
        return []
    _ensure_product_ids_in_cache(conn, cache, [r[0] for r in rows])
    out = []
    still_pending = []
    for r in rows:
        product_gid, *rest = r
        pid = cache.get(str(product_gid))
        if not pid:
            still_pending.append(r)
            continue
        out.append((pid, *rest))
    if out:
        cur.executemany(sql, out)
        conn.commit()
    return still_pending
