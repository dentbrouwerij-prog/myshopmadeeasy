from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QInputDialog,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProductMetaobjectsDialog(QDialog):
    def __init__(self, db: ProductDatabase, product_id: int, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.product_id = int(product_id)

        self.setWindowTitle("Metaobjects for product")
        self.resize(980, 640)

        outer = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Search:"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by type, handle, gid, or metafield...")
        top.addWidget(self.search, 1)
        self.btn_refresh = QPushButton("Refresh")
        top.addWidget(self.btn_refresh)
        outer.addLayout(top)

        self.info_label = QLabel("")
        self.info_label.setStyleSheet("color: #666;")
        outer.addWidget(self.info_label)

        body = QHBoxLayout()

        self.list_table = QTableWidget(0, 5)
        self.list_table.setHorizontalHeaderLabels(["Type", "Handle", "Metafield", "Pos", "GID"])
        self.list_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.list_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.list_table.horizontalHeader().setStretchLastSection(True)
        body.addWidget(self.list_table, 2)

        right = QVBoxLayout()

        right.addWidget(QLabel("Fields"))
        self.fields_note = QLabel("No cached fields.")
        self.fields_note.setStyleSheet("color: #666;")
        right.addWidget(self.fields_note)
        self.fields_table = QTableWidget(0, 2)
        self.fields_table.setHorizontalHeaderLabels(["Key", "Value"])
        self.fields_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.fields_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.fields_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.fields_table.horizontalHeader().setStretchLastSection(True)
        right.addWidget(self.fields_table, 1)

        self.used_by_label = QLabel("Used by: -")
        right.addWidget(self.used_by_label)

        body.addLayout(right, 2)
        outer.addLayout(body, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_link = QPushButton("Link...")
        self.btn_unlink = QPushButton("Unlink")
        self.btn_close = QPushButton("Close")
        bottom.addWidget(self.btn_link)
        bottom.addWidget(self.btn_unlink)
        bottom.addWidget(self.btn_close)
        outer.addLayout(bottom)

        self.btn_close.clicked.connect(self.accept)
        self.btn_refresh.clicked.connect(self._on_refresh)
        self.btn_link.clicked.connect(self._on_link)
        self.btn_unlink.clicked.connect(self._on_unlink)
        self.search.textChanged.connect(self._apply_filter)
        self.list_table.itemSelectionChanged.connect(self._on_select)

        self._tables_ok = self._check_tables()
        if not self._tables_ok:
            self.btn_link.setEnabled(False)
            self.btn_unlink.setEnabled(False)
            self.btn_refresh.setEnabled(False)
            self.info_label.setText("Metaobject index not available.")
        else:
            self._load_rows()

    def _check_tables(self) -> bool:
        try:
            row1 = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metaobject_references' LIMIT 1"
            ).fetchone()
            row2 = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metaobjects' LIMIT 1"
            ).fetchone()
            row3 = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='product_metafields' LIMIT 1"
            ).fetchone()
            return bool(row1 and row2 and row3)
        except Exception:
            return False

    def _load_rows(self) -> None:
        self.list_table.setRowCount(0)
        self.info_label.setText("")

        refs = self.db.conn.execute(
            """
            SELECT metaobject_gid, namespace, key, is_list, position, id
            FROM metaobject_references
            WHERE owner_type='product' AND owner_local_id=?
            ORDER BY namespace, key, COALESCE(position, 999999), id
            """,
            (self.product_id,),
        ).fetchall()

        if not refs:
            self.info_label.setText("No metaobjects referenced by this product.")
            self.fields_table.setRowCount(0)
            self.used_by_label.setText("Used by: -")
            return

        gids = [str(r[0] or "") for r in refs if r and r[0]]
        meta_map: Dict[str, Dict[str, Any]] = {}
        if gids:
            for chunk in self._chunks(gids, 900):
                q = f"SELECT shopify_gid, type, handle FROM metaobjects WHERE shopify_gid IN ({','.join('?' for _ in chunk)})"
                for row in self.db.conn.execute(q, tuple(chunk)):
                    gid = str(row[0] or "")
                    meta_map[gid] = {"type": row[1], "handle": row[2]}

        for r in refs:
            gid = str(r[0] or "")
            ns = str(r[1] or "")
            key = str(r[2] or "")
            is_list = int(r[3] or 0)
            pos = r[4]

            meta = meta_map.get(gid, {})
            typ = str(meta.get("type") or "")
            handle = str(meta.get("handle") or "")
            mf_label = f"{ns}.{key}".strip(".")
            pos_label = "" if (pos is None or not is_list) else str(pos)

            row_idx = self.list_table.rowCount()
            self.list_table.insertRow(row_idx)
            self.list_table.setItem(row_idx, 0, QTableWidgetItem(typ))
            self.list_table.setItem(row_idx, 1, QTableWidgetItem(handle))
            self.list_table.setItem(row_idx, 2, QTableWidgetItem(mf_label))
            self.list_table.setItem(row_idx, 3, QTableWidgetItem(pos_label))
            gid_item = QTableWidgetItem(gid)
            gid_item.setData(
                Qt.ItemDataRole.UserRole,
                {
                    "gid": gid,
                    "namespace": ns,
                    "key": key,
                    "is_list": is_list,
                    "position": pos,
                },
            )
            self.list_table.setItem(row_idx, 4, gid_item)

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
            for c in range(self.list_table.columnCount()):
                item = self.list_table.item(r, c)
                if item:
                    parts.append(item.text().lower())
            match = any(q in p for p in parts)
            self.list_table.setRowHidden(r, not match)

    def _selected_row_data(self) -> Optional[Dict[str, Any]]:
        items = self.list_table.selectedItems()
        if not items:
            return None
        row = items[0].row()
        item = self.list_table.item(row, 4)
        if not item:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _on_select(self) -> None:
        data = self._selected_row_data()
        if not data:
            self.fields_table.setRowCount(0)
            self.used_by_label.setText("Used by: -")
            return
        gid = str(data.get("gid") or "")
        if not gid:
            return

        self._render_fields_for_gid(gid)
        try:
            row = self.db.conn.execute(
                "SELECT COUNT(*) FROM metaobject_references WHERE metaobject_gid=?",
                (gid,),
            ).fetchone()
            cnt = int(row[0] or 0) if row else 0
        except Exception:
            cnt = 0
        self.used_by_label.setText(f"Used by: {cnt}")

    def _render_fields_for_gid(self, gid: str) -> None:
        self.fields_table.setRowCount(0)
        self.fields_note.setText("No cached fields.")
        try:
            row = self.db.conn.execute(
                "SELECT fields_json FROM metaobjects WHERE shopify_gid=? LIMIT 1",
                (gid,),
            ).fetchone()
            raw = str(row[0] or "") if row else ""
        except Exception:
            raw = ""

        if not raw:
            return

        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None

        if isinstance(parsed, list):
            fields = parsed
        elif isinstance(parsed, dict):
            fields = [{"key": k, "value": v} for k, v in parsed.items()]
        else:
            fields = []

        if not fields:
            return

        self.fields_note.setText("")
        for rec in fields:
            r = self.fields_table.rowCount()
            self.fields_table.insertRow(r)
            self.fields_table.setItem(r, 0, QTableWidgetItem(str(rec.get("key") or "")))
            self.fields_table.setItem(r, 1, QTableWidgetItem(str(rec.get("value") or "")))

    def _on_refresh(self) -> None:
        if not self._tables_ok:
            return
        try:
            self.db.rebuild_metaobject_reference_index_for_product(self.product_id)
        except Exception:
            pass
        self._load_rows()

    def _load_reference_metafields(self) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            """
            SELECT namespace, key, type, value
            FROM product_metafields
            WHERE product_id=?
              AND lower(type) IN ('metaobject_reference','list.metaobject_reference')
            ORDER BY namespace, key
            """,
            (self.product_id,),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                "namespace": str(r[0] or ""),
                "key": str(r[1] or ""),
                "type": str(r[2] or ""),
                "value": r[3],
            })
        return out

    def _load_metaobjects_catalog(self) -> List[Dict[str, Any]]:
        rows = self.db.conn.execute(
            """
            SELECT shopify_gid, type, handle
            FROM metaobjects
            ORDER BY COALESCE(type,''), COALESCE(handle,''), shopify_gid
            """
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            out.append({
                "gid": str(r[0] or ""),
                "type": str(r[1] or ""),
                "handle": str(r[2] or ""),
            })
        return out

    def _on_link(self) -> None:
        if not self._tables_ok:
            return

        metafields = self._load_reference_metafields()
        if not metafields:
            QMessageBox.information(self, "Metaobjects", "This product has no metaobject reference metafields yet.")
            return

        mf_labels = [f"{m['namespace']}.{m['key']} ({m['type']})" for m in metafields]
        choice, ok = QInputDialog.getItem(
            self,
            "Select metafield",
            "Target metafield:",
            mf_labels,
            0,
            False,
        )
        if not ok or not choice:
            return

        idx = mf_labels.index(choice)
        mf = metafields[idx]
        mtype = (mf.get("type") or "").lower()

        catalog = self._load_metaobjects_catalog()
        if not catalog:
            QMessageBox.information(self, "Metaobjects", "No cached metaobjects available.")
            return

        if mtype == "metaobject_reference":
            items = [f"{c['type']} · {c['handle']} · {c['gid']}" for c in catalog]
            sel, ok = QInputDialog.getItem(
                self,
                "Select metaobject",
                "Metaobject:",
                items,
                0,
                False,
            )
            if not ok or not sel:
                return
            sel_idx = items.index(sel)
            gid = catalog[sel_idx]["gid"]
            new_value = gid
        else:
            gids = self._pick_metaobjects_multi(catalog)
            if not gids:
                return
            existing = self._parse_list_value(mf.get("value"))
            merged = []
            seen = set()
            for g in existing + gids:
                if g and g not in seen:
                    seen.add(g)
                    merged.append(g)
            new_value = json.dumps(merged, ensure_ascii=False)

        if self._update_metafield_value(mf, new_value):
            self._on_refresh()
            self._toast(self._link_toast_text(), ms=2000)

    def _on_unlink(self) -> None:
        data = self._selected_row_data()
        if not data:
            QMessageBox.information(self, "Metaobjects", "Select a metaobject reference to unlink.")
            return

        ns = str(data.get("namespace") or "")
        key = str(data.get("key") or "")
        gid = str(data.get("gid") or "")
        is_list = int(data.get("is_list") or 0)

        if not ns or not key:
            return

        confirm = QMessageBox.question(
            self,
            "Unlink metaobject",
            "This will change product metafields (DB-first). Proceed?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return

        row = self.db.conn.execute(
            "SELECT type, value FROM product_metafields WHERE product_id=? AND namespace=? AND key=? LIMIT 1",
            (self.product_id, ns, key),
        ).fetchone()
        if not row:
            return
        mtype = str(row[0] or "").lower()
        value = row[1]

        if is_list or mtype == "list.metaobject_reference":
            cur_list = self._parse_list_value(value)
            new_list = [g for g in cur_list if g != gid]
            new_value = json.dumps(new_list, ensure_ascii=False)
        else:
            new_value = ""

        mf = {"namespace": ns, "key": key, "type": mtype, "value": value}
        if self._update_metafield_value(mf, new_value):
            self._on_refresh()
            self._toast(self._unlink_toast_text(), ms=2000)

    def _update_metafield_value(self, mf: Dict[str, Any], new_value: str) -> bool:
        ns = str(mf.get("namespace") or "")
        key = str(mf.get("key") or "")
        if not ns or not key:
            return False

        ts = _utc_now()
        try:
            self.db.conn.execute(
                """
                UPDATE product_metafields
                SET value=?, changed=1, changed_columns='value', updated_at=?
                WHERE product_id=? AND namespace=? AND key=?
                """,
                (new_value, ts, self.product_id, ns, key),
            )
            self._mark_product_changed("metafields")
            self.db.conn.commit()
            return True
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            return False

    def _mark_product_changed(self, col: str) -> None:
        col = (col or "").strip()
        if not col:
            return
        try:
            row = self.db.conn.execute(
                "SELECT changed_columns FROM products WHERE id=? LIMIT 1",
                (self.product_id,),
            ).fetchone()
            prev = str(row[0] or "") if row else ""
            cols = [c.strip() for c in prev.split(",") if c.strip()]
            lc = {c.lower() for c in cols}
            if col.lower() not in lc:
                cols.append(col)
            new_cols = ",".join(cols)
            self.db.conn.execute(
                "UPDATE products SET changed=1, changed_columns=?, updated_at=? WHERE id=?",
                (new_cols, _utc_now(), self.product_id),
            )
        except Exception:
            pass

    def _parse_list_value(self, value: Any) -> List[str]:
        raw = str(value or "").strip()
        if not raw:
            return []
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x).strip()]
            except Exception:
                pass
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts

    def _pick_metaobjects_multi(self, catalog: List[Dict[str, Any]]) -> List[str]:
        dlg = QDialog(self)
        dlg.setWindowTitle("Select metaobjects")
        dlg.resize(520, 420)

        layout = QVBoxLayout(dlg)
        layout.addWidget(QLabel("Select one or more metaobjects:"))

        lst = QListWidget()
        lst.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        items: List[QListWidgetItem] = []
        for c in catalog:
            label = f"{c['type']} · {c['handle']} · {c['gid']}"
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.UserRole, c["gid"])
            lst.addItem(it)
            items.append(it)
        layout.addWidget(lst, 1)

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_ok = QPushButton("OK")
        btn_cancel = QPushButton("Cancel")
        btns.addWidget(btn_ok)
        btns.addWidget(btn_cancel)
        layout.addLayout(btns)

        btn_ok.clicked.connect(dlg.accept)
        btn_cancel.clicked.connect(dlg.reject)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return []

        gids: List[str] = []
        for it in lst.selectedItems():
            gid = it.data(Qt.ItemDataRole.UserRole)
            if gid:
                gids.append(str(gid))
        return gids

    @staticmethod
    def _chunks(lst: List[str], size: int) -> List[List[str]]:
        return [lst[i:i + size] for i in range(0, len(lst), size)]

    def _refs_count(self) -> Optional[int]:
        try:
            row = self.db.conn.execute(
                "SELECT COUNT(*) FROM metaobject_references WHERE owner_type='product' AND owner_local_id=?",
                (self.product_id,),
            ).fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:
            return None

    def _link_toast_text(self) -> str:
        base = "Linked metaobject(s). Metafield updated and references rebuilt."
        cnt = self._refs_count()
        if cnt is None:
            return base
        return f"{base} Refs now: {cnt}"

    def _unlink_toast_text(self) -> str:
        base = "Unlinked metaobject. Metafield updated and references rebuilt."
        cnt = self._refs_count()
        if cnt is None:
            return base
        return f"{base} Refs now: {cnt}"

    def _toast(self, text: str, ms: int = 1600) -> None:
        toast = QLabel(text, self)
        toast.setStyleSheet(
            "QLabel { background: rgba(30,30,30,200); color: white; padding: 6px 10px; border-radius: 6px; }"
        )
        toast.adjustSize()
        toast.move(12, 12)
        toast.show()
        QTimer.singleShot(ms, toast.hide)
        QTimer.singleShot(ms, toast.deleteLater)
