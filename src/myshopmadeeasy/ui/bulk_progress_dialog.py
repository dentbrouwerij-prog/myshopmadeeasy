from __future__ import annotations

from typing import Any, Dict, List

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFormLayout,
    QLabel,
    QListWidget,
    QVBoxLayout,
)


class BulkProgressDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Bulk sync progress")
        self.setModal(False)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.resize(560, 420)

        layout = QVBoxLayout(self)
        self.status_label = QLabel("Bulk sync running...")
        layout.addWidget(self.status_label)

        form = QFormLayout()
        self.lines_label = QLabel("0")
        self.products_label = QLabel("0")
        form.addRow("Lines processed", self.lines_label)
        form.addRow("Products processed", self.products_label)
        layout.addLayout(form)

        layout.addWidget(QLabel("Recent product titles"))
        self.titles_list = QListWidget()
        self.titles_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.titles_list.setUniformItemSizes(True)
        layout.addWidget(self.titles_list, 1)

    def update_progress(self, payload: Dict[str, Any]) -> None:
        try:
            lines = int(payload.get("lines") or 0)
        except Exception:
            lines = 0
        counts = payload.get("counts") or {}
        try:
            products = int(counts.get("Product") or 0)
        except Exception:
            products = 0

        self.lines_label.setText(str(lines))
        self.products_label.setText(str(products))

        titles = payload.get("last_titles") or []
        if isinstance(titles, list):
            self._set_titles([str(t or "") for t in titles if str(t or "").strip()])

    def _set_titles(self, titles: List[str]) -> None:
        self.titles_list.setUpdatesEnabled(False)
        self.titles_list.clear()
        for title in titles:
            self.titles_list.addItem(title)
        if titles:
            self.titles_list.scrollToBottom()
        self.titles_list.setUpdatesEnabled(True)

    def mark_complete(self, ok: bool, message: str = "") -> None:
        status = "Bulk sync completed." if ok else "Bulk sync failed."
        if message:
            status = f"{status}\n{message}"
        self.status_label.setText(status)
        self.close()
