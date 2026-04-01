from __future__ import annotations

import sys
from PyQt6.QtWidgets import QApplication

from myshopmadeeasy.ui.main_window import MainWindow


def main() -> int:
    app = QApplication(sys.argv)
    w = MainWindow()
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())