from __future__ import annotations
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Optional, Dict, Any

from PyQt6.QtCore import QThread, pyqtSignal

from myshopmadeeasy.db.database import open_or_create_db
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.sync.bulk_ingest import (
    ingest_collections_metadata_jsonl,
    ingest_products_bulk_jsonl,
    ingest_variants_media_jsonl,
    utc_now,
)


@dataclass
class BulkPlan:
    do_products: bool = True
    do_collections: bool = True
    products_mode: str = "full"
    products_query_filter: str | None = None


class BulkSyncWorker(QThread):
    status = pyqtSignal(str)
    finished_ok = pyqtSignal(str)
    finished_error = pyqtSignal(str)
    bulk_finished = pyqtSignal()
    timer_tick = pyqtSignal(int, int)  # mm, ss
    progress_update = pyqtSignal(dict)

    def __init__(self, *, db_path, shop_domain: str, access_token: str, api_version: str, plan: BulkPlan):
        super().__init__()
        self.db_path = db_path
        self.shop_domain = shop_domain
        self.access_token = access_token
        self.api_version = api_version
        self.plan = plan
        self._cancel = False

    def cancel(self) -> None:
        self._cancel = True

    def _is_cancelled(self) -> bool:
        return bool(getattr(self, "_cancel", False))

    def run(self) -> None:
        stop_flag = {"stop": False}
        phase = "init"
        conn = None
        db = None

        def fail(failing_phase: str, exc: Exception) -> None:
            payload = {
                "phase": str(failing_phase or "unknown"),
                "error_type": exc.__class__.__name__,
                "message": str(exc or ""),
                "repr": repr(exc),
            }
            try:
                self.finished_error.emit(json.dumps(payload, ensure_ascii=False))
            except Exception:
                try:
                    self.finished_error.emit(
                        f"[{payload['phase']}] {payload['error_type']}: {payload['message']}"
                    )
                except Exception:
                    pass

        def _object_count(op: Dict[str, Any]) -> int | None:
            raw = str(op.get("objectCount") or "").strip()
            return int(raw) if raw.isdigit() else None

        def _clear_full_products_mirror() -> None:
            try:
                conn.execute("DELETE FROM collection_products_cache")
            except Exception:
                pass
            try:
                conn.execute("DELETE FROM collection_products_sync")
            except Exception:
                pass
            try:
                conn.execute("DELETE FROM product_nested_sync")
            except Exception:
                pass
            conn.execute("DELETE FROM products")
            conn.commit()

        def _clear_variant_media_mirror() -> None:
            try:
                conn.execute("DELETE FROM variant_media")
                conn.commit()
            except Exception:
                pass

        def _clear_collections_mirror() -> None:
            conn.execute("DELETE FROM collections")
            conn.commit()

        try:
            # Separate connection in worker thread
            phase = "open_db"
            conn = open_or_create_db(self.db_path)
            db = ProductDatabase(conn)
            phase = "init_client"
            client = ShopifyClient(shop_url=self.shop_domain, admin_token=self.access_token, api_version=self.api_version)

            now = utc_now()

            start_ts = time.monotonic()

            def ticker() -> None:
                last = -1
                while not stop_flag["stop"]:
                    elapsed = int(time.monotonic() - start_ts)
                    if elapsed != last:
                        last = elapsed
                        mm = elapsed // 60
                        ss = elapsed % 60
                        try:
                            self.timer_tick.emit(mm, ss)
                        except Exception:
                            pass
                    time.sleep(0.2)

            t = threading.Thread(target=ticker, daemon=True)
            t.start()

            if self._is_cancelled():
                raise RuntimeError("cancelled")

            products_mode = str(getattr(self.plan, "products_mode", "full") or "full").strip().lower()
            products_query_filter = str(getattr(self.plan, "products_query_filter", "") or "").strip() or None
            products_incremental = products_mode == "incremental"

            # PRODUCTS BULK
            if self.plan.do_products and not self._cancel:
                phase = "products_incremental" if products_incremental else "products"
                self.status.emit(
                    "Quick sync: changed Shopify products — starting…"
                    if products_incremental
                    else "Bulk sync: products — starting…"
                )
                try:
                    print(
                        json.dumps(
                            {
                                "event": "bulk_start",
                                "label": "products_incremental" if products_incremental else "products",
                                "query_filter": products_query_filter,
                            }
                        )
                    )
                except Exception:
                    pass
                product_job_type = "products_incremental" if products_incremental else "products"
                job_id = db.insert_bulk_job(product_job_type, shop_domain=self.shop_domain, status="RUNNING")

                op = client.run_bulk_products_index(query_filter=products_query_filter)
                st = str(op.get("status") or "")
                db.update_bulk_job(
                    job_id,
                    bulk_operation_gid=str(op.get("id") or ""),
                    status=st,
                    error_code=op.get("errorCode"),
                    object_count=int(op.get("objectCount") or 0) if str(op.get("objectCount") or "").isdigit() else None,
                    file_size=int(op.get("fileSize") or 0) if str(op.get("fileSize") or "").isdigit() else None,
                    url=op.get("url"),
                    partial_data_url=op.get("partialDataUrl"),
                    finished_at=str(op.get("completedAt") or ""),
                )
                try:
                    print(json.dumps({
                        "event": "bulk_complete",
                        "label": product_job_type,
                        "status": st,
                        "errorCode": op.get("errorCode"),
                        "url_present": bool(op.get("url")),
                    }))
                except Exception:
                    pass

                if st != "COMPLETED":
                    raise RuntimeError(f"Products bulk failed: status={st} error={op.get('errorCode')}")

                object_count = _object_count(op)
                url = str(op.get("url") or "")
                if not url:
                    if object_count == 0:
                        if products_incremental:
                            self.status.emit("Quick sync: no changed Shopify products.")
                        else:
                            self.status.emit("Bulk sync: Shopify returned 0 products; clearing local mirror…")
                            _clear_full_products_mirror()
                    else:
                        raise RuntimeError("Products bulk completed but URL missing")
                else:
                    phase = "ingest_products_incremental" if products_incremental else "ingest_products"
                    self.status.emit(
                        "Quick sync: ingesting changed products JSONL…"
                        if products_incremental
                        else "Bulk sync: ingesting products JSONL…"
                    )
                    try:
                        print(json.dumps({"event": "ingest_start", "label": product_job_type}))
                    except Exception:
                        pass
                    try:
                        ingest_products_bulk_jsonl(
                            conn,
                            url,
                            job_mark_now=now,
                            batch_size=5000,
                            mirror_mode=("incremental" if products_incremental else "full"),
                            cancel_cb=self._is_cancelled,
                            progress_cb=self.progress_update.emit,
                        )
                    except RuntimeError as ie:
                        if str(ie).strip().lower() == "cancelled":
                            raise RuntimeError("cancelled")
                        raise

                db.update_bulk_job(job_id, status="COMPLETED", finished_at=utc_now())

                if not products_incremental:
                    # VARIANT MEDIA BULK
                    phase = "variant_media"
                    self.status.emit("Bulk sync: variant_media — starting…")
                    try:
                        print(json.dumps({"event": "bulk_start", "label": "variant_media"}))
                    except Exception:
                        pass
                    job_id = db.insert_bulk_job("variant_media", shop_domain=self.shop_domain, status="RUNNING")

                    op = client.run_bulk_variants_media_index()
                    st = str(op.get("status") or "")
                    db.update_bulk_job(
                        job_id,
                        bulk_operation_gid=str(op.get("id") or ""),
                        status=st,
                        error_code=op.get("errorCode"),
                        object_count=int(op.get("objectCount") or 0) if str(op.get("objectCount") or "").isdigit() else None,
                        file_size=int(op.get("fileSize") or 0) if str(op.get("fileSize") or "").isdigit() else None,
                        url=op.get("url"),
                        partial_data_url=op.get("partialDataUrl"),
                        finished_at=str(op.get("completedAt") or ""),
                    )
                    try:
                        print(json.dumps({
                            "event": "bulk_complete",
                            "label": "variant_media",
                            "status": st,
                            "errorCode": op.get("errorCode"),
                            "url_present": bool(op.get("url")),
                        }))
                    except Exception:
                        pass

                    if st != "COMPLETED":
                        raise RuntimeError(f"Variants media bulk failed: status={st} error={op.get('errorCode')}")

                    object_count = _object_count(op)
                    url = str(op.get("url") or "")
                    if not url:
                        if object_count == 0:
                            self.status.emit("Bulk sync: Shopify returned 0 variant-media links; clearing local links…")
                            _clear_variant_media_mirror()
                        else:
                            raise RuntimeError("Variants media bulk completed but URL missing")
                    else:
                        phase = "ingest_variant_media"
                        self.status.emit("Bulk sync: ingesting variant_media JSONL…")
                        try:
                            print(json.dumps({"event": "ingest_start", "label": "variant_media"}))
                        except Exception:
                            pass
                        try:
                            ingest_variants_media_jsonl(
                                conn,
                                url,
                                job_mark_now=now,
                                batch_size=5000,
                                cancel_cb=self._is_cancelled,
                                progress_cb=self.progress_update.emit,
                            )
                        except RuntimeError as ie:
                            if str(ie).strip().lower() == "cancelled":
                                raise RuntimeError("cancelled")
                            raise

                    try:
                        vm_cnt = int(conn.execute("SELECT COUNT(*) FROM variant_media").fetchone()[0])
                    except Exception:
                        vm_cnt = 0
                    try:
                        print(json.dumps({
                            "event": "post_ingest_counts",
                            "label": "variant_media",
                            "counts": {"variant_media": vm_cnt},
                        }))
                    except Exception:
                        pass

                    db.update_bulk_job(job_id, status="COMPLETED", finished_at=utc_now())

            # COLLECTIONS METADATA BULK
            if self.plan.do_collections and not self._cancel:
                phase = "collections_metadata"
                self.status.emit("Bulk sync: collections_metadata — starting…")
                try:
                    print(json.dumps({"event": "bulk_start", "label": "collections_metadata"}))
                except Exception:
                    pass
                job_id = db.insert_bulk_job("collections_metadata", shop_domain=self.shop_domain, status="RUNNING")

                op = client.run_bulk_collections_metadata_index()
                st = str(op.get("status") or "")
                db.update_bulk_job(
                    job_id,
                    bulk_operation_gid=str(op.get("id") or ""),
                    status=st,
                    error_code=op.get("errorCode"),
                    object_count=int(op.get("objectCount") or 0) if str(op.get("objectCount") or "").isdigit() else None,
                    file_size=int(op.get("fileSize") or 0) if str(op.get("fileSize") or "").isdigit() else None,
                    url=op.get("url"),
                    partial_data_url=op.get("partialDataUrl"),
                    finished_at=str(op.get("completedAt") or ""),
                )
                try:
                    print(json.dumps({
                        "event": "bulk_complete",
                        "label": "collections_metadata",
                        "status": st,
                        "errorCode": op.get("errorCode"),
                        "url_present": bool(op.get("url")),
                    }))
                except Exception:
                    pass

                if st != "COMPLETED":
                    raise RuntimeError(f"Collections metadata bulk failed: status={st} error={op.get('errorCode')}")

                object_count = _object_count(op)
                url = str(op.get("url") or "")
                if not url:
                    if object_count == 0:
                        self.status.emit("Bulk sync: Shopify returned 0 collections; clearing local collections mirror…")
                        _clear_collections_mirror()
                    else:
                        raise RuntimeError("Collections metadata bulk completed but URL missing")
                else:
                    phase = "ingest_collections_metadata"
                    self.status.emit("Bulk sync: ingesting collections metadata JSONL…")
                    try:
                        print(json.dumps({"event": "ingest_start", "label": "collections_metadata"}))
                    except Exception:
                        pass
                    try:
                        ingest_collections_metadata_jsonl(
                            conn,
                            url,
                            job_mark_now=now,
                            batch_size=5000,
                            cancel_cb=self._is_cancelled,
                            progress_cb=self.progress_update.emit,
                        )
                    except RuntimeError as ie:
                        if str(ie).strip().lower() == "cancelled":
                            raise RuntimeError("cancelled")
                        raise

                db.update_bulk_job(job_id, status="COMPLETED", finished_at=utc_now())

            self.finished_ok.emit(
                "Quick product sync completed." if products_incremental else "Bulk sync completed."
            )
            self.bulk_finished.emit()

        except Exception as e:
            if str(e).strip().lower() == "cancelled":
                try:
                    self.status.emit("Bulk sync cancelled.")
                except Exception:
                    pass
                try:
                    self.finished_ok.emit("Bulk sync cancelled.")
                except Exception:
                    pass
                try:
                    self.bulk_finished.emit()
                except Exception:
                    pass
            else:
                fail(phase, e)

        finally:
            try:
                if db is not None:
                    db.close()
            except Exception:
                pass
            stop_flag["stop"] = True


