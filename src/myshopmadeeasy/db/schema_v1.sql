PRAGMA foreign_keys = ON;

-- ----------------------------
-- Schema metadata (v1)
-- ----------------------------
CREATE TABLE schema_info (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);


INSERT INTO schema_info(key, value) VALUES ('schema_version', '1');
INSERT INTO schema_info(key, value) VALUES ('created_at', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

-- ----------------------------
-- App metadata (required by runtime validator)
-- ----------------------------
CREATE TABLE app_meta (
  id INTEGER PRIMARY KEY,
  app_id TEXT NOT NULL,
  schema_version INTEGER NOT NULL,
  meta_key TEXT,
  meta_value TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

INSERT INTO app_meta (id, app_id, schema_version)
VALUES (1, 'myshopmadeeasy', 1);
CREATE UNIQUE INDEX IF NOT EXISTS uidx_app_meta_meta_key
ON app_meta(meta_key);

-- ----------------------------
-- Shopify config (required by ProductDatabase.get_shopify_config)
-- ----------------------------
CREATE TABLE shopify_config (
  id INTEGER PRIMARY KEY CHECK(id=1),
  shop_domain TEXT NOT NULL,
  access_token TEXT NOT NULL,
  api_version TEXT NOT NULL,
  verified_shop_gid TEXT,
  verified_myshopify_domain TEXT,
  verified_at TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- ----------------------------
-- UI saved filters
-- ----------------------------
CREATE TABLE IF NOT EXISTS ui_filters (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  scope TEXT NOT NULL,                 -- 'products' / 'collections'
  name TEXT NOT NULL,
  definition_json TEXT NOT NULL,       -- {"schema_version":1,"clauses":[...]}
  is_enabled INTEGER NOT NULL DEFAULT 0,
  sort_order INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(scope, name)
);
CREATE INDEX IF NOT EXISTS idx_ui_filters_scope_enabled ON ui_filters(scope, is_enabled);

-- ----------------------------
-- Products
-- ----------------------------
CREATE TABLE products (
  id INTEGER PRIMARY KEY AUTOINCREMENT,

  -- Shopify identity
  shopify_gid TEXT UNIQUE,          -- gid://shopify/Product/...

  -- Core product fields
  handle TEXT,
  title TEXT,
  vendor TEXT,
  product_type TEXT,
  status TEXT,
  tags TEXT,                        -- CSV

  body_html TEXT,
  description TEXT,
  seo_title TEXT,
  seo_description TEXT,
  template_suffix TEXT,
  category TEXT,
  category_gid TEXT,

  created_at_shopify TEXT,
  updated_at_shopify TEXT,
  published_at_shopify TEXT,
  online_store_url TEXT,
  online_store_preview_url TEXT,

  tracks_inventory INTEGER NOT NULL DEFAULT 0,
  total_inventory INTEGER,

  featured_media_json TEXT,
  media_json TEXT,
  price_range_v2_json TEXT,

  -- Product Options (flattened into products table)
  option1_name TEXT,
  option1_values_json TEXT,
  option2_name TEXT,
  option2_values_json TEXT,
  option3_name TEXT,
  option3_values_json TEXT,

  raw_json TEXT,
  extra_json TEXT,

  -- DB-first change tracking / mirroring
  changed INTEGER NOT NULL DEFAULT 0,
  changed_columns TEXT NOT NULL DEFAULT '',
  sync_state TEXT NOT NULL DEFAULT 'none' CHECK(sync_state IN ('none','pending','priority','error')),
  deleted INTEGER NOT NULL DEFAULT 0,          -- soft delete marker (optional)
  seen INTEGER NOT NULL DEFAULT 1,             -- for true mirror sweeps

  -- Optional “index status” fields (handig voor bulk ingest)
  metafields_index_status TEXT,
  variants_index_status TEXT,
  media_index_status TEXT,
  metafields_indexed_at TEXT,
  variants_indexed_at TEXT,
  media_indexed_at TEXT,

  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX idx_products_shopify_gid ON products(shopify_gid);
CREATE INDEX idx_products_handle     ON products(handle);
CREATE INDEX idx_products_status     ON products(status);
CREATE INDEX idx_products_sync_state ON products(sync_state);

-- ----------------------------
-- Product Metafields
-- ----------------------------
CREATE TABLE product_metafields (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,

  shopify_gid TEXT,                       -- gid://shopify/Metafield/...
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

  UNIQUE(product_id, namespace, key)
);

CREATE INDEX idx_product_metafields_product_id ON product_metafields(product_id);
CREATE INDEX idx_product_metafields_ns_key     ON product_metafields(namespace, key);

-- ----------------------------
-- Product Media (images, videos, external videos, 3d, etc.)
-- ----------------------------
CREATE TABLE product_media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,

  shopify_gid TEXT,                     -- gid://shopify/MediaImage/..., Video..., etc
  media_type TEXT,                      -- MediaImage / Video / ExternalVideo / Model3d
  url TEXT,
  alt_text TEXT,
  position INTEGER,
  preview_image_url TEXT,
  sources_json TEXT,                    -- for video sources etc (optional)

  raw_json TEXT,
  extra_json TEXT,

  changed INTEGER NOT NULL DEFAULT 0,
  changed_columns TEXT NOT NULL DEFAULT '',
  created_at_shopify TEXT,
  updated_at_shopify TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

  UNIQUE(product_id, shopify_gid)
);

CREATE INDEX idx_product_media_product_id ON product_media(product_id);
CREATE INDEX idx_product_media_gid        ON product_media(shopify_gid);

-- ----------------------------
-- Variants
-- ----------------------------
CREATE TABLE product_variants (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,

  shopify_gid TEXT UNIQUE,
  inventory_item_gid TEXT,
  created_at_shopify TEXT,
  updated_at_shopify TEXT,

  title TEXT,
  position INTEGER,
  sku TEXT,
  barcode TEXT,

  price TEXT,
  compare_at_price TEXT,
  cost TEXT,

  taxable INTEGER,
  tax_code TEXT,

  requires_shipping INTEGER,
  weight REAL,
  weight_unit TEXT,
  harmonized_system_code TEXT,
  country_of_origin TEXT,
  province_of_origin TEXT,

  fulfillment_service TEXT,
  fulfillment_service_gid TEXT,

  inventory_policy TEXT,
  inventory_management TEXT,
  inventory_tracked INTEGER,
  inventory_quantity INTEGER,
  inventory_levels_json TEXT,
  available_for_sale INTEGER,

  option1 TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
  option2 TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
  option3 TEXT NOT NULL DEFAULT '' COLLATE NOCASE,

  image_media_id INTEGER REFERENCES product_media(id) ON DELETE SET NULL,
  image_url TEXT,
  image_alt_text TEXT,

  raw_json TEXT,
  extra_json TEXT,

  changed INTEGER NOT NULL DEFAULT 0,
  changed_columns TEXT NOT NULL DEFAULT '',
  sync_state TEXT NOT NULL DEFAULT 'clean' CHECK(sync_state IN ('clean','new','dirty','deleted','error')),
  sync_error TEXT,
  last_synced_at TEXT,

  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

  UNIQUE(product_id, option1, option2, option3)
);

CREATE INDEX idx_product_variants_product_id  ON product_variants(product_id);
CREATE INDEX idx_product_variants_shopify_gid ON product_variants(shopify_gid);
CREATE INDEX idx_product_variants_sku         ON product_variants(sku);

-- ----------------------------
-- Variant Metafields
-- ----------------------------
CREATE TABLE variant_metafields (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  variant_id INTEGER NOT NULL REFERENCES product_variants(id) ON DELETE CASCADE,
  product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,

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

  UNIQUE(variant_id, namespace, key)
);

CREATE INDEX idx_variant_metafields_variant_id ON variant_metafields(variant_id);

-- ----------------------------
-- Variant ↔ Media
-- ----------------------------
CREATE TABLE variant_media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  variant_id INTEGER NOT NULL REFERENCES product_variants(id) ON DELETE CASCADE,
  media_id INTEGER NOT NULL REFERENCES product_media(id) ON DELETE CASCADE,
  role TEXT,
  position INTEGER,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  UNIQUE(variant_id, media_id)
);

CREATE INDEX idx_variant_media_variant_id ON variant_media(variant_id);

-- ----------------------------
-- Collections + membership cache
-- ----------------------------
CREATE TABLE collections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shopify_gid TEXT UNIQUE,
  handle TEXT,
  title TEXT,
  description_html TEXT,
  sort_order TEXT,
  products_count INTEGER,
  rule_set_json TEXT,

  -- Shopify collection type (SMART / CUSTOM) when available
  collection_type TEXT,

  -- Collection image (Shopify collections have a single `image` object)
  image_url TEXT,
  image_alt_text TEXT,
  image_width INTEGER,
  image_height INTEGER,
  image_json TEXT,

  raw_json TEXT,
  created_at_shopify TEXT,
  updated_at_shopify TEXT,
  changed INTEGER NOT NULL DEFAULT 0,
  changed_columns TEXT NOT NULL DEFAULT '',
  sync_state TEXT NOT NULL DEFAULT 'none' CHECK(sync_state IN ('none','pending','priority','error')),
  deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX idx_collections_shopify_gid ON collections(shopify_gid);
CREATE INDEX idx_collections_handle     ON collections(handle);
CREATE INDEX idx_collections_title      ON collections(title);
CREATE INDEX idx_collections_sync_state ON collections(sync_state);

CREATE TABLE collection_products_cache (
  collection_gid TEXT NOT NULL,
  product_gid TEXT NOT NULL,
  title TEXT,
  handle TEXT,
  vendor TEXT,
  product_type TEXT,
  status TEXT,
  PRIMARY KEY (collection_gid, product_gid)
);

CREATE INDEX idx_collection_products_cache_collection_gid ON collection_products_cache(collection_gid);
CREATE INDEX idx_collection_products_cache_product_gid    ON collection_products_cache(product_gid);

CREATE TABLE collection_products_sync (
  collection_gid TEXT PRIMARY KEY,
  end_cursor TEXT,
  has_next_page INTEGER NOT NULL DEFAULT 0,
  fetched_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE collection_membership_ops (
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

CREATE INDEX idx_collection_membership_ops_status ON collection_membership_ops(status);
CREATE INDEX idx_collection_membership_ops_collection ON collection_membership_ops(collection_gid);

-- Optional: Collection Media (future-proofing; Shopify collections typically have one image)
CREATE TABLE collection_media (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,

  shopify_gid TEXT,                     -- gid://shopify/MediaImage/... (if available)
  media_type TEXT,                      -- Image / MediaImage / etc.
  url TEXT,
  alt_text TEXT,
  position INTEGER,
  preview_image_url TEXT,
  sources_json TEXT,

  raw_json TEXT,
  extra_json TEXT,

  created_at_shopify TEXT,
  updated_at_shopify TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),

  UNIQUE(collection_id, shopify_gid)
);

CREATE INDEX idx_collection_media_collection_id ON collection_media(collection_id);
CREATE INDEX idx_collection_media_gid          ON collection_media(shopify_gid);

-- ----------------------------
-- Bulk jobs (Shopify Bulk Operations tracking)
-- ----------------------------
CREATE TABLE bulk_jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  shop_domain TEXT,
  job_type TEXT NOT NULL,
  bulk_operation_gid TEXT,
  operation_gid TEXT,
  status TEXT NOT NULL DEFAULT 'new',
  started_at TEXT,
  finished_at TEXT,
  object_count INTEGER,
  file_size INTEGER,
  url TEXT,
  partial_data_url TEXT,
  created_at_shopify TEXT,
  completed_at_shopify TEXT,
  error_code TEXT,
  error_message TEXT,
  error TEXT,
  raw_json TEXT,
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX idx_bulk_jobs_status ON bulk_jobs(status);
CREATE INDEX idx_bulk_jobs_type ON bulk_jobs(job_type);
CREATE INDEX idx_bulk_jobs_bulk_operation_gid ON bulk_jobs(bulk_operation_gid);
CREATE INDEX idx_bulk_jobs_error_code ON bulk_jobs(error_code);
