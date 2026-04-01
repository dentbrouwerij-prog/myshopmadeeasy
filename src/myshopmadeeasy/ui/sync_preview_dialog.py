from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
)


class SyncPreviewDialog(QDialog):
    def __init__(self, preview_text: str, parent=None, *, dry_run_default: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle("Preview changes")
        self.resize(920, 620)

        outer = QVBoxLayout(self)

        self.preview_edit = QTextEdit()
        self.preview_edit.setReadOnly(True)
        self.preview_edit.setPlainText(str(preview_text or ""))
        outer.addWidget(self.preview_edit, 1)

        self.chk_dry_run = QCheckBox("Dry run (no Shopify writes)")
        self.chk_dry_run.setChecked(bool(dry_run_default))
        outer.addWidget(self.chk_dry_run, 0, Qt.AlignmentFlag.AlignLeft)

        btns = QHBoxLayout()
        btns.addStretch(1)

        self.btn_copy = QPushButton("Copy to clipboard")
        self.btn_cancel = QPushButton("Cancel")
        self.btn_apply = QPushButton("Apply")

        self.btn_apply.setDefault(True)
        self.btn_apply.setAutoDefault(True)

        btns.addWidget(self.btn_copy)
        btns.addWidget(self.btn_cancel)
        btns.addWidget(self.btn_apply)
        outer.addLayout(btns)

        self.btn_copy.clicked.connect(self._on_copy)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_apply.clicked.connect(self.accept)

    def is_dry_run(self) -> bool:
        return bool(self.chk_dry_run.isChecked())

    def _on_copy(self) -> None:
        QApplication.clipboard().setText(self.preview_edit.toPlainText())
