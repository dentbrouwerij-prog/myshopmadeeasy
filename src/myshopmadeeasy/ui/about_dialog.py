from __future__ import annotations

import platform
import sys

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from myshopmadeeasy.versioning import get_build_info


class AboutDialog(QDialog):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        info = get_build_info()

        self.setWindowTitle("About MyShopMadeEasy")
        self.setModal(True)
        self.resize(460, 260)

        layout = QVBoxLayout(self)

        title = QLabel("MyShopMadeEasy")
        title.setAlignment(Qt.AlignmentFlag.AlignLeft)
        title.setStyleSheet("font-size: 18px; font-weight: 600;")
        layout.addWidget(title)

        version_lbl = QLabel(f"Version: {info.version}")
        version_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(version_lbl)

        build_ts_lbl = QLabel(f"Build timestamp (UTC): {info.timestamp_utc}")
        build_ts_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(build_ts_lbl)

        build_sha_lbl = QLabel(f"Git commit: {info.git_sha}")
        build_sha_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(build_sha_lbl)

        runtime_lbl = QLabel(f"Runtime: Python {platform.python_version()} on {platform.platform()}")
        runtime_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(runtime_lbl)

        desc = QLabel(f"Interpreter: {sys.executable}")
        desc.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        layout.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_close = QPushButton("Close")
        btn_close.clicked.connect(self.accept)
        btn_row.addWidget(btn_close)
        layout.addLayout(btn_row)
