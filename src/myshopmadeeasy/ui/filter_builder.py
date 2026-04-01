from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, QModelIndex, QSortFilterProxyModel
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QWidget,
    QComboBox,
    QLineEdit,
    QToolButton,
    QCheckBox,
)


# ----------------------------
# Data model: one filter clause
# ----------------------------

@dataclass
class FilterClause:
    column: str
    op: str
    value: str = ""
    case_sensitive: bool = False

    def matches(self, row: Dict[str, Any]) -> bool:
        v = row.get(self.column)
        s = "" if v is None else str(v)
        val = "" if self.value is None else str(self.value)

        if self.op in {"csv_contains", "csv_not_contains"}:
            tokens = [part.strip() for part in s.split(",") if part and part.strip()]
            if self.case_sensitive:
                needle = val.strip()
                matched = needle in tokens
            else:
                needle = val.strip().casefold()
                matched = needle in {part.casefold() for part in tokens}
            return matched if self.op == "csv_contains" else not matched

        # Empty checks
        if self.op == "is_empty":
            return s.strip() == ""
        if self.op == "not_empty":
            return s.strip() != ""

        # Numeric comparisons
        if self.op in {">", ">=", "<", "<="}:
            try:
                left = float(s)
                right = float(val)
            except Exception:
                return False
            if self.op == ">":
                return left > right
            if self.op == ">=":
                return left >= right
            if self.op == "<":
                return left < right
            if self.op == "<=":
                return left <= right
            return False

        # String comparisons (case handling)
        if self.case_sensitive:
            left = s
            right = val
        else:
            left = s.lower()
            right = val.lower()

        if self.op == "contains":
            return right in left
        if self.op == "starts":
            return left.startswith(right)
        if self.op == "ends":
            return left.endswith(right)
        if self.op == "=":
            return left == right
        if self.op == "!=":
            return left != right

        # Unknown op: accept
        return True


# ----------------------------
# Proxy: applies FilterClause list
# ----------------------------

