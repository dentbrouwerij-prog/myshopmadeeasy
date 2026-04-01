from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView
)

from myshopmadeeasy.db.products_repo import ProductDatabase


class ProductPickerDialog(QDialog):
    """
    DB-wide product picker with search.
    Returns selected product_id (int) for single-select, or lists for multi-select.
    """

    def __init__(
        self,
        db: ProductDatabase,
        parent=None,
        *,
        multi_select: bool = False,
        select_button_label: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.multi_select = bool(multi_select)
        self.selected_product_id: Optional[int] = None
        self._selected_product_ids: List[int] = []
        self._selected_product_gids: List[str] = []
        self._rows: List[Dict[str, Any]] = []

        self.setWindowTitle("Select products" if self.multi_select else "Select source product")
        self.resize(820, 520)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        top = QHBoxLayout()
        top.addWidget(QLabel("Search:"))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter by id, title, vendor, status…")
        top.addWidget(self.search, 1)
        self.btn_clear = QPushButton("Clear")
        top.addWidget(self.btn_clear)
        outer.addLayout(top)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["ID", "Title", "Vendor", "Status", "#Options", "#Variants"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
            if self.multi_select
            else QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)

        outer.addWidget(self.table, 1)

        self._selected_label: QLabel | None = None
        if self.multi_select:
            self._selected_label = QLabel("Selected: 0")
            outer.addWidget(self._selected_label)

        btns = QHBoxLayout()
        btns.addStretch(1)
        if select_button_label is None:
            select_button_label = "Add selected" if self.multi_select else "Select"
        self.btn_select = QPushButton(select_button_label)
        self.btn_cancel = QPushButton("Cancel")
        btns.addWidget(self.btn_select)
        btns.addWidget(self.btn_cancel)
        outer.addLayout(btns)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_select.clicked.connect(self._accept_selected)
        self.table.cellDoubleClicked.connect(lambda *_: self._accept_selected())
        if self.multi_select and self.table.selectionModel():
            self.table.selectionModel().selectionChanged.connect(lambda *_: self._update_selected_label())

        self.btn_clear.clicked.connect(lambda: self.search.setText(""))

        # debounce search to avoid spamming queries
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(150)
        self.search.textChanged.connect(lambda *_: self._debounce.start())
        self._debounce.timeout.connect(self.reload)

        self.reload()
        self._update_selected_label()

    def _accept_selected(self) -> None:
        self._selected_product_ids = []
        self._selected_product_gids = []

        if self.multi_select:
            sel = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
            seen_ids = set()
            seen_gids = set()
            for idx in sel:
                row = idx.row()
                if row < 0 or row >= len(self._rows):
                    continue
                rec = self._rows[row]
                pid = rec.get("id")
                gid = rec.get("shopify_gid")
                if pid is not None:
                    try:
                        pid_i = int(pid)
                        if pid_i not in seen_ids:
                            self._selected_product_ids.append(pid_i)
                            seen_ids.add(pid_i)
                    except Exception:
                        pass
                if gid:
                    sgid = str(gid)
                    if sgid not in seen_gids:
                        self._selected_product_gids.append(sgid)
                        seen_gids.add(sgid)

            if not self._selected_product_ids and not self._selected_product_gids:
                return
        else:
            row = self.table.currentRow()
            if row < 0 or row >= len(self._rows):
                return
            rec = self._rows[row]
            try:
                self.selected_product_id = int(rec.get("id"))
            except Exception:
                self.selected_product_id = None
            if self.selected_product_id is None:
                return
            gid = rec.get("shopify_gid")
            if gid:
                self._selected_product_gids = [str(gid)]

        self.accept()

    def reload(self) -> None:
        needle = (self.search.text() or "").strip()
        rows = self._query_products(needle)
        self._rows = list(rows)

        self.table.setRowCount(0)
        for rec in rows:
            r = self.table.rowCount()
            self.table.insertRow(r)
            self.table.setItem(r, 0, QTableWidgetItem(str(rec["id"])))
            self.table.setItem(r, 1, QTableWidgetItem(rec.get("title", "")))
            self.table.setItem(r, 2, QTableWidgetItem(rec.get("vendor", "")))
            self.table.setItem(r, 3, QTableWidgetItem(rec.get("status", "")))
            self.table.setItem(r, 4, QTableWidgetItem(str(rec.get("options_count", 0))))
            self.table.setItem(r, 5, QTableWidgetItem(str(rec.get("variants_count", 0))))
        self._update_selected_label()

    def _dedupe_preserve_order(self, items: List[Any]) -> List[Any]:
        seen = set()
        out = []
        for item in items:
            if item in seen:
                continue
            seen.add(item)
            out.append(item)
        return out

    def _update_selected_label(self) -> None:
        if not self._selected_label:
            return
        count = len(self.table.selectionModel().selectedRows()) if self.table.selectionModel() else 0
        self._selected_label.setText(f"Selected: {count}")

    def selected_product_ids(self) -> List[int]:
        if self.multi_select:
            return self._dedupe_preserve_order(list(self._selected_product_ids))
        if self.selected_product_id is None:
            return []
        return [int(self.selected_product_id)]

    def selected_product_gids(self) -> List[str]:
        return self._dedupe_preserve_order(list(self._selected_product_gids))

    def _query_products(self, needle: str) -> List[Dict[str, Any]]:
        # Keep it fast and robust: simple LIKE search on a few columns.
        # Also safe when needle is empty (top recent IDs).
        params: Tuple[Any, ...] = ()
        where = ""
        if needle:
            like = f"%{needle}%"
            where = (
                "WHERE CAST(p.id AS TEXT) LIKE ? "
                "   OR COALESCE(p.title,'') LIKE ? "
                "   OR COALESCE(p.vendor,'') LIKE ? "
                "   OR COALESCE(p.status,'') LIKE ?"
            )
            params = (like, like, like, like)

        sql = f"""
        SELECT
          p.id,
          p.shopify_gid,
          COALESCE(p.title,'')  AS title,
          COALESCE(p.vendor,'') AS vendor,
          COALESCE(p.status,'') AS status,
          (CASE WHEN p.option1_name IS NOT NULL THEN 1 ELSE 0 END +
           CASE WHEN p.option2_name IS NOT NULL THEN 1 ELSE 0 END +
           CASE WHEN p.option3_name IS NOT NULL THEN 1 ELSE 0 END) AS options_count,
          COALESCE(v.cnt, 0) AS variants_count
        FROM products p
        LEFT JOIN (
          SELECT product_id, COUNT(*) AS cnt
          FROM product_variants
          GROUP BY product_id
        ) v ON v.product_id = p.id
        {where}
        ORDER BY p.id DESC
        LIMIT 500
        """
        try:
            cur = self.db.conn.execute(sql, params)
            cols = [d[0] for d in (cur.description or [])]
            out: List[Dict[str, Any]] = []
            for row in cur.fetchall():
                out.append({cols[i]: row[i] for i in range(len(cols))})
            return out
        except Exception:
            return []
