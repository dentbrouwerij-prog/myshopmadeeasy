from __future__ import annotations

import hashlib
from pathlib import Path
from typing import List

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import QDialog, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.filter_builder import FilterClause
from myshopmadeeasy.ui.product_browser_widget import ProductBrowserWidget
from myshopmadeeasy.versioning import get_version


class ProductEditorDialog(QDialog):
    request_force_bulk_sync = pyqtSignal()
    request_incremental_sync = pyqtSignal()
    collection_created = pyqtSignal(str)

    def __init__(
        self,
        shopify_client: ShopifyClient,
        db: ProductDatabase,
        db_path: Path | None = None,
        parent=None,
        *,
        initial_filter_column: str | None = None,
        initial_filter_value: str | None = None,
        initial_filters: list[FilterClause] | None = None,
        initial_product_ids: list[int] | None = None,
        initial_selected_product_ids: list[int] | None = None,
        opened_focus_entries: list[dict[str, object]] | None = None,
        apply_saved_filters: bool = True,
        show_hidden_options_products: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ProductEditorDialog")
        self.setModal(True)
        self.setWindowTitle(f"Shopify Product Editor — v{get_version()}")
        self.resize(1260, 820)

        try:
            thumb_ns = hashlib.sha1(str(db_path).encode("utf-8"), usedforsecurity=False).hexdigest() if db_path else ""
        except Exception:
            thumb_ns = ""

        self.setStyleSheet(self._dialog_stylesheet())

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(0)

        shell = QFrame(self)
        shell.setObjectName("ProductEditorShell")
        shell_layout = QVBoxLayout(shell)
        shell_layout.setContentsMargins(18, 18, 18, 18)
        shell_layout.setSpacing(14)
        layout.addWidget(shell)

        hero = QFrame(shell)
        hero.setObjectName("ProductEditorHero")
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(18, 16, 18, 16)
        hero_layout.setSpacing(14)
        shell_layout.addWidget(hero)

        title_box = QVBoxLayout()
        title_box.setContentsMargins(0, 0, 0, 0)
        title_box.setSpacing(2)
        hero_layout.addLayout(title_box, 1)

        kicker = QLabel("Product Atelier", hero)
        kicker.setObjectName("ProductEditorKicker")
        title_box.addWidget(kicker)

        title = QLabel("Shopify Product Editor", hero)
        title.setObjectName("ProductEditorTitle")
        title_box.addWidget(title)

        subtitle = QLabel(
            self._build_subtitle(
                db_path=db_path,
                initial_filters=initial_filters,
                initial_product_ids=initial_product_ids,
                initial_selected_product_ids=initial_selected_product_ids,
                opened_focus_entries=opened_focus_entries,
                initial_filter_column=initial_filter_column,
                initial_filter_value=initial_filter_value,
            ),
            hero,
        )
        subtitle.setObjectName("ProductEditorSubtitle")
        subtitle.setWordWrap(True)
        title_box.addWidget(subtitle)

        badge = QLabel("Creme Atelier", hero)
        badge.setObjectName("ProductEditorBadge")
        hero_layout.addWidget(badge, 0)

        browser_host = QFrame(shell)
        browser_host.setObjectName("ProductEditorBrowserHost")
        browser_layout = QVBoxLayout(browser_host)
        browser_layout.setContentsMargins(0, 0, 0, 0)
        browser_layout.setSpacing(0)
        shell_layout.addWidget(browser_host, 1)

        self.browser = ProductBrowserWidget(
            db=db,
            thumb_ns=thumb_ns,
            mode="editor",
            shopify_client=shopify_client,
            db_path=db_path,
            product_id_whitelist=initial_product_ids,
            parent=self,
        )
        browser_layout.addWidget(self.browser, 1)
        self.browser.set_saved_filters_enabled(bool(apply_saved_filters))
        if show_hidden_options_products is not None:
            self.browser.set_show_hidden_options_products_for_session(bool(show_hidden_options_products))

        filters = [f for f in (initial_filters or []) if isinstance(f, FilterClause)]
        focus_entries = [
            dict(item or {})
            for item in (opened_focus_entries or [])
            if isinstance(item, dict)
        ]
        filter_column = str(initial_filter_column or "").strip()
        filter_value = str(initial_filter_value or "").strip()
        if not filters and filter_column and filter_value:
            filters = [FilterClause(column=filter_column, op="=", value=filter_value)]
        if focus_entries:
            self.browser.set_external_focus_entries(
                focus_entries,
                fallback_filters=filters,
                key="external",
            )
        elif filters:
            self.browser.set_external_filters(filters, name="Opened filters")
        if initial_selected_product_ids:
            self.browser.set_selected_product_ids([int(v) for v in (initial_selected_product_ids or [])])

        btns = QHBoxLayout()
        btns.addStretch(1)
        btn_close = QPushButton("Close", shell)
        btn_close.setObjectName("ProductEditorCloseButton")
        btn_close.clicked.connect(self.accept)
        btns.addWidget(btn_close)
        shell_layout.addLayout(btns)

        self.browser.request_bulk_sync.connect(self.request_force_bulk_sync)
        self.browser.request_incremental_sync.connect(self.request_incremental_sync)
        self.browser.collection_created.connect(self.collection_created)

    def _build_subtitle(
        self,
        *,
        db_path: Path | None,
        initial_filters: list[FilterClause] | None,
        initial_product_ids: list[int] | None,
        initial_selected_product_ids: list[int] | None,
        opened_focus_entries: list[dict[str, object]] | None,
        initial_filter_column: str | None,
        initial_filter_value: str | None,
    ) -> str:
        parts = ["Browse, filter and edit the local Shopify mirror in a lighter workspace."]
        if db_path is not None:
            parts.append(f"DB: {db_path.name}")
        if initial_product_ids:
            parts.append(f"Subset: {len(initial_product_ids)} products")
        elif initial_selected_product_ids:
            parts.append(f"Selected: {len(initial_selected_product_ids)} products")
        if opened_focus_entries:
            parts.append(f"Opened focus: {len(opened_focus_entries)}")
        elif initial_filters:
            parts.append(f"Subset: {len(initial_filters)} filter(s)")
        elif initial_filter_column and initial_filter_value:
            parts.append(f"Focus: {initial_filter_column} = {initial_filter_value}")
        return "  •  ".join(parts)

    def _dialog_stylesheet(self) -> str:
        return """
        QDialog#ProductEditorDialog {
            background: #f5efe6;
        }
        QFrame#ProductEditorShell {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 #fcf8f2, stop:1 #f3ebdf);
            border: 1px solid #e6d8c2;
            border-radius: 26px;
        }
        QFrame#ProductEditorHero {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                stop:0 #f8f0e4, stop:1 #efe3d2);
            border: 1px solid #dfc7a2;
            border-radius: 18px;
        }
        QLabel#ProductEditorKicker {
            color: #9b6b2f;
            font-size: 11px;
            font-weight: 700;
            letter-spacing: 0.12em;
        }
        QLabel#ProductEditorTitle {
            color: #24160c;
            font-size: 28px;
            font-weight: 800;
        }
        QLabel#ProductEditorSubtitle {
            color: #6f5d49;
            font-size: 12px;
        }
        QLabel#ProductEditorBadge {
            background: #fff9f0;
            border: 1px solid #d7bb8d;
            border-radius: 12px;
            color: #8a5c22;
            font-size: 11px;
            font-weight: 700;
            padding: 7px 11px;
        }
        QFrame#ProductEditorBrowserHost {
            background: rgba(255, 251, 245, 0.96);
            border: 1px solid #e6d8c2;
            border-radius: 20px;
        }
        QWidget#ProductBrowserRoot,
        QWidget#BrowserHeaderContainer,
        QWidget#BrowserMainMenuBar,
        QWidget#BrowserInfoBar,
        QWidget#BrowserViewControlsBar {
            background: transparent;
        }
        QWidget#SelectionActionBar {
            border-radius: 12px;
        }
        QWidget#SelectionActionBar[hasSelection="true"] {
            background: #eff6ff;
            border: 1px solid #bfdbfe;
        }
        QWidget#SelectionActionBar[hasSelection="false"] {
            background: #f8fafc;
            border: 1px solid #e2e8f0;
        }
        QWidget#SelectionActionBar[hasSelection="false"] QLabel {
            color: #64748b;
        }
        QLineEdit {
            background: #fffdf9;
            border: 1px solid #ddcfb8;
            border-radius: 12px;
            color: #25180f;
            padding: 7px 10px;
            selection-background-color: #edd3aa;
            selection-color: #25180f;
        }
        QLineEdit:focus {
            border: 1px solid #bb8a44;
        }
        QPushButton,
        QToolButton {
            color: #3d2a18;
        }
        QPushButton#ProductEditorCloseButton {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                stop:0 #6f4930, stop:1 #8a603f);
            border: 1px solid #6d4a2f;
            border-radius: 12px;
            color: #fffaf2;
            font-size: 12px;
            font-weight: 700;
            min-width: 92px;
            padding: 8px 14px;
        }
        QPushButton#ProductEditorCloseButton:hover {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                stop:0 #80553a, stop:1 #9a6a47);
            border: 1px solid #80553a;
        }
        QTableView#BrowserProductTable {
            background: #fffdf9;
            alternate-background-color: #fbf4ea;
            border: 1px solid #e6d8c2;
            border-radius: 14px;
            color: #24160c;
            gridline-color: #ece0cf;
            selection-background-color: #f3dfbf;
            selection-color: #24160c;
        }
        QListView#BrowserProductGrid {
            background: #fffdf9;
            border: 1px solid #e6d8c2;
            border-radius: 14px;
            padding: 8px;
        }
        QHeaderView::section {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #f7efe3, stop:1 #efe4d3);
            border: none;
            border-bottom: 1px solid #dfceb5;
            color: #5a4330;
            font-weight: 700;
            padding: 8px 10px;
        }
        QMenu {
            background: #fffdf9;
            border: 1px solid #e4d4bd;
            border-radius: 10px;
            padding: 6px;
        }
        QMenu::item {
            padding: 7px 12px;
            border-radius: 8px;
        }
        QMenu::item:selected {
            background: #f2e2c4;
            color: #24160c;
        }
        QScrollBar:vertical {
            background: transparent;
            width: 10px;
            margin: 4px;
        }
        QScrollBar::handle:vertical {
            background: #d2b083;
            border-radius: 5px;
            min-height: 28px;
        }
        QScrollBar:horizontal {
            background: transparent;
            height: 10px;
            margin: 4px;
        }
        QScrollBar::handle:horizontal {
            background: #d2b083;
            border-radius: 5px;
            min-width: 28px;
        }
        QScrollBar::add-line,
        QScrollBar::sub-line,
        QScrollBar::add-page,
        QScrollBar::sub-page {
            background: transparent;
            border: none;
        }
        """

    def on_bulk_refresh(self) -> None:
        self.browser.on_bulk_refresh()

    def set_bulk_status(self, mm: int | None, ss: int | None) -> None:
        self.browser.set_bulk_status(mm, ss)

    def get_selected_product_ids(self) -> List[int]:
        return self.browser.get_selected_product_ids()

    def get_selected_product_gids(self) -> List[str]:
        return self.browser.get_selected_product_gids()
