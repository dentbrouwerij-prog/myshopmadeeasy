from __future__ import annotations

import json
from typing import Any, Dict, List

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.metaobjects_dialog import MetaobjectsDialog


def _normalize_metaobject_gid(value: Any) -> str | None:
    gid = str(value or "").strip().strip('"').strip("'")
    if not gid:
        return None
    if "gid://shopify/Metaobject/" not in gid:
        return None
    return gid


def _parse_gid_list(value_raw: Any) -> list[str]:
    raw = str(value_raw or "").strip()
    if not raw:
        return []

    out: list[str] = []

    def _append(v: Any) -> None:
        gid = _normalize_metaobject_gid(v)
        if gid:
            out.append(gid)

    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None

    if isinstance(parsed, list):
        for item in parsed:
            _append(item)
    elif isinstance(parsed, str):
        _append(parsed)
    else:
        for part in raw.split(","):
            _append(part)

    deduped: list[str] = []
    seen: set[str] = set()
    for gid in out:
        if gid in seen:
            continue
        seen.add(gid)
        deduped.append(gid)
    return deduped


def _metaobject_title(rec: dict[str, Any]) -> str:
    # Best-effort title extraction for display.
    for key in ("title", "display_name", "displayName", "name"):
        value = str(rec.get(key) or "").strip()
        if value:
            return value

    fields_raw = rec.get("fields_json")
    if fields_raw:
        try:
            fields_obj = json.loads(str(fields_raw))
        except Exception:
            fields_obj = None
        if isinstance(fields_obj, list):
            for item in fields_obj:
                if not isinstance(item, dict):
                    continue
                fkey = str(item.get("key") or "").strip().lower()
                if fkey in {"title", "name", "display_name", "displayname"}:
                    value = str(item.get("value") or "").strip()
                    if value:
                        return value

    raw = rec.get("raw_json")
    if raw:
        try:
            obj = json.loads(str(raw))
        except Exception:
            obj = None
        if isinstance(obj, dict):
            for key in ("displayName", "title", "name"):
                value = str(obj.get(key) or "").strip()
                if value:
                    return value
    return ""


