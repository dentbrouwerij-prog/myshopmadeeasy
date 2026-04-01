from __future__ import annotations

from typing import Any, Callable, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QInputDialog,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QHeaderView,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.filter_builder import (
    FilterBuilderDialog,
    clauses_from_json,
    clauses_to_json,
    summarize_clauses,
)


class SavedFiltersDialog(QDialog):
    filters_changed = pyqtSignal()

    def __init__(
        self,
        db: ProductDatabase,
        scope: str,
        available_columns: List[str],
        parent=None,
        *,
        extra_filters: Optional[List[dict[str, Any]]] = None,
        on_extra_filter_toggled: Optional[Callable[[str, bool], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.scope = scope
        self.available_columns = list(available_columns or [])
        self.extra_filters = [dict(item or {}) for item in (extra_filters or []) if isinstance(item, dict)]
        self.on_extra_filter_toggled = on_extra_filter_toggled

        self.setWindowTitle("Saved Filters")
        self.resize(760, 420)

        self._loading = False
        self._rows: List[dict[str, Any]] = []

        outer = QVBoxLayout(self)

        self.hint = QLabel("No saved filters yet. Click Add.")
        self.hint.setStyleSheet("color: #666;")
        outer.addWidget(self.hint)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["UI", "Warn", "Name", "Summary"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.itemChanged.connect(self._on_item_changed)
        outer.addWidget(self.table, 1)

        try:
            hdr = self.table.horizontalHeader()
            hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        except Exception:
            pass

        btns = QHBoxLayout()
        self.btn_add = QPushButton("Add")
        self.btn_edit = QPushButton("Edit")
        self.btn_dup = QPushButton("Duplicate")
        self.btn_del = QPushButton("Delete")
        self.btn_close = QPushButton("Close")

        self.btn_add.clicked.connect(self._on_add)
        self.btn_edit.clicked.connect(self._on_edit)
        self.btn_dup.clicked.connect(self._on_duplicate)
        self.btn_del.clicked.connect(self._on_delete)
        self.btn_close.clicked.connect(self.accept)

        btns.addWidget(self.btn_add)
        btns.addWidget(self.btn_edit)
        btns.addWidget(self.btn_dup)
        btns.addWidget(self.btn_del)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        outer.addLayout(btns)

        try:
            sel = self.table.selectionModel()
            if sel is not None:
                sel.selectionChanged.connect(lambda *_: self._sync_buttons())
        except Exception:
            pass

        self._load()

    def _sync_buttons(self) -> None:
        rec = self._current_row()
        can_edit_saved = bool(rec and str(rec.get("source") or "saved") == "saved")
        self.btn_edit.setEnabled(can_edit_saved)
        self.btn_dup.setEnabled(can_edit_saved)
        self.btn_del.setEnabled(can_edit_saved)

    def _current_row(self) -> Optional[dict[str, Any]]:
        try:
            sel = self.table.selectionModel()
            if sel is None:
                return None
            rows = sel.selectedRows()
            if not rows:
                return None
            idx = rows[0].row()
            if idx < 0 or idx >= len(self._rows):
                return None
            return self._rows[idx]
        except Exception:
            return None

    def _load(self) -> None:
        self._loading = True
        try:
            saved_rows = self.db.list_ui_filters(self.scope)
            extra_rows: List[dict[str, Any]] = []
            for rec in self.extra_filters:
                key = str(rec.get("key") or "").strip()
                name = str(rec.get("name") or "").strip()
                if not key or not name:
                    continue
                extra_rows.append(
                    {
                        "source": "extra",
                        "extra_key": key,
                        "is_enabled": bool(rec.get("enabled")),
                        "is_warn_enabled": False,
                        "name": name,
                        "summary": str(rec.get("summary") or "").strip() or "--",
                    }
                )

            self._rows = extra_rows + [
                {
                    **dict(rec or {}),
                    "source": "saved",
                }
                for rec in (saved_rows or [])
            ]
            self.table.setRowCount(len(self._rows))

            for r, rec in enumerate(self._rows):
                enabled = bool(rec.get("is_enabled"))
                is_saved = str(rec.get("source") or "saved") == "saved"
                warn_enabled = bool(rec.get("is_warn_enabled"))
                name = str(rec.get("name") or "")
                if is_saved:
                    definition = str(rec.get("definition_json") or "")
                    clauses = clauses_from_json(definition)
                    summary = summarize_clauses(clauses)
                else:
                    summary = str(rec.get("summary") or "").strip() or "--"

                it_enabled = QTableWidgetItem()
                it_enabled.setFlags(
                    Qt.ItemFlag.ItemIsEnabled
                    | Qt.ItemFlag.ItemIsSelectable
                    | Qt.ItemFlag.ItemIsUserCheckable
                )
                it_enabled.setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)

                it_warn = QTableWidgetItem()
                if is_saved:
                    it_warn.setFlags(
                        Qt.ItemFlag.ItemIsEnabled
                        | Qt.ItemFlag.ItemIsSelectable
                        | Qt.ItemFlag.ItemIsUserCheckable
                    )
                    it_warn.setCheckState(
                        Qt.CheckState.Checked if warn_enabled else Qt.CheckState.Unchecked
                    )
                else:
                    it_warn.setText("—")
                    it_warn.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

                it_name = QTableWidgetItem(name)
                it_name.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

                it_summary = QTableWidgetItem(summary or "--")
                it_summary.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

                self.table.setItem(r, 0, it_enabled)
                self.table.setItem(r, 1, it_warn)
                self.table.setItem(r, 2, it_name)
                self.table.setItem(r, 3, it_summary)

            self.hint.setVisible(len(self._rows) == 0)
            self._sync_buttons()
        finally:
            self._loading = False

    def _prompt_name(self, title: str, default: str = "") -> Optional[str]:
        name, ok = QInputDialog.getText(self, title, "Name:", text=default)
        if not ok:
            return None
        name = (name or "").strip()
        if not name:
            QMessageBox.warning(self, "Name", "Please enter a name.")
            return None
        return name

    def _on_item_changed(self, item: QTableWidgetItem) -> None:
        if self._loading:
            return
        if item.column() not in (0, 1):
            return
        row_idx = item.row()
        if row_idx < 0 or row_idx >= len(self._rows):
            return
        rec = self._rows[row_idx]
        source = str(rec.get("source") or "saved")
        enabled = item.checkState() == Qt.CheckState.Checked
        if source == "extra":
            if item.column() != 0:
                return
            key = str(rec.get("extra_key") or "").strip()
            if not key or not callable(self.on_extra_filter_toggled):
                return
            try:
                self.on_extra_filter_toggled(key, enabled)
                for extra in self.extra_filters:
                    if str(extra.get("key") or "").strip() == key:
                        extra["enabled"] = enabled
                        break
            except Exception as e:
                QMessageBox.warning(self, "Saved Filters", str(e))
            self._load()
            self.filters_changed.emit()
            return
        try:
            fid = int(rec.get("id"))
        except Exception:
            return
        try:
            if item.column() == 0:
                self.db.set_ui_filter_enabled(fid, enabled)
            else:
                self.db.set_ui_filter_warn_enabled(fid, enabled)
        except Exception as e:
            QMessageBox.warning(self, "Saved Filters", str(e))
        self._load()
        self.filters_changed.emit()

    def _on_add(self) -> None:
        name = self._prompt_name("Add saved filter")
        if not name:
            return

        dlg = FilterBuilderDialog(self.available_columns, None, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        clauses = dlg.get_filters()
        payload = clauses_to_json(clauses)
        try:
            self.db.upsert_ui_filter(
                scope=self.scope,
                name=name,
                definition_json=payload,
                is_enabled=False,
                is_warn_enabled=False,
                sort_order=0,
            )
        except Exception as e:
            QMessageBox.warning(self, "Add filter", str(e))
            return

        self._load()
        self.filters_changed.emit()

    def _on_edit(self) -> None:
        rec = self._current_row()
        if not rec:
            return

        name = str(rec.get("name") or "")
        definition = str(rec.get("definition_json") or "")
        clauses = clauses_from_json(definition)

        dlg = FilterBuilderDialog(self.available_columns, clauses, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        new_name = self._prompt_name("Edit filter name", name)
        if new_name is None:
            new_name = name

        updated = dlg.get_filters()
        payload = clauses_to_json(updated)
        try:
            if new_name != name:
                self.db.upsert_ui_filter(
                    scope=self.scope,
                    name=new_name,
                    definition_json=payload,
                    is_enabled=bool(rec.get("is_enabled")),
                    is_warn_enabled=bool(rec.get("is_warn_enabled")),
                    sort_order=int(rec.get("sort_order") or 0),
                )
                self.db.delete_ui_filter(int(rec.get("id")))
            else:
                self.db.upsert_ui_filter(
                    scope=self.scope,
                    name=name,
                    definition_json=payload,
                    is_enabled=bool(rec.get("is_enabled")),
                    is_warn_enabled=bool(rec.get("is_warn_enabled")),
                    sort_order=int(rec.get("sort_order") or 0),
                )
        except Exception as e:
            QMessageBox.warning(self, "Edit filter", str(e))
            return

        self._load()
        self.filters_changed.emit()

    def _on_duplicate(self) -> None:
        rec = self._current_row()
        if not rec:
            return

        name = str(rec.get("name") or "")
        default = f"Copy of {name}" if name else "Copy"
        new_name = self._prompt_name("Duplicate filter", default)
        if not new_name:
            return

        definition = str(rec.get("definition_json") or "")
        try:
            self.db.upsert_ui_filter(
                scope=self.scope,
                name=new_name,
                definition_json=definition,
                is_enabled=False,
                is_warn_enabled=False,
                sort_order=int(rec.get("sort_order") or 0),
            )
        except Exception as e:
            QMessageBox.warning(self, "Duplicate filter", str(e))
            return

        self._load()
        self.filters_changed.emit()

    def _on_delete(self) -> None:
        rec = self._current_row()
        if not rec:
            return

        name = str(rec.get("name") or "")
        msg = f"Delete saved filter '{name}'?"
        if QMessageBox.question(
            self,
            "Delete",
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return

        try:
            self.db.delete_ui_filter(int(rec.get("id")))
        except Exception as e:
            QMessageBox.warning(self, "Delete filter", str(e))
            return

        self._load()
        self.filters_changed.emit()
