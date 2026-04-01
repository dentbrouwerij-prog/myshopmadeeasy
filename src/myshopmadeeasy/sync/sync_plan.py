from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import logging
from pathlib import Path
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from myshopmadeeasy.sync.bulk_ingest import (
    ingest_collections_metadata_jsonl,
    ingest_products_bulk_jsonl,
    ingest_variants_media_jsonl,
    utc_now,
)
from myshopmadeeasy.sync.writers import (
    ProductWriter,
    CollectionWriter,
    MetafieldsWriter,
    VariantsWriter,
    MediaWriter,
    SyncResult,
    parse_changed_columns,
)


logger = logging.getLogger(__name__)


def _parse_iso_ts(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_ts(value: Any) -> str:
    return str(value or "").strip() or "unknown"


def _db_shop_domain(db) -> str:
    try:
        cfg = db.get_shopify_config() or {}
    except Exception:
        cfg = {}
    return str(cfg.get("shop_domain") or "").strip()


@dataclass
class PullPlan:
    include_products: bool = True
    include_collections: bool = True


@dataclass
class VerifyPlan:
    product_gids: List[str] = field(default_factory=list)
    collection_gids: List[str] = field(default_factory=list)


@dataclass
class VerifyResult:
    products_verified: int = 0
    collections_verified: int = 0
    errors: List[str] = field(default_factory=list)


@dataclass
class ApplyOperation:
    op_id: str
    op_type: str
    target_gid: str
    title: str
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ApplyPlan:
    operations: List[ApplyOperation] = field(default_factory=list)
    scope: str = "products"
    selection: Dict[str, Any] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return len(self.operations) == 0


@dataclass
class ApplyOperationResult:
    op_id: str
    op_type: str
    target_gid: str
    ok: bool
    message: str = ""


@dataclass
class ApplyResult:
    op_results: List[ApplyOperationResult] = field(default_factory=list)
    verify_plan: VerifyPlan = field(default_factory=VerifyPlan)
    details: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok_count(self) -> int:
        return sum(1 for r in self.op_results if r.ok)

    @property
    def failed_count(self) -> int:
        return sum(1 for r in self.op_results if not r.ok)


@dataclass
class ProductSyncPlan:
    product_id: int
    product_gid: str
    do_product: bool
    do_metafields: bool
    do_variants: bool
    do_media: bool


class SyncEngine:
    """DB-first sync engine with explicit pull/apply/verify phases."""

    PRODUCT_EDITABLE_COLUMNS = [
        "title",
        "body_html",
        "vendor",
        "product_type",
        "status",
        "tags",
        "seo_title",
        "seo_description",
        "template_suffix",
        "category",
    ]
    COLLECTION_EDITABLE_COLUMNS = [
        "title",
        "handle",
        "description_html",
        "sort_order",
        "rule_set_json",
    ]

    OP_PRIORITY = {
        "PRODUCT_CONFLICT": 1,
        "PRODUCT_CREATE": 5,
        "PRODUCT_UPDATE": 10,
        "METAFIELDS_UPSERT": 20,
        "VARIANTS_UPDATE": 30,
        "MEDIA_CREATE": 40,
        "PRODUCT_DELETE": 45,
        "COLLECTION_CREATE": 50,
        "COLLECTION_UPDATE": 60,
        "COLLECTION_METAFIELDS_UPSERT": 70,
        "COLLECTION_MEMBERSHIP_ADD": 80,
        "COLLECTION_MEMBERSHIP_REMOVE": 90,
        "COLLECTION_DELETE": 100,
    }
    BULK_V1_PRODUCTINPUT_WHITELIST = {
        "id",
        "title",
        "descriptionHtml",
        "vendor",
        "productType",
        "status",
        "tags",
        "templateSuffix",
        "seo",
    }

    def __init__(self, db, client) -> None:
        self.db = db
        self.conn = db.conn
        self.client = client
        self._verify_missing_tracks_inventory_logged = 0
        self._remote_product_by_gid_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        self._remote_product_by_handle_cache: Dict[str, Optional[Dict[str, Any]]] = {}

        self.product_writer = ProductWriter(client)
        self.collection_writer = CollectionWriter(client)
        self.metafields_writer = MetafieldsWriter(client)
        self.variants_writer = VariantsWriter(client)
        self.media_writer = MediaWriter(client)

    def _prepare_write_client(self):
        client = self.db.build_shopify_client_from_db()
        token_shop = self.db.ensure_db_bound_to_token_shop(client)
        expected_shop = _db_shop_domain(self.db)
        client.bind_expected_shop_domain(expected_shop)
        client.assert_bound_to_shop(expected_shop)
        self.client = client
        self.product_writer = ProductWriter(client)
        self.collection_writer = CollectionWriter(client)
        self.metafields_writer = MetafieldsWriter(client)
        self.variants_writer = VariantsWriter(client)
        self.media_writer = MediaWriter(client)
        try:
            prefix = str(getattr(client, "admin_token", "") or "")[:10]
            print(
                f"[write-guard] db_shop={expected_shop} token_shop={token_shop} token_prefix={prefix}"
            )
        except Exception:
            pass
        return client, token_shop

    # ---------------- explicit pull ----------------

    def plan_pull(self, *, include_products: bool = True, include_collections: bool = True) -> PullPlan:
        return PullPlan(include_products=bool(include_products), include_collections=bool(include_collections))

    def run_pull(self, plan: PullPlan) -> Dict[str, Any]:
        """Run a synchronous pull (Shopify -> DB baseline) as an exact Shopify mirror."""
        if self.client is None:
            raise RuntimeError("Shopify client is not configured.")
        applied: Dict[str, Any] = {
            "products": False,
            "variant_media": False,
            "collections": False,
        }

        if plan.include_products:
            op = self.client.run_bulk_products_index()
            status = str((op or {}).get("status") or "")
            url = str((op or {}).get("url") or "").strip()
            if status != "COMPLETED" or not url:
                raise RuntimeError("Products bulk pull did not complete successfully.")
            ingest_products_bulk_jsonl(self.conn, url, job_mark_now=utc_now(), batch_size=5000)
            applied["products"] = True

            op = self.client.run_bulk_variants_media_index()
            status = str((op or {}).get("status") or "")
            url = str((op or {}).get("url") or "").strip()
            if status != "COMPLETED" or not url:
                raise RuntimeError("Variant-media bulk pull did not complete successfully.")
            ingest_variants_media_jsonl(self.conn, url, job_mark_now=utc_now(), batch_size=5000)
            applied["variant_media"] = True

        if plan.include_collections:
            op = self.client.run_bulk_collections_metadata_index()
            status = str((op or {}).get("status") or "")
            url = str((op or {}).get("url") or "").strip()
            if status != "COMPLETED" or not url:
                raise RuntimeError("Collections metadata bulk pull did not complete successfully.")
            ingest_collections_metadata_jsonl(self.conn, url, job_mark_now=utc_now(), batch_size=5000)
            applied["collections"] = True

        return applied

    # ---------------- explicit apply planning ----------------

    def plan_apply(self, scope: str = "products", selection: Optional[Dict[str, Any]] = None) -> ApplyPlan:
        sel = selection or {}
        scope_norm = (scope or "products").strip().lower()
        self._remote_product_by_gid_cache = {}
        self._remote_product_by_handle_cache = {}
        plan = ApplyPlan(scope=scope_norm, selection=sel, operations=[])

        if scope_norm in {"products", "all"}:
            for pid in self._resolve_product_ids(sel):
                plan.operations.extend(self._build_product_operations(pid))

        if scope_norm in {"collections", "all"}:
            collection_gids = self._resolve_collection_gids(sel)
            for collection_gid in collection_gids:
                plan.operations.extend(self._build_collection_operations(collection_gid))
            overrides = sel.get("membership_overrides")
            if isinstance(overrides, dict) and overrides:
                plan.operations.extend(self._build_membership_ops_from_overrides(overrides))
            else:
                plan.operations.extend(self._build_membership_ops_from_db(collection_gids or None))

        return plan

    # ---------------- explicit apply execution ----------------

    def run_apply(self, plan: ApplyPlan, *, dry_run: bool = False, use_bulk: bool = False) -> ApplyResult:
        bulk_eligible = self.is_bulk_v1_eligible(plan)
        bulk_selected = bool(use_bulk and bulk_eligible)
        mode = "bulk_v1" if bulk_selected else "standard"
        mode_label = "Bulk" if bulk_selected else "Standard"

        if dry_run:
            ops = sorted(plan.operations, key=lambda o: (self.OP_PRIORITY.get(o.op_type, 999), o.op_id))
            results = [
                ApplyOperationResult(
                    op_id=op.op_id,
                    op_type=op.op_type,
                    target_gid=op.target_gid,
                    ok=(op.op_type != "PRODUCT_CONFLICT"),
                    message=(
                        str(op.payload.get("message") or "Conflict")
                        if op.op_type == "PRODUCT_CONFLICT"
                        else ("Would apply (dry-run bulk)" if bulk_selected else "Would apply (dry-run standard)")
                    ),
                )
                for op in ops
            ]
            details: Dict[str, Any] = {
                "mode": mode,
                "mode_label": mode_label,
                "dry_run": True,
                "bulk_eligible": bool(bulk_eligible),
                "bulk_selected": bool(use_bulk),
            }
            if bulk_eligible and not use_bulk:
                details["bulk_note"] = "Bulk eligible: yes (not selected)"
            if bulk_selected:
                entries, safety_lines, dropped_products_count, skipped_products_count = self._prepare_bulk_v1_entries(plan)
                jsonl_preview = [
                    json.dumps({"input": e.get("input")}, ensure_ascii=False)
                    for e in entries
                    if not bool(e.get("skipped"))
                ]
                details["bulk_v1_jsonl_preview"] = jsonl_preview[:100]
                details["bulk_v1_jsonl_preview_count"] = int(len(jsonl_preview))
                details["bulk_v1_safety"] = {
                    "lines": safety_lines,
                    "dropped_products_count": int(dropped_products_count),
                    "skipped_products_count": int(skipped_products_count),
                }
            return ApplyResult(op_results=results, verify_plan=VerifyPlan(), details=details)

        if bulk_selected:
            res = self.run_apply_bulk_v1(plan)
            details = dict(res.details or {})
            details.update(
                {
                    "mode": mode,
                    "mode_label": mode_label,
                    "dry_run": False,
                    "bulk_eligible": bool(bulk_eligible),
                    "bulk_selected": bool(use_bulk),
                }
            )
            return ApplyResult(op_results=list(res.op_results or []), verify_plan=res.verify_plan, details=details)

        client, token_shop = self._prepare_write_client()
        try:
            prefix = str(getattr(client, "admin_token", "") or "")[:10]
            print(f"[shopify-write] op=sync_apply token_prefix={prefix} shop={token_shop}")
        except Exception:
            pass

        results: List[ApplyOperationResult] = []
        verify_products: set[str] = set()
        verify_collections: set[str] = set()

        ops = sorted(plan.operations, key=lambda o: (self.OP_PRIORITY.get(o.op_type, 999), o.op_id))

        audit_job_id: Optional[int] = None
        try:
            audit_job_id = self.db.insert_bulk_job("apply_changes", status="RUNNING")
        except Exception:
            audit_job_id = None

        for op in ops:
            try:
                if op.op_type == "PRODUCT_CONFLICT":
                    results.append(
                        ApplyOperationResult(
                            op_id=op.op_id,
                            op_type=op.op_type,
                            target_gid=op.target_gid,
                            ok=False,
                            message=str(op.payload.get("message") or "Conflict"),
                        )
                    )
                elif op.op_type == "PRODUCT_CREATE":
                    created_gid = self._exec_product_create(op)
                    if created_gid:
                        verify_products.add(str(created_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "PRODUCT_UPDATE":
                    self._exec_product_update(op)
                    resolved_gid = self._resolve_product_gid_for_op(op)
                    if resolved_gid:
                        verify_products.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "METAFIELDS_UPSERT":
                    self._exec_metafields_upsert(op)
                    resolved_gid = self._resolve_product_gid_for_op(op)
                    if resolved_gid:
                        verify_products.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "VARIANTS_UPDATE":
                    self._exec_variants_update(op)
                    resolved_gid = self._resolve_product_gid_for_op(op)
                    if resolved_gid:
                        verify_products.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "MEDIA_CREATE":
                    self._exec_media_create(op)
                    resolved_gid = self._resolve_product_gid_for_op(op)
                    if resolved_gid:
                        verify_products.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "PRODUCT_DELETE":
                    self._exec_product_delete(op)
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "COLLECTION_CREATE":
                    created_gid = self._exec_collection_create(op)
                    if created_gid:
                        verify_collections.add(str(created_gid))
                    results.append(
                        ApplyOperationResult(
                            op_id=op.op_id,
                            op_type=op.op_type,
                            target_gid=created_gid or op.target_gid,
                            ok=True,
                            message="Applied",
                        )
                    )
                elif op.op_type == "COLLECTION_UPDATE":
                    self._exec_collection_update(op)
                    resolved_gid = self._resolve_collection_gid_for_op(op)
                    if resolved_gid:
                        verify_collections.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=resolved_gid or op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "COLLECTION_METAFIELDS_UPSERT":
                    self._exec_collection_metafields_upsert(op)
                    resolved_gid = self._resolve_collection_gid_for_op(op)
                    if resolved_gid:
                        verify_collections.add(str(resolved_gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=resolved_gid or op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "COLLECTION_MEMBERSHIP_ADD":
                    self._exec_collection_membership(op, add=True)
                    resolved_gid = self._resolve_collection_gid_for_op(op)
                    if resolved_gid:
                        verify_collections.add(str(resolved_gid))
                    for gid in op.payload.get("product_gids") or []:
                        verify_products.add(str(gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=resolved_gid or op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "COLLECTION_MEMBERSHIP_REMOVE":
                    self._exec_collection_membership(op, add=False)
                    resolved_gid = self._resolve_collection_gid_for_op(op)
                    if resolved_gid:
                        verify_collections.add(str(resolved_gid))
                    for gid in op.payload.get("product_gids") or []:
                        verify_products.add(str(gid))
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=resolved_gid or op.target_gid, ok=True, message="Applied"))
                elif op.op_type == "COLLECTION_DELETE":
                    self._exec_collection_delete(op)
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=True, message="Applied"))
                else:
                    results.append(ApplyOperationResult(op_id=op.op_id, op_type=op.op_type, target_gid=op.target_gid, ok=False, message="Unsupported operation type"))
            except Exception as e:
                if op.op_type in {"COLLECTION_MEMBERSHIP_ADD", "COLLECTION_MEMBERSHIP_REMOVE"}:
                    try:
                        op_ids = [int(x) for x in (op.payload.get("op_ids") or [])]
                        if op_ids:
                            self.db.mark_collection_membership_ops_error(op_ids, str(e))
                    except Exception:
                        pass
                results.append(
                    ApplyOperationResult(
                        op_id=op.op_id,
                        op_type=op.op_type,
                        target_gid=op.target_gid,
                        ok=False,
                        message=str(e),
                    )
                )

        verify_plan = VerifyPlan(
            product_gids=sorted({g for g in verify_products if g}),
            collection_gids=sorted({g for g in verify_collections if g}),
        )

        if audit_job_id is not None:
            try:
                failed = sum(1 for r in results if not r.ok)
                self.db.update_bulk_job(
                    audit_job_id,
                    status="FAILED" if failed else "COMPLETED",
                    error_message=(f"{failed} operation(s) failed" if failed else None),
                    finished_at=utc_now(),
                )
            except Exception:
                pass

        details: Dict[str, Any] = {
            "mode": "standard",
            "mode_label": "Standard",
            "dry_run": False,
            "bulk_eligible": bool(bulk_eligible),
            "bulk_selected": bool(use_bulk),
        }
        if bulk_eligible and not use_bulk:
            details["bulk_note"] = "Bulk eligible: yes (not selected)"
        return ApplyResult(op_results=results, verify_plan=verify_plan, details=details)

    def is_bulk_v1_eligible(self, plan: ApplyPlan) -> bool:
        ops = list((plan or ApplyPlan()).operations or [])
        if not ops:
            return False
        product_targets: set[str] = set()
        for op in ops:
            if str(op.op_type or "") != "PRODUCT_UPDATE":
                return False
            gid = str(op.target_gid or "").strip()
            if not gid:
                return False
            product_targets.add(gid)
        return bool(product_targets)

    def bulk_v1_ineligibility_reason(self, plan: ApplyPlan) -> str:
        ops = list((plan or ApplyPlan()).operations or [])
        if not ops:
            return "No operations in the plan."
        for op in ops:
            op_type = str(op.op_type or "")
            if op_type != "PRODUCT_UPDATE":
                return f"Contains unsupported operation type: {op_type}"
            if not str(op.target_gid or "").strip():
                return "Contains product update without a target product id."
        return ""

    def _filter_product_input_for_bulk_v1(self, product_input: dict) -> tuple[dict, list[str]]:
        src = dict(product_input or {})
        filtered: Dict[str, Any] = {}
        dropped: List[str] = []

        for key, value in src.items():
            k = str(key or "")
            if k == "seo":
                if "seo" not in self.BULK_V1_PRODUCTINPUT_WHITELIST:
                    dropped.append("seo")
                    continue
                if isinstance(value, dict):
                    seo_out: Dict[str, Any] = {}
                    for sk, sv in value.items():
                        sks = str(sk or "")
                        if sks in {"title", "description"}:
                            seo_out[sks] = sv
                        else:
                            dropped.append(f"seo.{sks}")
                    if seo_out:
                        filtered["seo"] = seo_out
                else:
                    dropped.append("seo")
                continue

            if k in self.BULK_V1_PRODUCTINPUT_WHITELIST:
                filtered[k] = value
            else:
                dropped.append(k)

        if "id" in src and "id" not in filtered:
            filtered["id"] = src.get("id")
        elif "id" not in filtered:
            filtered["id"] = src.get("id")

        deduped_dropped: List[str] = []
        seen: set[str] = set()
        for d in dropped:
            ds = str(d or "").strip()
            if not ds or ds in seen:
                continue
            seen.add(ds)
            deduped_dropped.append(ds)
        return filtered, deduped_dropped

    def _prepare_bulk_v1_entries(
        self,
        plan: ApplyPlan,
    ) -> tuple[List[Dict[str, Any]], List[str], int, int]:
        ops = sorted((plan or ApplyPlan()).operations or [], key=lambda o: (self.OP_PRIORITY.get(o.op_type, 999), o.op_id))
        entries: List[Dict[str, Any]] = []
        safety_lines: List[str] = []
        dropped_products_count = 0
        skipped_products_count = 0

        for op in ops:
            row = dict(op.payload.get("product_row") or {})
            changed_cols = [str(c) for c in (op.payload.get("changed_columns") or []) if str(c)]
            input_payload = self._build_product_update_input_for_apply(op.target_gid, row, changed_cols)
            filtered_input, dropped_keys = self._filter_product_input_for_bulk_v1(dict(input_payload or {}))
            product_gid = str(op.target_gid or "")
            if dropped_keys:
                dropped_products_count += 1
                safety_lines.append(
                    f"{product_gid}: bulk_v1 dropped keys: {', '.join(sorted(dropped_keys))}"
                )
            skipped = (set(filtered_input.keys()) <= {"id"})
            if skipped:
                skipped_products_count += 1
                safety_lines.append(
                    f"{product_gid}: bulk_v1 skipped (no whitelisted fields to update)"
                )
            entries.append(
                {
                    "op": op,
                    "input": filtered_input,
                    "product_id": int(op.payload.get("product_id") or 0),
                    "changed_cols": changed_cols,
                    "target_gid": product_gid,
                    "skipped": skipped,
                }
            )

        return entries, safety_lines, int(dropped_products_count), int(skipped_products_count)

    def _build_product_update_input_for_apply(
        self,
        product_gid: str,
        row: Dict[str, Any],
        changed_columns: Sequence[str],
    ) -> Dict[str, Any]:
        # Prefer ShopifyClient helper when available so mapping stays centralized.
        if self.client is not None and hasattr(self.client, "build_product_update_input"):
            try:
                return self.client.build_product_update_input(
                    product_gid,
                    row,
                    [str(c) for c in (changed_columns or []) if str(c)],
                )
            except Exception:
                pass

        changed = [str(c) for c in (changed_columns or []) if str(c)]
        out: Dict[str, Any] = {"id": str(product_gid)}
        col_map = {
            "title": "title",
            "body_html": "descriptionHtml",
            "vendor": "vendor",
            "product_type": "productType",
            "status": "status",
            "tags": "tags",
        }
        for col in changed:
            if col not in col_map:
                continue
            if col == "tags":
                tags_str = row.get("tags") or ""
                out["tags"] = [t.strip() for t in str(tags_str).split(",") if t.strip()]
            else:
                out[col_map[col]] = row.get(col)

        seo_obj: Dict[str, Any] = {}
        if "seo_title" in changed:
            seo_obj["title"] = row.get("seo_title") or None
        if "seo_description" in changed:
            seo_obj["description"] = row.get("seo_description") or None
        if seo_obj:
            out["seo"] = seo_obj
        if "template_suffix" in changed:
            out["templateSuffix"] = row.get("template_suffix") or None
        return out

    def run_apply_bulk_v1(self, plan: ApplyPlan) -> ApplyResult:
        client, token_shop = self._prepare_write_client()
        try:
            prefix = str(getattr(client, "admin_token", "") or "")[:10]
            print(f"[shopify-write] op=sync_apply_bulk_v1 token_prefix={prefix} shop={token_shop}")
        except Exception:
            pass
        if not self.is_bulk_v1_eligible(plan):
            raise RuntimeError("Plan is not eligible for Bulk v1 apply.")
        entries, safety_lines, dropped_products_count, skipped_products_count = self._prepare_bulk_v1_entries(plan)

        if not entries:
            return ApplyResult(
                op_results=[],
                verify_plan=VerifyPlan(),
                details={
                    "bulk_v1_safety": {
                        "lines": safety_lines,
                        "dropped_products_count": int(dropped_products_count),
                        "skipped_products_count": int(skipped_products_count),
                    }
                },
            )

        mutation = """
        mutation BulkApply($input: ProductInput!) {
          productUpdate(input: $input) {
            product { id }
            userErrors { field message }
          }
        }
        """

        ok_by_idx: List[bool] = [False] * len(entries)
        msg_by_idx: List[str] = [""] * len(entries)
        skip_by_idx: List[bool] = [False] * len(entries)

        send_pairs: List[Tuple[int, Dict[str, Any]]] = []
        for idx, e in enumerate(entries):
            if bool(e.get("skipped")) or len(dict(e.get("input") or {})) <= 1:
                skip_by_idx[idx] = True
                ok_by_idx[idx] = True
                msg_by_idx[idx] = "Skipped (no whitelisted fields)"
            else:
                send_pairs.append((idx, e))

        if send_pairs:
            tmp_path = ""
            try:
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".jsonl", delete=False) as tf:
                    tmp_path = tf.name
                    for _, e in send_pairs:
                        tf.write(json.dumps({"input": e["input"]}, ensure_ascii=False) + "\n")

                file_size = int(Path(tmp_path).stat().st_size)
                staged = self.client.staged_upload_create(file_size=file_size, mime_type="text/jsonl")
                self.client.upload_to_staged(
                    str(staged.get("url") or ""),
                    list(staged.get("parameters") or []),
                    tmp_path,
                )
                staged_path = str(staged.get("resourceUrl") or "").strip()
                if not staged_path:
                    raise RuntimeError("Staged upload path is missing.")

                op_id = self.client.bulkOperationRunMutation(mutation, staged_path)
                terminal = self.client.poll_bulk_operation(expect_id=op_id)
                status = str(terminal.get("status") or "")
                if status != "COMPLETED":
                    raise RuntimeError(
                        f"Bulk apply failed: status={status} errorCode={terminal.get('errorCode')}"
                    )
                result_url = str(terminal.get("url") or terminal.get("partialDataUrl") or "").strip()
                if not result_url:
                    raise RuntimeError("Bulk apply completed but result URL is missing.")

                result_lines = self.client.download_bulk_result_jsonl(result_url)
            finally:
                if tmp_path:
                    try:
                        Path(tmp_path).unlink(missing_ok=True)
                    except Exception:
                        pass

            max_idx = min(len(send_pairs), len(result_lines))
            for line_idx in range(max_idx):
                idx, _entry = send_pairs[line_idx]
                raw = str(result_lines[line_idx] or "").strip()
                if not raw:
                    msg_by_idx[idx] = "Empty bulk result line"
                    continue
                try:
                    obj = json.loads(raw)
                except Exception as e:
                    msg_by_idx[idx] = f"Invalid bulk result JSON: {e}"
                    continue

                top_errors = obj.get("errors") or []
                if top_errors:
                    msg_by_idx[idx] = self._format_bulk_errors(top_errors) or "Bulk result error"
                    continue

                update = (obj.get("data") or {}).get("productUpdate") or {}
                user_errors = update.get("userErrors") or []
                if user_errors:
                    msg_by_idx[idx] = self._format_bulk_errors(user_errors) or "productUpdate userErrors"
                    continue

                ok_by_idx[idx] = True
                msg_by_idx[idx] = "Applied (bulk)"

            for line_idx in range(max_idx, len(send_pairs)):
                idx, _entry = send_pairs[line_idx]
                msg_by_idx[idx] = "Missing bulk result line"

        verify_products: set[str] = set()
        op_results: List[ApplyOperationResult] = []
        for idx, entry in enumerate(entries):
            op = entry["op"]
            ok = bool(ok_by_idx[idx])
            msg = str(msg_by_idx[idx] or ("Applied (bulk)" if ok else "Bulk apply failed"))
            if ok:
                pid = int(entry.get("product_id") or 0)
                cols = [str(c) for c in (entry.get("changed_cols") or []) if str(c)]
                if pid and not bool(skip_by_idx[idx]):
                    self.db.clear_product_changed_columns(pid, cols)
                if not bool(skip_by_idx[idx]):
                    verify_products.add(str(entry.get("target_gid") or ""))
            op_results.append(
                ApplyOperationResult(
                    op_id=str(op.op_id or ""),
                    op_type=str(op.op_type or ""),
                    target_gid=str(op.target_gid or ""),
                    ok=ok,
                    message=msg,
                )
            )

        verify_plan = VerifyPlan(
            product_gids=sorted({g for g in verify_products if g}),
            collection_gids=[],
        )
        return ApplyResult(
            op_results=op_results,
            verify_plan=verify_plan,
            details={
                "bulk_v1_safety": {
                    "lines": safety_lines,
                    "dropped_products_count": int(dropped_products_count),
                    "skipped_products_count": int(skipped_products_count),
                }
            },
        )

    # ---------------- explicit verify ----------------

    def run_verify(self, verify_plan: VerifyPlan) -> VerifyResult:
        out = VerifyResult()
        if self.client is None:
            raise RuntimeError("Shopify client is not configured.")
        self._verify_missing_tracks_inventory_logged = 0

        for gid in verify_plan.product_gids:
            try:
                if self._verify_one_product(gid):
                    out.products_verified += 1
            except Exception as e:
                out.errors.append(f"product {gid}: {e}")

        for gid in verify_plan.collection_gids:
            try:
                if self._verify_one_collection(gid):
                    out.collections_verified += 1
            except Exception as e:
                out.errors.append(f"collection {gid}: {e}")

        return out

    # ---------------- preview rendering ----------------

    def render_apply_plan(self, plan: ApplyPlan, *, sample_limit: int = 8) -> str:
        ops = sorted(plan.operations, key=lambda o: (str(o.target_gid or ""), self.OP_PRIORITY.get(o.op_type, 999), o.op_id))
        lines: List[str] = [
            "Plan preview",
            "",
            f"Scope: {plan.scope}",
            f"Operations: {len(ops)}",
            "",
        ]
        if not ops:
            lines.append("No changes planned.")
            return "\n".join(lines).strip() + "\n"

        grouped: Dict[str, Dict[str, Any]] = {}
        totals = {
            "product_targets": 0,
            "collection_targets": 0,
            "product_conflicts": 0,
            "product_create": 0,
            "product_delete": 0,
            "product_fields": 0,
            "tags_added": 0,
            "tags_removed": 0,
            "metafields_upsert": 0,
            "metafields_delete": 0,
            "variants_touched": 0,
            "variant_field_changes": 0,
            "media_create": 0,
            "media_delete": 0,
            "collection_fields": 0,
            "collection_metafields_upsert": 0,
            "membership_add": 0,
            "membership_remove": 0,
        }

        for op in ops:
            target = str(op.target_gid or "")
            bucket = grouped.setdefault(
                target,
                {
                    "target_kind": "product",
                    "product_conflicts": [],
                    "product_create": 0,
                    "product_delete": 0,
                    "product_fields": [],
                    "tag_added": [],
                    "tag_removed": [],
                    "metafields_upsert": [],
                    "metafields_delete": [],
                    "variant_changes": [],
                    "media_create": 0,
                    "media_delete": 0,
                    "collection_fields": [],
                    "collection_metafields_upsert": [],
                    "membership_add": [],
                    "membership_remove": [],
                },
            )

            if op.op_type == "PRODUCT_CREATE":
                bucket["product_create"] += 1
                totals["product_create"] += 1
                for d in (op.payload.get("diffs") or []):
                    field = str(d.get("field") or "").strip()
                    if not field:
                        continue
                    bucket["product_fields"].append((field, self._short_value(d.get("after"))))
                    totals["product_fields"] += 1

            elif op.op_type == "PRODUCT_UPDATE":
                for d in (op.payload.get("diffs") or []):
                    field = str(d.get("field") or "").strip()
                    if not field:
                        continue
                    if field == "tags":
                        before_tags = self._parse_tags_value(d.get("before"))
                        after_tags = self._parse_tags_value(d.get("after"))
                        add, remove = self._diff_tags(before_tags, after_tags)
                        bucket["tag_added"].extend(add)
                        bucket["tag_removed"].extend(remove)
                        totals["tags_added"] += len(add)
                        totals["tags_removed"] += len(remove)
                        continue
                    bucket["product_fields"].append((field, self._short_value(d.get("after"))))
                    totals["product_fields"] += 1

            elif op.op_type == "PRODUCT_CONFLICT":
                bucket["product_conflicts"].append(str(op.payload.get("message") or "Conflict"))
                totals["product_conflicts"] += 1

            elif op.op_type == "METAFIELDS_UPSERT":
                rows = list(op.payload.get("rows") or [])
                rows_sorted = sorted(
                    rows,
                    key=lambda r: (str(r.get("namespace") or ""), str(r.get("key") or ""), str(r.get("id") or "")),
                )
                for r in rows_sorted:
                    ns = str(r.get("namespace") or "").strip()
                    key = str(r.get("key") or "").strip()
                    nk = f"{ns}.{key}".strip(".")
                    val = r.get("value")
                    if val is None or str(val).strip() == "":
                        bucket["metafields_delete"].append(nk)
                        totals["metafields_delete"] += 1
                    else:
                        bucket["metafields_upsert"].append((nk, self._short_value(val)))
                        totals["metafields_upsert"] += 1

            elif op.op_type == "VARIANTS_UPDATE":
                rows = list(op.payload.get("rows") or [])
                rows_sorted = sorted(rows, key=lambda r: (str(r.get("shopify_gid") or ""), str(r.get("id") or "")))
                for r in rows_sorted:
                    vg = str(r.get("shopify_gid") or "").strip()
                    changed = parse_changed_columns(r.get("changed_columns"))
                    if not changed:
                        changed = [f for f in ("sku", "barcode", "price", "compare_at_price") if r.get(f) is not None]
                    parts: List[str] = []
                    for f in ("sku", "barcode", "price", "compare_at_price"):
                        if f not in changed:
                            continue
                        parts.append(f"{f}={self._short_value(r.get(f))}")
                    if parts:
                        bucket["variant_changes"].append((vg or "(variant)", parts))
                        totals["variants_touched"] += 1
                        totals["variant_field_changes"] += len(parts)

            elif op.op_type == "MEDIA_CREATE":
                cnt = len(op.payload.get("rows") or [])
                bucket["media_create"] += cnt
                totals["media_create"] += cnt

            elif op.op_type == "PRODUCT_DELETE":
                bucket["product_delete"] += 1
                totals["product_delete"] += 1

            elif op.op_type == "COLLECTION_UPDATE":
                bucket["target_kind"] = "collection"
                for d in (op.payload.get("diffs") or []):
                    field = str(d.get("field") or "").strip()
                    if not field:
                        continue
                    bucket["collection_fields"].append((field, self._short_value(d.get("after"))))
                    totals["collection_fields"] += 1

            elif op.op_type == "COLLECTION_METAFIELDS_UPSERT":
                bucket["target_kind"] = "collection"
                rows = list(op.payload.get("rows") or [])
                rows_sorted = sorted(
                    rows,
                    key=lambda r: (str(r.get("namespace") or ""), str(r.get("key") or ""), str(r.get("id") or "")),
                )
                for r in rows_sorted:
                    ns = str(r.get("namespace") or "").strip()
                    key = str(r.get("key") or "").strip()
                    nk = f"{ns}.{key}".strip(".")
                    bucket["collection_metafields_upsert"].append((nk, self._short_value(r.get("value"))))
                    totals["collection_metafields_upsert"] += 1

            elif op.op_type == "COLLECTION_MEMBERSHIP_ADD":
                bucket["target_kind"] = "collection"
                gids = [str(g) for g in (op.payload.get("product_gids") or []) if str(g)]
                bucket["membership_add"].extend(gids)
                totals["membership_add"] += len(gids)

            elif op.op_type == "COLLECTION_MEMBERSHIP_REMOVE":
                bucket["target_kind"] = "collection"
                gids = [str(g) for g in (op.payload.get("product_gids") or []) if str(g)]
                bucket["membership_remove"].extend(gids)
                totals["membership_remove"] += len(gids)

        totals["product_targets"] = sum(1 for b in grouped.values() if b.get("target_kind") == "product")
        totals["collection_targets"] = sum(1 for b in grouped.values() if b.get("target_kind") == "collection")

        for target in sorted(grouped.keys()):
            b = grouped[target]
            lines.append(f"{'Collection' if b.get('target_kind') == 'collection' else 'Product'}: {target}")

            if b["product_create"]:
                lines.append("  Create: yes")
            if b["product_conflicts"]:
                lines.append(f"  Conflicts: {len(b['product_conflicts'])}")
                for msg in b["product_conflicts"][:sample_limit]:
                    lines.append(f"    - {msg}")
                if len(b["product_conflicts"]) > sample_limit:
                    lines.append(f"    - ... {len(b['product_conflicts']) - sample_limit} more")
            if b["product_delete"]:
                lines.append("  Delete: yes")

            if b["product_fields"]:
                lines.append("  Product fields:")
                for field, value in b["product_fields"][:sample_limit]:
                    lines.append(f"    - {field} -> {value}")
                if len(b["product_fields"]) > sample_limit:
                    lines.append(f"    - ... {len(b['product_fields']) - sample_limit} more")

            if b["collection_fields"]:
                lines.append("  Collection fields:")
                for field, value in b["collection_fields"][:sample_limit]:
                    lines.append(f"    - {field} -> {value}")
                if len(b["collection_fields"]) > sample_limit:
                    lines.append(f"    - ... {len(b['collection_fields']) - sample_limit} more")

            added = self._unique_keep_order(b["tag_added"])
            removed = self._unique_keep_order(b["tag_removed"])
            if added or removed:
                lines.append(f"  Tags: +{len(added)} / -{len(removed)}")
                for t in added[:sample_limit]:
                    lines.append(f"    + {t}")
                if len(added) > sample_limit:
                    lines.append(f"    + ... {len(added) - sample_limit} more")
                for t in removed[:sample_limit]:
                    lines.append(f"    - {t}")
                if len(removed) > sample_limit:
                    lines.append(f"    - ... {len(removed) - sample_limit} more")

            if b["metafields_upsert"] or b["metafields_delete"]:
                lines.append(
                    f"  Metafields: upsert {len(b['metafields_upsert'])}, delete {len(b['metafields_delete'])}"
                )
                for nk, val in b["metafields_upsert"][:sample_limit]:
                    lines.append(f"    upsert {nk} = {val}")
                if len(b["metafields_upsert"]) > sample_limit:
                    lines.append(f"    ... {len(b['metafields_upsert']) - sample_limit} more upserts")
                for nk in b["metafields_delete"][:sample_limit]:
                    lines.append(f"    delete {nk}")
                if len(b["metafields_delete"]) > sample_limit:
                    lines.append(f"    ... {len(b['metafields_delete']) - sample_limit} more deletes")

            if b["collection_metafields_upsert"]:
                lines.append(f"  Collection metafields: upsert {len(b['collection_metafields_upsert'])}")
                for nk, val in b["collection_metafields_upsert"][:sample_limit]:
                    lines.append(f"    upsert {nk} = {val}")
                if len(b["collection_metafields_upsert"]) > sample_limit:
                    lines.append(
                        f"    ... {len(b['collection_metafields_upsert']) - sample_limit} more upserts"
                    )

            if b["variant_changes"]:
                lines.append(f"  Variants: {len(b['variant_changes'])}")
                for vg, parts in b["variant_changes"][:sample_limit]:
                    lines.append(f"    - {vg}: {', '.join(parts)}")
                if len(b["variant_changes"]) > sample_limit:
                    lines.append(f"    - ... {len(b['variant_changes']) - sample_limit} more")

            if b["media_create"] or b["media_delete"]:
                lines.append(f"  Media: create {int(b['media_create'])}, delete {int(b['media_delete'])}")

            if b["membership_add"] or b["membership_remove"]:
                lines.append(
                    f"  Membership: add {len(b['membership_add'])}, remove {len(b['membership_remove'])}"
                )
                for g in b["membership_add"][:sample_limit]:
                    lines.append(f"    add {g}")
                for g in b["membership_remove"][:sample_limit]:
                    lines.append(f"    remove {g}")

            lines.append("")

        lines.append("Totals")
        lines.append(f"  Product targets: {totals['product_targets']}")
        lines.append(f"  Collection targets: {totals['collection_targets']}")
        lines.append(f"  Product conflicts: {totals['product_conflicts']}")
        lines.append(f"  Product creates: {totals['product_create']}")
        lines.append(f"  Product deletes: {totals['product_delete']}")
        lines.append(f"  Product field updates: {totals['product_fields']}")
        lines.append(f"  Collection field updates: {totals['collection_fields']}")
        lines.append(f"  Tags: +{totals['tags_added']} / -{totals['tags_removed']}")
        lines.append(
            f"  Metafields: upsert {totals['metafields_upsert']}, delete {totals['metafields_delete']}"
        )
        lines.append(f"  Collection metafields: upsert {totals['collection_metafields_upsert']}")
        lines.append(
            f"  Variants: {totals['variants_touched']} rows, {totals['variant_field_changes']} field changes"
        )
        lines.append(f"  Media: create {totals['media_create']}, delete {totals['media_delete']}")
        lines.append(
            f"  Membership: add {totals['membership_add']}, remove {totals['membership_remove']}"
        )

        return "\n".join(lines).strip() + "\n"

    # ---------------- compatibility with legacy callers ----------------

    def build_plan_for_product(self, product_id: int) -> ProductSyncPlan:
        row = self.conn.execute(
            "SELECT shopify_gid, changed, changed_columns FROM products WHERE id=?",
            (product_id,),
        ).fetchone()
        if not row or not row[0]:
            raise RuntimeError(f"Product {product_id} has no shopify_gid")

        product_gid = str(row[0])
        p_changed = int(row[1] or 0) == 1
        p_cols = parse_changed_columns(row[2])

        mf_changed = self._safe_count(
            "SELECT COUNT(*) FROM product_metafields WHERE product_id=? AND changed=1",
            (product_id,),
        ) > 0
        v_changed = self._safe_count(
            "SELECT COUNT(*) FROM product_variants WHERE product_id=? AND changed=1",
            (product_id,),
        ) > 0
        media_changed = self._safe_count(
            "SELECT COUNT(*) FROM product_media WHERE product_id=? AND changed=1",
            (product_id,),
        ) > 0

        return ProductSyncPlan(
            product_id=product_id,
            product_gid=product_gid,
            do_product=p_changed and bool(p_cols),
            do_metafields=mf_changed,
            do_variants=v_changed,
            do_media=media_changed,
        )

    def preview_one_product(self, product_id: int) -> Dict[str, Any]:
        plan = self.plan_apply(scope="products", selection={"product_ids": [int(product_id)]})
        actions = {
            "product": {"will_run": False, "changed_columns": []},
            "metafields": {"will_run": False, "changed_rows": 0},
            "variants": {"will_run": False, "changed_rows": 0},
            "media": {"will_run": False, "changed_rows": 0},
        }
        product_gid = ""
        for op in plan.operations:
            product_gid = op.target_gid
            if op.op_type == "PRODUCT_UPDATE":
                actions["product"] = {
                    "will_run": True,
                    "changed_columns": [d.get("field") for d in (op.payload.get("diffs") or [])],
                }
            elif op.op_type == "METAFIELDS_UPSERT":
                actions["metafields"] = {
                    "will_run": True,
                    "changed_rows": len(op.payload.get("rows") or []),
                }
            elif op.op_type == "VARIANTS_UPDATE":
                actions["variants"] = {
                    "will_run": True,
                    "changed_rows": len(op.payload.get("rows") or []),
                }
            elif op.op_type == "MEDIA_CREATE":
                actions["media"] = {
                    "will_run": True,
                    "changed_rows": len(op.payload.get("rows") or []),
                }

        return {
            "product_id": int(product_id),
            "product_gid": product_gid,
            "actions": actions,
        }

    def sync_one_product(self, product_id: int, *, dry_run: bool = False) -> Dict[str, Any]:
        if dry_run:
            return self.preview_one_product(product_id)

        plan = self.plan_apply(scope="products", selection={"product_ids": [int(product_id)]})
        apply_res = self.run_apply(plan, dry_run=False)
        verify_res = self.run_verify(apply_res.verify_plan)
        return {
            "product_id": int(product_id),
            "results": [(r.op_type, r.ok, r.message) for r in apply_res.op_results],
            "verify": {
                "products_verified": verify_res.products_verified,
                "collections_verified": verify_res.collections_verified,
                "errors": verify_res.errors,
            },
        }

    # ---------------- op builders ----------------

    def _resolve_product_ids(self, selection: Dict[str, Any]) -> List[int]:
        explicit = selection.get("product_ids") or []
        ids: List[int] = []
        seen: set[int] = set()
        for raw in explicit:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            ids.append(pid)

        if ids:
            return ids

        # fallback: all changed product roots/children
        discovered: set[int] = set()
        for table in ("products", "product_metafields", "product_variants", "product_media"):
            try:
                if table == "products":
                    rows = self.conn.execute("SELECT id FROM products WHERE changed=1").fetchall()
                    for r in rows:
                        discovered.add(int(r[0]))
                else:
                    rows = self.conn.execute(f"SELECT DISTINCT product_id FROM {table} WHERE changed=1").fetchall()
                    for r in rows:
                        discovered.add(int(r[0]))
            except Exception:
                continue
        return sorted(discovered)

    def _resolve_collection_gids(self, selection: Dict[str, Any]) -> List[str]:
        explicit = selection.get("collection_gids") or []
        gids: List[str] = []
        seen: set[str] = set()
        for raw in explicit:
            gid = str(raw or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            gids.append(gid)
        if gids:
            return gids

        discovered: set[str] = set()
        try:
            for row in self.db.list_changed_collections():
                gid = str((row or {}).get("shopify_gid") or "").strip()
                if gid:
                    discovered.add(gid)
        except Exception:
            pass
        try:
            rows = self.conn.execute(
                """
                SELECT DISTINCT c.shopify_gid
                FROM collection_metafields cm
                JOIN collections c ON c.id = cm.collection_id
                WHERE cm.changed=1 AND COALESCE(c.shopify_gid, '') <> ''
                """
            ).fetchall()
            for row in rows:
                gid = str(row[0] or "").strip()
                if gid:
                    discovered.add(gid)
        except Exception:
            pass
        try:
            for row in self.db.list_pending_collection_membership_ops(None):
                gid = str((row or {}).get("collection_gid") or "").strip()
                if gid:
                    discovered.add(gid)
        except Exception:
            pass
        return sorted(discovered)

    def _resolve_collection_gid_for_op(self, op: ApplyOperation) -> str:
        collection_id = int(op.payload.get("collection_id") or 0)
        if collection_id > 0:
            row = self.db.get_collection_by_id(collection_id) or {}
            gid = str(row.get("shopify_gid") or "").strip()
            if gid and not self.db.is_local_collection_gid(gid):
                return gid

        for raw in (
            op.payload.get("collection_gid"),
            op.payload.get("collection_ref"),
            op.target_gid,
        ):
            gid = str(raw or "").strip()
            if gid and not self.db.is_local_collection_gid(gid):
                return gid
        return ""

    def _ensure_read_client(self):
        if self.client is not None:
            return self.client
        client = self.db.build_shopify_client_from_db()
        expected_shop = _db_shop_domain(self.db)
        if expected_shop:
            client.bind_expected_shop_domain(expected_shop)
        self.client = client
        return client

    def _get_remote_product_basic(self, product_gid: str) -> Dict[str, Any] | None:
        gid = str(product_gid or "").strip()
        if not gid:
            return None
        if gid in self._remote_product_by_gid_cache:
            return self._remote_product_by_gid_cache[gid]
        client = self._ensure_read_client()
        try:
            product = client.get_product_basic(gid)
        except Exception:
            product = None
        self._remote_product_by_gid_cache[gid] = product
        return product

    def _find_remote_product_for_handle(self, handle: str) -> Dict[str, Any] | None:
        handle_norm = str(handle or "").strip()
        if not handle_norm:
            return None
        if handle_norm in self._remote_product_by_handle_cache:
            return self._remote_product_by_handle_cache[handle_norm]
        client = self._ensure_read_client()
        try:
            product = client.find_product_by_handle(handle_norm)
        except Exception:
            product = None
        self._remote_product_by_handle_cache[handle_norm] = product
        return product

    @staticmethod
    def _variant_rows_are_price_only(rows: Sequence[Dict[str, Any]]) -> bool:
        allowed = {"price", "compare_at_price"}
        saw_change = False
        for row in rows or []:
            changed = parse_changed_columns(row.get("changed_columns"))
            if not changed:
                changed = [f for f in ("price", "compare_at_price") if row.get(f) is not None]
            normalized = {str(col or "").strip().lower() for col in changed if str(col or "").strip()}
            if not normalized:
                continue
            saw_change = True
            if not normalized.issubset(allowed):
                return False
        return saw_change

    def _describe_product_change_kind(
        self,
        *,
        product_changed: bool,
        changed_cols: Sequence[str],
        metafields_rows: Sequence[Dict[str, Any]],
        variant_rows: Sequence[Dict[str, Any]],
        media_rows: Sequence[Dict[str, Any]],
    ) -> str:
        if product_changed:
            return "product"
        if metafields_rows or media_rows:
            return "nested"
        if self._variant_rows_are_price_only(variant_rows):
            return "price_only"
        if variant_rows:
            return "variants"
        return "unchanged"

    def _build_product_conflict_operation(
        self,
        *,
        product: Dict[str, Any],
        target_gid: str,
        reason: str,
        message: str,
        local_ts: Any = None,
        remote_ts: Any = None,
        remote_product: Dict[str, Any] | None = None,
    ) -> ApplyOperation:
        product_id = int(product.get("id") or 0)
        payload = {
            "product_id": product_id,
            "product_gid": str(product.get("shopify_gid") or "").strip(),
            "reason": reason,
            "message": message,
            "local_updated_at": _fmt_ts(local_ts),
            "remote_updated_at": _fmt_ts(remote_ts),
            "product_row": product,
        }
        if remote_product:
            payload["remote_product"] = dict(remote_product)
        return ApplyOperation(
            op_id=self._make_op_id("PRODUCT_CONFLICT", target_gid, {"product_id": product_id, "reason": reason}),
            op_type="PRODUCT_CONFLICT",
            target_gid=target_gid,
            title=f"Product conflict ({product_id})",
            payload=payload,
        )

    def _build_product_operations(self, product_id: int) -> List[ApplyOperation]:
        ops: List[ApplyOperation] = []
        row = self.conn.execute("SELECT * FROM products WHERE id=?", (int(product_id),)).fetchone()
        if not row:
            return ops
        product = dict(row)
        product_gid = str(product.get("shopify_gid") or "").strip()
        target_gid = product_gid or f"local:{int(product_id)}"

        product_changed = int(product.get("changed") or 0) == 1
        changed_cols = parse_changed_columns(product.get("changed_columns")) if product_changed else []
        product_deleted = int(product.get("deleted") or 0) == 1 or "delete" in {c.lower() for c in changed_cols}

        mf_rows = self._fetch_changed_metafields(int(product_id))
        v_rows = self._fetch_changed_variants(int(product_id))
        m_rows = self._fetch_changed_media_rows(int(product_id))
        media_inputs = [self._media_row_to_create_input(r) for r in m_rows]
        media_inputs = [x for x in media_inputs if x]

        if product_changed and not changed_cols:
            # changed=1 is the source of truth; infer fields from raw_json baseline.
            inferred_diffs = self._build_product_field_diffs(product, self.PRODUCT_EDITABLE_COLUMNS)
            changed_cols = [
                str(d.get("field") or "")
                for d in inferred_diffs
                if str(d.get("field") or "") and self._values_differ(d.get("before"), d.get("after"))
            ]
            if not changed_cols:
                changed_cols = list(self.PRODUCT_EDITABLE_COLUMNS)

        has_local_changes = bool(product_changed or product_deleted or mf_rows or v_rows or media_inputs)
        if not has_local_changes:
            return ops

        change_kind = self._describe_product_change_kind(
            product_changed=product_changed,
            changed_cols=changed_cols,
            metafields_rows=mf_rows,
            variant_rows=v_rows,
            media_rows=m_rows,
        )
        local_updated_at = product.get("updated_at")
        last_shopify_updated_at = product.get("updated_at_shopify")

        if not product_gid:
            remote_match = self._find_remote_product_for_handle(product.get("handle"))
            if remote_match:
                handle = str(product.get("handle") or "").strip() or "(empty handle)"
                message = (
                    f"Conflict: local draft matches existing Shopify handle '{handle}'. "
                    f"Compare timestamps before merging. "
                    f"Local updated_at={_fmt_ts(local_updated_at)}; "
                    f"Shopify updatedAt={_fmt_ts(remote_match.get('updatedAt'))}."
                )
                return [
                    self._build_product_conflict_operation(
                        product=product,
                        target_gid=target_gid,
                        reason="draft_matches_remote_handle",
                        message=message,
                        local_ts=local_updated_at,
                        remote_ts=remote_match.get("updatedAt"),
                        remote_product=remote_match,
                    )
                ]
            if not product_changed:
                message = (
                    "Conflict: local draft has nested pending changes but is not marked for product create. "
                    "Mark the product itself as changed or recreate the draft."
                )
                return [
                    self._build_product_conflict_operation(
                        product=product,
                        target_gid=target_gid,
                        reason="draft_missing_create_flag",
                        message=message,
                        local_ts=local_updated_at,
                    )
                ]

        elif product_deleted:
            remote_product = self._get_remote_product_basic(product_gid)
            if remote_product:
                payload = {
                    "product_id": int(product_id),
                    "product_gid": product_gid,
                    "product_row": product,
                }
                ops.append(
                    ApplyOperation(
                        op_id=self._make_op_id("PRODUCT_DELETE", product_gid, {"product_id": int(product_id)}),
                        op_type="PRODUCT_DELETE",
                        target_gid=product_gid,
                        title=f"Product delete ({product_id})",
                        payload=payload,
                    )
                )
                return ops
            message = (
                "Conflict: local product is pending delete, but Shopify no longer has this product. "
                f"Nothing uploaded. Local updated_at={_fmt_ts(local_updated_at)}; "
                f"last Shopify updatedAt={_fmt_ts(last_shopify_updated_at)}."
            )
            return [
                self._build_product_conflict_operation(
                    product=product,
                    target_gid=target_gid,
                    reason="delete_missing_remote",
                    message=message,
                    local_ts=local_updated_at,
                    remote_ts=last_shopify_updated_at,
                )
            ]

        else:
            remote_product = self._get_remote_product_basic(product_gid)
            if not remote_product:
                label = "price-only change" if change_kind == "price_only" else "local change"
                message = (
                    f"Conflict: Shopify product is missing for this {label}. "
                    f"Compare timestamps before deciding whether to recreate or discard. "
                    f"Local updated_at={_fmt_ts(local_updated_at)}; "
                    f"last Shopify updatedAt={_fmt_ts(last_shopify_updated_at)}."
                )
                return [
                    self._build_product_conflict_operation(
                        product=product,
                        target_gid=target_gid,
                        reason="remote_missing",
                        message=message,
                        local_ts=local_updated_at,
                        remote_ts=last_shopify_updated_at,
                    )
                ]

        if not product_gid and product_changed:
            create_diffs = self._build_product_field_diffs(product, self.PRODUCT_EDITABLE_COLUMNS)
            clear_cols = ["create", *self.PRODUCT_EDITABLE_COLUMNS]
            payload = {
                "product_id": int(product_id),
                "changed_columns": clear_cols,
                "diffs": create_diffs,
                "product_row": product,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("PRODUCT_CREATE", target_gid, {"product_id": int(product_id)}),
                    op_type="PRODUCT_CREATE",
                    target_gid=target_gid,
                    title=f"Product create ({product_id})",
                    payload=payload,
                )
            )
        elif changed_cols:
            diffs = self._build_product_field_diffs(product, changed_cols)
            payload = {
                "product_id": int(product_id),
                "product_gid": product_gid,
                "changed_columns": list(changed_cols),
                "diffs": diffs,
                "product_row": product,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("PRODUCT_UPDATE", target_gid, {"changed_columns": changed_cols}),
                    op_type="PRODUCT_UPDATE",
                    target_gid=target_gid,
                    title=f"Product update ({product_id})",
                    payload=payload,
                )
            )

        if mf_rows:
            payload = {
                "product_id": int(product_id),
                "product_gid": product_gid,
                "rows": mf_rows,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("METAFIELDS_UPSERT", target_gid, {"row_ids": [r.get("id") for r in mf_rows]}),
                    op_type="METAFIELDS_UPSERT",
                    target_gid=target_gid,
                    title=f"Metafields upsert ({len(mf_rows)})",
                    payload=payload,
                )
            )

        if v_rows:
            payload = {
                "product_id": int(product_id),
                "product_gid": product_gid,
                "rows": v_rows,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("VARIANTS_UPDATE", target_gid, {"row_ids": [r.get("id") for r in v_rows]}),
                    op_type="VARIANTS_UPDATE",
                    target_gid=target_gid,
                    title=f"Variants update ({len(v_rows)})",
                    payload=payload,
                )
            )

        if media_inputs:
            payload = {
                "product_id": int(product_id),
                "product_gid": product_gid,
                "rows": m_rows,
                "inputs": media_inputs,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("MEDIA_CREATE", target_gid, {"row_ids": [r.get("id") for r in m_rows]}),
                    op_type="MEDIA_CREATE",
                    target_gid=target_gid,
                    title=f"Media create ({len(media_inputs)})",
                    payload=payload,
                )
            )

        return ops

    def _build_collection_operations(self, collection_gid: str) -> List[ApplyOperation]:
        ops: List[ApplyOperation] = []
        collection_ref = str(collection_gid or "").strip()
        collection = self.db.get_collection_by_gid(collection_ref) or {}
        if not collection:
            return ops
        target_gid = str(collection.get("shopify_gid") or "").strip()
        is_local_draft = self.db.is_local_collection_gid(target_gid)
        remote_gid = "" if is_local_draft else target_gid

        collection_id = int(collection.get("id") or 0)
        is_deleted = int(collection.get("deleted") or 0) == 1
        collection_changed = int(collection.get("changed") or 0) == 1
        changed_cols = parse_changed_columns(collection.get("changed_columns")) if collection_changed else []
        metadata_cols = [c for c in changed_cols if c in self.COLLECTION_EDITABLE_COLUMNS]

        if is_deleted:
            if remote_gid:
                payload = {
                    "collection_id": collection_id,
                    "collection_gid": remote_gid,
                    "collection_ref": collection_ref or remote_gid,
                    "collection_row": collection,
                }
                ops.append(
                    ApplyOperation(
                        op_id=self._make_op_id("COLLECTION_DELETE", remote_gid, {"collection_id": collection_id}),
                        op_type="COLLECTION_DELETE",
                        target_gid=remote_gid,
                        title=f"Collection delete ({collection_id})",
                        payload=payload,
                    )
                )
            return ops

        if is_local_draft:
            payload = {
                "collection_id": collection_id,
                "collection_gid": collection_ref,
                "collection_ref": collection_ref,
                "changed_columns": list(metadata_cols),
                "collection_row": collection,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("COLLECTION_CREATE", collection_ref, {"collection_id": collection_id}),
                    op_type="COLLECTION_CREATE",
                    target_gid=collection_ref,
                    title=f"Collection create ({collection_id})",
                    payload=payload,
                )
            )
        elif collection_changed and metadata_cols:
            diffs = self._build_collection_field_diffs(collection, metadata_cols)
            payload = {
                "collection_id": collection_id,
                "collection_gid": remote_gid,
                "collection_ref": collection_ref or remote_gid,
                "changed_columns": list(metadata_cols),
                "diffs": diffs,
                "collection_row": collection,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id("COLLECTION_UPDATE", remote_gid, {"changed_columns": metadata_cols}),
                    op_type="COLLECTION_UPDATE",
                    target_gid=remote_gid,
                    title=f"Collection update ({collection_id})",
                    payload=payload,
                )
            )

        mf_rows = self._fetch_changed_collection_metafields(collection_id)
        if mf_rows:
            payload = {
                "collection_id": collection_id,
                "collection_gid": collection_ref or remote_gid,
                "collection_ref": collection_ref or remote_gid,
                "rows": mf_rows,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id(
                        "COLLECTION_METAFIELDS_UPSERT",
                        collection_ref or remote_gid,
                        {"row_ids": [r.get("id") for r in mf_rows]},
                    ),
                    op_type="COLLECTION_METAFIELDS_UPSERT",
                    target_gid=collection_ref or remote_gid,
                    title=f"Collection metafields upsert ({len(mf_rows)})",
                    payload=payload,
                )
            )

        return ops

    def _build_membership_ops_from_db(self, collection_gids: Optional[Sequence[str]]) -> List[ApplyOperation]:
        rows = self.db.list_pending_collection_membership_ops(None)
        allow = {str(g) for g in (collection_gids or []) if str(g)}
        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}

        for r in rows:
            cg = str(r.get("collection_gid") or "")
            pg = str(r.get("product_gid") or "")
            op = str(r.get("op") or "").upper()
            if not cg or not pg or op not in {"ADD", "REMOVE"}:
                continue
            if allow and cg not in allow:
                continue
            key = (cg, op)
            bucket = grouped.setdefault(key, {"product_gids": [], "op_ids": []})
            bucket["product_gids"].append(pg)
            try:
                bucket["op_ids"].append(int(r.get("id")))
            except Exception:
                pass

        return self._membership_ops_from_grouped(grouped)

    def _build_membership_ops_from_overrides(self, overrides: Dict[str, Any]) -> List[ApplyOperation]:
        grouped: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for collection_gid, spec in (overrides or {}).items():
            cg = str(collection_gid or "").strip()
            if not cg or not isinstance(spec, dict):
                continue
            add = [str(g).strip() for g in (spec.get("add") or []) if str(g).strip()]
            rem = [str(g).strip() for g in (spec.get("remove") or []) if str(g).strip()]
            if add:
                grouped[(cg, "ADD")] = {"product_gids": add, "op_ids": []}
            if rem:
                grouped[(cg, "REMOVE")] = {"product_gids": rem, "op_ids": []}
        return self._membership_ops_from_grouped(grouped)

    def _membership_ops_from_grouped(self, grouped: Dict[Tuple[str, str], Dict[str, Any]]) -> List[ApplyOperation]:
        ops: List[ApplyOperation] = []
        for (collection_gid, op), payload in sorted(grouped.items(), key=lambda x: (x[0][0], x[0][1])):
            gids = sorted({str(g) for g in (payload.get("product_gids") or []) if str(g)})
            op_ids = sorted({int(i) for i in (payload.get("op_ids") or []) if i is not None})
            if not gids:
                continue
            collection = self.db.get_collection_by_gid(collection_gid) or {}
            collection_id = int(collection.get("id") or 0)
            op_type = "COLLECTION_MEMBERSHIP_ADD" if op == "ADD" else "COLLECTION_MEMBERSHIP_REMOVE"
            body = {
                "collection_id": collection_id,
                "collection_gid": collection_gid,
                "collection_ref": collection_gid,
                "product_gids": gids,
                "op_ids": op_ids,
            }
            ops.append(
                ApplyOperation(
                    op_id=self._make_op_id(op_type, collection_gid, {"count": len(gids), "first": gids[:5]}),
                    op_type=op_type,
                    target_gid=collection_gid,
                    title=f"{op} memberships ({len(gids)})",
                    payload=body,
                )
            )
        return ops

    # ---------------- execution helpers ----------------

    def _resolve_product_gid_for_op(self, op: ApplyOperation) -> str:
        target = str(op.target_gid or "").strip()
        if target.startswith("gid://shopify/Product/"):
            return target
        product_id = int(op.payload.get("product_id") or 0)
        if product_id <= 0:
            return ""
        row = self.db.get_product_row(product_id) or {}
        return str(row.get("shopify_gid") or "").strip()

    def _exec_product_create(self, op: ApplyOperation) -> str:
        row = dict(op.payload.get("product_row") or {})
        res = self.product_writer.create(row)
        if not res.ok:
            raise RuntimeError(res.message or "Product create failed")
        product = dict((res.details or {}).get("product") or {})
        product_id = int(op.payload.get("product_id") or 0)
        if product_id <= 0:
            raise RuntimeError("Product create is missing local product id")
        self.db.attach_local_product_to_shopify(product_id, product, commit=False)
        self.db.clear_product_changed_columns(product_id, op.payload.get("changed_columns") or [], commit=False)
        self.conn.commit()
        return str(product.get("id") or "").strip()

    def _exec_product_update(self, op: ApplyOperation) -> None:
        row = dict(op.payload.get("product_row") or {})
        changed_cols = [str(c) for c in (op.payload.get("changed_columns") or []) if str(c)]
        if not changed_cols:
            return
        row["changed_columns"] = ",".join(changed_cols)
        product_gid = self._resolve_product_gid_for_op(op)
        if not product_gid:
            raise RuntimeError("Product update is missing Shopify product id")
        res = self.product_writer.update(product_gid, row)
        if not res.ok:
            raise RuntimeError(res.message or "Product update failed")
        self.db.clear_product_changed_columns(int(op.payload.get("product_id") or 0), changed_cols)

    def _exec_metafields_upsert(self, op: ApplyOperation) -> None:
        rows = list(op.payload.get("rows") or [])
        product_gid = self._resolve_product_gid_for_op(op)
        if not product_gid:
            raise RuntimeError("Metafields upsert is missing Shopify product id")
        res = self.metafields_writer.upsert_product_metafields(product_gid, rows)
        if not res.ok:
            raise RuntimeError(res.message or "Metafields upsert failed")
        row_ids = [int(r.get("id")) for r in rows if r.get("id") is not None]
        if row_ids:
            self.db.clear_changed_rows_by_ids("product_metafields", row_ids)
        pid = int(op.payload.get("product_id") or 0)
        if pid:
            self.db.clear_product_changed_column(pid, "metafields")

    def _exec_variants_update(self, op: ApplyOperation) -> None:
        rows = list(op.payload.get("rows") or [])
        unresolved = [r for r in rows if not str(r.get("shopify_gid") or "").strip()]
        if unresolved:
            raise RuntimeError("Variant create for local-only variants is not supported yet.")
        product_gid = self._resolve_product_gid_for_op(op)
        if not product_gid:
            raise RuntimeError("Variants update is missing Shopify product id")
        res = self.variants_writer.bulk_update(product_gid, rows)
        if not res.ok:
            raise RuntimeError(res.message or "Variants update failed")
        row_ids = [int(r.get("id")) for r in rows if r.get("id") is not None]
        if row_ids:
            self.db.clear_changed_rows_by_ids("product_variants", row_ids)

    def _exec_media_create(self, op: ApplyOperation) -> None:
        inputs = list(op.payload.get("inputs") or [])
        product_gid = self._resolve_product_gid_for_op(op)
        if not product_gid:
            raise RuntimeError("Media create is missing Shopify product id")
        res = self.media_writer.sync_images_create_only(product_gid, inputs)
        if not res.ok:
            raise RuntimeError(res.message or "Media create failed")
        rows = list(op.payload.get("rows") or [])
        row_ids = [int(r.get("id")) for r in rows if r.get("id") is not None]
        if row_ids:
            self.db.clear_changed_rows_by_ids("product_media", row_ids)
        pid = int(op.payload.get("product_id") or 0)
        if pid:
            self.db.clear_product_changed_column(pid, "media")

    def _exec_product_delete(self, op: ApplyOperation) -> None:
        product_gid = self._resolve_product_gid_for_op(op)
        if not product_gid:
            self.db.purge_products_by_ids([int(op.payload.get("product_id") or 0)])
            return
        try:
            res = self.product_writer.delete(product_gid)
            if not res.ok:
                raise RuntimeError(res.message or "Product delete failed")
        except Exception as e:
            msg = str(e or "")
            if "not found" not in msg.lower() and "does not exist" not in msg.lower():
                raise
        self.db.purge_products_by_ids([int(op.payload.get("product_id") or 0)])

    def _exec_collection_create(self, op: ApplyOperation) -> str:
        row = dict(op.payload.get("collection_row") or {})
        collection_id = int(op.payload.get("collection_id") or 0)
        local_ref = str(op.payload.get("collection_ref") or op.payload.get("collection_gid") or op.target_gid or "").strip()
        res = self.collection_writer.create(row)
        if not res.ok:
            raise RuntimeError(res.message or "Collection create failed")
        collection_gid = str((res.details or {}).get("collection_gid") or "").strip()
        if not collection_gid:
            raise RuntimeError("Collection create returned no Shopify ID")
        if local_ref:
            self.db.replace_collection_gid_refs(local_ref, collection_gid, commit=False)
        if collection_id > 0:
            self.db.clear_collection_changed_columns(
                collection_id,
                self.COLLECTION_EDITABLE_COLUMNS,
                commit=False,
            )
        self.conn.commit()
        return collection_gid

    def _exec_collection_update(self, op: ApplyOperation) -> None:
        row = dict(op.payload.get("collection_row") or {})
        changed_cols = [str(c) for c in (op.payload.get("changed_columns") or []) if str(c)]
        if not changed_cols:
            return
        row["changed_columns"] = ",".join(changed_cols)
        collection_gid = self._resolve_collection_gid_for_op(op)
        if not collection_gid:
            raise RuntimeError("Collection update is missing Shopify collection id")
        res = self.collection_writer.update(collection_gid, row)
        if not res.ok:
            raise RuntimeError(res.message or "Collection update failed")
        collection_id = int(op.payload.get("collection_id") or 0)
        if collection_id:
            self.db.clear_collection_changed_columns(collection_id, changed_cols)

    def _exec_collection_metafields_upsert(self, op: ApplyOperation) -> None:
        rows = list(op.payload.get("rows") or [])
        collection_gid = self._resolve_collection_gid_for_op(op)
        if not collection_gid:
            raise RuntimeError("Collection metafields upsert is missing Shopify collection id")
        res = self.metafields_writer.upsert_collection_metafields(collection_gid, rows)
        if not res.ok:
            raise RuntimeError(res.message or "Collection metafields upsert failed")
        collection_id = int(op.payload.get("collection_id") or 0)
        if collection_id:
            self.db.clear_changed_collection_metafields(collection_id)
            self.db.clear_collection_changed_column(collection_id, "metafields")
            try:
                self.db.rebuild_metaobject_reference_index_for_collection(collection_id)
            except Exception:
                pass

    def _exec_collection_delete(self, op: ApplyOperation) -> None:
        collection_gid = self._resolve_collection_gid_for_op(op)
        if collection_gid:
            try:
                res = self.collection_writer.delete(collection_gid)
                if not res.ok:
                    raise RuntimeError(res.message or "Collection delete failed")
            except Exception as e:
                msg = str(e or "")
                if "not found" not in msg.lower() and "does not exist" not in msg.lower():
                    raise
        self.db.purge_local_collection(
            collection_id=int(op.payload.get("collection_id") or 0) or None,
            collection_gid=str(op.payload.get("collection_ref") or collection_gid or "").strip() or None,
            commit=True,
        )

    def _exec_collection_membership(self, op: ApplyOperation, *, add: bool) -> None:
        collection_gid = self._resolve_collection_gid_for_op(op)
        product_gids = [str(g) for g in (op.payload.get("product_gids") or []) if str(g)]
        if not collection_gid or not product_gids:
            return
        if add:
            self.client.collection_add_products(collection_gid, product_gids)
        else:
            self.client.collection_remove_products(collection_gid, product_gids)
        op_ids = [int(x) for x in (op.payload.get("op_ids") or []) if x is not None]
        if op_ids:
            self.db.mark_collection_membership_ops_applied(op_ids, delete_applied=False)
        try:
            remaining = self.db.list_pending_collection_membership_ops(collection_gid)
        except Exception:
            remaining = []
        if not remaining:
            collection_id = int(op.payload.get("collection_id") or 0)
            if collection_id <= 0:
                collection = self.db.get_collection_by_gid(collection_gid) or {}
                collection_id = int(collection.get("id") or 0)
            if collection_id:
                self.db.clear_collection_changed_column(collection_id, "membership")

    # ---------------- verify helpers ----------------

    def _verify_one_product(self, product_gid: str) -> bool:
        vcur = None
        icur = None
        mcur = None

        merged_product: Dict[str, Any] | None = None
        variant_edges: List[Dict[str, Any]] = []
        image_edges: List[Dict[str, Any]] = []
        metafield_edges: List[Dict[str, Any]] = []

        while True:
            page = self.client.fetch_product_nested_page(
                product_gid,
                variants_cursor=vcur,
                images_cursor=icur,
                metafields_cursor=mcur,
                page_size=100,
            )
            product = (page or {}).get("product") or {}
            if not isinstance(product, dict) or not product:
                return False

            if merged_product is None:
                merged_product = dict(product)
                merged_product["variants"] = {"edges": []}
                merged_product["images"] = {"edges": []}
                merged_product["metafields"] = {"edges": []}

            vc = (product.get("variants") or {}) if isinstance(product.get("variants"), dict) else {}
            ic = (product.get("images") or {}) if isinstance(product.get("images"), dict) else {}
            mc = (product.get("metafields") or {}) if isinstance(product.get("metafields"), dict) else {}

            variant_edges.extend([e for e in (vc.get("edges") or []) if isinstance(e, dict)])
            image_edges.extend([e for e in (ic.get("edges") or []) if isinstance(e, dict)])
            metafield_edges.extend([e for e in (mc.get("edges") or []) if isinstance(e, dict)])

            vpi = vc.get("pageInfo") or {}
            ipi = ic.get("pageInfo") or {}
            mpi = mc.get("pageInfo") or {}

            v_has = bool(vpi.get("hasNextPage"))
            i_has = bool(ipi.get("hasNextPage"))
            m_has = bool(mpi.get("hasNextPage"))

            vcur = vpi.get("endCursor") if v_has else None
            icur = ipi.get("endCursor") if i_has else None
            mcur = mpi.get("endCursor") if m_has else None

            if not (v_has or i_has or m_has):
                break

        if merged_product is None:
            return False

        if (
            "tracksInventory" not in merged_product
            and "tracks_inventory" not in merged_product
            and self._verify_missing_tracks_inventory_logged < 10
        ):
            logger.debug(
                json.dumps(
                    {
                        "event": "verify_missing_tracks_inventory",
                        "product_gid": str(product_gid or ""),
                    },
                    ensure_ascii=False,
                )
            )
            self._verify_missing_tracks_inventory_logged += 1

        merged_product["variants"] = {"edges": variant_edges}
        merged_product["images"] = {"edges": image_edges}
        merged_product["metafields"] = {"edges": metafield_edges}
        self.db.upsert_products([merged_product])
        return True

    def _verify_one_collection(self, collection_gid: str) -> bool:
        basic = self.client.get_collection_basic(collection_gid)
        if basic:
            self.db.upsert_collection_metadata_from_shopify(basic)

        products = self.client.list_collection_products(collection_gid)
        self.db.clear_collection_products_cache(collection_gid)
        self.db.upsert_collection_products_page(
            collection_gid,
            products,
            end_cursor=None,
            has_next_page=False,
        )
        return True

    # ---------------- local-change snapshot/restore for pull ----------------

    def _snapshot_local_changes(self) -> Dict[str, Any]:
        snap: Dict[str, Any] = {
            "products": [],
            "metafields": [],
            "variants": [],
            "media": [],
            "collections": [],
            "collection_metafields": [],
            "membership_ops": [],
        }

        try:
            rows = self.conn.execute(
                """
                SELECT id, shopify_gid, changed, changed_columns, deleted,
                       title, body_html, vendor, product_type, status, tags,
                       seo_title, seo_description, template_suffix, updated_at
                FROM products
                WHERE changed=1
                """
            ).fetchall()
            snap["products"] = [dict(r) for r in rows]
        except Exception:
            pass

        for table, key in (
            ("product_metafields", "metafields"),
            ("product_variants", "variants"),
            ("product_media", "media"),
        ):
            try:
                rows = self.conn.execute(
                    f"""
                    SELECT t.*, p.shopify_gid AS product_gid
                    FROM {table} t
                    JOIN products p ON p.id = t.product_id
                    WHERE t.changed=1
                    """
                ).fetchall()
                snap[key] = [dict(r) for r in rows]
            except Exception:
                snap[key] = []

        try:
            rows = self.conn.execute(
                """
                SELECT *
                FROM collections
                WHERE changed=1 AND deleted=0
                """
            ).fetchall()
            snap["collections"] = [dict(r) for r in rows]
        except Exception:
            pass

        try:
            rows = self.conn.execute(
                """
                SELECT cm.*, c.shopify_gid AS collection_gid
                FROM collection_metafields cm
                JOIN collections c ON c.id = cm.collection_id
                WHERE cm.changed=1
                """
            ).fetchall()
            snap["collection_metafields"] = [dict(r) for r in rows]
        except Exception:
            pass

        try:
            rows = self.conn.execute(
                "SELECT * FROM collection_membership_ops WHERE status='new'"
            ).fetchall()
            snap["membership_ops"] = [dict(r) for r in rows]
        except Exception:
            pass

        return snap

    def _restore_local_changes(self, snapshot: Dict[str, Any]) -> None:
        def _product_id_from_gid(gid: str) -> int | None:
            row = self.conn.execute(
                "SELECT id FROM products WHERE shopify_gid=? LIMIT 1",
                (str(gid or ""),),
            ).fetchone()
            if not row:
                return None
            try:
                return int(row[0])
            except Exception:
                return None

        # products
        for r in snapshot.get("products") or []:
            gid = str(r.get("shopify_gid") or "")
            if not gid:
                continue
            row = self.conn.execute("SELECT id FROM products WHERE shopify_gid=?", (gid,)).fetchone()
            if not row:
                continue
            pid = int(row[0])
            self.conn.execute(
                """
                UPDATE products
                SET title=?, body_html=?, vendor=?, product_type=?, status=?, tags=?,
                    seo_title=?, seo_description=?, template_suffix=?,
                    changed=?, changed_columns=?, deleted=?, updated_at=?
                WHERE id=?
                """,
                (
                    r.get("title"),
                    r.get("body_html"),
                    r.get("vendor"),
                    r.get("product_type"),
                    r.get("status"),
                    r.get("tags"),
                    r.get("seo_title"),
                    r.get("seo_description"),
                    r.get("template_suffix"),
                    int(r.get("changed") or 1),
                    str(r.get("changed_columns") or ""),
                    int(r.get("deleted") or 0),
                    r.get("updated_at") or utc_now(),
                    pid,
                ),
            )

        # changed product metafields
        for r in snapshot.get("metafields") or []:
            pid = _product_id_from_gid(str(r.get("product_gid") or ""))
            if pid is None:
                continue
            ns = str(r.get("namespace") or "").strip()
            key = str(r.get("key") or "").strip()
            if not ns or not key:
                continue
            self.conn.execute(
                """
                INSERT INTO product_metafields (
                  product_id, shopify_gid, namespace, key, type, value,
                  raw_json, changed, changed_columns,
                  created_at_shopify, updated_at_shopify, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(product_id, namespace, key) DO UPDATE SET
                  shopify_gid=excluded.shopify_gid,
                  type=excluded.type,
                  value=excluded.value,
                  raw_json=excluded.raw_json,
                  changed=excluded.changed,
                  changed_columns=excluded.changed_columns,
                  updated_at=excluded.updated_at
                """,
                (
                    pid,
                    r.get("shopify_gid"),
                    ns,
                    key,
                    r.get("type"),
                    r.get("value"),
                    r.get("raw_json"),
                    int(r.get("changed") or 1),
                    str(r.get("changed_columns") or "value"),
                    r.get("created_at_shopify"),
                    r.get("updated_at_shopify"),
                    r.get("created_at") or utc_now(),
                    r.get("updated_at") or utc_now(),
                ),
            )

        # changed product variants
        for r in snapshot.get("variants") or []:
            pid = _product_id_from_gid(str(r.get("product_gid") or ""))
            vg = str(r.get("shopify_gid") or "").strip()
            if pid is None or not vg:
                continue
            self.conn.execute(
                """
                INSERT INTO product_variants (
                  product_id, shopify_gid, title, sku, barcode, price, compare_at_price,
                  raw_json, changed, changed_columns, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shopify_gid) DO UPDATE SET
                  product_id=excluded.product_id,
                  title=excluded.title,
                  sku=excluded.sku,
                  barcode=excluded.barcode,
                  price=excluded.price,
                  compare_at_price=excluded.compare_at_price,
                  raw_json=excluded.raw_json,
                  changed=excluded.changed,
                  changed_columns=excluded.changed_columns,
                  updated_at=excluded.updated_at
                """,
                (
                    pid,
                    vg,
                    r.get("title"),
                    r.get("sku"),
                    r.get("barcode"),
                    r.get("price"),
                    r.get("compare_at_price"),
                    r.get("raw_json"),
                    int(r.get("changed") or 1),
                    str(r.get("changed_columns") or ""),
                    r.get("created_at") or utc_now(),
                    r.get("updated_at") or utc_now(),
                ),
            )

        # changed product media
        for r in snapshot.get("media") or []:
            pid = _product_id_from_gid(str(r.get("product_gid") or ""))
            if pid is None:
                continue
            mg = str(r.get("shopify_gid") or "").strip()
            if mg:
                self.conn.execute(
                    """
                    INSERT INTO product_media (
                      product_id, shopify_gid, media_type, url, alt_text, position,
                      preview_image_url, sources_json, raw_json,
                      changed, changed_columns, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(product_id, shopify_gid) DO UPDATE SET
                      media_type=excluded.media_type,
                      url=excluded.url,
                      alt_text=excluded.alt_text,
                      position=excluded.position,
                      preview_image_url=excluded.preview_image_url,
                      sources_json=excluded.sources_json,
                      raw_json=excluded.raw_json,
                      changed=excluded.changed,
                      changed_columns=excluded.changed_columns,
                      updated_at=excluded.updated_at
                    """,
                    (
                        pid,
                        mg,
                        r.get("media_type"),
                        r.get("url"),
                        r.get("alt_text"),
                        r.get("position"),
                        r.get("preview_image_url"),
                        r.get("sources_json"),
                        r.get("raw_json"),
                        int(r.get("changed") or 1),
                        str(r.get("changed_columns") or ""),
                        r.get("created_at") or utc_now(),
                        r.get("updated_at") or utc_now(),
                    ),
                )
            else:
                rid = r.get("id")
                try:
                    rid_i = int(rid)
                except Exception:
                    rid_i = None
                if rid_i is not None:
                    self.conn.execute(
                        """
                        UPDATE product_media
                        SET media_type=?, url=?, alt_text=?, position=?, preview_image_url=?,
                            sources_json=?, raw_json=?, changed=?, changed_columns=?, updated_at=?
                        WHERE id=?
                        """,
                        (
                            r.get("media_type"),
                            r.get("url"),
                            r.get("alt_text"),
                            r.get("position"),
                            r.get("preview_image_url"),
                            r.get("sources_json"),
                            r.get("raw_json"),
                            int(r.get("changed") or 1),
                            str(r.get("changed_columns") or ""),
                            r.get("updated_at") or utc_now(),
                            rid_i,
                        ),
                    )

        # membership pending ops
        ops = snapshot.get("membership_ops") or []
        if ops:
            for op in ops:
                try:
                    self.conn.execute(
                        """
                        INSERT INTO collection_membership_ops (collection_gid, product_gid, op, status, error, created_at, updated_at)
                        VALUES (?, ?, ?, 'new', ?, ?, ?)
                        ON CONFLICT(collection_gid, product_gid, op, status) DO UPDATE SET
                          error=excluded.error,
                          updated_at=excluded.updated_at
                        """,
                        (
                            op.get("collection_gid"),
                            op.get("product_gid"),
                            op.get("op"),
                            op.get("error"),
                            op.get("created_at") or utc_now(),
                            op.get("updated_at") or utc_now(),
                        ),
                    )
                except Exception:
                    continue

        # changed collections
        for r in snapshot.get("collections") or []:
            gid = str(r.get("shopify_gid") or "").strip()
            if not gid:
                continue
            row = self.conn.execute("SELECT id FROM collections WHERE shopify_gid=?", (gid,)).fetchone()
            if not row:
                continue
            self.conn.execute(
                """
                UPDATE collections
                SET handle=?, title=?, description_html=?, sort_order=?, products_count=?,
                    rule_set_json=?, collection_type=?, image_url=?, image_alt_text=?,
                    image_width=?, image_height=?, image_json=?, raw_json=?,
                    changed=?, changed_columns=?, created_at_shopify=?, updated_at_shopify=?, updated_at=?
                WHERE shopify_gid=?
                """,
                (
                    r.get("handle"),
                    r.get("title"),
                    r.get("description_html"),
                    r.get("sort_order"),
                    r.get("products_count"),
                    r.get("rule_set_json"),
                    r.get("collection_type"),
                    r.get("image_url"),
                    r.get("image_alt_text"),
                    r.get("image_width"),
                    r.get("image_height"),
                    r.get("image_json"),
                    r.get("raw_json"),
                    int(r.get("changed") or 1),
                    str(r.get("changed_columns") or ""),
                    r.get("created_at_shopify"),
                    r.get("updated_at_shopify"),
                    r.get("updated_at") or utc_now(),
                    gid,
                ),
            )

        # changed collection metafields
        for r in snapshot.get("collection_metafields") or []:
            gid = str(r.get("collection_gid") or "").strip()
            if not gid:
                continue
            collection = self.db.get_collection_by_gid(gid) or {}
            collection_id = int(collection.get("id") or 0)
            if not collection_id:
                continue
            ns = str(r.get("namespace") or "").strip()
            key = str(r.get("key") or "").strip()
            if not ns or not key:
                continue
            self.conn.execute(
                """
                INSERT INTO collection_metafields (
                  collection_id, shopify_gid, namespace, key, type, value,
                  raw_json, changed, changed_columns,
                  created_at_shopify, updated_at_shopify, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(collection_id, namespace, key) DO UPDATE SET
                  shopify_gid=excluded.shopify_gid,
                  type=excluded.type,
                  value=excluded.value,
                  raw_json=excluded.raw_json,
                  changed=excluded.changed,
                  changed_columns=excluded.changed_columns,
                  updated_at=excluded.updated_at
                """,
                (
                    collection_id,
                    r.get("shopify_gid"),
                    ns,
                    key,
                    r.get("type"),
                    r.get("value"),
                    r.get("raw_json"),
                    int(r.get("changed") or 1),
                    str(r.get("changed_columns") or "value"),
                    r.get("created_at_shopify"),
                    r.get("updated_at_shopify"),
                    r.get("created_at") or utc_now(),
                    r.get("updated_at") or utc_now(),
                ),
            )

        self.conn.commit()

    # ---------------- row fetch helpers ----------------

    def _fetch_changed_metafields(self, product_id: int) -> List[Dict[str, Any]]:
        try:
            rows = self.conn.execute(
                """
                SELECT id, namespace, key, type, value
                FROM product_metafields
                WHERE product_id=? AND changed=1
                ORDER BY id
                """,
                (int(product_id),),
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _fetch_changed_variants(self, product_id: int) -> List[Dict[str, Any]]:
        try:
            rows = self.conn.execute(
                """
                SELECT id, shopify_gid, sku, barcode, price, compare_at_price, changed_columns
                FROM product_variants
                WHERE product_id=? AND changed=1
                ORDER BY id
                """,
                (int(product_id),),
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _fetch_changed_collection_metafields(self, collection_id: int) -> List[Dict[str, Any]]:
        try:
            rows = self.conn.execute(
                """
                SELECT id, namespace, key, type, value
                FROM collection_metafields
                WHERE collection_id=? AND changed=1
                ORDER BY id
                """,
                (int(collection_id),),
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _fetch_changed_media_rows(self, product_id: int) -> List[Dict[str, Any]]:
        try:
            rows = self.conn.execute(
                """
                SELECT id, media_type, url, alt_text, preview_image_url, sources_json, changed_columns
                FROM product_media
                WHERE product_id=? AND changed=1
                ORDER BY COALESCE(position, 999999), id
                """,
                (int(product_id),),
            ).fetchall()
        except Exception:
            return []
        return [dict(r) for r in rows]

    def _media_row_to_create_input(self, row: Dict[str, Any]) -> Dict[str, Any]:
        mt = str(row.get("media_type") or "").strip().lower()
        src = str(row.get("url") or "").strip()
        if not src:
            return {}

        if mt in {"", "mediaimage", "image"}:
            mct = "IMAGE"
        elif "external" in mt:
            mct = "EXTERNAL_VIDEO"
        elif "video" in mt:
            mct = "VIDEO"
        elif "model" in mt or "3d" in mt:
            mct = "MODEL_3D"
        else:
            return {}

        out: Dict[str, Any] = {
            "mediaContentType": mct,
            "originalSource": src,
        }

        alt = row.get("alt_text")
        if alt is not None and str(alt).strip():
            out["alt"] = str(alt)

        psrc = row.get("preview_image_url")
        if psrc is not None and str(psrc).strip():
            out["previewImageSource"] = str(psrc)

        sj = row.get("sources_json")
        if sj is not None and str(sj).strip():
            out["_sources_json"] = str(sj)

        return out

    # ---------------- diff helpers ----------------

    def _build_product_field_diffs(self, row: Dict[str, Any], changed_cols: Sequence[str]) -> List[Dict[str, Any]]:
        raw = self._safe_json_dict(row.get("raw_json"))
        seo = raw.get("seo") or {}
        if not isinstance(seo, dict):
            seo = {}

        before_map: Dict[str, Any] = {
            "title": raw.get("title"),
            "body_html": raw.get("descriptionHtml") if "descriptionHtml" in raw else raw.get("bodyHtml"),
            "vendor": raw.get("vendor"),
            "product_type": raw.get("productType"),
            "status": raw.get("status"),
            "tags": self._normalize_tags_from_raw(raw.get("tags")),
            "seo_title": seo.get("title"),
            "seo_description": seo.get("description"),
            "template_suffix": raw.get("templateSuffix"),
        }

        diffs: List[Dict[str, Any]] = []
        for col in changed_cols:
            c = str(col or "").strip()
            if not c:
                continue
            diffs.append(
                {
                    "field": c,
                    "before": before_map.get(c),
                    "after": row.get(c),
                }
            )
        return diffs

    def _build_collection_field_diffs(self, row: Dict[str, Any], changed_cols: Sequence[str]) -> List[Dict[str, Any]]:
        raw = self._safe_json_dict(row.get("raw_json"))
        before_map: Dict[str, Any] = {
            "title": raw.get("title"),
            "handle": raw.get("handle"),
            "description_html": raw.get("descriptionHtml"),
            "sort_order": raw.get("sortOrder"),
            "rule_set_json": raw.get("ruleSet"),
        }

        diffs: List[Dict[str, Any]] = []
        for col in changed_cols:
            c = str(col or "").strip()
            if not c:
                continue
            after = row.get(c)
            if c == "rule_set_json":
                after = self._safe_json_dict(after)
            diffs.append(
                {
                    "field": c,
                    "before": before_map.get(c),
                    "after": after,
                }
            )
        return diffs

    @staticmethod
    def _safe_json_dict(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if raw in (None, ""):
            return {}
        try:
            obj = json.loads(str(raw))
        except Exception:
            return {}
        return obj if isinstance(obj, dict) else {}

    @staticmethod
    def _normalize_tags_from_raw(tags: Any) -> str:
        if tags is None:
            return ""
        if isinstance(tags, list):
            return ",".join(str(t).strip() for t in tags if str(t).strip())
        return str(tags)

    @staticmethod
    def _short_value(value: Any, max_len: int = 80) -> str:
        if value is None:
            return ""
        s = str(value).replace("\n", " ").strip()
        if len(s) <= max_len:
            return s
        return s[: max_len - 1] + "…"

    @staticmethod
    def _format_bulk_errors(errors: Any) -> str:
        parts: List[str] = []
        for e in (errors or []):
            if not isinstance(e, dict):
                continue
            field = e.get("field")
            if isinstance(field, list):
                f = ".".join(str(x) for x in field if x is not None)
            else:
                f = str(field or "").strip()
            msg = str(e.get("message") or "").strip()
            if f and msg:
                parts.append(f"{f}: {msg}")
            elif msg:
                parts.append(msg)
            elif f:
                parts.append(f)
        return "; ".join(parts)

    @staticmethod
    def _values_differ(before: Any, after: Any) -> bool:
        return str(before if before is not None else "") != str(after if after is not None else "")

    @staticmethod
    def _parse_tags_value(tags: Any) -> List[str]:
        if tags is None:
            return []
        if isinstance(tags, list):
            out: List[str] = []
            seen: set[str] = set()
            for raw in tags:
                s = str(raw or "").strip()
                if not s:
                    continue
                k = s.lower()
                if k in seen:
                    continue
                seen.add(k)
                out.append(s)
            return out
        s = str(tags or "").strip()
        if not s:
            return []
        out: List[str] = []
        seen: set[str] = set()
        for raw in s.split(","):
            t = str(raw or "").strip()
            if not t:
                continue
            k = t.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(t)
        return out

    @staticmethod
    def _diff_tags(before: Sequence[str], after: Sequence[str]) -> Tuple[List[str], List[str]]:
        before_l = {str(t).lower() for t in before}
        after_l = {str(t).lower() for t in after}
        add = [str(t) for t in after if str(t).lower() not in before_l]
        remove = [str(t) for t in before if str(t).lower() not in after_l]
        return add, remove

    @staticmethod
    def _unique_keep_order(items: Sequence[str]) -> List[str]:
        out: List[str] = []
        seen: set[str] = set()
        for raw in items or []:
            s = str(raw or "").strip()
            if not s:
                continue
            k = s.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(s)
        return out

    @staticmethod
    def _make_op_id(op_type: str, target_gid: str, payload_hint: Dict[str, Any]) -> str:
        blob = json.dumps(
            {
                "op_type": op_type,
                "target_gid": target_gid,
                "hint": payload_hint,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        h = hashlib.sha1(blob.encode("utf-8"), usedforsecurity=False).hexdigest()[:12]
        return f"{op_type.lower()}_{h}"

    def _safe_count(self, sql: str, params: tuple = ()) -> int:
        try:
            row = self.conn.execute(sql, params).fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:
            return 0
