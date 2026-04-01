from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


def _normalize_metaobject_gid(value: Any) -> str | None:
    gid = str(value or "").strip().strip('"').strip("'")
    if not gid or "gid://shopify/Metaobject/" not in gid:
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
    def __init__(self, db: ProductDatabase, *, multi: bool, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self._multi = bool(multi)
        self.setWindowTitle("Select metaobject" if not multi else "Select metaobjects")
        self.resize(900, 580)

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
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if self._multi
            else QAbstractItemView.SelectionMode.SingleSelection
        )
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
            self.table.setItem(row, 0, QTableWidgetItem(str(rec.get("type") or "")))
            self.table.setItem(row, 1, QTableWidgetItem(str(rec.get("handle") or "")))
            self.table.setItem(row, 2, QTableWidgetItem(_metaobject_title(rec)))
            gid_item = QTableWidgetItem(gid)
            gid_item.setData(Qt.ItemDataRole.UserRole, gid)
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

    def selected_gids(self) -> List[str]:
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()})
        out: List[str] = []
        seen: Set[str] = set()
        for row in rows:
            item = self.table.item(row, 3)
            gid = str(item.data(Qt.ItemDataRole.UserRole) if item is not None else "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            out.append(gid)
        return out


class BulkMetaobjectsDialog(QDialog):
    def __init__(self, db: ProductDatabase, product_ids: List[int], parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.all_product_ids = self._dedupe_ids(product_ids)
        self.selected_product_ids: Set[int] = set(self.all_product_ids)
        self._products: Dict[int, Dict[str, Any]] = {}
        self._product_order: List[int] = []
        self._slot_records: Dict[int, Dict[Tuple[str, str, str], Dict[str, Any]]] = {}
        self._slot_selection: Tuple[str, str, str] | None = None
        self._metaobjects_by_gid: Dict[str, Dict[str, Any]] = {}
        self._rebuilding_products = False

        self.setWindowTitle("Bulk metaobjects")
        self.resize(1240, 780)

        main_v = QVBoxLayout(self)
        self.summary_label = QLabel("")
        main_v.addWidget(self.summary_label)

        root_split = QSplitter(Qt.Orientation.Vertical, self)
        main_v.addWidget(root_split, 1)

        top_box = QGroupBox("Selected products")
        top_v = QVBoxLayout(top_box)
        top_actions = QHBoxLayout()
        self.selected_count_label = QLabel("")
        self.btn_select_all = QPushButton("Select all")
        self.btn_clear_selected = QPushButton("Clear selected")
        top_actions.addWidget(self.selected_count_label)
        top_actions.addStretch(1)
        top_actions.addWidget(self.btn_select_all)
        top_actions.addWidget(self.btn_clear_selected)
        top_v.addLayout(top_actions)

        self.products_table = QTableWidget(0, 4, self)
        self.products_table.setHorizontalHeaderLabels(["Sel", "ID", "Title", "Ref slots"])
        self.products_table.verticalHeader().setVisible(False)
        self.products_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.products_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.products_table.setAlternatingRowColors(True)
        self.products_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.products_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.products_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.products_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        top_v.addWidget(self.products_table, 1)

        lower_split = QSplitter(Qt.Orientation.Horizontal, self)

        slots_box = QGroupBox("Reference slots")
        slots_v = QVBoxLayout(slots_box)
        self.slots_table = QTableWidget(0, 5, self)
        self.slots_table.setHorizontalHeaderLabels(["Namespace", "Key", "Type", "#Products", "#Selected"])
        self.slots_table.verticalHeader().setVisible(False)
        self.slots_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.slots_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.slots_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.slots_table.setAlternatingRowColors(True)
        self.slots_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.slots_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.slots_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.slots_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.slots_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        slots_v.addWidget(self.slots_table, 1)

        slot_create = QHBoxLayout()
        self.slot_ns_edit = QLineEdit(self)
        self.slot_ns_edit.setPlaceholderText("namespace")
        self.slot_key_edit = QLineEdit(self)
        self.slot_key_edit.setPlaceholderText("key")
        self.slot_type_combo = QComboBox(self)
        self.slot_type_combo.addItems(["metaobject_reference", "list.metaobject_reference"])
        self.btn_create_slot_selected = QPushButton("Create on selected")
        self.btn_create_slot_all = QPushButton("Create on all")
        slot_create.addWidget(self.slot_ns_edit, 1)
        slot_create.addWidget(self.slot_key_edit, 1)
        slot_create.addWidget(self.slot_type_combo)
        slot_create.addWidget(self.btn_create_slot_selected)
        slot_create.addWidget(self.btn_create_slot_all)
        slots_v.addLayout(slot_create)

        refs_box = QGroupBox("Linked metaobjects")
        refs_v = QVBoxLayout(refs_box)
        self.refs_info_label = QLabel("Select a slot to inspect linked metaobjects.")
        refs_v.addWidget(self.refs_info_label)
        self.refs_table = QTableWidget(0, 6, self)
        self.refs_table.setHorizontalHeaderLabels(["Type", "Handle", "Title", "GID", "#Products", "#Selected"])
        self.refs_table.verticalHeader().setVisible(False)
        self.refs_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.refs_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.refs_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.refs_table.setAlternatingRowColors(True)
        self.refs_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.refs_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.refs_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.refs_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.refs_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.refs_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        refs_v.addWidget(self.refs_table, 1)

        ref_actions = QHBoxLayout()
        self.btn_link_selected = QPushButton("Link to selected")
        self.btn_link_all = QPushButton("Link to all")
        self.btn_unlink_selected = QPushButton("Unlink from selected")
        self.btn_unlink_all = QPushButton("Unlink from all")
        ref_actions.addWidget(self.btn_link_selected)
        ref_actions.addWidget(self.btn_link_all)
        ref_actions.addStretch(1)
        ref_actions.addWidget(self.btn_unlink_selected)
        ref_actions.addWidget(self.btn_unlink_all)
        refs_v.addLayout(ref_actions)

        lower_split.addWidget(slots_box)
        lower_split.addWidget(refs_box)
        lower_split.setSizes([560, 640])

        root_split.addWidget(top_box)
        root_split.addWidget(lower_split)
        root_split.setSizes([290, 470])

        footer = QHBoxLayout()
        self.status_label = QLabel("")
        self.btn_close = QPushButton("Close")
        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.btn_close)
        main_v.addLayout(footer)

        self.btn_select_all.clicked.connect(self._select_all_products)
        self.btn_clear_selected.clicked.connect(self._clear_selected_products)
        self.btn_create_slot_selected.clicked.connect(
            lambda: self._create_slot_for_scope(set(self.selected_product_ids), "create slot on selected")
        )
        self.btn_create_slot_all.clicked.connect(
            lambda: self._create_slot_for_scope(set(self._product_order), "create slot on all")
        )
        self.btn_link_selected.clicked.connect(
            lambda: self._link_metaobjects_for_scope(set(self.selected_product_ids), "link to selected")
        )
        self.btn_link_all.clicked.connect(
            lambda: self._link_metaobjects_for_scope(set(self._product_order), "link to all")
        )
        self.btn_unlink_selected.clicked.connect(
            lambda: self._unlink_metaobjects_for_scope(set(self.selected_product_ids), "unlink from selected")
        )
        self.btn_unlink_all.clicked.connect(
            lambda: self._unlink_metaobjects_for_scope(set(self._product_order), "unlink from all")
        )
        self.btn_close.clicked.connect(self.reject)
        self.slots_table.itemSelectionChanged.connect(self._on_slot_selection_changed)

        self._load_metaobjects_catalog()
        self._load_products_and_slots()
        self._refresh_all()

    @staticmethod
    def _dedupe_ids(product_ids: List[int]) -> List[int]:
        out: List[int] = []
        seen: Set[int] = set()
        for raw in product_ids or []:
            try:
                pid = int(raw)
            except Exception:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            out.append(pid)
        return out

    def _load_metaobjects_catalog(self) -> None:
        self._metaobjects_by_gid = {}
        try:
            rows = self.db.list_metaobjects()
        except Exception:
            rows = []
        for rec in rows:
            gid = str(rec.get("shopify_gid") or "").strip()
            if gid:
                self._metaobjects_by_gid[gid] = dict(rec)

    def _load_products_and_slots(self) -> None:
        self._products = {}
        self._product_order = []
        self._slot_records = {}
        if not self.all_product_ids:
            return

        q = ",".join("?" for _ in self.all_product_ids)
        product_rows = self.db.conn.execute(
            f"""
            SELECT id, title
            FROM products
            WHERE id IN ({q})
            ORDER BY lower(COALESCE(title,'')), id
            """,
            tuple(self.all_product_ids),
        ).fetchall()

        for row in product_rows:
            pid = int(row[0])
            self._products[pid] = {"id": pid, "title": str(row[1] or "")}
            self._product_order.append(pid)
            self._slot_records[pid] = {}

        if not self._product_order:
            self.selected_product_ids.clear()
            return

        q2 = ",".join("?" for _ in self._product_order)
        slot_rows = self.db.conn.execute(
            f"""
            SELECT product_id, namespace, key, type, value
            FROM product_metafields
            WHERE product_id IN ({q2})
              AND lower(type) IN ('metaobject_reference', 'list.metaobject_reference')
            ORDER BY namespace, key, product_id
            """,
            tuple(self._product_order),
        ).fetchall()

        for row in slot_rows:
            pid = int(row[0])
            ns = str(row[1] or "").strip()
            key = str(row[2] or "").strip()
            mtype = str(row[3] or "").strip()
            if not ns or not key or not mtype:
                continue
            slot_key = (ns, key, mtype.lower())
            self._slot_records.setdefault(pid, {})[slot_key] = {
                "namespace": ns,
                "key": key,
                "type": mtype,
                "value": str(row[4] or ""),
                "gids": self._gids_for_value(mtype, row[4]),
            }

        self.selected_product_ids &= set(self._product_order)
        if not self.selected_product_ids:
            self.selected_product_ids = set(self._product_order)

    def _gids_for_value(self, mtype: str, value: Any) -> List[str]:
        mtype_l = str(mtype or "").strip().lower()
        if mtype_l == "list.metaobject_reference":
            return _parse_gid_list(value)
        gid = _normalize_metaobject_gid(value)
        return [gid] if gid else []

    def _slot_stats(self) -> List[Dict[str, Any]]:
        stats: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        for pid in self._product_order:
            selected = pid in self.selected_product_ids
            for slot_key, rec in self._slot_records.get(pid, {}).items():
                bucket = stats.setdefault(
                    slot_key,
                    {
                        "slot_key": slot_key,
                        "namespace": rec["namespace"],
                        "key": rec["key"],
                        "type": rec["type"],
                        "count_all": 0,
                        "count_selected": 0,
                    },
                )
                bucket["count_all"] += 1
                if selected:
                    bucket["count_selected"] += 1
        return sorted(
            stats.values(),
            key=lambda rec: (
                str(rec["namespace"]).lower(),
                str(rec["key"]).lower(),
                str(rec["type"]).lower(),
            ),
        )

    def _selected_slot_key(self) -> Tuple[str, str, str] | None:
        rows = self.slots_table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self.slots_table.item(row, 0)
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if isinstance(data, tuple) and len(data) == 3:
            return data
        return None

    def _selected_ref_gids(self) -> List[str]:
        rows = sorted({idx.row() for idx in self.refs_table.selectionModel().selectedRows()})
        out: List[str] = []
        for row in rows:
            item = self.refs_table.item(row, 0)
            gid = str(item.data(Qt.ItemDataRole.UserRole) if item is not None else "").strip()
            if gid:
                out.append(gid)
        return out

    def _ref_stats_for_slot(self, slot_key: Tuple[str, str, str] | None) -> List[Dict[str, Any]]:
        if slot_key is None:
            return []
        stats: Dict[str, Dict[str, Any]] = {}
        for pid in self._product_order:
            slot = self._slot_records.get(pid, {}).get(slot_key)
            if not slot:
                continue
            selected = pid in self.selected_product_ids
            for gid in slot.get("gids") or []:
                bucket = stats.setdefault(
                    gid,
                    {
                        "gid": gid,
                        "count_all": 0,
                        "count_selected": 0,
                    },
                )
                bucket["count_all"] += 1
                if selected:
                    bucket["count_selected"] += 1

        rows: List[Dict[str, Any]] = []
        for gid, rec in stats.items():
            meta = self._metaobjects_by_gid.get(gid) or {}
            rows.append(
                {
                    "gid": gid,
                    "type": str(meta.get("type") or ""),
                    "handle": str(meta.get("handle") or ""),
                    "title": _metaobject_title(meta) if meta else "",
                    "count_all": int(rec["count_all"]),
                    "count_selected": int(rec["count_selected"]),
                }
            )
        rows.sort(key=lambda rec: (-int(rec["count_all"]), str(rec["gid"]).lower()))
        return rows

    def _refresh_all(self) -> None:
        self._refresh_summary()
        self._refresh_products_table()
        self._refresh_slots_table()
        self._refresh_refs_table()

    def _refresh_summary(self) -> None:
        total = len(self._product_order)
        selected = len(self.selected_product_ids)
        slots = len(self._slot_stats())
        refs_total = 0
        for pid in self._product_order:
            for slot in self._slot_records.get(pid, {}).values():
                refs_total += len(slot.get("gids") or [])
        self.summary_label.setText(
            f"Products in dialog: {total}   Selected products: {selected}   Ref slots: {slots}   Linked metaobjects: {refs_total}"
        )
        self.selected_count_label.setText(f"{selected} of {total} selected")

    def _refresh_products_table(self) -> None:
        self._rebuilding_products = True
        self.products_table.setRowCount(len(self._product_order))
        for row, pid in enumerate(self._product_order):
            prod = self._products[pid]
            chk = QCheckBox()
            chk.setChecked(pid in self.selected_product_ids)
            chk.stateChanged.connect(
                lambda state, product_id=pid: self._on_product_checked(
                    product_id, state == Qt.CheckState.Checked.value
                )
            )
            chk_wrap = QWidget()
            chk_l = QHBoxLayout(chk_wrap)
            chk_l.setContentsMargins(6, 0, 6, 0)
            chk_l.addWidget(chk)
            chk_l.addStretch(1)
            self.products_table.setCellWidget(row, 0, chk_wrap)

            id_item = QTableWidgetItem(str(pid))
            id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            title_item = QTableWidgetItem(str(prod.get("title") or ""))
            slot_count = len(self._slot_records.get(pid) or {})
            slots_item = QTableWidgetItem(str(slot_count))
            slots_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.products_table.setItem(row, 1, id_item)
            self.products_table.setItem(row, 2, title_item)
            self.products_table.setItem(row, 3, slots_item)
        self._rebuilding_products = False

    def _refresh_slots_table(self) -> None:
        prev = self._selected_slot_key()
        if prev is not None:
            self._slot_selection = prev

        rows = self._slot_stats()
        self.slots_table.setRowCount(len(rows))
        for row, rec in enumerate(rows):
            slot_key = rec["slot_key"]
            ns_item = QTableWidgetItem(str(rec["namespace"]))
            ns_item.setData(Qt.ItemDataRole.UserRole, slot_key)
            key_item = QTableWidgetItem(str(rec["key"]))
            type_item = QTableWidgetItem(str(rec["type"]))
            all_item = QTableWidgetItem(str(int(rec["count_all"])))
            sel_item = QTableWidgetItem(str(int(rec["count_selected"])))
            all_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            sel_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.slots_table.setItem(row, 0, ns_item)
            self.slots_table.setItem(row, 1, key_item)
            self.slots_table.setItem(row, 2, type_item)
            self.slots_table.setItem(row, 3, all_item)
            self.slots_table.setItem(row, 4, sel_item)

        self.slots_table.clearSelection()
        if self._slot_selection is not None:
            for row in range(self.slots_table.rowCount()):
                item = self.slots_table.item(row, 0)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == self._slot_selection:
                    self.slots_table.selectRow(row)
                    break
        if self.slots_table.rowCount() and not self.slots_table.selectionModel().selectedRows():
            self.slots_table.selectRow(0)

    def _refresh_refs_table(self) -> None:
        slot_key = self._selected_slot_key() or self._slot_selection
        rows = self._ref_stats_for_slot(slot_key)
        self.refs_table.setRowCount(len(rows))
        if slot_key is None:
            self.refs_info_label.setText("Select a slot to inspect linked metaobjects.")
        else:
            self.refs_info_label.setText(
                f"Slot: {slot_key[0]}.{slot_key[1]} ({slot_key[2]})"
            )
        for row, rec in enumerate(rows):
            type_item = QTableWidgetItem(str(rec["type"] or ""))
            type_item.setData(Qt.ItemDataRole.UserRole, str(rec["gid"]))
            handle_item = QTableWidgetItem(str(rec["handle"] or ""))
            title_item = QTableWidgetItem(str(rec["title"] or ""))
            gid_item = QTableWidgetItem(str(rec["gid"] or ""))
            all_item = QTableWidgetItem(str(int(rec["count_all"])))
            sel_item = QTableWidgetItem(str(int(rec["count_selected"])))
            all_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            sel_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.refs_table.setItem(row, 0, type_item)
            self.refs_table.setItem(row, 1, handle_item)
            self.refs_table.setItem(row, 2, title_item)
            self.refs_table.setItem(row, 3, gid_item)
            self.refs_table.setItem(row, 4, all_item)
            self.refs_table.setItem(row, 5, sel_item)

    def _on_product_checked(self, pid: int, checked: bool) -> None:
        if self._rebuilding_products:
            return
        if checked:
            self.selected_product_ids.add(int(pid))
        else:
            self.selected_product_ids.discard(int(pid))
        self._refresh_summary()
        self._refresh_slots_table()
        self._refresh_refs_table()

    def _on_slot_selection_changed(self) -> None:
        self._slot_selection = self._selected_slot_key()
        self._refresh_refs_table()

    def _select_all_products(self) -> None:
        self.selected_product_ids = set(self._product_order)
        self._refresh_all()

    def _clear_selected_products(self) -> None:
        self.selected_product_ids.clear()
        self._refresh_all()

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _slot_form_data(self) -> Tuple[str, str, str] | None:
        ns = str(self.slot_ns_edit.text() or "").strip()
        key = str(self.slot_key_edit.text() or "").strip()
        mtype = str(self.slot_type_combo.currentText() or "").strip().lower()
        if not ns or not key or not mtype:
            return None
        return ns, key, mtype

    def _create_slot_for_scope(self, product_ids: Set[int], label: str) -> None:
        slot = self._slot_form_data()
        if slot is None:
            self._set_status("Vul namespace, key en type in voor de nieuwe slot.")
            return
        if not product_ids:
            self._set_status("Geen producten in deze scope.")
            return

        ns, key, mtype = slot
        skipped_conflict = 0
        changed = 0
        try:
            self.db.conn.execute("BEGIN")
            for pid in self._product_order:
                if pid not in product_ids:
                    continue
                existing = None
                for slot_key, rec in self._slot_records.get(pid, {}).items():
                    if slot_key[0].lower() == ns.lower() and slot_key[1].lower() == key.lower():
                        existing = rec
                        break
                if existing is not None:
                    existing_type = str(existing.get("type") or "").strip().lower()
                    if existing_type != mtype:
                        skipped_conflict += 1
                    continue
                value = "[]" if mtype == "list.metaobject_reference" else ""
                self.db.upsert_product_metafield_value(
                    pid,
                    namespace=ns,
                    key=key,
                    mtype=mtype,
                    value=value,
                    raw_json={"namespace": ns, "key": key, "type": mtype, "value": value},
                    commit=False,
                )
                self.db.mark_product_changed_column(pid, "metafields", commit=False)
                changed += 1
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Create slot", str(e))
            return

        if changed:
            self._reload_products_and_indexes(product_ids)
        self.slot_ns_edit.setText(ns)
        self.slot_key_edit.setText(key)
        self._slot_selection = (ns, key, mtype)
        self._refresh_all()
        msg = f"{changed} product(en) aangepast: {label}."
        if skipped_conflict:
            msg += f" {skipped_conflict} overgeslagen door typeconflict."
        self._set_status(msg)

    def _pick_metaobject_gids(self, *, allow_multi: bool) -> List[str]:
        dlg = _MetaobjectPickerDialog(self.db, multi=allow_multi, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return []
        return dlg.selected_gids()

    def _link_metaobjects_for_scope(self, product_ids: Set[int], label: str) -> None:
        slot_key = self._selected_slot_key() or self._slot_selection
        if slot_key is None:
            self._set_status("Selecteer eerst een slot.")
            return
        if not product_ids:
            self._set_status("Geen producten in deze scope.")
            return

        allow_multi = slot_key[2] == "list.metaobject_reference"
        gids = self._pick_metaobject_gids(allow_multi=allow_multi)
        if not gids:
            return

        changed = 0
        skipped_conflict = 0
        ns, key, mtype = slot_key

        try:
            self.db.conn.execute("BEGIN")
            for pid in self._product_order:
                if pid not in product_ids:
                    continue
                slot = self._slot_records.get(pid, {}).get(slot_key)
                has_conflict = False
                if slot is None:
                    for existing_key, rec in self._slot_records.get(pid, {}).items():
                        if existing_key[0].lower() == ns.lower() and existing_key[1].lower() == key.lower():
                            skipped_conflict += 1
                            has_conflict = True
                            break
                if has_conflict:
                    continue
                if slot is None:
                    current_value = "[]" if mtype == "list.metaobject_reference" else ""
                    current_gids: List[str] = []
                else:
                    current_value = str(slot.get("value") or "")
                    current_gids = list(slot.get("gids") or [])

                if mtype == "list.metaobject_reference":
                    merged: List[str] = []
                    seen: Set[str] = set()
                    for gid in current_gids + gids:
                        if gid in seen:
                            continue
                        seen.add(gid)
                        merged.append(gid)
                    new_value = json.dumps(merged, ensure_ascii=False)
                else:
                    new_value = gids[0]

                if str(new_value) == str(current_value):
                    continue

                self.db.upsert_product_metafield_value(
                    pid,
                    namespace=ns,
                    key=key,
                    mtype=mtype,
                    value=new_value,
                    raw_json={"namespace": ns, "key": key, "type": mtype, "value": new_value},
                    commit=False,
                )
                self.db.mark_product_changed_column(pid, "metafields", commit=False)
                changed += 1
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Link metaobject(s)", str(e))
            return

        if changed:
            self._reload_products_and_indexes(product_ids)
        self._refresh_all()
        msg = f"{changed} product(en) aangepast: {label}."
        if skipped_conflict:
            msg += f" {skipped_conflict} overgeslagen door typeconflict."
        self._set_status(msg)

    def _unlink_metaobjects_for_scope(self, product_ids: Set[int], label: str) -> None:
        slot_key = self._selected_slot_key() or self._slot_selection
        if slot_key is None:
            self._set_status("Selecteer eerst een slot.")
            return
        gids = self._selected_ref_gids()
        if not gids:
            self._set_status("Selecteer eerst één of meer gekoppelde metaobjects.")
            return
        if not product_ids:
            self._set_status("Geen producten in deze scope.")
            return

        target = set(gids)
        changed = 0
        ns, key, mtype = slot_key

        try:
            self.db.conn.execute("BEGIN")
            for pid in self._product_order:
                if pid not in product_ids:
                    continue
                slot = self._slot_records.get(pid, {}).get(slot_key)
                if slot is None:
                    continue
                current_value = str(slot.get("value") or "")
                current_gids = list(slot.get("gids") or [])
                if not current_gids:
                    continue

                if mtype == "list.metaobject_reference":
                    remaining = [gid for gid in current_gids if gid not in target]
                    new_value = json.dumps(remaining, ensure_ascii=False)
                else:
                    if current_gids[0] not in target:
                        continue
                    new_value = ""

                if str(new_value) == str(current_value):
                    continue

                self.db.upsert_product_metafield_value(
                    pid,
                    namespace=ns,
                    key=key,
                    mtype=mtype,
                    value=new_value,
                    raw_json={"namespace": ns, "key": key, "type": mtype, "value": new_value},
                    commit=False,
                )
                self.db.mark_product_changed_column(pid, "metafields", commit=False)
                changed += 1
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Unlink metaobject(s)", str(e))
            return

        if changed:
            self._reload_products_and_indexes(product_ids)
        self._refresh_all()
        self._set_status(f"{changed} product(en) aangepast: {label}.")

    def _reload_products_and_indexes(self, product_ids: Set[int]) -> None:
        for pid in sorted(product_ids):
            try:
                self.db.rebuild_metaobject_reference_index_for_product(int(pid))
            except Exception:
                pass
        self._load_products_and_slots()
