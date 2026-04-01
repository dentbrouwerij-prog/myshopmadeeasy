from __future__ import annotations

from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QMessageBox,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


class ConnectShopifyDialog(QDialog):
    def __init__(self, parent=None, *, db: ProductDatabase) -> None:
        super().__init__(parent)
        self.db = db

        self.setWindowTitle("Shopify credentials")
        self.resize(520, 180)

        layout = QVBoxLayout(self)

        self.in_shop = QLineEdit()
        self.in_token = QLineEdit()
        self.in_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.in_version = QLineEdit()
        self.in_version.setPlaceholderText("bijv. 2025-01")

        layout.addWidget(QLabel("Shop domain (bijv. myshop.myshopify.com)"))
        layout.addWidget(self.in_shop)
        layout.addWidget(QLabel("Admin access token"))
        layout.addWidget(self.in_token)
        layout.addWidget(QLabel("API version"))
        layout.addWidget(self.in_version)

        btns = QHBoxLayout()
        self.btn_cancel = QPushButton("Annuleren")
        self.btn_ok = QPushButton("Opslaan")
        btns.addWidget(self.btn_cancel)
        btns.addWidget(self.btn_ok)
        layout.addLayout(btns)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok.clicked.connect(self._on_ok)

        cfg = self.db.get_shopify_config()
        if cfg:
            self.in_shop.setText(cfg["shop_domain"] or "")
            self.in_token.setText(cfg["access_token"] or "")
            self.in_version.setText(cfg["api_version"] or "")

    def _on_ok(self) -> None:
        shop = self.in_shop.text().strip()
        token = self.in_token.text().strip()
        ver = self.in_version.text().strip() or "2025-01"

        if not shop or not token:
            QMessageBox.warning(self, "Onvolledig", "Shop domain en token zijn verplicht.")
            return

        self.db.set_shopify_config(shop_domain=shop, access_token=token, api_version=ver)
        self.accept()