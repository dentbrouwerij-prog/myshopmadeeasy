from __future__ import annotations

from typing import Dict

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


class IndexManagerDialog(QDialog):
    SORTABLE_COLUMNS = [
        "title",
        "vendor",
        "product_type",
        "status",
        "handle",
        "tags",
        "seo_title",
        "template_suffix",
    ]

    def __init__(self, db: ProductDatabase, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self._boxes: Dict[str, QCheckBox] = {}

        self.setWindowTitle("Manage sorting indexes")
        self.resize(460, 420)

        outer = QVBoxLayout(self)
        outer.addWidget(QLabel("Choose which product columns may be indexed for sorting."))

        body = QVBoxLayout()
        body.setSpacing(8)
        outer.addLayout(body, 1)

        enabled_by_col: Dict[str, bool] = {}
        try:
            for rec in self.db.get_product_indexes():
                col = str(rec.get("column_name") or "").strip()
                if not col:
                    continue
                enabled_by_col[col] = int(rec.get("enabled") or 0) == 1
        except Exception:
            enabled_by_col = {}

        for col in self.SORTABLE_COLUMNS:
            chk = QCheckBox(col)
            chk.setChecked(bool(enabled_by_col.get(col, False)))
            chk.stateChanged.connect(lambda state, c=col: self._on_toggle(c, state))
            body.addWidget(chk)
            self._boxes[col] = chk

        body.addStretch(1)

        self.status_label = QLabel("Ready.")
        self.status_label.setWordWrap(True)
        outer.addWidget(self.status_label)

        btns = QHBoxLayout()
        self.btn_cleanup = QPushButton("Reclaim disk (drop disabled indexes)")
        self.btn_close = QPushButton("Close")
        btns.addWidget(self.btn_cleanup)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        outer.addLayout(btns)

        self.btn_cleanup.clicked.connect(self._on_cleanup)
        self.btn_close.clicked.connect(self.accept)

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _on_toggle(self, column: str, state: int) -> None:
        enabled = state == int(Qt.CheckState.Checked)
        try:
            if enabled:
                self.db.ensure_index_exists(column)
                self.db.set_index_enabled(column, True)
                self._set_status(f"Enabled index for '{column}'.")
            else:
                self.db.set_index_enabled(column, False)
                self._set_status(f"Disabled index flag for '{column}'.")
        except Exception as e:
            box = self._boxes.get(column)
            if box is not None:
                box.blockSignals(True)
                box.setChecked(not enabled)
                box.blockSignals(False)
            QMessageBox.warning(self, "Indexes", str(e))

    def _on_cleanup(self) -> None:
        try:
            self.db.cleanup_disabled_indexes()
            self._set_status("Dropped physically disabled indexes.")
        except Exception as e:
            QMessageBox.warning(self, "Indexes", str(e))