def _ingest_collections_jsonl(conn: sqlite3.Connection, url: str, *, cancel_cb=None) -> None:
    """Ingest bulk JSONL output of run_bulk_collections_index.

    The JSONL stream contains:
      - Product rows (__typename=Product)
      - Collection rows (__typename=Collection) with __parentId = Product.id

    We will:
      - reset collection_products_cache + collection_products_sync
      - clear collections table (mirror)
      - upsert collections
      - upsert membership cache (collection_gid -> product_gid)
      - mark sync complete per collection

    NOTE: This bulk query does not include collection images yet. That is OK:
      - UI will fall back to first product image.
      - If you later extend the bulk query to include `image`, ProductDatabase.upsert_collection_from_shopify
        will store it automatically.
    """

    import requests

    db = ProductDatabase(conn)
    db.reset_collections_cache()

    # Mirror behavior: clear collections table before repopulating
    try:
        conn.execute("DELETE FROM collections")
    except Exception:
        pass

    # Cache product core info so we can write it into collection_products_cache
    product_info: dict[str, dict] = {}

    with requests.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        for line in r.iter_lines(decode_unicode=True):
            if cancel_cb and cancel_cb():
                raise RuntimeError("cancelled")
            if not line:
                continue

            obj = json.loads(line)
            t = obj.get("__typename")
            gid = str(obj.get("id") or "")
            parent = obj.get("__parentId")

            if t == "Product":
                product_info[gid] = {
                    "product_gid": gid,
                    "title": str(obj.get("title") or ""),
                    "handle": str(obj.get("handle") or ""),
                    "vendor": str(obj.get("vendor") or ""),
                    "product_type": str(obj.get("productType") or ""),
                    "status": str(obj.get("status") or ""),
                }
                continue

            if t == "Collection" and parent:
                product_gid = str(parent)
                collection_gid = gid

                # Upsert collection itself
                try:
                    db.upsert_collection_from_shopify(obj)
                except Exception:
                    pass

                p = product_info.get(product_gid)

                # If we somehow see a collection before its product line, fallback to DB lookup
                if p is None:
                    row = conn.execute(
                        "SELECT title, handle, vendor, product_type, status FROM products WHERE shopify_gid=? LIMIT 1",
                        (product_gid,),
                    ).fetchone()
                    p = {
                        "product_gid": product_gid,
                        "title": str(row[0] or "") if row else "",
                        "handle": str(row[1] or "") if row else "",
                        "vendor": str(row[2] or "") if row else "",
                        "product_type": str(row[3] or "") if row else "",
                        "status": str(row[4] or "") if row else "",
                    }

                db.upsert_collection_product(
                    collection_gid=collection_gid,
                    product_gid=product_gid,
                    title=p["title"],
                    handle=p["handle"],
                    vendor=p["vendor"],
                    product_type=p["product_type"],
                    status=p["status"],
                )

    conn.commit()

    # Mark sync complete per collection based on counts
    rows = conn.execute(
        "SELECT collection_gid, COUNT(*) FROM collection_products_cache GROUP BY collection_gid"
    ).fetchall()
    for cg, cnt in rows:
        db.mark_collection_sync_complete(str(cg), int(cnt))
