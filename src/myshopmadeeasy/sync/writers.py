from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List
from urllib.parse import urlparse, unquote


_SIZE_SUFFIX_RE = re.compile(r"_(\d+x\d+|\d+x)\.(jpg|jpeg|png|webp|gif)$", re.IGNORECASE)


def canonical_image_key(url: str) -> str:
    """Canonical key for Shopify CDN images: path-only, lower, no query, optional size-suffix stripped."""
    if not url:
        return ""
    u = unquote(url.strip())
    p = urlparse(u)
    path = (p.path or "").lower().strip()
    if not path:
        return ""
    path = _SIZE_SUFFIX_RE.sub(r".\2", path)
    return path


def parse_changed_columns(changed_columns: str | None) -> List[str]:
    if not changed_columns:
        return []
    return [c.strip() for c in str(changed_columns).split(",") if c.strip()]


@dataclass
class SyncResult:
    ok: bool
    message: str = ""
    details: Dict[str, Any] | None = None


class ProductWriter:
    """Write core product fields back to Shopify using ShopifyClient.update_product(row, changed_columns)."""

    def __init__(self, client) -> None:
        self.client = client

    def update(self, product_gid: str, product_row: Dict[str, Any]) -> SyncResult:
        changed_cols = parse_changed_columns(product_row.get("changed_columns"))
        if not changed_cols:
            return SyncResult(True, "No product changes")

        # uses your existing method
        self.client.update_product(product_gid, product_row, changed_cols)
        return SyncResult(True, f"Product updated ({len(changed_cols)} fields)")

    def create(self, product_row: Dict[str, Any]) -> SyncResult:
        product = self.client.product_create(product_row)
        return SyncResult(
            True,
            "Product created",
            details={"product": product},
        )

    def delete(self, product_gid: str) -> SyncResult:
        self.client.product_delete(product_gid)
        return SyncResult(True, "Product deleted")


class CollectionWriter:
    """Write editable collection metadata back to Shopify."""

    def __init__(self, client) -> None:
        self.client = client

    METAFIELD_RULE_COLUMNS = {
        "PRODUCT_METAFIELD_DEFINITION": "PRODUCT",
        "VARIANT_METAFIELD_DEFINITION": "PRODUCTVARIANT",
    }

    def _resolve_rule_set_for_shopify(self, rule_set: Dict[str, Any] | None) -> Dict[str, Any] | None:
        payload = dict(rule_set or {})
        rules_in = [rule for rule in (payload.get("rules") or []) if isinstance(rule, dict)]
        if not rules_in:
            return None

        rules_out: List[Dict[str, Any]] = []
        for rule in rules_in:
            column_name = str(rule.get("column") or "").strip().upper()
            relation_name = str(rule.get("relation") or "").strip().upper()
            condition_value = str(rule.get("condition") or "")
            out_rule: Dict[str, Any] = {
                "column": column_name,
                "relation": relation_name,
                "condition": condition_value,
            }
            owner_type = str(self.METAFIELD_RULE_COLUMNS.get(column_name) or "")
            if owner_type:
                namespace = str(rule.get("metafield_namespace") or "").strip().lower()
                key = str(rule.get("metafield_key") or "").strip()
                if not namespace or not key:
                    raise RuntimeError(
                        f"Rule {column_name} requires condition format 'namespace.key :: value'."
                    )
                definition = self.client.resolve_collection_condition_metafield_definition(
                    owner_type=owner_type,
                    namespace=namespace,
                    key=key,
                )
                definition_id = str(definition.get("id") or "").strip()
                if not definition_id:
                    raise RuntimeError(
                        f"No collection-condition metafield definition found for {namespace}.{key} ({owner_type})."
                    )
                out_rule["conditionObjectId"] = definition_id
            rules_out.append(out_rule)

        return {
            "appliedDisjunctively": bool(payload.get("appliedDisjunctively")),
            "rules": rules_out,
        }

    def _collection_rule_set_from_row(self, collection_row: Dict[str, Any]) -> Dict[str, Any] | None:
        raw_rule_set = collection_row.get("rule_set_json")
        if isinstance(raw_rule_set, dict):
            return raw_rule_set if raw_rule_set else None
        raw_text = str(raw_rule_set or "").strip()
        if not raw_text:
            return None
        try:
            parsed = json.loads(raw_text)
        except Exception:
            parsed = None
        return parsed if isinstance(parsed, dict) and parsed else None

    def create(self, collection_row: Dict[str, Any]) -> SyncResult:
        rule_set = self._resolve_rule_set_for_shopify(self._collection_rule_set_from_row(collection_row))
        gid = self.client.create_collection(
            title=str(collection_row.get("title") or "").strip(),
            handle=str(collection_row.get("handle") or "").strip() or None,
            description_html=str(collection_row.get("description_html") or ""),
            rule_set=rule_set,
        )
        return SyncResult(True, "Collection created", details={"collection_gid": str(gid or "").strip()})

    def update(self, collection_gid: str, collection_row: Dict[str, Any]) -> SyncResult:
        changed_cols = parse_changed_columns(collection_row.get("changed_columns"))
        if not changed_cols:
            return SyncResult(True, "No collection changes")

        title = collection_row.get("title") if "title" in changed_cols else None
        handle = collection_row.get("handle") if "handle" in changed_cols else None
        description_html = collection_row.get("description_html") if "description_html" in changed_cols else None
        sort_order = collection_row.get("sort_order") if "sort_order" in changed_cols else None

        rule_set = None
        if "rule_set_json" in changed_cols:
            rule_set = self._resolve_rule_set_for_shopify(
                self._collection_rule_set_from_row(collection_row)
            )

        self.client.update_collection(
            collection_gid,
            title=title,
            handle=handle,
            description_html=description_html,
            sort_order=sort_order,
            rule_set=rule_set,
        )
        return SyncResult(True, f"Collection updated ({len(changed_cols)} fields)")

    def delete(self, collection_gid: str) -> SyncResult:
        self.client.delete_collection(collection_gid)
        return SyncResult(True, "Collection deleted")