class ProductFilterProxy(QSortFilterProxyModel):
    """QSortFilterProxyModel that filters via a list of FilterClause.

    Sorting is handled by normal proxy sorting; you can set SortRole externally.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.filters: List[FilterClause] = []

    def set_filters(self, filters: List[FilterClause]) -> None:
        self.filters = list(filters or [])
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # type: ignore[override]
        model = self.sourceModel()
        if model is None:
            return True

        # Assumes source model has `rows: List[Dict[str,Any]]`
        try:
            row = model.rows[source_row]
        except Exception:
            return True

        for f in self.filters:
            try:
                if not f.matches(row):
                    return False
            except Exception:
                # If a filter errors, fail closed for that row to avoid surprising results
                return False

        return True


# ----------------------------
# UI: one filter row
# ----------------------------

class FilterRowWidget(QWidget):
    """A single filter row: column + operator + value + case + remove."""

    OPS = [
        "contains",
        "=",
        "!=",
        ">",
        ">=",
        "<",
        "<=",
        "starts",
        "ends",
        "is_empty",
        "not_empty",
    ]

    def __init__(self, columns: List[str], parent=None) -> None:
        super().__init__(parent)

        self.columns = columns

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.col = QComboBox()
        self.col.addItems(columns)

        self.op = QComboBox()
        self.op.addItems(self.OPS)

        self.val = QLineEdit()
        self.val.setPlaceholderText("value")

        self.case_cb = QCheckBox("Aa")
        self.case_cb.setToolTip("Case sensitive (default: case-insensitive)")
        self.case_cb.setChecked(False)

        self.btn_remove = QToolButton()
        self.btn_remove.setText("−")
        self.btn_remove.setToolTip("Remove filter row")

        layout.addWidget(self.col)
        layout.addWidget(self.op)
        layout.addWidget(self.val, 1)
        layout.addWidget(self.case_cb)
        layout.addWidget(self.btn_remove)

        self.op.currentTextChanged.connect(self._on_op_changed)
        self._on_op_changed(self.op.currentText())

    def _on_op_changed(self, op: str) -> None:
        # Disable value for is_empty/not_empty
        if op in {"is_empty", "not_empty"}:
            self.val.setEnabled(False)
            self.val.setText("")
        else:
            self.val.setEnabled(True)

        # Disable case-sensitivity for numeric ops
        if op in {">", ">=", "<", "<="}:
            self.case_cb.setEnabled(False)
            self.case_cb.setChecked(False)
        else:
            self.case_cb.setEnabled(True)

    def to_clause(self) -> FilterClause:
        return FilterClause(
            column=self.col.currentText(),
            op=self.op.currentText(),
            value=self.val.text(),
            case_sensitive=self.case_cb.isChecked(),
        )

    def load_clause(self, clause: FilterClause) -> None:
        if clause.column in self.columns:
            self.col.setCurrentText(clause.column)
        if clause.op:
            self.op.setCurrentText(clause.op)
        self.val.setText(clause.value or "")
        self.case_cb.setChecked(bool(getattr(clause, "case_sensitive", False)))
        self._on_op_changed(self.op.currentText())


# ----------------------------
# Dialog: build a list of clauses
# ----------------------------

class FilterBuilderDialog(QDialog):
    def __init__(self, columns: List[str], existing: Optional[List[FilterClause]] = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Filter builder")
        self.resize(900, 420)

        self.columns = list(columns)
        self.rows: List[FilterRowWidget] = []

        outer = QVBoxLayout(self)

        # Scrollable container
        self.container = QWidget()
        self.v = QVBoxLayout(self.container)
        self.v.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.container)
        outer.addWidget(scroll, 1)

        # Initial rows
        if existing:
            for c in existing:
                r = self._add_row()
                r.load_clause(c)
        else:
            self._add_row()

        # Buttons
        btns = QHBoxLayout()
        btn_add = QPushButton("+ Add")
        btn_clear = QPushButton("Clear")
        btn_cancel = QPushButton("Cancel")
        btn_apply = QPushButton("Apply")

        btn_add.clicked.connect(self._add_row)
        btn_clear.clicked.connect(self._clear)
        btn_cancel.clicked.connect(self.reject)
        btn_apply.clicked.connect(self.accept)

        btns.addWidget(btn_add)
        btns.addWidget(btn_clear)
        btns.addStretch(1)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_apply)
        outer.addLayout(btns)

    def _add_row(self) -> FilterRowWidget:
        row = FilterRowWidget(self.columns, self)
        self.rows.append(row)
        self.v.addWidget(row)
        row.btn_remove.clicked.connect(lambda: self._remove_row(row))
        return row

    def _remove_row(self, row: FilterRowWidget) -> None:
        if row in self.rows:
            self.rows.remove(row)
        row.setParent(None)
        row.deleteLater()

    def _clear(self) -> None:
        for r in list(self.rows):
            self._remove_row(r)
        self._add_row()

    def get_filters(self) -> List[FilterClause]:
        out: List[FilterClause] = []
        for r in self.rows:
            c = r.to_clause()
            # ignore empty value rows if op expects value
            if c.op not in {"is_empty", "not_empty"} and c.value.strip() == "":
                continue
            out.append(c)
        return out


# ----------------------------
# Helpers: JSON + summary
# ----------------------------

def clauses_to_json(clauses: List[FilterClause]) -> str:
    payload = {
        "schema_version": 1,
        "clauses": [],
    }
    for c in clauses or []:
        if not c.column or not c.op:
            continue
        payload["clauses"].append(
            {
                "column": str(c.column),
                "op": str(c.op),
                "value": "" if c.value is None else str(c.value),
                "case_sensitive": bool(getattr(c, "case_sensitive", False)),
            }
        )
    return json.dumps(payload, ensure_ascii=False)


def clauses_from_json(s: str) -> List[FilterClause]:
    if not s:
        return []
    try:
        data = json.loads(s)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    if int(data.get("schema_version") or 0) != 1:
        return []
    raw = data.get("clauses")
    if not isinstance(raw, list):
        return []

    allowed_ops = set(FilterRowWidget.OPS)
    out: List[FilterClause] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        col = str(item.get("column") or "").strip()
        op = str(item.get("op") or "").strip()
        if not col or not op or op not in allowed_ops:
            continue
        val = item.get("value")
        if val is None:
            val_s = ""
        else:
            val_s = str(val)
        cs = item.get("case_sensitive")
        if isinstance(cs, bool):
            cs_val = cs
        elif isinstance(cs, (int, float)):
            cs_val = bool(cs)
        else:
            cs_val = str(cs or "").strip().lower() in {"1", "true", "yes", "y", "on"}
        out.append(FilterClause(column=col, op=op, value=val_s, case_sensitive=cs_val))
    return out


def _quote_value(val: str) -> str:
    s = "" if val is None else str(val)
    if "'" in s and '"' not in s:
        return f"\"{s}\""
    return "'" + s.replace("'", "\\'") + "'"


def summarize_clauses(clauses: List[FilterClause]) -> str:
    if not clauses:
        return "--"
    parts: List[str] = []
    for c in clauses:
        col = c.column
        op = c.op
        if op == "is_empty":
            parts.append(f"{col} is empty")
        elif op == "not_empty":
            parts.append(f"{col} not empty")
        elif op == "contains":
            parts.append(f"{col} contains {_quote_value(c.value)}")
        elif op == "starts":
            parts.append(f"{col} starts with {_quote_value(c.value)}")
        elif op == "ends":
            parts.append(f"{col} ends with {_quote_value(c.value)}")
        elif op in {">", ">=", "<", "<="}:
            parts.append(f"{col} {op} {c.value}")
        elif op in {"=", "!="}:
            parts.append(f"{col} {op} {_quote_value(c.value)}")
        else:
            parts.append(f"{col} {op} {_quote_value(c.value)}")
    return " AND ".join(parts)


# ----------------------------
# Optional helper
# ----------------------------

def build_preview_text(filters: List[FilterClause]) -> str:
    """Human-readable preview for debugging/logging."""
    lines: List[str] = []
    for f in filters:
        cs = "CS" if f.case_sensitive else "ci"
        if f.op in {"is_empty", "not_empty"}:
            lines.append(f"{f.column} {f.op} ({cs})")
        else:
            lines.append(f"{f.column} {f.op} {f.value!r} ({cs})")
    return "\n".join(lines)
