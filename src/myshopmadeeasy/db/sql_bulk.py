# src/myshopmadeeasy/db/sql_bulk.py
from __future__ import annotations

SQL_UPSERT_PRODUCT = """
INSERT INTO products (
  shopify_gid,
  handle, title, vendor, product_type, status, tags,
  body_html, description,
  seo_title, seo_description, template_suffix,
  created_at_shopify, published_at_shopify, updated_at_shopify,
  category,
  featured_media_json, media_json, price_range_v2_json,
  total_inventory, tracks_inventory,
  online_store_url, online_store_preview_url,
  raw_json,
  seen,
  created_at, updated_at
)
VALUES (
  ?, ?, ?, ?, ?, ?, ?,
  ?, ?,
  ?, ?, ?,
  ?, ?, ?,
  ?,
  ?, ?, ?,
  ?, ?,
  ?, ?,
  ?,
  1,
  ?, ?
)
ON CONFLICT(shopify_gid) DO UPDATE SET
  handle = excluded.handle,
  title = excluded.title,
  vendor = excluded.vendor,
  product_type = excluded.product_type,
  status = excluded.status,
  tags = excluded.tags,
  body_html = excluded.body_html,
  description = excluded.description,
  seo_title = excluded.seo_title,
  seo_description = excluded.seo_description,
  template_suffix = excluded.template_suffix,
  created_at_shopify = excluded.created_at_shopify,
  published_at_shopify = excluded.published_at_shopify,
  updated_at_shopify = excluded.updated_at_shopify,
  category = excluded.category,
  featured_media_json = excluded.featured_media_json,
  media_json = excluded.media_json,
  price_range_v2_json = excluded.price_range_v2_json,
  total_inventory = excluded.total_inventory,
  tracks_inventory = excluded.tracks_inventory,
  online_store_url = excluded.online_store_url,
  online_store_preview_url = excluded.online_store_preview_url,
  raw_json = excluded.raw_json,
  seen = 1,
  updated_at = excluded.updated_at;
"""

SQL_LOOKUP_PRODUCT_ID = """
SELECT id FROM products WHERE shopify_gid=? LIMIT 1
"""