from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MetaobjectsDialog(QDialog):
    def __init__(
        self,
        db: ProductDatabase,
        client: Optional[ShopifyClient] = None,
        parent=None,
        *,
        owner_type: str | None = None,
        owner_local_id: int | None = None,
        title: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.client = client
        self.owner_type = owner_type
        self.owner_local_id = owner_local_id

        self.setWindowTitle(title or "Metaobjects")
        self.resize(1100, 700)

        outer = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Search:"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by type, handle, or gid...")
        top.addWidget(self.search, 1)

        self.btn_refresh = QPushButton("Refresh index")
        self.btn_fetch = QPushButton("Fetch details")
        self.btn_close = QPushButton("Close")
        top.addWidget(self.btn_refresh)
        top.addWidget(self.btn_fetch)
        top.addWidget(self.btn_close)
        outer.addLayout(top)

        self.fetch_note = QLabel("Open with Shopify credentials to fetch details.")
        self.fetch_note.setStyleSheet("color: #666;")
        self.fetch_note.setVisible(self.client is None)
        if self.client is None:
            self.btn_fetch.setEnabled(False)
        outer.addWidget(self.fetch_note)

        self.info_label = QLabel("")
        self.info_label.setStyleSheet("color: #666;")
        outer.addWidget(self.info_label)

        body = QHBoxLayout()

        self.list_table = QTableWidget(0, 5)
        if self.owner_type and self.owner_local_id is not None:
            self.list_table.setHorizontalHeaderLabels(["Type", "Handle", "GID", "Metafield", "Updated"])
        else:
            self.list_table.setHorizontalHeaderLabels(["Type", "Handle", "GID", "Used by", "Updated"])
        self.list_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.list_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list_table.horizontalHeader().setStretchLastSection(True)
        body.addWidget(self.list_table, 2)

        right = QVBoxLayout()

        right.addWidget(QLabel("Fields"))
        self.fields_table = QTableWidget(0, 2)
        self.fields_table.setHorizontalHeaderLabels(["Key", "Value"])
        self.fields_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.fields_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.fields_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.fields_table.horizontalHeader().setStretchLastSection(True)
        right.addWidget(self.fields_table, 1)

        right.addWidget(QLabel("Used by"))
        self.used_by_table = QTableWidget(0, 3)
        self.used_by_table.setHorizontalHeaderLabels(["Owner", "Namespace.Key", "Position"])
        self.used_by_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.used_by_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.used_by_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.used_by_table.horizontalHeader().setStretchLastSection(True)
        right.addWidget(self.used_by_table, 1)

        body.addLayout(right, 2)
        outer.addLayout(body, 1)

        self.search.textChanged.connect(self._apply_filter)
        self.list_table.itemSelectionChanged.connect(self._on_select)
        self.btn_refresh.clicked.connect(self._on_refresh_index)
        self.btn_fetch.clicked.connect(self._on_fetch_details)
        self.btn_close.clicked.connect(self.accept)

        self._load_metaobjects()

    def _load_metaobjects(self) -> None:
        self.list_table.setRowCount(0)
        self.info_label.setText("")

        if self.owner_type and self.owner_local_id is not None:
            if not self._table_exists("metaobject_references"):
                self.info_label.setText("Metaobject index not available.")
                return
            rows = self._list_metaobjects_for_owner(self.owner_type, self.owner_local_id)
            if not rows:
                self.info_label.setText("No metaobjects referenced by this product.")
        else:
            if not self._table_exists("metaobjects"):
                self.info_label.setText("Metaobjects table not available.")
                return
            try:
                rows = self.db.list_metaobjects()
            except Exception:
                rows = []

        for rec in rows:
            r = self.list_table.rowCount()
            self.list_table.insertRow(r)
            typ = str(rec.get("type") or "")
            handle = str(rec.get("handle") or "")
            gid = str(rec.get("shopify_gid") or rec.get("metaobject_gid") or "")
            used_by = str(rec.get("used_by") or rec.get("metafield_label") or "")
            updated = str(rec.get("updated_at_shopify") or "")

            self.list_table.setItem(r, 0, QTableWidgetItem(typ))
            self.list_table.setItem(r, 1, QTableWidgetItem(handle))
            gid_item = QTableWidgetItem(gid)
            gid_item.setData(Qt.ItemDataRole.UserRole, gid)
            self.list_table.setItem(r, 2, gid_item)
            self.list_table.setItem(r, 3, QTableWidgetItem(used_by))
            self.list_table.setItem(r, 4, QTableWidgetItem(updated))

        if self.list_table.rowCount() > 0:
            self.list_table.selectRow(0)
        self._apply_filter()

    def _apply_filter(self) -> None:
        q = (self.search.text() or "").strip().lower()
        for r in range(self.list_table.rowCount()):
            if not q:
                self.list_table.setRowHidden(r, False)
                continue
            parts = []
            for c in range(3):
                item = self.list_table.item(r, c)
                if item:
                    parts.append(item.text().lower())
            match = any(q in p for p in parts)
            self.list_table.setRowHidden(r, not match)

    def _table_exists(self, name: str) -> bool:
        try:
            row = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1;",
                (name,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    def _list_metaobjects_for_owner(self, owner_type: str, owner_local_id: int) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            """
            SELECT
              mor.metaobject_gid,
              mor.namespace,
              mor.key,
              mor.position,
              m.type,
              m.handle,
              m.updated_at_shopify
            FROM metaobject_references mor
            LEFT JOIN metaobjects m ON m.shopify_gid = mor.metaobject_gid
            WHERE mor.owner_type=? AND mor.owner_local_id=?
            ORDER BY mor.namespace, mor.key, COALESCE(mor.position, 999999), mor.id
            """,
            (owner_type, owner_local_id),
        ).fetchall()

        by_gid: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            gid = str(r["metaobject_gid"] or "")
            if not gid:
                continue
            rec = by_gid.get(gid)
            if rec is None:
                rec = {
                    "metaobject_gid": gid,
                    "type": r["type"],
                    "handle": r["handle"],
                    "updated_at_shopify": r["updated_at_shopify"],
                    "refs": [],
                }
                by_gid[gid] = rec
            ns = str(r["namespace"] or "")
            key = str(r["key"] or "")
            pos = r["position"]
            ref = f"{ns}.{key}".strip(".")
            if pos is not None:
                ref = f"{ref} ({pos})"
            rec["refs"].append(ref)

        out: List[Dict[str, Any]] = []
        for rec in by_gid.values():
            refs = [r for r in rec.get("refs") or [] if r]
            refs_label = ", ".join(refs)
            if refs_label:
                rec["metafield_label"] = f"Referenced by metafield: {refs_label}"
            else:
                rec["metafield_label"] = "Referenced by metafield: —"
            out.append(rec)

        def _sort_key(x: Dict[str, Any]) -> tuple:
            return (str(x.get("type") or ""), str(x.get("handle") or ""), str(x.get("metaobject_gid") or ""))

        out.sort(key=_sort_key)
        return out

    def _selected_gid(self) -> str | None:
        items = self.list_table.selectedItems()
        if not items:
            return None
        row = items[0].row()
        item = self.list_table.item(row, 2)
        if not item:
            return None
        gid = item.data(Qt.ItemDataRole.UserRole) or item.text()
        return str(gid) if gid else None

    def _parse_fields(self, meta: Dict[str, Any]) -> List[Dict[str, Any]]:
        fields: List[Dict[str, Any]] = []
        raw_fields = meta.get("fields_json")
        if raw_fields:
            try:
                parsed = json.loads(raw_fields)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict):
                            fields.append({"key": item.get("key"), "value": item.get("value")})
                elif isinstance(parsed, dict):
                    for k, v in parsed.items():
                        fields.append({"key": k, "value": v})
            except Exception:
                pass

        if not fields and meta.get("raw_json"):
            try:
                parsed = json.loads(meta.get("raw_json") or "{}")
                raw_list = parsed.get("fields") if isinstance(parsed, dict) else None
                if isinstance(raw_list, list):
                    for item in raw_list:
                        if isinstance(item, dict):
                            fields.append({"key": item.get("key"), "value": item.get("value")})
            except Exception:
                pass

        return fields

    def _render_fields(self, fields: List[Dict[str, Any]]) -> None:
        self.fields_table.setRowCount(0)
        for rec in fields:
            r = self.fields_table.rowCount()
            self.fields_table.insertRow(r)
            self.fields_table.setItem(r, 0, QTableWidgetItem(str(rec.get("key") or "")))
            self.fields_table.setItem(r, 1, QTableWidgetItem(str(rec.get("value") or "")))

    def _render_used_by(self, used_by: List[Dict[str, Any]]) -> None:
        self.used_by_table.setRowCount(0)
        for rec in used_by:
            r = self.used_by_table.rowCount()
            self.used_by_table.insertRow(r)

            owner_type = str(rec.get("owner_type") or "")
            owner_gid = str(rec.get("owner_gid") or "")
            owner_title = str(rec.get("owner_title") or "")
            owner_handle = str(rec.get("owner_handle") or "")
            collection_title = str(rec.get("collection_title") or "")
            collection_handle = str(rec.get("collection_handle") or "")

            if owner_type == "product":
                if owner_title and owner_handle:
                    owner_label = f"product: {owner_title} ({owner_handle})"
                elif owner_title:
                    owner_label = f"product: {owner_title}"
                elif owner_handle:
                    owner_label = f"product: {owner_handle}"
                else:
                    owner_label = f"product: {owner_gid}"
            elif owner_type == "collection":
                if collection_title and collection_handle:
                    owner_label = f"collection: {collection_title} ({collection_handle})"
                elif collection_title:
                    owner_label = f"collection: {collection_title}"
                elif collection_handle:
                    owner_label = f"collection: {collection_handle}"
                else:
                    owner_label = f"collection: {owner_gid}"
            elif owner_type:
                owner_label = f"{owner_type}: {owner_gid}"
            else:
                owner_label = owner_gid

            ns_key = f"{rec.get('namespace') or ''}.{rec.get('key') or ''}".strip(".")
            pos = rec.get("position")
            pos_label = "" if pos is None else str(pos)

            self.used_by_table.setItem(r, 0, QTableWidgetItem(owner_label))
            self.used_by_table.setItem(r, 1, QTableWidgetItem(ns_key))
            self.used_by_table.setItem(r, 2, QTableWidgetItem(pos_label))

    def _on_select(self) -> None:
        gid = self._selected_gid()
        if not gid:
            self.fields_table.setRowCount(0)
            self.used_by_table.setRowCount(0)
            return

        meta = self.db.get_metaobject(gid) or {}
        fields = self._parse_fields(meta)
        try:
            used_by = self.db.get_metaobject_used_by(gid)
            if self.owner_type and self.owner_local_id is not None:
                used_by = [
                    r for r in used_by
                    if str(r.get("owner_type") or "") == self.owner_type
                    and int(r.get("owner_local_id") or -1) == int(self.owner_local_id)
                ]
        except Exception:
            used_by = []

        self._render_fields(fields)
        self._render_used_by(used_by)

    def _on_refresh_index(self) -> None:
        try:
            self.db.rebuild_metaobject_reference_index()
        except Exception:
            pass
        self._load_metaobjects()
        self._on_select()

    def _on_fetch_details(self) -> None:
        if not self.client:
            return
        gid = self._selected_gid()
        if not gid:
            return
        try:
            res = self.client.get_metaobjects_by_ids([gid])
        except Exception:
            res = []
        if not res:
            return

        meta = res[0]
        now = _utc_now()
        fields_json = None
        try:
            fields_json = json.dumps(meta.get("fields") or [], ensure_ascii=False)
        except Exception:
            fields_json = None

        raw_json = None
        try:
            raw_json = json.dumps(meta, ensure_ascii=False)
        except Exception:
            raw_json = None

        try:
            self.db.conn.execute(
                """
                INSERT INTO metaobjects (
                  shopify_gid, type, handle, fields_json, raw_json, updated_at_shopify, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shopify_gid) DO UPDATE SET
                  type=excluded.type,
                  handle=excluded.handle,
                  fields_json=excluded.fields_json,
                  raw_json=excluded.raw_json,
                  updated_at_shopify=excluded.updated_at_shopify,
                  updated_at=excluded.updated_at;
                """,
                (
                    str(meta.get("id") or gid),
                    meta.get("type"),
                    meta.get("handle"),
                    fields_json,
                    raw_json,
                    meta.get("updatedAt"),
                    now,
                ),
            )
            self.db.conn.commit()
        except Exception:
            pass

        self._load_metaobjects()
        self._on_select()