class _MetaobjectPickerDialog(QDialog):
    def __init__(self, db: ProductDatabase, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Pick metaobject")
        self.resize(880, 580)

        lay = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Search"))
        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Filter by type, handle, title, or gid")
        top.addWidget(self.search, 1)
        lay.addLayout(top)

        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Type", "Handle", "Title", "GID"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Cancel", self)
        self.btn_select = QPushButton("Select", self)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_select)
        lay.addLayout(footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_select.clicked.connect(self.accept)
        self.search.textChanged.connect(self._apply_filter)
        self.table.doubleClicked.connect(lambda *_: self.accept())

        self._load_rows()

    def _load_rows(self) -> None:
        self.table.setRowCount(0)
        try:
            rows = self.db.list_metaobjects()
        except Exception:
            rows = []

        for rec in rows:
            gid = str(rec.get("shopify_gid") or "").strip()
            if not gid:
                continue
            row = self.table.rowCount()
            self.table.insertRow(row)

            type_item = QTableWidgetItem(str(rec.get("type") or ""))
            handle_item = QTableWidgetItem(str(rec.get("handle") or ""))
            title_item = QTableWidgetItem(_metaobject_title(rec))
            gid_item = QTableWidgetItem(gid)
            gid_item.setData(Qt.ItemDataRole.UserRole, gid)

            self.table.setItem(row, 0, type_item)
            self.table.setItem(row, 1, handle_item)
            self.table.setItem(row, 2, title_item)
            self.table.setItem(row, 3, gid_item)

        if self.table.rowCount() > 0:
            self.table.selectRow(0)

    def _apply_filter(self) -> None:
        needle = str(self.search.text() or "").strip().lower()
        for row in range(self.table.rowCount()):
            if not needle:
                self.table.setRowHidden(row, False)
                continue
            blob = " ".join(
                str(self.table.item(row, col).text() if self.table.item(row, col) else "")
                for col in range(self.table.columnCount())
            ).lower()
            self.table.setRowHidden(row, needle not in blob)

    def selected_gid(self) -> str | None:
        sel = self.table.selectionModel().selectedRows()
        if not sel:
            return None
        row = sel[0].row()
        item = self.table.item(row, 3)
        gid = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        gid_s = str(gid or "").strip()
        return gid_s or None


class CollectionMetaobjectsDialog(QDialog):
    def __init__(
        self,
        db: ProductDatabase,
        *,
        collection_id: int,
        collection_gid: str | None = None,
        thumb_ns: str | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.collection_id = int(collection_id)
        self.collection_gid = str(collection_gid or "").strip()
        self.thumb_ns = str(thumb_ns or "")

        self._collection_title = ""
        self._collection_handle = ""
        self._slot_rows: list[dict[str, Any]] = []

        self.setWindowTitle("Metaobjects — Collection")
        self.resize(1180, 720)

        root = QVBoxLayout(self)

        self.header_label = QLabel("", self)
        self.header_label.setWordWrap(True)
        root.addWidget(self.header_label)

        self.status_label = QLabel("", self)
        self.status_label.setStyleSheet("color: #666;")
        root.addWidget(self.status_label)

        body = QHBoxLayout()
        root.addLayout(body, 1)

        left = QVBoxLayout()
        left.addWidget(QLabel("Reference slots", self))

        self.slots_table = QTableWidget(0, 3, self)
        self.slots_table.setHorizontalHeaderLabels(["Metafield", "Type", "Refs"])
        self.slots_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.slots_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.slots_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.slots_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.slots_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.slots_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        left.addWidget(self.slots_table, 1)
        body.addLayout(left, 1)

        right = QVBoxLayout()
        right.addWidget(QLabel("Referenced metaobjects", self))

        self.meta_table = QTableWidget(0, 5, self)
        self.meta_table.setHorizontalHeaderLabels(["GID", "Type", "Handle", "Title", "Used-by"])
        self.meta_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.meta_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.meta_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.meta_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.meta_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.meta_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.meta_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.meta_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        right.addWidget(self.meta_table, 1)
        body.addLayout(right, 2)

        footer = QHBoxLayout()
        self.btn_link = QPushButton("Link...", self)
        self.btn_unlink = QPushButton("Unlink", self)
        self.btn_edit = QPushButton("Edit...", self)
        self.btn_delete = QPushButton("Delete metaobject...", self)
        self.btn_refresh = QPushButton("Refresh", self)
        self.btn_close = QPushButton("Close", self)

        footer.addWidget(self.btn_link)
        footer.addWidget(self.btn_unlink)
        footer.addWidget(self.btn_edit)
        footer.addWidget(self.btn_delete)
        footer.addStretch(1)
        footer.addWidget(self.btn_refresh)
        footer.addWidget(self.btn_close)
        root.addLayout(footer)

        self.slots_table.itemSelectionChanged.connect(self._sync_action_state)
        self.meta_table.itemSelectionChanged.connect(self._sync_action_state)
        self.btn_link.clicked.connect(self._on_link)
        self.btn_unlink.clicked.connect(self._on_unlink)
        self.btn_edit.clicked.connect(self._on_edit)
        self.btn_delete.clicked.connect(self._on_delete_metaobject)
        self.btn_refresh.clicked.connect(lambda: self._reload(rebuild=True))
        self.btn_close.clicked.connect(self.accept)

        self._reload(rebuild=True)

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _resolve_collection_info(self) -> None:
        rec = None
        try:
            rec = self.db.get_collection_by_id(self.collection_id)
        except Exception:
            rec = None

        if rec:
            self.collection_gid = str(rec.get("shopify_gid") or self.collection_gid or "").strip()
            self._collection_title = str(rec.get("title") or "").strip()
            self._collection_handle = str(rec.get("handle") or "").strip()

        title = self._collection_title or "(untitled)"
        handle_part = f" | Handle: {self._collection_handle}" if self._collection_handle else ""
        gid_part = f" | GID: {self.collection_gid}" if self.collection_gid else ""
        self.header_label.setText(
            f"Collection: {title}{handle_part}{gid_part} | Collection ID: {self.collection_id}"
        )

    def _load_meta_rows_for_gids(self, gids: list[str]) -> list[dict[str, Any]]:
        if not gids:
            return []

        gid_set = {g for g in gids if g}
        placeholders = ",".join("?" for _ in gid_set)
        try:
            rows = self.db.conn.execute(
                f"""
                SELECT id, shopify_gid, type, handle, fields_json, raw_json
                FROM metaobjects
                WHERE shopify_gid IN ({placeholders})
                """,
                tuple(gid_set),
            ).fetchall()
        except Exception:
            rows = []

        by_gid: dict[str, dict[str, Any]] = {}
        for row in rows:
            rec = dict(row)
            gid = str(rec.get("shopify_gid") or "").strip()
            if gid:
                by_gid[gid] = rec

        try:
            used_rows = self.db.conn.execute(
                f"""
                SELECT metaobject_gid, COUNT(*) AS used_by
                FROM metaobject_references
                WHERE metaobject_gid IN ({placeholders})
                GROUP BY metaobject_gid
                """,
                tuple(gid_set),
            ).fetchall()
            used_by = {str(r[0] or ""): int(r[1] or 0) for r in used_rows}
        except Exception:
            used_by = {}

        out: list[dict[str, Any]] = []
        for gid in gids:
            if gid not in gid_set:
                continue
            meta = by_gid.get(gid, {"shopify_gid": gid})
            out.append(
                {
                    "shopify_gid": gid,
                    "type": str(meta.get("type") or ""),
                    "handle": str(meta.get("handle") or ""),
                    "title": _metaobject_title(meta),
                    "used_by": int(used_by.get(gid, 0)),
                }
            )

        out.sort(key=lambda r: (str(r.get("type") or ""), str(r.get("handle") or ""), str(r.get("shopify_gid") or "")))
        return out

    def _reload(self, *, rebuild: bool) -> None:
        self._resolve_collection_info()

        if rebuild:
            try:
                summary = self.db.rebuild_metaobject_reference_index_for_collection(self.collection_id)
                self._set_status(
                    f"References rebuilt: {int(summary.get('references') or 0)} | "
                    f"Metaobjects: {int(summary.get('metaobjects') or 0)}"
                )
            except Exception as e:
                self._set_status(f"Rebuild failed: {e}")

        try:
            self._slot_rows = self.db.list_collection_metaobject_refs(self.collection_id)
        except Exception as e:
            self._slot_rows = []
            self._set_status(f"Failed to load collection metafields: {e}")

        self._render_slots()
        self._render_metaobjects()
        self._sync_action_state()

    def _render_slots(self) -> None:
        self.slots_table.setRowCount(0)
        for slot in self._slot_rows:
            row = self.slots_table.rowCount()
            self.slots_table.insertRow(row)
            label = f"{slot.get('namespace') or ''}.{slot.get('key') or ''}".strip(".")
            gids = [str(g or "").strip() for g in (slot.get("metaobject_gids") or []) if str(g or "").strip()]

            item0 = QTableWidgetItem(label)
            item0.setData(Qt.ItemDataRole.UserRole, dict(slot))
            item1 = QTableWidgetItem(str(slot.get("type") or ""))
            item2 = QTableWidgetItem(str(len(gids)))

            self.slots_table.setItem(row, 0, item0)
            self.slots_table.setItem(row, 1, item1)
            self.slots_table.setItem(row, 2, item2)

        if self.slots_table.rowCount() > 0:
            self.slots_table.selectRow(0)

    def _render_metaobjects(self) -> None:
        all_gids: list[str] = []
        seen: set[str] = set()
        for slot in self._slot_rows:
            for gid in slot.get("metaobject_gids") or []:
                gid_s = str(gid or "").strip()
                if not gid_s or gid_s in seen:
                    continue
                seen.add(gid_s)
                all_gids.append(gid_s)

        rows = self._load_meta_rows_for_gids(all_gids)

        self.meta_table.setRowCount(0)
        for rec in rows:
            row = self.meta_table.rowCount()
            self.meta_table.insertRow(row)

            gid = str(rec.get("shopify_gid") or "")
            gid_item = QTableWidgetItem(gid)
            gid_item.setData(Qt.ItemDataRole.UserRole, gid)
            gid_item.setData(Qt.ItemDataRole.UserRole + 1, int(rec.get("used_by") or 0))

            self.meta_table.setItem(row, 0, gid_item)
            self.meta_table.setItem(row, 1, QTableWidgetItem(str(rec.get("type") or "")))
            self.meta_table.setItem(row, 2, QTableWidgetItem(str(rec.get("handle") or "")))
            self.meta_table.setItem(row, 3, QTableWidgetItem(str(rec.get("title") or "")))
            self.meta_table.setItem(row, 4, QTableWidgetItem(str(int(rec.get("used_by") or 0))))

        if self.meta_table.rowCount() > 0:
            self.meta_table.selectRow(0)

    def _selected_slot(self) -> dict[str, Any] | None:
        sel = self.slots_table.selectionModel().selectedRows()
        if not sel:
            return None
        row = sel[0].row()
        item = self.slots_table.item(row, 0)
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        return dict(data) if isinstance(data, dict) else None

    def _selected_metaobject_gid(self) -> str | None:
        sel = self.meta_table.selectionModel().selectedRows()
        if not sel:
            return None
        row = sel[0].row()
        item = self.meta_table.item(row, 0)
        if item is None:
            return None
        gid = str(item.data(Qt.ItemDataRole.UserRole) or item.text() or "").strip()
        return gid or None

    def _selected_metaobject_used_by(self) -> int:
        sel = self.meta_table.selectionModel().selectedRows()
        if not sel:
            return 0
        row = sel[0].row()
        item = self.meta_table.item(row, 0)
        if item is None:
            return 0
        try:
            return int(item.data(Qt.ItemDataRole.UserRole + 1) or 0)
        except Exception:
            return 0

    def _sync_action_state(self) -> None:
        has_slot = self._selected_slot() is not None
        has_meta = self._selected_metaobject_gid() is not None
        self.btn_unlink.setEnabled(has_slot and has_meta)
        self.btn_edit.setEnabled(has_meta)
        self.btn_delete.setEnabled(has_meta)
        self.btn_link.setEnabled(self.collection_id > 0)

    def _choose_slot_for_link(self) -> dict[str, Any] | None:
        slots = self._slot_rows
        options = [f"{s.get('namespace') or ''}.{s.get('key') or ''} ({s.get('type') or ''})" for s in slots]
        options.append("Create new...")

        choice, ok = QInputDialog.getItem(
            self,
            "Link metaobject",
            "Choose metafield slot",
            options,
            0,
            False,
        )
        if not ok:
            return None

        if choice == "Create new...":
            ns, ok_ns = QInputDialog.getText(self, "Create metafield", "Namespace")
            if not ok_ns:
                return None
            key, ok_key = QInputDialog.getText(self, "Create metafield", "Key")
            if not ok_key:
                return None
            mtype, ok_type = QInputDialog.getItem(
                self,
                "Create metafield",
                "Type",
                ["metaobject_reference", "list.metaobject_reference"],
                0,
                False,
            )
            if not ok_type:
                return None

            ns_s = str(ns or "").strip()
            key_s = str(key or "").strip()
            if not ns_s or not key_s:
                QMessageBox.warning(self, "Link", "Namespace and key are required.")
                return None
            return {
                "namespace": ns_s,
                "key": key_s,
                "type": str(mtype or "metaobject_reference"),
                "value_raw": "",
                "metaobject_gids": [],
            }

        idx = options.index(choice)
        return dict(slots[idx]) if 0 <= idx < len(slots) else None

    def _choose_metaobject_gid(self) -> str | None:
        dlg = _MetaobjectPickerDialog(self.db, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        gid = dlg.selected_gid()
        if not gid:
            QMessageBox.information(self, "Link", "No metaobject selected.")
            return None
        return gid

    def _on_link(self) -> None:
        slot = self._choose_slot_for_link()
        if not slot:
            return
        gid = self._choose_metaobject_gid()
        if not gid:
            return

        namespace = str(slot.get("namespace") or "").strip()
        key = str(slot.get("key") or "").strip()
        mtype = str(slot.get("type") or "metaobject_reference").strip()
        mtype_l = mtype.lower()

        if mtype_l == "list.metaobject_reference":
            current = [str(g or "").strip() for g in (slot.get("metaobject_gids") or []) if str(g or "").strip()]
            if gid in current:
                self._set_status("Metaobject is already linked in this metafield.")
                return
            current.append(gid)
            value = json.dumps(current, ensure_ascii=False)
        else:
            value = gid

        try:
            self.db.upsert_collection_metafield(
                self.collection_id,
                namespace=namespace,
                key=key,
                mtype=mtype,
                value=value,
            )
            self.db.rebuild_metaobject_reference_index_for_collection(self.collection_id)
        except Exception as e:
            QMessageBox.critical(self, "Link", str(e))
            return

        self._set_status("Linked")
        self._reload(rebuild=False)

    def _on_unlink(self) -> None:
        slot = self._selected_slot()
        gid = self._selected_metaobject_gid()
        if not slot or not gid:
            return

        namespace = str(slot.get("namespace") or "").strip()
        key = str(slot.get("key") or "").strip()
        mtype = str(slot.get("type") or "").strip().lower()

        try:
            if mtype == "list.metaobject_reference":
                gids = [str(g or "").strip() for g in (slot.get("metaobject_gids") or []) if str(g or "").strip()]
                gids = [g for g in gids if g != gid]
                if gids:
                    self.db.upsert_collection_metafield(
                        self.collection_id,
                        namespace=namespace,
                        key=key,
                        mtype="list.metaobject_reference",
                        value=json.dumps(gids, ensure_ascii=False),
                    )
                else:
                    self.db.delete_collection_metafield(self.collection_id, namespace, key)
            else:
                self.db.delete_collection_metafield(self.collection_id, namespace, key)

            self.db.rebuild_metaobject_reference_index_for_collection(self.collection_id)
        except Exception as e:
            QMessageBox.critical(self, "Unlink", str(e))
            return

        self._set_status("Unlinked")
        self._reload(rebuild=False)

    def _on_edit(self) -> None:
        gid = self._selected_metaobject_gid()
        if not gid:
            return

        dlg = MetaobjectsDialog(
            self.db,
            None,
            self,
            title=f"Metaobjects (Search for: {gid})",
        )
        try:
            dlg.search.setText(gid)
            for row in range(dlg.list_table.rowCount()):
                item = dlg.list_table.item(row, 2)
                value = str(item.data(Qt.ItemDataRole.UserRole) if item else "")
                if value == gid:
                    dlg.list_table.selectRow(row)
                    break
        except Exception:
            pass
        dlg.exec()

    def _remove_gid_from_slots(self, gid: str) -> None:
        for slot in list(self._slot_rows):
            namespace = str(slot.get("namespace") or "").strip()
            key = str(slot.get("key") or "").strip()
            mtype = str(slot.get("type") or "").strip().lower()
            gids = [str(g or "").strip() for g in (slot.get("metaobject_gids") or []) if str(g or "").strip()]
            if gid not in gids:
                continue

            if mtype == "list.metaobject_reference":
                remaining = [g for g in gids if g != gid]
                if remaining:
                    self.db.upsert_collection_metafield(
                        self.collection_id,
                        namespace=namespace,
                        key=key,
                        mtype="list.metaobject_reference",
                        value=json.dumps(remaining, ensure_ascii=False),
                    )
                else:
                    self.db.delete_collection_metafield(self.collection_id, namespace, key)
            else:
                self.db.delete_collection_metafield(self.collection_id, namespace, key)

    def _on_delete_metaobject(self) -> None:
        gid = self._selected_metaobject_gid()
        if not gid:
            return

        used_by = self._selected_metaobject_used_by()
        if used_by > 1:
            QMessageBox.warning(
                self,
                "Delete metaobject",
                (
                    f"This metaobject is referenced by {used_by} items. "
                    "Unlink it from other items first."
                ),
            )
            return

        ok = QMessageBox.question(
            self,
            "Delete metaobject",
            "Delete this metaobject from the local database and unlink it from this collection?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ok != QMessageBox.StandardButton.Yes:
            return

        try:
            self._remove_gid_from_slots(gid)
            self.db.conn.execute("DELETE FROM metaobject_references WHERE metaobject_gid=?", (gid,))
            self.db.conn.execute("DELETE FROM metaobjects WHERE shopify_gid=?", (gid,))
            self.db.conn.commit()
            self.db.rebuild_metaobject_reference_index_for_collection(self.collection_id)
        except Exception as e:
            QMessageBox.critical(self, "Delete metaobject", str(e))
            return

        self._set_status("Metaobject deleted")
        self._reload(rebuild=False)
