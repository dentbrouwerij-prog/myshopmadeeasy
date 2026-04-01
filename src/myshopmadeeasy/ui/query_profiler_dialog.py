from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QHeaderView,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


def _safe_ident(name: str) -> str:
    n = str(name or "").strip()
    if not n or (not n.replace("_", "").isalnum()) or n[0].isdigit():
        raise ValueError(f"Unsafe identifier: {name}")
    return n


class QueryProfilerDialog(QDialog):
    def __init__(self, db: ProductDatabase, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.setWindowTitle("Query Profiler")
        self.resize(1260, 760)

        outer = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel("Threshold (ms)"))
        self.spin_threshold = QSpinBox()
        self.spin_threshold.setRange(1, 100000)
        self.spin_threshold.setValue(50)
        top.addWidget(self.spin_threshold)

        top.addWidget(QLabel("Search"))
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter sample SQL...")
        top.addWidget(self.search_edit, 1)

        self.btn_refresh = QPushButton("Refresh")
        self.btn_explain = QPushButton("Explain Selected")
        self.btn_copy = QPushButton("Copy SQL")
        top.addWidget(self.btn_refresh)
        top.addWidget(self.btn_explain)
        top.addWidget(self.btn_copy)
        outer.addLayout(top)

        split = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(split, 1)

        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.addWidget(QLabel("Observed slow queries"))
        self.tbl_queries = QTableWidget(0, 5)
        self.tbl_queries.setHorizontalHeaderLabels(["avg_ms", "max_ms", "exec_count", "last_seen", "sample_sql"])
        self.tbl_queries.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_queries.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_queries.setSortingEnabled(True)
        hq = self.tbl_queries.horizontalHeader()
        hq.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hq.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hq.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hq.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hq.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        left_lay.addWidget(self.tbl_queries, 1)
        split.addWidget(left)

        right = QWidget()
        right_lay = QVBoxLayout(right)
        right_lay.addWidget(QLabel("Recommended indexes"))
        self.tbl_recs = QTableWidget(0, 6)
        self.tbl_recs.setHorizontalHeaderLabels(["table", "index_name", "columns", "reason", "ddl", "status"])
        self.tbl_recs.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_recs.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.tbl_recs.setSortingEnabled(True)
        hr = self.tbl_recs.horizontalHeader()
        hr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        right_lay.addWidget(self.tbl_recs, 1)

        rec_btns = QHBoxLayout()
        self.btn_create_index = QPushButton("Create index")
        self.btn_drop_index = QPushButton("Drop index")
        rec_btns.addWidget(self.btn_create_index)
        rec_btns.addWidget(self.btn_drop_index)
        rec_btns.addStretch(1)
        right_lay.addLayout(rec_btns)
        split.addWidget(right)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 2)

        outer.addWidget(QLabel("Selected SQL"))
        self.sql_view = QTextEdit()
        self.sql_view.setReadOnly(True)
        self.sql_view.setPlaceholderText("Select a query row to view full SQL")
        self.sql_view.setMaximumHeight(160)
        outer.addWidget(self.sql_view)

        outer.addWidget(QLabel("Explain plan"))
        self.plan_view = QTextEdit()
        self.plan_view.setReadOnly(True)
        self.plan_view.setPlaceholderText("Run Explain Selected to compute a plan")
        self.plan_view.setMaximumHeight(180)
        outer.addWidget(self.plan_view)

        self.status_label = QLabel("Ready.")
        outer.addWidget(self.status_label)

        self.btn_refresh.clicked.connect(self.refresh_all)
        self.btn_explain.clicked.connect(self.explain_selected)
        self.btn_copy.clicked.connect(self.copy_sql)
        self.btn_create_index.clicked.connect(self.create_selected_index)
        self.btn_drop_index.clicked.connect(self.drop_selected_index)
        self.spin_threshold.valueChanged.connect(lambda *_: self.refresh_all())
        self.search_edit.textChanged.connect(lambda *_: self.refresh_all())
        self.tbl_queries.itemSelectionChanged.connect(self._on_query_selected)

        self.refresh_all()

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _selected_query(self) -> Dict[str, Any] | None:
        sel = self.tbl_queries.selectedItems()
        if not sel:
            return None
        row = self.tbl_queries.currentRow()
        if row < 0:
            return None
        item = self.tbl_queries.item(row, 0)
        if item is None:
            return None
        rec = item.data(Qt.ItemDataRole.UserRole)
        return rec if isinstance(rec, dict) else None

    def _selected_rec(self) -> Dict[str, Any] | None:
        row = self.tbl_recs.currentRow()
        if row < 0:
            return None
        item = self.tbl_recs.item(row, 0)
        if item is None:
            return None
        rec = item.data(Qt.ItemDataRole.UserRole)
        return rec if isinstance(rec, dict) else None

    def _load_queries(self) -> List[Dict[str, Any]]:
        threshold = int(self.spin_threshold.value())
        search = str(self.search_edit.text() or "").strip().lower()
        rows = self.db.conn.execute(
            """
            SELECT id, fingerprint, sample_sql, normalized_sql, avg_ms, max_ms, exec_count, last_seen, last_plan_json
            FROM query_log
            WHERE (avg_ms >= ? OR max_ms >= ?)
            ORDER BY avg_ms DESC, max_ms DESC, exec_count DESC, last_seen DESC
            """,
            (threshold, threshold),
        ).fetchall()
        out: List[Dict[str, Any]] = []
        for r in rows:
            rec = dict(r) if isinstance(r, sqlite3.Row) else {
                "id": r[0],
                "fingerprint": r[1],
                "sample_sql": r[2],
                "normalized_sql": r[3],
                "avg_ms": r[4],
                "max_ms": r[5],
                "exec_count": r[6],
                "last_seen": r[7],
                "last_plan_json": r[8],
            }
            if search and search not in str(rec.get("sample_sql") or "").lower() and search not in str(rec.get("normalized_sql") or "").lower():
                continue
            out.append(rec)
        return out

    def _existing_index_names(self) -> set[str]:
        rows = self.db.conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        out: set[str] = set()
        for r in rows:
            out.add(str(r[0] if not isinstance(r, sqlite3.Row) else r["name"]))
        return out

    def _load_recommendations(self) -> List[Dict[str, Any]]:
        recs = self.db.query_profiler.recommend_indexes()
        existing = self._existing_index_names()
        for rec in recs:
            idx_name = str(rec.get("index_name") or "")
            rec["status"] = "Exists" if idx_name in existing else "Missing"
        return recs

    def refresh_all(self) -> None:
        self.tbl_queries.setRowCount(0)
        self.tbl_recs.setRowCount(0)

        try:
            queries = self._load_queries()
        except Exception as e:
            QMessageBox.warning(self, "Query Profiler", str(e))
            return

        self.tbl_queries.setRowCount(len(queries))
        for i, rec in enumerate(queries):
            sample = str(rec.get("sample_sql") or "").strip()
            short = sample if len(sample) <= 140 else sample[:137] + "..."
            vals = [
                f"{float(rec.get('avg_ms') or 0):.2f}",
                f"{float(rec.get('max_ms') or 0):.2f}",
                str(int(rec.get("exec_count") or 0)),
                str(rec.get("last_seen") or ""),
                short,
            ]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, rec)
                self.tbl_queries.setItem(i, c, item)

        try:
            recs = self._load_recommendations()
        except Exception as e:
            QMessageBox.warning(self, "Query Profiler", str(e))
            recs = []

        self.tbl_recs.setRowCount(len(recs))
        for i, rec in enumerate(recs):
            vals = [
                str(rec.get("table") or ""),
                str(rec.get("index_name") or ""),
                str(rec.get("columns") or ""),
                str(rec.get("reason") or ""),
                str(rec.get("ddl") or ""),
                str(rec.get("status") or ""),
            ]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 0:
                    item.setData(Qt.ItemDataRole.UserRole, rec)
                self.tbl_recs.setItem(i, c, item)

        self._set_status(f"Loaded {len(queries)} slow query rows, {len(recs)} recommendations.")

    def _on_query_selected(self) -> None:
        rec = self._selected_query()
        if not rec:
            self.sql_view.clear()
            return
        self.sql_view.setPlainText(str(rec.get("sample_sql") or ""))
        plan_json = str(rec.get("last_plan_json") or "").strip()
        if plan_json:
            try:
                parsed = json.loads(plan_json)
                self.plan_view.setPlainText("\n".join(str(p) for p in parsed))
            except Exception:
                self.plan_view.setPlainText(plan_json)
        else:
            self.plan_view.clear()

    def explain_selected(self) -> None:
        rec = self._selected_query()
        if not rec:
            QMessageBox.information(self, "Query Profiler", "Select a query first.")
            return
        sql = str(rec.get("sample_sql") or "").strip()
        if not sql:
            QMessageBox.information(self, "Query Profiler", "Selected query has no SQL sample.")
            return
        try:
            plan_rows, plan_json = self.db.query_profiler.explain_with_auto_limit(sql)
            self.plan_view.setPlainText("\n".join(str(r) for r in plan_rows))
            self.db.conn.execute("UPDATE query_log SET last_plan_json=? WHERE id=?", (plan_json, int(rec.get("id") or 0)))
            self.db.conn.commit()
            self._set_status("Explain plan updated.")
        except Exception as e:
            QMessageBox.warning(self, "Query Profiler", str(e))

    def copy_sql(self) -> None:
        rec = self._selected_query()
        if rec:
            text = str(rec.get("sample_sql") or "")
            if text:
                QApplication.clipboard().setText(text)
                self._set_status("Copied SQL to clipboard.")
                return

        idx_rec = self._selected_rec()
        if idx_rec:
            ddl = str(idx_rec.get("ddl") or "")
            if ddl:
                QApplication.clipboard().setText(ddl)
                self._set_status("Copied DDL to clipboard.")
                return

        self._set_status("Nothing to copy.")

    def create_selected_index(self) -> None:
        rec = self._selected_rec()
        if not rec:
            QMessageBox.information(self, "Query Profiler", "Select an index recommendation first.")
            return
        ddl = str(rec.get("ddl") or "").strip()
        table_name = str(rec.get("table") or "").strip()
        index_name = str(rec.get("index_name") or "").strip()
        if not ddl or not table_name or not index_name:
            QMessageBox.warning(self, "Query Profiler", "Selected recommendation is incomplete.")
            return

        if QMessageBox.question(
            self,
            "Create index",
            f"Create index '{index_name}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return

        try:
            self.db.conn.execute(ddl)
            now = self.db.conn.execute("SELECT datetime('now')").fetchone()[0]
            self.db.conn.execute(
                """
                INSERT INTO index_registry (table_name, index_name, ddl, created_at, source, enabled, notes)
                VALUES (?, ?, ?, ?, 'recommended', 1, NULL)
                ON CONFLICT(index_name) DO UPDATE SET
                  table_name=excluded.table_name,
                  ddl=excluded.ddl,
                  source='recommended',
                  enabled=1
                """,
                (table_name, index_name, ddl, now),
            )
            self.db.conn.commit()
            self._set_status(f"Created index {index_name}.")
            self.refresh_all()
        except Exception as e:
            QMessageBox.warning(self, "Query Profiler", str(e))

    def drop_selected_index(self) -> None:
        rec = self._selected_rec()
        if not rec:
            QMessageBox.information(self, "Query Profiler", "Select an index recommendation first.")
            return
        index_name = str(rec.get("index_name") or "").strip()
        if not index_name:
            QMessageBox.warning(self, "Query Profiler", "Selected recommendation has no index name.")
            return

        if QMessageBox.question(
            self,
            "Drop index",
            f"Drop index '{index_name}'?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
        ) != QMessageBox.StandardButton.Yes:
            return

        try:
            idx = _safe_ident(index_name)
            self.db.conn.execute(f"DROP INDEX IF EXISTS {idx}")
            now = self.db.conn.execute("SELECT datetime('now')").fetchone()[0]
            self.db.conn.execute(
                """
                INSERT INTO index_registry (table_name, index_name, ddl, created_at, source, enabled, notes)
                VALUES (?, ?, ?, ?, 'recommended', 0, NULL)
                ON CONFLICT(index_name) DO UPDATE SET
                  table_name=excluded.table_name,
                  ddl=excluded.ddl,
                  source='recommended',
                  enabled=0
                """,
                (
                    str(rec.get("table") or ""),
                    idx,
                    str(rec.get("ddl") or f"DROP INDEX IF EXISTS {idx};"),
                    now,
                ),
            )
            self.db.conn.commit()
            self._set_status(f"Dropped index {idx}.")
            self.refresh_all()
        except Exception as e:
            QMessageBox.warning(self, "Query Profiler", str(e))
