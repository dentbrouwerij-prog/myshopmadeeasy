from __future__ import annotations

from typing import List, Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


class MetafieldsExplorerDialog(QDialog):
    _limit = 200

    def __init__(self, db: ProductDatabase, parent=None) -> None:
        super().__init__(parent)
        self.db = db

        self.setWindowTitle("Metafields Explorer")
        self.resize(1100, 650)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        filters = QHBoxLayout()
        self.scope_combo = QComboBox()
        self.scope_combo.addItems(["Products", "Collections"])
        filters.addWidget(self.scope_combo)

        self.namespace_filter = QLineEdit()
        self.namespace_filter.setPlaceholderText("Namespace contains")
        filters.addWidget(self.namespace_filter, 1)

        self.key_filter = QLineEdit()
        self.key_filter.setPlaceholderText("Key contains")
        filters.addWidget(self.key_filter, 1)

        self.type_filter = QLineEdit()
        self.type_filter.setPlaceholderText("Type contains")
        filters.addWidget(self.type_filter, 1)

        self.value_filter = QLineEdit()
        self.value_filter.setPlaceholderText("Value contains")
        filters.addWidget(self.value_filter, 1)

        self.btn_search = QPushButton("Search")
        self.btn_reset = QPushButton("Reset")
        filters.addWidget(self.btn_search)
        filters.addWidget(self.btn_reset)
        outer.addLayout(filters)

        self.table_stack = QStackedWidget()
        outer.addWidget(self.table_stack, 1)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            ["owner_id", "owner_title", "namespace", "key", "type", "value_preview"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)

        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)

        self.table_stack.addWidget(self.table)

        self.empty_label = QLabel("")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table_stack.addWidget(self.empty_label)

        footer = QHBoxLayout()
        self.footer_label = QLabel("Showing 0 rows (max 200)")
        footer.addWidget(self.footer_label)
        footer.addStretch(1)
        self.btn_close = QPushButton("Close")
        footer.addWidget(self.btn_close)
        outer.addLayout(footer)

        self.btn_close.clicked.connect(self.accept)
        self.btn_search.clicked.connect(self.search)
        self.btn_reset.clicked.connect(self.reset)
        self.scope_combo.currentIndexChanged.connect(self.search)

        self.namespace_filter.returnPressed.connect(self.search)
        self.key_filter.returnPressed.connect(self.search)
        self.type_filter.returnPressed.connect(self.search)
        self.value_filter.returnPressed.connect(self.search)

        self.search()

    def reset(self) -> None:
        self.scope_combo.setCurrentIndex(0)
        self.namespace_filter.clear()
        self.key_filter.clear()
        self.type_filter.clear()
        self.value_filter.clear()
        self.search()

    def search(self) -> None:
        scope = self.scope_combo.currentText()
        if scope == "Collections":
            self._load_collections()
        else:
            self._load_products()

    def _load_products(self) -> None:
        table_name = "product_metafields"
        if not self._table_exists(table_name):
            self._show_empty_message("This database has no product_metafields table.")
            return

        join_clause = ""
        owner_title_expr = "NULL"
        if self._table_exists("products"):
            join_clause = "LEFT JOIN products p ON p.id = pm.product_id"
            owner_title_expr = "p.title"

        sql, params = self._build_query(
            table_name=table_name,
            alias="pm",
            owner_id_col="pm.product_id",
            owner_title_expr=owner_title_expr,
            join_clause=join_clause,
        )
        self._run_query(sql, params)

    def _load_collections(self) -> None:
        table_name = "collection_metafields"
        if not self._table_exists(table_name):
            self._show_empty_message("This database has no collection_metafields table.")
            return

        join_clause = ""
        owner_title_expr = "NULL"
        if self._table_exists("collections"):
            join_clause = "LEFT JOIN collections c ON c.id = cm.collection_id"
            owner_title_expr = "c.title"

        sql, params = self._build_query(
            table_name=table_name,
            alias="cm",
            owner_id_col="cm.collection_id",
            owner_title_expr=owner_title_expr,
            join_clause=join_clause,
        )
        self._run_query(sql, params)

    def _build_query(
        self,
        *,
        table_name: str,
        alias: str,
        owner_id_col: str,
        owner_title_expr: str,
        join_clause: str,
    ) -> tuple[str, list[str]]:
        conditions: List[str] = []
        params: List[str] = []

        namespace_text = (self.namespace_filter.text() or "").strip()
        key_text = (self.key_filter.text() or "").strip()
        type_text = (self.type_filter.text() or "").strip()
        value_text = (self.value_filter.text() or "").strip()

        if namespace_text:
            conditions.append(f"lower({alias}.namespace) LIKE '%' || lower(?) || '%'")
            params.append(namespace_text)
        if key_text:
            conditions.append(f"lower({alias}.\"key\") LIKE '%' || lower(?) || '%'")
            params.append(key_text)
        if type_text:
            conditions.append(f"lower({alias}.type) LIKE '%' || lower(?) || '%'")
            params.append(type_text)
        if value_text:
            conditions.append(f"lower({alias}.value) LIKE '%' || lower(?) || '%'")
            params.append(value_text)

        where_sql = ""
        if conditions:
            where_sql = "WHERE " + " AND ".join(conditions)

        join_sql = f" {join_clause}" if join_clause else ""

        sql = (
            f"SELECT {owner_id_col}, {owner_title_expr}, {alias}.namespace, {alias}.\"key\", "
            f"{alias}.type, substr({alias}.value, 1, 120) "
            f"FROM {table_name} {alias}{join_sql} "
            f"{where_sql} "
            f"ORDER BY {alias}.namespace, {alias}.\"key\" "
            f"LIMIT {self._limit};"
        )
        return sql, params

    def _run_query(self, sql: str, params: Sequence[str]) -> None:
        try:
            cur = self.db.conn.execute(sql, params)
            rows = cur.fetchall()
        except Exception as e:
            QMessageBox.warning(self, "Metafields Explorer", str(e))
            self._show_empty_message("No results.")
            return

        if not rows:
            self._show_empty_message("No results.")
            return

        self.table.setRowCount(0)
        for row in rows:
            r = self.table.rowCount()
            self.table.insertRow(r)
            for c, value in enumerate(row):
                item = self._make_item("" if value is None else str(value))
                self.table.setItem(r, c, item)

        self.footer_label.setText(f"Showing {len(rows)} rows (max 200)")
        self.table_stack.setCurrentWidget(self.table)

    def _show_empty_message(self, message: str) -> None:
        self.table.setRowCount(0)
        self.empty_label.setText(message)
        self.footer_label.setText("Showing 0 rows (max 200)")
        self.table_stack.setCurrentWidget(self.empty_label)

    def _table_exists(self, name: str) -> bool:
        try:
            row = self.db.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (name,),
            ).fetchone()
            return bool(row)
        except Exception:
            return False

    @staticmethod
    def _make_item(text: str) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
        return item
