from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from typing import List, Optional, Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QMenu,
    QSplitter,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.settings_store import app_settings


@dataclass
class DbObject:
    obj_type: str
    name: str
    sql: Optional[str]
    rows: str


class DatabaseExplorerDialog(QDialog):
    _preview_limit = 50
    _count_timeout_s = 0.4
    _count_progress_steps = 10000
    _recent_sql_samples_key = "db_explorer/recent_sql_samples"
    _recent_sql_samples_limit = 20

    def __init__(
        self,
        db: ProductDatabase,
        parent=None,
        *,
        initial_table: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self._initial_table = str(initial_table or "").strip()
        self._objects: List[DbObject] = []
        self._filtered: List[DbObject] = []
        self._sql_write_confirmed = False
        self._current_preview_name = ""
        self._current_preview_type = ""
        self._preview_offset = 0
        self._preview_has_more = False
        self._preview_last_row_count = 0

        self.setWindowTitle("Database Explorer")
        self.resize(1000, 620)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        top = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search tables/views…")
        self.btn_refresh = QPushButton("Refresh")
        top.addWidget(self.search, 1)
        top.addWidget(self.btn_refresh)
        outer.addLayout(top)

        splitter = QSplitter()
        outer.addWidget(splitter, 1)

        self.objects_table = QTableWidget(0, 3)
        self.objects_table.setHorizontalHeaderLabels(["Type", "Name", "Rows"])
        self.objects_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.objects_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.objects_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.objects_table.verticalHeader().setVisible(False)

        hdr = self.objects_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)

        splitter.addWidget(self.objects_table)

        right = QTabWidget()
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 5)

        schema_tab = QWidget()
        schema_layout = QVBoxLayout(schema_tab)
        schema_layout.setContentsMargins(0, 0, 0, 0)
        self.schema_text = QTextEdit()
        self.schema_text.setReadOnly(True)
        self.schema_text.setAcceptRichText(False)
        schema_layout.addWidget(self.schema_text, 1)
        right.addTab(schema_tab, "Schema")

        preview_tab = QWidget()
        preview_layout = QVBoxLayout(preview_tab)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(8)

        preview_controls = QHBoxLayout()
        self.btn_preview_prev = QPushButton("Previous")
        self.btn_preview_next = QPushButton("Next")
        self.spin_preview_page_size = QSpinBox()
        self.spin_preview_page_size.setRange(10, 1000)
        self.spin_preview_page_size.setValue(self._preview_limit)
        self.spin_preview_page_size.setSuffix(" rows")
        self.lbl_preview_page_size = QLabel("Page size")
        self.preview_status = QLabel("—")

        preview_controls.addWidget(self.btn_preview_prev)
        preview_controls.addWidget(self.btn_preview_next)
        preview_controls.addSpacing(8)
        preview_controls.addWidget(self.lbl_preview_page_size)
        preview_controls.addWidget(self.spin_preview_page_size)
        preview_controls.addStretch(1)
        preview_controls.addWidget(self.preview_status)
        preview_layout.addLayout(preview_controls)

        self.preview_stack = QStackedWidget()
        preview_layout.addWidget(self.preview_stack, 1)

        self.preview_table = QTableWidget(0, 0)
        self.preview_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preview_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preview_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.preview_table.verticalHeader().setVisible(False)

        self.preview_error = QTextEdit()
        self.preview_error.setReadOnly(True)
        self.preview_error.setAcceptRichText(False)

        self.preview_stack.addWidget(self.preview_table)
        self.preview_stack.addWidget(self.preview_error)
        right.addTab(preview_tab, "Preview")
        self._build_sql_tab(right)

        self.btn_refresh.clicked.connect(self.reload)
        self.search.textChanged.connect(self._apply_filter)
        self.objects_table.currentCellChanged.connect(self._on_row_selected)
        self.btn_preview_prev.clicked.connect(self._preview_prev_page)
        self.btn_preview_next.clicked.connect(self._preview_next_page)
        self.spin_preview_page_size.valueChanged.connect(self._on_preview_page_size_changed)

        self.reload()

    def reload(self) -> None:
        selected_name = None
        row = self.objects_table.currentRow()
        if 0 <= row < len(self._filtered):
            selected_name = self._filtered[row].name
        if not selected_name and self._initial_table:
            selected_name = self._initial_table

        self._objects = self._load_objects()
        self._apply_filter()

        if selected_name:
            self._select_by_name(selected_name)
        else:
            self._select_first()
        self._initial_table = ""

    def focus_table(self, name: str) -> None:
        table = str(name or "").strip()
        if not table:
            return
        self._select_by_name(table)

    def _load_objects(self) -> List[DbObject]:
        sql = (
            "SELECT type, name, sql "
            "FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' "
            "ORDER BY type, name;"
        )
        try:
            rows = self.db.conn.execute(sql).fetchall()
        except Exception as e:
            QMessageBox.warning(
                self,
                "Database Explorer",
                f"Could not load database objects.\n\n{e}",
            )
            return []

        objects: List[DbObject] = []
        for row in rows:
            obj_type = str(row[0] or "")
            name = str(row[1] or "")
            sql_text = row[2] if row[2] is not None else None
            if obj_type == "table":
                rows_text = self._safe_count(name)
            else:
                rows_text = "—"
            objects.append(DbObject(obj_type=obj_type, name=name, sql=sql_text, rows=rows_text))
        return objects

    def _apply_filter(self) -> None:
        needle = (self.search.text() or "").strip().lower()
        if needle:
            self._filtered = [obj for obj in self._objects if needle in obj.name.lower()]
        else:
            self._filtered = list(self._objects)

        self.objects_table.setRowCount(0)
        for obj in self._filtered:
            r = self.objects_table.rowCount()
            self.objects_table.insertRow(r)
            self.objects_table.setItem(r, 0, self._make_item(obj.obj_type))
            self.objects_table.setItem(r, 1, self._make_item(obj.name))
            rows_item = self._make_item(obj.rows)
            rows_item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            self.objects_table.setItem(r, 2, rows_item)

        self._select_first()

    def _select_by_name(self, name: str) -> None:
        for i, obj in enumerate(self._filtered):
            if obj.name == name:
                self.objects_table.setCurrentCell(i, 0)
                return
        self._select_first()

    def _select_first(self) -> None:
        if not self._filtered:
            self.schema_text.setPlainText("—")
            self._show_preview_error("No table or view selected.")
            return
        self.objects_table.setCurrentCell(0, 0)

    def _on_row_selected(self, current_row: int, _current_col: int, _prev_row: int, _prev_col: int) -> None:
        if current_row < 0 or current_row >= len(self._filtered):
            self.schema_text.setPlainText("—")
            self._show_preview_error("No table or view selected.")
            return

        obj = self._filtered[current_row]
        self.schema_text.setPlainText(obj.sql or "—")
        self._preview_offset = 0
        self._load_preview(obj.name, obj_type=obj.obj_type)

    def _load_preview(self, name: str, *, obj_type: str = "") -> None:
        page_size = max(1, int(self.spin_preview_page_size.value()))
        offset = max(0, int(self._preview_offset))
        query = (
            f"SELECT * FROM {self._quote_ident(name)} "
            f"LIMIT {page_size + 1} OFFSET {offset};"
        )
        try:
            cur = self.db.conn.execute(query)
            fetched = cur.fetchall()
            columns = [col[0] for col in (cur.description or [])]
            self._current_preview_name = str(name or "")
            self._current_preview_type = str(obj_type or "")
            self._preview_has_more = len(fetched) > page_size
            rows = fetched[:page_size] if self._preview_has_more else fetched
            self._preview_last_row_count = len(rows)
            self._populate_preview(columns, rows)
            self._update_preview_status()
        except Exception as e:
            self._show_preview_error(f"Preview failed: {e}")

    def _populate_preview(self, columns: List[str], rows: Sequence[Sequence[object]]) -> None:
        self.preview_table.clear()
        self.preview_table.setRowCount(0)
        self.preview_table.setColumnCount(len(columns))
        if columns:
            self.preview_table.setHorizontalHeaderLabels(columns)

        for row in rows:
            r = self.preview_table.rowCount()
            self.preview_table.insertRow(r)
            for c, value in enumerate(row):
                item = self._make_item("" if value is None else str(value))
                self.preview_table.setItem(r, c, item)

        hdr = self.preview_table.horizontalHeader()
        for i in range(len(columns)):
            hdr.setSectionResizeMode(i, QHeaderView.ResizeMode.ResizeToContents)
        self.preview_stack.setCurrentWidget(self.preview_table)

    def _show_preview_error(self, message: str) -> None:
        self.preview_error.setPlainText(message)
        self.preview_stack.setCurrentWidget(self.preview_error)
        self.preview_status.setText("Preview unavailable")
        self.btn_preview_prev.setEnabled(False)
        self.btn_preview_next.setEnabled(False)

    def _current_preview_object(self) -> DbObject | None:
        name = str(self._current_preview_name or "").strip()
        if not name:
            return None
        for obj in self._objects:
            if obj.name == name:
                return obj
        return None

    def _update_preview_status(self) -> None:
        page_size = max(1, int(self.spin_preview_page_size.value()))
        start = int(self._preview_offset) + 1 if self._preview_last_row_count > 0 else 0
        end = int(self._preview_offset) + int(self._preview_last_row_count)
        obj = self._current_preview_object()

        if obj is not None and obj.obj_type == "table":
            try:
                total = int(str(obj.rows or "0"))
            except Exception:
                total = -1
            if total >= 0:
                if self._preview_last_row_count <= 0:
                    self.preview_status.setText(f"0 / {total} rows")
                else:
                    self.preview_status.setText(f"Rows {start}-{end} of {total}")
                self.btn_preview_next.setEnabled(end < total)
            else:
                self.preview_status.setText(f"Rows {start}-{end}" if end > 0 else "0 rows")
                self.btn_preview_next.setEnabled(bool(self._preview_has_more))
        else:
            if self._preview_last_row_count <= 0:
                self.preview_status.setText("0 rows")
            else:
                page_no = (int(self._preview_offset) // page_size) + 1
                suffix = " +" if self._preview_has_more else ""
                self.preview_status.setText(f"Page {page_no} — rows {start}-{end}{suffix}")
            self.btn_preview_next.setEnabled(bool(self._preview_has_more))

        self.btn_preview_prev.setEnabled(int(self._preview_offset) > 0)

    def _preview_prev_page(self) -> None:
        if not self._current_preview_name:
            return
        page_size = max(1, int(self.spin_preview_page_size.value()))
        self._preview_offset = max(0, int(self._preview_offset) - page_size)
        self._load_preview(self._current_preview_name, obj_type=self._current_preview_type)

    def _preview_next_page(self) -> None:
        if not self._current_preview_name or not self._preview_has_more:
            return
        page_size = max(1, int(self.spin_preview_page_size.value()))
        self._preview_offset = max(0, int(self._preview_offset) + page_size)
        self._load_preview(self._current_preview_name, obj_type=self._current_preview_type)

    def _on_preview_page_size_changed(self, _value: int) -> None:
        self._preview_offset = 0
        if self._current_preview_name:
            self._load_preview(self._current_preview_name, obj_type=self._current_preview_type)

    def _build_sql_tab(self, tabs: QTabWidget) -> None:
        sql_tab = QWidget()
        lay = QVBoxLayout(sql_tab)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        self.sql_edit = QPlainTextEdit()
        self.sql_edit.setPlaceholderText("Write SQL here…")
        lay.addWidget(self.sql_edit, 1)

        controls = QHBoxLayout()
        self.btn_sql_run = QPushButton("Run")
        self.btn_sql_explain = QPushButton("Explain")
        self.btn_sql_clear = QPushButton("Clear")
        self.btn_sql_copy = QPushButton("Copy results")
        self.btn_sql_samples = QToolButton()
        self.btn_sql_samples.setText("Sample queries")
        self.btn_sql_samples.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._sql_samples_menu = QMenu(self.btn_sql_samples)
        self.btn_sql_samples.setMenu(self._sql_samples_menu)
        self.btn_sql_reset_samples = QPushButton("Reset samples")
        self.chk_sql_readonly = QCheckBox("Read-only")
        self.chk_sql_readonly.setChecked(True)
        self.chk_sql_read_only = self.chk_sql_readonly
        self.spin_sql_limit = QSpinBox()
        self.spin_sql_limit.setRange(100, 50000)
        self.spin_sql_limit.setValue(5000)
        self.spin_sql_limit.setSuffix(" rows")
        self.spin_sql_limit.setToolTip("Maximum number of rows to fetch.")
        self.lbl_sql_limit = QLabel("Limit")

        controls.addWidget(self.btn_sql_run)
        controls.addWidget(self.btn_sql_explain)
        controls.addWidget(self.btn_sql_clear)
        controls.addWidget(self.btn_sql_copy)
        controls.addWidget(self.btn_sql_samples)
        controls.addWidget(self.btn_sql_reset_samples)
        controls.addSpacing(8)
        controls.addWidget(self.chk_sql_readonly)
        controls.addStretch(1)
        controls.addWidget(self.lbl_sql_limit)
        controls.addWidget(self.spin_sql_limit)
        lay.addLayout(controls)

        self.sql_status = QLabel("Ready.")
        lay.addWidget(self.sql_status)

        self.sql_table = QTableWidget(0, 0)
        self.sql_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.sql_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.sql_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.sql_table.setSortingEnabled(True)
        self.sql_table.verticalHeader().setVisible(False)
        self.sql_table.horizontalHeader().setStretchLastSection(True)
        self.sql_results = self.sql_table
        lay.addWidget(self.sql_table, 1)

        self.btn_sql_run.clicked.connect(lambda: self._run_sql(explain=False))
        self.btn_sql_explain.clicked.connect(lambda: self._run_sql(explain=True))
        self.btn_sql_clear.clicked.connect(self._on_sql_clear_clicked)
        self.btn_sql_copy.clicked.connect(self._on_sql_copy_results_clicked)
        self.btn_sql_reset_samples.clicked.connect(self._reset_recent_sql_samples)

        self._refresh_sql_samples_menu()

        tabs.addTab(sql_tab, "SQL")

    def _base_sql_samples(self) -> List[str]:
        return [
            "SELECT COUNT(*) FROM products;",
            "SELECT COUNT(*) FROM collections;",
            "SELECT id, title, status FROM products ORDER BY id DESC LIMIT 200;",
            "SELECT id, title, status FROM products WHERE title LIKE '%gift%' ORDER BY id DESC LIMIT 200;",
            "SELECT id, title, vendor, product_type FROM products WHERE lower(title) LIKE lower('%shoe%') ORDER BY id DESC LIMIT 200;",
            "SELECT id, title, category, category_gid FROM products WHERE category IS NOT NULL AND TRIM(category) <> '' ORDER BY id DESC LIMIT 200;",
            "SELECT * FROM collection_products_cache LIMIT 200;",
            "SELECT * FROM collection_products_sync LIMIT 200;",
        ]

    def _load_recent_sql_samples(self) -> List[str]:
        try:
            raw = str(app_settings().value(self._recent_sql_samples_key, "") or "").strip()
            if not raw:
                return []
            data = json.loads(raw)
            if not isinstance(data, list):
                return []
            out: List[str] = []
            seen: set[str] = set()
            for item in data:
                q = str(item or "").strip()
                if not q or q in seen:
                    continue
                seen.add(q)
                out.append(q)
            return out[: self._recent_sql_samples_limit]
        except Exception:
            return []

    def _save_recent_sql_samples(self, queries: List[str]) -> None:
        try:
            app_settings().setValue(
                self._recent_sql_samples_key,
                json.dumps(list(queries or []), ensure_ascii=False),
            )
        except Exception:
            pass

    def _record_recent_sql_sample(self, sql_text: str) -> None:
        query = str(sql_text or "").strip()
        if not query or not self._is_read_only_sql(query):
            return
        current = self._load_recent_sql_samples()
        merged = [query] + [q for q in current if q != query]
        self._save_recent_sql_samples(merged[: self._recent_sql_samples_limit])
        self._refresh_sql_samples_menu()

    def _refresh_sql_samples_menu(self) -> None:
        self._sql_samples_menu.clear()

        for sample in self._base_sql_samples():
            action = self._sql_samples_menu.addAction(sample)
            action.triggered.connect(lambda _checked=False, q=sample: self.sql_edit.setPlainText(q))

        recent = self._load_recent_sql_samples()
        if recent:
            self._sql_samples_menu.addSeparator()
            header = self._sql_samples_menu.addAction("Recent valid queries")
            header.setEnabled(False)
            for sample in recent:
                action = self._sql_samples_menu.addAction(sample)
                action.triggered.connect(lambda _checked=False, q=sample: self.sql_edit.setPlainText(q))

    def _reset_recent_sql_samples(self) -> None:
        self._save_recent_sql_samples([])
        self._refresh_sql_samples_menu()
        self._set_sql_status("Recent samples reset.", error=False)

    def _set_sql_status(self, text: str, *, error: bool = False) -> None:
        self.sql_status.setText(text)
        if error:
            self.sql_status.setStyleSheet("QLabel { color: #B00020; }")
        else:
            self.sql_status.setStyleSheet("")

    @staticmethod
    def _strip_leading_sql_comments(sql_text: str) -> str:
        s = str(sql_text or "")
        i = 0
        n = len(s)
        while i < n:
            while i < n and s[i].isspace():
                i += 1
            if i + 1 < n and s[i:i + 2] == "--":
                i += 2
                while i < n and s[i] not in "\r\n":
                    i += 1
                continue
            if i + 1 < n and s[i:i + 2] == "/*":
                end = s.find("*/", i + 2)
                if end == -1:
                    return ""
                i = end + 2
                continue
            break
        return s[i:]

    @classmethod
    def _is_read_only_sql(cls, sql_text: str) -> bool:
        probe = cls._strip_leading_sql_comments(sql_text).lstrip().upper()
        return (
            probe.startswith("SELECT")
            or probe.startswith("WITH")
            or probe.startswith("PRAGMA")
            or probe.startswith("EXPLAIN")
        )

    def _get_conn(self) -> sqlite3.Connection | None:
        try:
            if isinstance(getattr(self, "db", None), sqlite3.Connection):
                return getattr(self, "db")
        except Exception:
            pass
        try:
            conn = getattr(self.db, "conn", None)
            if isinstance(conn, sqlite3.Connection):
                return conn
        except Exception:
            pass
        try:
            conn = getattr(self, "conn", None)
            if isinstance(conn, sqlite3.Connection):
                return conn
        except Exception:
            pass
        return None

    def _populate_sql_results(self, columns: List[str], rows: Sequence[Sequence[object]]) -> None:
        self.sql_table.blockSignals(True)
        try:
            self.sql_table.setSortingEnabled(False)
            self.sql_table.clear()
            self.sql_table.setRowCount(0)
            self.sql_table.setColumnCount(len(columns))
            if columns:
                self.sql_table.setHorizontalHeaderLabels(columns)

            for row in rows:
                r = self.sql_table.rowCount()
                self.sql_table.insertRow(r)
                for c, value in enumerate(row):
                    item = self._make_item("" if value is None else str(value))
                    self.sql_table.setItem(r, c, item)

            hdr = self.sql_table.horizontalHeader()
            hdr.setStretchLastSection(True)
            self.sql_table.setSortingEnabled(True)
        finally:
            self.sql_table.blockSignals(False)

    def _run_sql(self, *, explain: bool) -> None:
        conn = self._get_conn()
        if conn is None:
            self._set_sql_status("SQL connection not available.", error=True)
            return

        sql_text = self.sql_edit.toPlainText()
        sql_body = (sql_text or "").strip()
        if not sql_body:
            self._set_sql_status("No SQL.")
            return

        sql_to_run = sql_body
        if explain:
            probe = self._strip_leading_sql_comments(sql_body).upper()
            if not probe.startswith("EXPLAIN"):
                sql_to_run = f"EXPLAIN QUERY PLAN {sql_body.rstrip(';')}"

        if self.chk_sql_readonly.isChecked():
            if not self._is_read_only_sql(sql_to_run):
                QMessageBox.warning(
                    self,
                    "Read-only mode",
                    "Only SELECT/PRAGMA/EXPLAIN allowed.",
                )
                return

        started = time.perf_counter()
        row_limit = int(self.spin_sql_limit.value())

        try:
            cur = conn.execute(sql_to_run)
            columns = [str(col[0] or "") for col in (cur.description or [])]

            if columns:
                rows = cur.fetchmany(row_limit + 1)
                truncated = len(rows) > row_limit
                if truncated:
                    rows = rows[:row_limit]
                self._populate_sql_results(columns, rows)
            else:
                rows = [("OK",)]
                truncated = False
                self._populate_sql_results(["result"], rows)

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            status = f"OK — {len(rows)} row(s) — {elapsed_ms} ms"
            if truncated:
                status += f" (truncated to {row_limit})"
            self._set_sql_status(status, error=False)
            self._record_recent_sql_sample(sql_body)
        except sqlite3.Error as e:
            self._set_sql_status(f"Error — {e}", error=True)
            QMessageBox.critical(self, "SQL error", str(e))
        except Exception as e:
            self._set_sql_status(f"Error — {e}", error=True)
            QMessageBox.critical(self, "SQL error", str(e))

    def _on_sql_clear_clicked(self) -> None:
        self.sql_edit.clear()
        self._populate_sql_results([], [])
        self._set_sql_status("Ready.", error=False)

    def _on_sql_copy_results_clicked(self) -> None:
        rows = self.sql_table.rowCount()
        cols = self.sql_table.columnCount()
        if rows <= 0:
            QApplication.clipboard().setText("")
            self._set_sql_status("No results to copy.")
            return

        headers: List[str] = []
        for c in range(cols):
            item = self.sql_table.horizontalHeaderItem(c)
            headers.append(item.text() if item is not None else f"col_{c + 1}")

        lines: List[str] = []
        if headers:
            lines.append("\t".join(headers))

        for r in range(rows):
            parts: List[str] = []
            for c in range(cols):
                item = self.sql_table.item(r, c)
                parts.append(item.text() if item is not None else "")
            lines.append("\t".join(parts))

        QApplication.clipboard().setText("\n".join(lines))
        self._set_sql_status(f"Copied {rows} rows to clipboard.", error=False)

    def _safe_count(self, name: str) -> str:
        start = time.monotonic()

        def _progress() -> int:
            if time.monotonic() - start > self._count_timeout_s:
                return 1
            return 0

        try:
            self.db.conn.set_progress_handler(_progress, self._count_progress_steps)
            row = self.db.conn.execute(
                f"SELECT COUNT(*) FROM {self._quote_ident(name)};"
            ).fetchone()
            if not row:
                return "0"
            return str(row[0])
        except Exception:
            return "—"
        finally:
            try:
                self.db.conn.set_progress_handler(None, 0)
            except Exception:
                pass

    @staticmethod
    def _make_item(text: str) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
        return item

    @staticmethod
    def _quote_ident(name: str) -> str:
        safe = name.replace('"', '""')
        return f'"{safe}"'