class MetafieldsWriter:
    def __init__(self, client) -> None:
        self.client = client

    def upsert_product_metafields(self, product_gid: str, mf_rows: List[Dict[str, Any]]) -> SyncResult:
        inputs: List[Dict[str, Any]] = []
        for r in mf_rows:
            ns = (r.get("namespace") or "").strip()
            key = (r.get("key") or "").strip()
            if not ns or not key:
                continue
            inputs.append(
                {
                    "ownerId": product_gid,
                    "namespace": ns,
                    "key": key,
                    "type": r.get("type") or "single_line_text_field",
                    "value": r.get("value") or "",
                }
            )

        if not inputs:
            return SyncResult(True, "No metafields to upsert")

        self.client.metafields_set(inputs)
        return SyncResult(True, f"Metafields upserted ({len(inputs)})")

    def upsert_collection_metafields(self, collection_gid: str, mf_rows: List[Dict[str, Any]]) -> SyncResult:
        inputs: List[Dict[str, Any]] = []
        for r in mf_rows:
            ns = (r.get("namespace") or "").strip()
            key = (r.get("key") or "").strip()
            if not ns or not key:
                continue
            inputs.append(
                {
                    "ownerId": collection_gid,
                    "namespace": ns,
                    "key": key,
                    "type": r.get("type") or "single_line_text_field",
                    "value": r.get("value") or "",
                }
            )

        if not inputs:
            return SyncResult(True, "No collection metafields to upsert")

        self.client.metafields_set(inputs)
        return SyncResult(True, f"Collection metafields upserted ({len(inputs)})")


class VariantsWriter:
    """Bulk update variants with productVariantsBulkUpdate.

    Note: SKU may or may not be accepted here depending on Shopify; barcode/price/compareAtPrice are typical.
    """

    def __init__(self, client) -> None:
        self.client = client

    def bulk_update(self, product_gid: str, variant_rows: List[Dict[str, Any]]) -> SyncResult:
        inputs: List[Dict[str, Any]] = []

        for r in variant_rows:
            vg = r.get("shopify_gid")
            if not vg:
                continue

            changed = parse_changed_columns(r.get("changed_columns"))
            if not changed:
                continue

            v_in: Dict[str, Any] = {"id": vg}

            if "price" in changed:
                v_in["price"] = r.get("price") or ""
            if "compare_at_price" in changed:
                v_in["compareAtPrice"] = r.get("compare_at_price") or ""
            if "barcode" in changed:
                v_in["barcode"] = r.get("barcode") or ""

            # SKU: only include if you are sure it's supported in your shop/API
            if "sku" in changed and (r.get("sku") is not None):
                v_in["sku"] = r.get("sku") or ""

            if len(v_in) > 1:
                inputs.append(v_in)

        if not inputs:
            return SyncResult(True, "No variant changes")

        self.client.product_variants_bulk_update(product_gid, inputs)
        return SyncResult(True, f"Variants updated ({len(inputs)})")


class MediaWriter:
    """Create media (images) idempotently."""

    def __init__(self, client) -> None:
        self.client = client

    def sync_images_create_only(self, product_gid: str, images: List[Dict[str, Any]]) -> SyncResult:
        existing_urls = self.client.fetch_product_media_image_urls(product_gid)
        existing_keys = {canonical_image_key(u) for u in existing_urls if u}

        to_upload: List[Dict[str, Any]] = []
        for im in images:
            src = (im.get("originalSource") or "").strip()
            if not src:
                continue
            if canonical_image_key(src) in existing_keys:
                continue
            to_upload.append(im)

        if not to_upload:
            return SyncResult(True, "No new images")

        self.client.product_create_media(product_gid, to_upload)
        return SyncResult(True, f"Images created ({len(to_upload)})")
