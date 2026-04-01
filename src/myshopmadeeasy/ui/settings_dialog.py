from __future__ import annotations

import json
import platform
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtCore import QSettings, pyqtSignal, QUrl, Qt
from PyQt6.QtGui import QDesktopServices, QGuiApplication
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QTabWidget,
    QWidget,
    QLabel,
    QLineEdit,
    QPushButton,
    QMessageBox,
    QFormLayout,
    QCheckBox,
    QGroupBox,
    QComboBox,
    QSpinBox,
    QSizePolicy,
    QFileDialog,
    QDialogButtonBox,
    QInputDialog,
    QScrollArea,
)

from myshopmadeeasy.db.database import open_or_create_db
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.thumb_loader import ThumbLoader
from myshopmadeeasy.ui.settings_store import (
    SETTINGS_KEY_AI_OLLAMA_MODEL,
    SETTINGS_KEY_AI_OLLAMA_URL,
    SETTINGS_KEY_AI_SERVER_API_KEY,
    SETTINGS_KEY_AI_SERVER_MODEL,
    SETTINGS_KEY_AI_SERVER_URL,
    SETTINGS_KEY_CATEGORY_SUGGEST_MODE,
)
from myshopmadeeasy.utils.cache_utils import get_directory_size_bytes, format_size_gb


SETTINGS_ORG = "myshopmadeeasy"
SETTINGS_APP = "myshopmadeeasy"
SETTINGS_KEY_BULK_AUTO_ENABLED = "bulk/auto_enabled"
SETTINGS_KEY_BULK_STALE_HOURS = "bulk/stale_hours"


@dataclass
class SettingsResult:
    shop_domain: str
    access_token: str
    api_version: str


class RebindCredentialsDialog(QDialog):
    def __init__(
        self, *, shop_domain: str, access_token: str, api_version: str, parent=None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Rebind database (wipe)")
        self.resize(520, 180)

        lay = QVBoxLayout(self)
        hint = QLabel(
            "Enter credentials for the shop you want this database to bind to.\n"
            "This flow can wipe all synced shop data."
        )
        hint.setWordWrap(True)
        lay.addWidget(hint)

        form = QFormLayout()
        self.shop_domain_edit = QLineEdit(str(shop_domain or ""))
        self.shop_domain_edit.setPlaceholderText("your-shop.myshopify.com")
        self.access_token_edit = QLineEdit(str(access_token or ""))
        self.access_token_edit.setPlaceholderText("shpat_...")
        self.access_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.api_version_edit = QLineEdit(str(api_version or "2025-10"))
        self.api_version_edit.setPlaceholderText("2025-10")
        form.addRow("Shop domain", self.shop_domain_edit)
        form.addRow("Admin token", self.access_token_edit)
        form.addRow("API version", self.api_version_edit)
        lay.addLayout(form)

        btns = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        lay.addWidget(btns)

    def values(self) -> tuple[str, str, str]:
        return (
            str(self.shop_domain_edit.text() or "").strip(),
            str(self.access_token_edit.text() or "").strip(),
            str(self.api_version_edit.text() or "").strip() or "2025-10",
        )


class SettingsDialog(QDialog):
    """
    Tabs:
      - Algemeen: app-level preferences (QSettings)
      - Shopify credentials: save to DB (preferred) + optional to QSettings as fallback
      - App gegevens: subscription/license placeholders (QSettings)

    Notes:
      - Shopify credentials should be stored in the DB (shopify_config) for the opened SQLite database.
      - QSettings can store a default shop domain (useful for Open Admin URLs).
    """

    shopify_saved = pyqtSignal()
    KEY_LAST_DB = "last_db_path"
    KEY_SHOP_DOMAIN = "shop_domain_default"
    KEY_SHOP_ADMIN_DISPLAY_DOMAIN = "shop_admin_display_domain"
    KEY_SHOP_DISPLAY_NAME = "shop_display_name"
    KEY_SHOP_DISPLAY_NAME_MAP_JSON = "shop_display_name_map_json"
    KEY_UI_DEFAULT_VIEW = "ui_default_view"  # deprecated; kept for backward compatibility
    KEY_LICENSE_KEY = "license_key"
    KEY_LICENSE_EMAIL = "license_email"
    KEY_LICENSE_STATUS = "license_status"
    KEY_LICENSE_LAST_CHECK = "license_last_check"
    KEY_SHOPIFY_APP_API_KEY = "shopify_app_api_key"
    KEY_SHOPIFY_APP_API_SECRET = "shopify_app_api_secret"
    KEY_SHOPIFY_APP_REDIRECT_URL = "shopify_app_redirect_url"
    KEY_PREFERRED_BROWSER = "preferred_browser"  # chrome/edge/safari/firefox
    KEY_BROWSER_PROFILE_DEFAULT = (
        "browser_profile_default"  # e.g. "Default", "Profile 1"
    )
    KEY_BROWSER_PROFILE_MAP_JSON = (
        "browser_profile_map_json"  # JSON dict: {shop_domain: profile_dir}
    )
    KEY_BULK_STALE_HOURS = "bulk_stale_hours"
    KEY_IMAGE_DISK_CACHE_DIR = "cache/images_disk_dir"
    KEY_IMAGE_DISK_CACHE_MODE = "cache/images_disk_mode"
    KEY_IMAGE_DISK_CACHE_MAX_GB = "cache/images_disk_max_gb"
    KEY_IMAGE_DISK_CACHE_MAX_FILES = "cache/images_disk_max_files"
    EST_PRIMARY_THUMB_BYTES = 150 * 1024
    EST_PRIMARY_IMAGE_BYTES = 500 * 1024
    EST_ALL_IMAGE_BYTES = 400 * 1024

    def __init__(
        self,
        db: Optional[ProductDatabase] = None,
        parent=None,
        on_bulk_sync_requested: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.on_bulk_sync_requested = on_bulk_sync_requested
        self.settings = QSettings(SETTINGS_ORG, SETTINGS_APP)

        self.setWindowTitle("Instellingen")
        self.resize(720, 520)
        self.setSizeGripEnabled(True)

        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        self._tab_general()
        self._tab_shopify()
        self._tab_app_data()

        # Footer
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Annuleren")
        self.btn_ok = QPushButton("Opslaan en sluiten")
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_ok)
        outer.addLayout(footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_ok.clicked.connect(self.accept)
        self._fit_to_screen()

    def _add_scroll_tab(self, content: QWidget, title: str) -> None:
        scroll = QScrollArea(self.tabs)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setWidget(content)
        self.tabs.addTab(scroll, title)

    def _fit_to_screen(self) -> None:
        screen = self.screen()
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            return

        available = screen.availableGeometry()
        max_width = max(520, int(available.width() * 0.92))
        max_height = max(420, int(available.height() * 0.88))
        hint = self.sizeHint()
        target_width = min(max(640, hint.width(), self.width()), max_width)
        target_height = min(max(420, min(hint.height(), self.height())), max_height)
        self.resize(target_width, target_height)

    # -----------------
    # Tab: Algemeen
    # -----------------
    def _detect_chrome_profiles(self) -> list[tuple[str, str]]:
        """
        Returns list of (profile_dir, label).
        profile_dir examples: 'Default', 'Profile 1'
        label is human-friendly name read from Preferences if possible.
        """
        out: list[tuple[str, str]] = []
        os_name = platform.system().lower()

        if os_name == "darwin":
            base = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
        elif os_name == "windows":
            base = Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
        else:
            base = Path.home() / ".config" / "google-chrome"

        if not base.exists():
            return out

        candidates: list[str] = []
        if (base / "Default").is_dir():
            candidates.append("Default")
        for p in sorted(base.glob("Profile *")):
            if p.is_dir():
                candidates.append(p.name)

        for prof in candidates:
            label = prof
            pref = base / prof / "Preferences"
            if pref.exists():
                try:
                    obj = json.loads(pref.read_text(encoding="utf-8"))
                    name = ((obj.get("profile") or {}).get("name") or "").strip()
                    if name:
                        label = f"{name} ({prof})"
                except Exception:
                    pass
            out.append((prof, label))

        return out

    def _tab_general(self) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        box = QGroupBox("Algemeen")
        form = QFormLayout(box)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.last_db_label = QLabel(
            str(self.settings.value(self.KEY_LAST_DB, "") or "—")
        )
        self.last_db_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        form.addRow("Laatst gebruikte DB", self.last_db_label)

        self.btn_reset_last_db = QPushButton("Reset")
        self.btn_reset_last_db.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.btn_reset_last_db.clicked.connect(self._reset_last_db)
        row_reset = QHBoxLayout()
        row_reset.addWidget(self.btn_reset_last_db)
        row_reset.addStretch(1)
        form.addRow(row_reset)

        self.btn_reset_product_view_state = QPushButton("Reset productweergave-status")
        self.btn_reset_product_view_state.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.btn_reset_product_view_state.setToolTip(
            "Wis de opgeslagen laatst gebruikte raster-/tabelweergave per database."
        )
        self.btn_reset_product_view_state.clicked.connect(
            self._reset_product_view_state
        )
        row_reset_view = QHBoxLayout()
        row_reset_view.addWidget(self.btn_reset_product_view_state)
        row_reset_view.addStretch(1)
        form.addRow(row_reset_view)

        # Bulk sync behavior
        self.bulk_auto_chk = QCheckBox("Auto bulk sync bij openen Producten/Collecties")
        self.bulk_auto_chk.setChecked(
            bool(self.settings.value(SETTINGS_KEY_BULK_AUTO_ENABLED, True))
        )
        form.addRow(self.bulk_auto_chk)

        self.bulk_stale_spin = QSpinBox()
        # 1..720 uur (max 30 dagen) zodat grote shops niet te vaak hoeven te syncen
        self.bulk_stale_spin.setRange(1, 24 * 30)
        # Prefer new key; fall back to legacy key if present
        raw_hours = self.settings.value(SETTINGS_KEY_BULK_STALE_HOURS, None)
        if raw_hours in (None, ""):
            raw_hours = self.settings.value(self.KEY_BULK_STALE_HOURS, 24)
        try:
            self.bulk_stale_spin.setValue(max(1, min(int(raw_hours), 24 * 30)))
        except Exception:
            self.bulk_stale_spin.setValue(24)
        form.addRow("Bulk stale window", self.bulk_stale_spin)

        def _toggle_bulk_hours(_checked: bool) -> None:
            try:
                self.bulk_stale_spin.setEnabled(bool(self.bulk_auto_chk.isChecked()))
            except Exception:
                pass

        self.bulk_auto_chk.toggled.connect(_toggle_bulk_hours)
        _toggle_bulk_hours(self.bulk_auto_chk.isChecked())

        self.btn_save_general = QPushButton("Opslaan")
        self.btn_save_general.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.btn_save_general.clicked.connect(self._save_general)
        row_save = QHBoxLayout()
        row_save.addWidget(self.btn_save_general)
        row_save.addStretch(1)
        form.addRow(row_save)

        lay.addWidget(box)

        box_ai = QGroupBox("AI categorie-suggesties")
        form_ai = QFormLayout(box_ai)
        form_ai.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form_ai.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form_ai.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.category_suggest_mode_combo = QComboBox()
        self.category_suggest_mode_combo.addItem("Heuristiek", "heuristic")
        self.category_suggest_mode_combo.addItem("AI lokaal (Ollama)", "ai_local")
        self.category_suggest_mode_combo.addItem("AI server", "ai_server")
        current_mode = str(
            self.settings.value(SETTINGS_KEY_CATEGORY_SUGGEST_MODE, "heuristic") or "heuristic"
        ).strip() or "heuristic"
        idx = max(0, self.category_suggest_mode_combo.findData(current_mode))
        self.category_suggest_mode_combo.setCurrentIndex(idx)
        form_ai.addRow("Standaard suggestie", self.category_suggest_mode_combo)

        self.ai_ollama_url_edit = QLineEdit(
            str(self.settings.value(SETTINGS_KEY_AI_OLLAMA_URL, "http://localhost:11434") or "http://localhost:11434")
        )
        self.ai_ollama_url_edit.setPlaceholderText("http://localhost:11434")
        form_ai.addRow("Ollama URL", self.ai_ollama_url_edit)

        self.ai_ollama_model_edit = QLineEdit(
            str(self.settings.value(SETTINGS_KEY_AI_OLLAMA_MODEL, "") or "")
        )
        self.ai_ollama_model_edit.setPlaceholderText("bijv. qwen3:8b")
        form_ai.addRow("Ollama model", self.ai_ollama_model_edit)

        self.ai_server_url_edit = QLineEdit(
            str(
                self.settings.value(
                    SETTINGS_KEY_AI_SERVER_URL,
                    "https://api.openai.com/v1/chat/completions",
                )
                or "https://api.openai.com/v1/chat/completions"
            )
        )
        self.ai_server_url_edit.setPlaceholderText("https://api.openai.com/v1/chat/completions")
        form_ai.addRow("Server endpoint", self.ai_server_url_edit)

        self.ai_server_model_edit = QLineEdit(
            str(self.settings.value(SETTINGS_KEY_AI_SERVER_MODEL, "") or "")
        )
        self.ai_server_model_edit.setPlaceholderText("bijv. gpt-4.1-mini")
        form_ai.addRow("Server model", self.ai_server_model_edit)

        self.ai_server_api_key_edit = QLineEdit(
            str(self.settings.value(SETTINGS_KEY_AI_SERVER_API_KEY, "") or "")
        )
        self.ai_server_api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.ai_server_api_key_edit.setPlaceholderText("Bearer API key")
        form_ai.addRow("Server API key", self.ai_server_api_key_edit)

        ai_help = QLabel(
            "AI kiest alleen uit een lokale shortlist van Shopify-categorieën. "
            "Dat houdt de suggestie controleerbaar."
        )
        ai_help.setWordWrap(True)
        form_ai.addRow("", ai_help)

        lay.addWidget(box_ai)

        # Cache tools (optional)
        box2 = QGroupBox("Cache")
        form2 = QFormLayout(box2)
        form2.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form2.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form2.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.thumb_cache_dir = QLabel("~/.myshopmadeeasy/thumb_cache/")
        form2.addRow("Thumbnail cache", self.thumb_cache_dir)

        raw_max_gb = self.settings.value(self.KEY_IMAGE_DISK_CACHE_MAX_GB, 15)
        try:
            max_gb = int(raw_max_gb)
        except Exception:
            max_gb = 15
        max_gb = max(0, min(max_gb, 2000))
        self.image_disk_cache_max_gb_spin = QSpinBox()
        self.image_disk_cache_max_gb_spin.setRange(0, 2000)
        self.image_disk_cache_max_gb_spin.setValue(max_gb)
        form2.addRow("Max disk cache size (GB)", self.image_disk_cache_max_gb_spin)

        cache_help = QLabel(
            "Disk cache stores downloaded image bytes. "
            "The app automatically keeps more important images longer and removes less important cached files first when the cache gets tight. "
            "Set the size to 0 GB to disable disk caching."
        )
        cache_help.setWordWrap(True)
        form2.addRow("", cache_help)

        self.btn_clear_thumb_cache = QPushButton("Clear thumbnail cache")
        self.btn_clear_thumb_cache.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.btn_clear_thumb_cache.clicked.connect(self._clear_thumb_cache_info)
        row_clear = QHBoxLayout()
        row_clear.addWidget(self.btn_clear_thumb_cache)
        row_clear.addStretch(1)
        form2.addRow(row_clear)

        image_cache_box = QGroupBox("Image Cache")
        image_cache_form = QFormLayout(image_cache_box)
        image_cache_form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        image_cache_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        image_cache_form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.current_cache_dir_label = QLabel("")
        self.current_cache_dir_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.current_cache_size_label = QLabel("Current size: 0.0 GB")
        self.current_cache_files_label = QLabel("Current files: 0")
        self.cache_db_inventory_label = QLabel("Database images: —")
        self.cache_estimates_label = QLabel("Estimated cache needed: —")
        self.cache_estimates_label.setWordWrap(True)
        image_cache_form.addRow("Current cache directory", self.current_cache_dir_label)
        image_cache_form.addRow("Current usage", self.current_cache_size_label)
        image_cache_form.addRow("Current files", self.current_cache_files_label)
        image_cache_form.addRow("Images in DB", self.cache_db_inventory_label)
        image_cache_form.addRow("Estimated needed", self.cache_estimates_label)

        cache_dir_btns = QHBoxLayout()
        self.btn_change_cache_dir = QPushButton("Change cache directory…")
        self.btn_change_cache_dir.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        self.btn_open_cache_dir = QPushButton("Open cache directory")
        self.btn_open_cache_dir.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed
        )
        cache_dir_btns.addWidget(self.btn_change_cache_dir)
        cache_dir_btns.addWidget(self.btn_open_cache_dir)
        cache_dir_btns.addStretch(1)
        image_cache_form.addRow(cache_dir_btns)

        lay.addWidget(box2)
        lay.addWidget(image_cache_box)
        lay.addStretch(1)

        self.btn_change_cache_dir.clicked.connect(self._change_cache_directory)
        self.btn_open_cache_dir.clicked.connect(self._open_cache_directory)
        self.image_disk_cache_max_gb_spin.valueChanged.connect(
            lambda _value: self._refresh_image_cache_info()
        )
        self._refresh_image_cache_info()

        self._add_scroll_tab(w, "Algemeen")

    def _reset_last_db(self) -> None:
        self.settings.setValue(self.KEY_LAST_DB, "")
        self.last_db_label.setText("—")

    def _reset_product_view_state(self) -> None:
        prefix = "ui/product_browser/last_view_mode/"
        try:
            for key in list(self.settings.allKeys()):
                key_s = str(key or "")
                if key_s.startswith(prefix):
                    self.settings.remove(key_s)
        except Exception:
            pass
        QMessageBox.information(
            self,
            "Instellingen",
            "Weergavestatus gewist. Heropen Producten om toe te passen.",
        )

    def _clear_thumb_cache_info(self) -> None:
        cache_dir = self._current_cache_dir_path()
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Clear cache")
        box.setText("Delete all cached image files?")
        box.setInformativeText(str(cache_dir))
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        btn_delete = box.addButton("Delete cache", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() is not btn_delete:
            return
        try:
            ThumbLoader.cleanup_cache_dir(cache_dir, max_bytes=0, max_files=0)
        except Exception as e:
            QMessageBox.critical(self, "Cache", str(e))
            return
        self._refresh_image_cache_info()
        QMessageBox.information(self, "Cache", "Cache cleared.")

    def _current_cache_dir_path(self) -> Path:
        return Path(ThumbLoader.disk_cache_dir()).expanduser()

    def _db_image_inventory(self) -> dict[str, int]:
        empty = {
            "products": 0,
            "products_with_image": 0,
            "image_rows": 0,
        }
        if self.db is None:
            return empty
        try:
            products = int(
                (self.db.conn.execute("SELECT COUNT(*) FROM products").fetchone() or [0])[0] or 0
            )
        except Exception:
            products = 0
        try:
            row = self.db.conn.execute(
                """
                SELECT
                  COUNT(DISTINCT product_id) AS products_with_image,
                  COUNT(*) AS image_rows
                FROM product_media
                WHERE COALESCE(url,'') <> ''
                  AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
                """
            ).fetchone()
            products_with_image = int((row[0] if row else 0) or 0)
            image_rows = int((row[1] if row else 0) or 0)
        except Exception:
            products_with_image = 0
            image_rows = 0
        return {
            "products": products,
            "products_with_image": products_with_image,
            "image_rows": image_rows,
        }

    @staticmethod
    def _format_size_bytes(num_bytes: int) -> str:
        try:
            amount = float(int(num_bytes or 0))
        except Exception:
            return "0 B"
        units = ["B", "KB", "MB", "GB", "TB"]
        idx = 0
        while amount >= 1024 and idx < len(units) - 1:
            amount /= 1024.0
            idx += 1
        if idx == 0:
            return f"{int(amount)} {units[idx]}"
        return f"{amount:.1f} {units[idx]}"

    def _cache_estimate_lines(self, inventory: dict[str, int]) -> list[str]:
        products_with_image = int(inventory.get("products_with_image") or 0)
        image_rows = int(inventory.get("image_rows") or 0)
        thumb_bytes = products_with_image * int(self.EST_PRIMARY_THUMB_BYTES)
        primary_bytes = products_with_image * int(self.EST_PRIMARY_IMAGE_BYTES)
        all_bytes = image_rows * int(self.EST_ALL_IMAGE_BYTES)
        configured_limit = self._format_size_bytes(
            int(self.image_disk_cache_max_gb_spin.value()) * (1024 ** 3)
        )
        return [
            f"Overview thumbnails reference: ~{self._format_size_bytes(thumb_bytes)}",
            f"Primary product images reference: ~{self._format_size_bytes(primary_bytes)}",
            f"All known images reference: ~{self._format_size_bytes(all_bytes)}",
            f"Configured cache limit: {configured_limit}",
            "The app keeps the most useful cached images first and trims less important ones when needed.",
        ]

    def _refresh_image_cache_info(self) -> None:
        cache_dir = self._current_cache_dir_path()
        size_bytes, files_count = ThumbLoader.cache_usage(cache_dir)
        inventory = self._db_image_inventory()
        self.thumb_cache_dir.setText(str(cache_dir))
        self.current_cache_dir_label.setText(str(cache_dir))
        self.current_cache_size_label.setText(
            f"{format_size_gb(size_bytes)} / {format_size_gb(ThumbLoader.disk_cache_max_bytes())}"
        )
        self.current_cache_files_label.setText(
            f"{int(files_count):,}".replace(",", ".")
        )
        self.cache_db_inventory_label.setText(
            (
                f"Products: {int(inventory.get('products') or 0):,}  |  "
                f"Products with image: {int(inventory.get('products_with_image') or 0):,}  |  "
                f"Total images: {int(inventory.get('image_rows') or 0):,}"
            ).replace(",", ".")
        )
        self.cache_estimates_label.setText("\n".join(self._cache_estimate_lines(inventory)))

    def _open_cache_directory(self) -> None:
        cache_dir = self._current_cache_dir_path()
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(
                self,
                "Cache directory",
                f"Could not access cache directory:\n\n{e}",
            )
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(cache_dir)))

    def _change_cache_directory(self) -> None:
        old_dir = self._current_cache_dir_path()
        selected = QFileDialog.getExistingDirectory(
            self,
            "Select image cache directory",
            str(old_dir),
        )
        if not selected:
            return

        new_dir = Path(selected).expanduser()
        try:
            old_resolved = old_dir.resolve()
        except Exception:
            old_resolved = old_dir
        try:
            new_resolved = new_dir.resolve()
        except Exception:
            new_resolved = new_dir
        if old_resolved == new_resolved:
            return

        try:
            new_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            QMessageBox.critical(
                self,
                "Cache directory",
                f"Could not create cache directory:\n\n{e}",
            )
            return

        old_size_gb = format_size_gb(get_directory_size_bytes(old_dir))
        self.settings.setValue(self.KEY_IMAGE_DISK_CACHE_DIR, str(new_dir))
        ThumbLoader.reload_cache_root()
        self._refresh_image_cache_info()

        QMessageBox.information(
            self,
            "Cache directory updated",
            "The new cache directory will be used from now on.\n\n"
            "Previous cache directory:\n"
            f"{old_dir}\n\n"
            "Current size:\n"
            f"{old_size_gb}\n\n"
            "The old cache was NOT deleted.\n"
            "You may remove it manually if desired.",
        )

    # -----------------
    # Tab: Shopify credentials
    # -----------------
    def _tab_shopify(self) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        info = QLabel(
            "<b>Shopify koppeling</b><br/>"
            "Voor sync gebruikt deze app alleen <b>Shop domain</b>, <b>Admin token</b> en <b>API version</b> "
            "(opgeslagen per database).<br/>"
            "<b>API key</b>, <b>API secret</b> en <b>Redirect URL</b> zijn optioneel, bedoeld voor een latere OAuth-flow, "
            "en hebben nu geen effect op sync/upload."
        )
        info.setWordWrap(True)
        lay.addWidget(info)

        # Load from DB if available
        db_cfg = self.db.get_shopify_config() if self.db else None
        default_domain = str(
            self.settings.value(self.KEY_SHOP_DOMAIN, "") or ""
        ).strip()

        # -------------------------
        # Section 1: Admin API token (per DB)
        # -------------------------
        box_admin = QGroupBox("1) Sync credentials (verplicht, per database)")
        form_admin = QFormLayout(box_admin)
        form_admin.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form_admin.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form_admin.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        bound_db_shop = ""
        bound_has_token = False
        bound_verified_myshop = False
        if self.db is not None:
            try:
                bound_db_shop = str(self.db.get_db_shop_domain() or "").strip()
            except Exception:
                bound_db_shop = ""
        try:
            bound_has_token = bool(str((db_cfg or {}).get("access_token") or "").strip())
        except Exception:
            bound_has_token = False
        try:
            bound_verified_myshop = bool(
                str((db_cfg or {}).get("verified_myshopify_domain") or "").strip()
            )
        except Exception:
            bound_verified_myshop = False

        initial_shop_domain = str((db_cfg or {}).get("shop_domain") or "").strip()
        if bound_db_shop:
            initial_shop_domain = bound_db_shop

        self.shop_domain_edit = QLineEdit(initial_shop_domain)
        self.shop_domain_edit.setPlaceholderText("your-shop.myshopify.com")
        self._shop_domain_locked = bool(
            bound_db_shop and (bound_has_token or bound_verified_myshop)
        )
        if self.settings.contains(self.KEY_SHOP_ADMIN_DISPLAY_DOMAIN):
            initial_display_domain = str(
                self.settings.value(self.KEY_SHOP_ADMIN_DISPLAY_DOMAIN, "") or ""
            ).strip()
        else:
            initial_display_domain = str(self.shop_domain_edit.text() or "").strip()
        initial_display_name = self.get_shop_display_name(initial_shop_domain or bound_db_shop or default_domain)
        self.shop_display_domain_edit = QLineEdit(initial_display_domain)
        self.shop_display_domain_edit.setPlaceholderText(
            "maison-quotidien.myshopify.com or maisonquotidien.com"
        )
        self.shop_display_domain_edit.setToolTip(
            "Used for Open Admin URLs and UI display only. "
            "Not used for DB binding checks or Shopify writes."
        )
        self.shop_display_name_edit = QLineEdit(initial_display_name)
        self.shop_display_name_edit.setPlaceholderText("Bijv. Maison Quotidien")
        self.shop_display_name_edit.setToolTip(
            "Used for the dashboard title and other UI labels only. "
            "Not used for DB binding checks or Shopify writes."
        )

        self.access_token_edit = QLineEdit(
            str((db_cfg or {}).get("access_token") or "")
        )
        self.access_token_edit.setPlaceholderText("shpat_...")
        self.access_token_edit.setEchoMode(QLineEdit.EchoMode.Password)

        self.api_version_edit = QLineEdit(
            str((db_cfg or {}).get("api_version") or "2025-10")
        )
        self.api_version_edit.setPlaceholderText("2025-10")

        form_admin.addRow("Shop domain", self.shop_domain_edit)
        form_admin.addRow(
            "Admin / display domain (optional)",
            self.shop_display_domain_edit,
        )
        form_admin.addRow("Shop name in UI (optional)", self.shop_display_name_edit)
        form_admin.addRow("Admin token (shpat...)", self.access_token_edit)
        form_admin.addRow("API version", self.api_version_edit)

        if self._shop_domain_locked:
            self.shop_domain_edit.setReadOnly(True)
            self.shop_domain_edit.setClearButtonEnabled(False)
            lock_note = QLabel(
                "This database is bound to a shop. To switch shops, create a new database."
            )
            lock_note.setWordWrap(True)
            form_admin.addRow("", lock_note)

        if not db_cfg and default_domain:
            self.shop_domain_edit.setText(default_domain)
            form_admin.addRow("Opmerking", QLabel("App-default domain (niet uit DB)."))

        self.chk_store_domain_as_default = QCheckBox(
            "Bewaar shop domain ook als app-default (voor Open Admin fallback)"
        )
        self.chk_store_domain_as_default.setChecked(True)
        form_admin.addRow(self.chk_store_domain_as_default)

        admin_btns = QHBoxLayout()
        self.btn_test_shopify = QPushButton("Test verbinding")
        self.btn_save_shopify = QPushButton("Opslaan (naar DB)")
        admin_btns.addWidget(self.btn_test_shopify)
        admin_btns.addWidget(self.btn_save_shopify)
        admin_btns.addStretch(1)
        admin_hint = QLabel(
            "Gebruik deze sectie voor bulk sync en upload naar Shopify."
        )
        admin_hint.setWordWrap(True)

        # -------------------------
        # Browser (Open Admin) settings
        # -------------------------
        box_browser = QGroupBox("2) Browser (Open Admin)")
        form_browser = QFormLayout(box_browser)
        form_browser.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form_browser.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form_browser.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.browser_combo = QComboBox()
        self.browser_combo.addItems(["chrome", "edge", "safari", "firefox"])
        self.browser_combo.setCurrentText(
            str(self.settings.value(self.KEY_PREFERRED_BROWSER, "chrome") or "chrome")
            .strip()
            .lower()
        )
        form_browser.addRow("Preferred browser", self.browser_combo)

        self.profile_combo = QComboBox()
        profiles = self._detect_chrome_profiles()
        if not profiles:
            self.profile_combo.addItem("(no Chrome profiles detected)", "")
        else:
            for prof_dir, label in profiles:
                self.profile_combo.addItem(label, prof_dir)

        shop_for_map = (self.shop_domain_edit.text() or "").strip()
        stored_prof = self.get_browser_profile(shop_for_map)
        if stored_prof:
            idx = self.profile_combo.findData(stored_prof)
            if idx >= 0:
                self.profile_combo.setCurrentIndex(idx)

        self.chk_profile_per_shop = QCheckBox("Remember profile per shop domain")
        self.chk_profile_per_shop.setChecked(True)

        form_browser.addRow("Chrome profile", self.profile_combo)
        form_browser.addRow(self.chk_profile_per_shop)

        browser_btns = QHBoxLayout()
        self.btn_save_browser = QPushButton("Save browser settings")
        self.btn_test_open_admin = QPushButton("Test Open Admin")
        browser_btns.addWidget(self.btn_save_browser)
        browser_btns.addWidget(self.btn_test_open_admin)
        browser_btns.addStretch(1)

        # -------------------------
        # Section 2: App credentials (app-wide QSettings)
        # -------------------------
        box_app = QGroupBox("3) OAuth app-velden (optioneel, nu niet actief)")
        form_app = QFormLayout(box_app)
        form_app.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form_app.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form_app.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow
        )

        self.app_api_key_edit = QLineEdit(
            str(self.settings.value(self.KEY_SHOPIFY_APP_API_KEY, "") or "")
        )
        self.app_api_key_edit.setPlaceholderText(
            "API key (optioneel, momenteel ongebruikt)"
        )

        self.app_api_secret_edit = QLineEdit(
            str(self.settings.value(self.KEY_SHOPIFY_APP_API_SECRET, "") or "")
        )
        self.app_api_secret_edit.setPlaceholderText(
            "API secret (optioneel, momenteel ongebruikt)"
        )
        self.app_api_secret_edit.setEchoMode(QLineEdit.EchoMode.Password)

        self.app_redirect_url_edit = QLineEdit(
            str(self.settings.value(self.KEY_SHOPIFY_APP_REDIRECT_URL, "") or "")
        )
        self.app_redirect_url_edit.setPlaceholderText(
            "https://.../auth/callback (optioneel, momenteel ongebruikt)"
        )

        form_app.addRow("API key", self.app_api_key_edit)
        form_app.addRow("API secret", self.app_api_secret_edit)
        form_app.addRow("Redirect URL", self.app_redirect_url_edit)

        app_btns = QHBoxLayout()
        self.btn_save_app_creds = QPushButton("Opslaan (app-wide, alleen bewaren)")
        app_btns.addWidget(self.btn_save_app_creds)
        app_btns.addStretch(1)
        oauth_hint = QLabel(
            "Deze velden worden nu alleen bewaard in app-instellingen en nog niet gebruikt door sync, verify of upload."
        )
        oauth_hint.setWordWrap(True)

        box_advanced = QGroupBox("Advanced")
        advanced_lay = QVBoxLayout(box_advanced)
        self.btn_create_new_db = QPushButton("Create new database for another shop…")
        self.btn_rebind_wipe = QPushButton(
            "Rebind this database to another shop (wipe) …"
        )
        self.btn_reset_shop_binding = QPushButton("Reset Shopify binding…")
        self.btn_reset_shop_binding.setVisible(self.db is not None)
        advanced_lay.addWidget(self.btn_create_new_db)
        advanced_lay.addWidget(self.btn_rebind_wipe)
        advanced_lay.addWidget(self.btn_reset_shop_binding)

        # Layout
        lay.addWidget(box_admin)
        lay.addLayout(admin_btns)
        lay.addWidget(admin_hint)
        lay.addSpacing(10)
        lay.addWidget(box_browser)
        lay.addLayout(browser_btns)
        lay.addSpacing(10)
        lay.addWidget(box_app)
        lay.addLayout(app_btns)
        lay.addWidget(oauth_hint)
        lay.addSpacing(10)
        lay.addWidget(box_advanced)
        lay.addStretch(1)

        # Wire
        self.btn_test_shopify.clicked.connect(self._test_shopify)
        self.btn_save_shopify.clicked.connect(self._save_shopify)
        self.btn_save_app_creds.clicked.connect(self._save_shopify_app_creds)

        self.btn_save_browser.clicked.connect(self._save_browser_settings)
        self.btn_test_open_admin.clicked.connect(self._test_open_admin)
        self.shop_domain_edit.textChanged.connect(
            self._on_shop_domain_changed_for_profile
        )
        self.btn_create_new_db.clicked.connect(
            self._create_new_database_for_another_shop
        )
        self.btn_rebind_wipe.clicked.connect(self._rebind_database_with_wipe)
        self.btn_reset_shop_binding.clicked.connect(self._reset_shopify_binding)

        self._add_scroll_tab(w, "Shopify credentials")

    def _save_general(self, *, notify: bool = True) -> bool:
        try:
            # Bulk sync settings
            try:
                self.settings.setValue(
                    SETTINGS_KEY_BULK_AUTO_ENABLED, bool(self.bulk_auto_chk.isChecked())
                )
            except Exception:
                self.settings.setValue(SETTINGS_KEY_BULK_AUTO_ENABLED, True)

            self.settings.setValue(
                SETTINGS_KEY_BULK_STALE_HOURS, int(self.bulk_stale_spin.value())
            )
            # Keep legacy key in sync for backward compatibility
            self.settings.setValue(
                self.KEY_BULK_STALE_HOURS, int(self.bulk_stale_spin.value())
            )
            self.settings.setValue(
                self.KEY_IMAGE_DISK_CACHE_MAX_GB,
                int(self.image_disk_cache_max_gb_spin.value()),
            )
            cache_size_gb = int(self.image_disk_cache_max_gb_spin.value())
            mode = ThumbLoader.CACHE_MODE_AUTO
            if cache_size_gb <= 0:
                mode = ThumbLoader.CACHE_MODE_NONE
                self.settings.setValue(self.KEY_IMAGE_DISK_CACHE_MAX_GB, 0)
            cache_enabled = cache_size_gb > 0
            self.settings.setValue(ThumbLoader.KEY_IMAGE_DISK_CACHE_ENABLED, cache_enabled)
            self.settings.setValue(self.KEY_IMAGE_DISK_CACHE_MODE, mode)
            self.settings.setValue(
                SETTINGS_KEY_CATEGORY_SUGGEST_MODE,
                str(self.category_suggest_mode_combo.currentData() or "heuristic"),
            )
            self.settings.setValue(
                SETTINGS_KEY_AI_OLLAMA_URL,
                str(self.ai_ollama_url_edit.text() or "").strip() or "http://localhost:11434",
            )
            self.settings.setValue(
                SETTINGS_KEY_AI_OLLAMA_MODEL,
                str(self.ai_ollama_model_edit.text() or "").strip(),
            )
            self.settings.setValue(
                SETTINGS_KEY_AI_SERVER_URL,
                str(self.ai_server_url_edit.text() or "").strip() or "https://api.openai.com/v1/chat/completions",
            )
            self.settings.setValue(
                SETTINGS_KEY_AI_SERVER_MODEL,
                str(self.ai_server_model_edit.text() or "").strip(),
            )
            self.settings.setValue(
                SETTINGS_KEY_AI_SERVER_API_KEY,
                str(self.ai_server_api_key_edit.text() or "").strip(),
            )
            ThumbLoader.reload_cache_root()
            new_max_bytes = 0 if not cache_enabled else int(self.image_disk_cache_max_gb_spin.value()) * (1024 ** 3)
            new_max_files = int(ThumbLoader.disk_cache_max_files())
            self._maybe_prompt_cache_cleanup_after_limit_change(
                max_bytes=new_max_bytes,
                max_files=new_max_files,
            )
            self._refresh_image_cache_info()

            if notify:
                QMessageBox.information(self, "Instellingen", "Opgeslagen.")
            return True
        except Exception as e:
            QMessageBox.critical(self, "Instellingen", str(e))
            return False

    def _maybe_prompt_cache_cleanup_after_limit_change(
        self,
        *,
        max_bytes: int,
        max_files: int,
    ) -> None:
        try:
            cache_root = ThumbLoader.disk_cache_dir()
            usage_bytes, usage_files = ThumbLoader.cache_usage(cache_root)
        except Exception:
            return

        if usage_bytes <= int(max_bytes) and usage_files <= int(max_files):
            return

        current_gb = float(usage_bytes) / float(1024 ** 3)
        limit_gb = float(max_bytes) / float(1024 ** 3)

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Cache cleanup")
        box.setText(
            f"Cache is currently {current_gb:.2f} GB but the limit is {limit_gb:.2f} GB. Clean up now?"
        )
        btn_later = box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        btn_clean = box.addButton("Clean now", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(btn_clean)
        box.exec()
        if box.clickedButton() is not btn_clean:
            return

        try:
            ThumbLoader.cleanup_cache_dir(
                cache_root,
                max_bytes=int(max_bytes),
                max_files=int(max_files),
            )
        except Exception:
            return

    def _test_shopify(self) -> None:
        shop = (self.shop_domain_edit.text() or "").strip()
        token = (self.access_token_edit.text() or "").strip()
        ver = (self.api_version_edit.text() or "").strip() or "2025-10"

        if not shop or not token:
            QMessageBox.warning(
                self,
                "Shopify",
                "Enter a shop domain and Admin token first.",
            )
            return

        try:
            client = ShopifyClient(shop_url=shop, admin_token=token, api_version=ver)
            identity = client.get_shop_identity()
            name = str(identity.get("name") or "").strip()
            myshopify_domain = str(identity.get("myshopify_domain") or "").strip()

            products_q = """
            query {
              products(first: 1) {
                edges {
                  node {
                    id
                    title
                  }
                }
              }
            }
            """
            try:
                products_data = client._post(products_q, {})
            except Exception as pe:
                QMessageBox.warning(
                    self,
                    "Shopify",
                    "Connection OK, but reading products failed.\n\n"
                    "Likely cause: your Admin token is missing required scopes (read_products).\n\n"
                    "Details:\n"
                    f"{pe}",
                )
                return

            first_title = "(no products returned)"
            try:
                edges = (
                    (products_data.get("products") or {}).get("edges") or []
                    if isinstance(products_data, dict)
                    else []
                )
                if edges:
                    raw_title = str(
                        ((edges[0] or {}).get("node") or {}).get("title") or ""
                    ).strip()
                    first_title = raw_title or "(no products returned)"
            except Exception:
                first_title = "(no products returned)"

            if self.db is not None:
                try:
                    token_shop = self.db.ensure_db_bound_to_token_shop(client)
                except Exception as bind_err:
                    QMessageBox.critical(self, "Shop mismatch", str(bind_err))
                    return
                db_shop = self.db.get_db_shop_domain()
                try:
                    print(f"[settings-test] token_shop={token_shop} db_shop={db_shop}")
                except Exception:
                    pass
                if db_shop:
                    self.shop_domain_edit.setText(db_shop)
                    self.shop_domain_edit.setReadOnly(True)
                    self.shop_domain_edit.setClearButtonEnabled(False)
                    self._shop_domain_locked = True
                    self.shopify_saved.emit()
            else:
                db_shop = ""
            display_domain = str(
                self.settings.value(self.KEY_SHOP_ADMIN_DISPLAY_DOMAIN, "") or ""
            ).strip()

            QMessageBox.information(
                self,
                "Shopify",
                "Connection OK.\n"
                f"Shop: {name or '(unknown)'}\n"
                f"Canonical domain (Shopify): {myshopify_domain or '(unknown)'}\n"
                f"Canonical bound domain (DB): {db_shop or '(unbound)'}\n"
                f"Admin/display domain (QSettings): {display_domain or '(not set)'}\n"
                "Products readable: yes\n"
                f"Sample: {first_title}",
            )
        except Exception as e:
            QMessageBox.critical(self, "Shopify", str(e))

    def _try_bind_existing_unbound_database(
        self, client: ShopifyClient
    ) -> Optional[bool]:
        if self.db is None:
            return False
        try:
            binding = self.db.get_shop_binding()
            counts = self.db.get_local_data_counts()
        except Exception:
            return False

        if binding:
            return False

        products_count = int((counts or {}).get("products_count") or 0)
        pending_count = int((counts or {}).get("pending_count") or 0)
        if products_count <= 0 and pending_count <= 0:
            return False

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Unbound database")
        box.setText("This database has data, but no shop binding exists yet.")
        box.setInformativeText(
            "If this database belongs to the current shop credentials, you can bind it now without wiping.\n\n"
            f"Local products: {products_count}\n"
            f"Pending local changes: {pending_count}"
        )
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        btn_bind = box.addButton(
            "Bind this database to current shop", QMessageBox.ButtonRole.AcceptRole
        )
        btn_rebind = box.addButton(
            "Advanced Rebind (wipe)…", QMessageBox.ButtonRole.DestructiveRole
        )
        box.setDefaultButton(btn_cancel)
        box.exec()

        clicked = box.clickedButton()
        if clicked == btn_rebind:
            self._rebind_database_with_wipe()
            return None
        if clicked != btn_bind:
            return None

        try:
            identity = client.get_shop_identity()
            shop_gid = str(identity.get("shop_gid") or "").strip()
            myshop = str(identity.get("myshopify_domain") or "").strip()
            bound_domain = (self.shop_domain_edit.text() or "").strip() or myshop

            self.db.set_shop_binding(
                bound_domain,
                shop_gid,
                myshop,
                force=False,
                commit=True,
            )
            self.db.set_verified_shop_identity(
                shop_gid=shop_gid,
                myshopify_domain=myshop,
                commit=True,
            )
        except Exception as e:
            QMessageBox.critical(self, "Shop binding", str(e))
            return None

        self.shop_domain_edit.setReadOnly(True)
        self.shop_domain_edit.setClearButtonEnabled(False)
        self._shop_domain_locked = True
        self.shopify_saved.emit()
        QMessageBox.information(
            self,
            "Shop binding",
            "This database is now bound to the current shop.",
        )
        return True

    def _save_shopify_local_preferences(self, shop_domain: str) -> None:
        normalized_shop = str(shop_domain or "").strip()
        if self.chk_store_domain_as_default.isChecked():
            self.settings.setValue(self.KEY_SHOP_DOMAIN, normalized_shop)
        self.settings.setValue(
            self.KEY_SHOP_ADMIN_DISPLAY_DOMAIN,
            str(self.shop_display_domain_edit.text() or "").strip(),
        )
        self._set_shop_display_name(
            normalized_shop,
            str(self.shop_display_name_edit.text() or "").strip(),
        )

    def _save_shopify(self, *, notify: bool = True) -> bool:
        shop = (self.shop_domain_edit.text() or "").strip()
        token = (self.access_token_edit.text() or "").strip()
        ver = (self.api_version_edit.text() or "").strip() or "2025-10"
        display_domain = str(self.shop_display_domain_edit.text() or "").strip()
        display_name = str(self.shop_display_name_edit.text() or "").strip()
        has_any_input = bool(shop or token or display_domain or display_name)

        if not has_any_input:
            return True

        if self.db is None:
            if token:
                QMessageBox.critical(
                    self,
                    "Shopify",
                    "No database is open. Open or create a database before saving Shopify credentials.",
                )
                return False
            if not shop:
                QMessageBox.warning(
                    self,
                    "Shopify",
                    "Shop domain is required to save admin/display settings.",
                )
                return False
            self._save_shopify_local_preferences(shop)
            if notify:
                QMessageBox.information(
                    self,
                    "Shopify",
                    "Admin/display settings opgeslagen.\n"
                    "Open een database om ook Shopify credentials op te slaan.",
                )
            return True

        if not shop:
            QMessageBox.warning(self, "Shopify", "Shop domain is required.")
            return False

        existing_cfg = self.db.get_shopify_config() or {}
        db_shop = ""
        try:
            db_shop = self.db.get_db_shop_domain()
        except Exception:
            db_shop = ""
        db_has_token = bool(str(existing_cfg.get("access_token") or "").strip())
        db_verified_myshop = bool(
            str(existing_cfg.get("verified_myshopify_domain") or "").strip()
        )
        db_is_bound = bool(db_shop and (db_has_token or db_verified_myshop))
        if db_is_bound and self._normalized_shop_domain(db_shop) != self._normalized_shop_domain(shop):
            QMessageBox.critical(
                self,
                "Shop binding is locked",
                f"This database is already bound to {db_shop}. To change shop, create a new database.",
            )
            self.shop_domain_edit.setText(db_shop)
            self.shop_domain_edit.setReadOnly(True)
            self.shop_domain_edit.setClearButtonEnabled(False)
            self._shop_domain_locked = True
            return False

        # Prefer saving into DB for this SQLite database
        if not token:
            # allow domain-only save (useful for admin URL), but warn
            ok = QMessageBox.question(
                self,
                "Shopify",
                "Admin token is empty. Save anyway (shop domain only)?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if ok != QMessageBox.StandardButton.Yes:
                return False
        try:
            self.db.set_shopify_config(
                shop_domain=shop, access_token=token, api_version=ver
            )
        except Exception as e:
            QMessageBox.critical(self, "Shopify", f"Saving to the database failed:\n\n{e}")
            return False

        if token:
            try:
                client = ShopifyClient(shop_url=shop, admin_token=token, api_version=ver)
                token_shop = self.db.ensure_db_bound_to_token_shop(client)
                try:
                    print(f"[settings-save] token_shop={token_shop} db_shop={self.db.get_db_shop_domain()}")
                except Exception:
                    pass
            except Exception as bind_err:
                QMessageBox.critical(self, "Shop mismatch", str(bind_err))
                return False

        # Optional: store domain as app-default
        canonical_db_shop = str(self.db.get_db_shop_domain() or "").strip()
        default_shop_to_store = canonical_db_shop or shop
        self._save_shopify_local_preferences(default_shop_to_store)

        saved_cfg = self.db.get_shopify_config()
        db_path = "(unknown)"
        if hasattr(self.db, "db_path"):
            db_path = str(getattr(self.db, "db_path") or "(unknown)")

        saved_shop = str((saved_cfg or {}).get("shop_domain") or "")
        saved_ver = str((saved_cfg or {}).get("api_version") or "")
        if token and canonical_db_shop:
            self.shop_domain_edit.setText(canonical_db_shop)
            self.shop_domain_edit.setReadOnly(True)
            self.shop_domain_edit.setClearButtonEnabled(False)
            self._shop_domain_locked = True
        if notify:
            QMessageBox.information(
                self,
                "Shopify",
                "Saved to the database.\n"
                f"DB: {db_path}\n"
                f"Shop: {saved_shop or '(empty)'}\n"
                f"API: {saved_ver or '(empty)'}",
            )
        self.shopify_saved.emit()
        return True

    def _create_new_database_for_another_shop(self) -> None:
        if self.db is None:
            QMessageBox.warning(self, "Create database", "Open a database first.")
            return

        default_name = str(Path.home() / "myshopmadeeasy-new.sqlite")
        path_text, _ = QFileDialog.getSaveFileName(
            self,
            "Create new database",
            default_name,
            "SQLite database (*.sqlite *.db);;All files (*)",
        )
        if not path_text:
            return

        target = Path(path_text).expanduser()
        new_db: ProductDatabase | None = None
        try:
            conn = open_or_create_db(target)
            new_db = ProductDatabase(conn)
            src_cfg = self.db.get_shopify_config() or {}
            if src_cfg:
                new_db.set_shopify_config(
                    shop_domain=str(src_cfg.get("shop_domain") or "").strip(),
                    access_token=str(src_cfg.get("access_token") or "").strip(),
                    api_version=str(src_cfg.get("api_version") or "2025-10").strip()
                    or "2025-10",
                    verified_shop_gid=str(
                        src_cfg.get("verified_shop_gid") or ""
                    ).strip()
                    or None,
                    verified_myshopify_domain=str(
                        src_cfg.get("verified_myshopify_domain") or ""
                    ).strip()
                    or None,
                    verified_at=str(src_cfg.get("verified_at") or "").strip() or None,
                )
        except Exception as e:
            QMessageBox.critical(self, "Create database", str(e))
            return
        finally:
            try:
                if new_db is not None:
                    new_db.close()
            except Exception:
                pass

        QMessageBox.information(
            self,
            "Create database",
            "New database created. Open it via File → Open…",
        )

    def _rebind_database_with_wipe(self) -> None:
        if self.db is None:
            QMessageBox.warning(self, "Rebind", "Open a database first.")
            return

        dlg = RebindCredentialsDialog(
            shop_domain=(self.shop_domain_edit.text() or "").strip(),
            access_token=(self.access_token_edit.text() or "").strip(),
            api_version=(self.api_version_edit.text() or "").strip() or "2025-10",
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        shop, token, ver = dlg.values()
        if not shop or not token:
            QMessageBox.warning(
                self, "Rebind", "Shop domain and Admin token are required."
            )
            return

        counts = self.db.get_local_data_counts()
        products_count = int(counts.get("products_count") or 0)
        pending_count = int(counts.get("pending_count") or 0)

        if products_count > 0 or pending_count > 0:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Confirm wipe and rebind")
            box.setText(
                "This will permanently wipe local synced data and bind this database to another shop."
            )
            box.setInformativeText(
                f"Local products: {products_count}\nPending local changes: {pending_count}"
            )
            btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
            btn_new_db = box.addButton(
                "Create new DB instead", QMessageBox.ButtonRole.ActionRole
            )
            btn_wipe = box.addButton(
                "Wipe & Rebind", QMessageBox.ButtonRole.DestructiveRole
            )
            box.setDefaultButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_new_db:
                self._create_new_database_for_another_shop()
                return
            if clicked != btn_wipe:
                return

        try:
            client = ShopifyClient(shop_url=shop, admin_token=token, api_version=ver)
            identity = client.get_shop_identity()
        except Exception as e:
            QMessageBox.critical(self, "Rebind", str(e))
            return

        try:
            self.db.rebind_shop_with_wipe(
                shop_domain=shop,
                access_token=token,
                api_version=ver,
                shop_gid=str(identity.get("shop_gid") or "").strip(),
                myshopify_domain=str(identity.get("myshopify_domain") or "").strip(),
            )
        except Exception as e:
            QMessageBox.critical(self, "Rebind", str(e))
            return

        self.shop_domain_edit.setText(shop)
        self.shop_domain_edit.setReadOnly(True)
        self._shop_domain_locked = True
        self.access_token_edit.setText(token)
        self.api_version_edit.setText(ver)
        self.shopify_saved.emit()

        ask = QMessageBox(self)
        ask.setIcon(QMessageBox.Icon.Question)
        ask.setWindowTitle("Rebind complete")
        ask.setText("Database was wiped and rebound. Run Bulk Sync now?")
        ask.setStandardButtons(
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        )
        ask.setDefaultButton(QMessageBox.StandardButton.No)
        choice = ask.exec()
        if choice == int(QMessageBox.StandardButton.Yes):
            if callable(self.on_bulk_sync_requested):
                try:
                    self.on_bulk_sync_requested()
                except Exception as e:
                    QMessageBox.warning(
                        self,
                        "Bulk Sync",
                        f"Could not start Bulk Sync automatically:\n\n{e}",
                    )
            else:
                QMessageBox.information(
                    self, "Bulk Sync", "Please run Bulk Sync from the main window."
                )

    @staticmethod
    def _normalized_shop_domain(value: str) -> str:
        s = str(value or "").strip().lower()
        if s.startswith("https://"):
            s = s[8:]
        elif s.startswith("http://"):
            s = s[7:]
        return s.strip().strip("/")

    def _reset_shopify_binding(self) -> None:
        if self.db is None:
            QMessageBox.warning(self, "Reset Shopify binding", "Open a database first.")
            return

        existing_cfg = self.db.get_shopify_config() or {}
        existing_shop = str(existing_cfg.get("shop_domain") or "").strip()
        expected = existing_shop or "RESET"
        typed, ok = QInputDialog.getText(
            self,
            "Reset Shopify binding",
            "Type the current shop domain to confirm reset.\n"
            "You can also type RESET.\n\n"
            f"Current domain: {existing_shop or '(none)'}",
        )
        if not ok:
            return
        typed_value = str(typed or "").strip()
        typed_norm = self._normalized_shop_domain(typed_value)
        expected_norm = self._normalized_shop_domain(expected)
        if typed_value.upper() != "RESET" and typed_norm != expected_norm:
            QMessageBox.warning(
                self,
                "Reset Shopify binding",
                "Confirmation did not match. Reset was cancelled.",
            )
            return

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Reset Shopify binding")
        box.setText(
            "Reset Shopify binding and clear saved Shopify credentials for this database?"
        )
        box.setInformativeText(
            "This is destructive for configuration and cannot be undone."
        )
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        btn_reset = box.addButton(
            "Reset binding", QMessageBox.ButtonRole.DestructiveRole
        )
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() is not btn_reset:
            return

        try:
            self.db.clear_shop_binding_and_config(commit=True)
        except Exception as e:
            QMessageBox.critical(self, "Reset Shopify binding", str(e))
            return

        self.shop_domain_edit.setReadOnly(False)
        self.shop_domain_edit.setClearButtonEnabled(True)
        self.shop_domain_edit.setText("")
        self.access_token_edit.setText("")
        if not (self.api_version_edit.text() or "").strip():
            self.api_version_edit.setText("2025-10")
        self._shop_domain_locked = False
        self.shopify_saved.emit()
        QMessageBox.information(
            self,
            "Reset Shopify binding",
            "Shopify binding was reset for this database. Enter credentials and save to continue.",
        )

    def _save_shopify_app_creds(self, *, notify: bool = True) -> bool:
        api_key = (self.app_api_key_edit.text() or "").strip()
        api_secret = (self.app_api_secret_edit.text() or "").strip()
        redirect_url = (self.app_redirect_url_edit.text() or "").strip()

        self.settings.setValue(self.KEY_SHOPIFY_APP_API_KEY, api_key)
        self.settings.setValue(self.KEY_SHOPIFY_APP_API_SECRET, api_secret)
        self.settings.setValue(self.KEY_SHOPIFY_APP_REDIRECT_URL, redirect_url)

        if notify:
            QMessageBox.information(
                self,
                "Shopify App",
                "App-velden opgeslagen (app-wide).\n\n"
                "Let op: deze velden worden momenteel niet gebruikt door sync/upload.",
            )
        return True

    def _on_shop_domain_changed_for_profile(self) -> None:
        shop = (self.shop_domain_edit.text() or "").strip()
        prof = self.get_browser_profile(shop)
        if prof:
            idx = self.profile_combo.findData(prof)
            if idx >= 0:
                self.profile_combo.setCurrentIndex(idx)
        if not str(self.shop_display_name_edit.text() or "").strip():
            display_name = self.get_shop_display_name(shop)
            if display_name:
                self.shop_display_name_edit.setText(display_name)

    def _set_shop_display_name(self, shop_domain: str, display_name: str) -> None:
        norm_shop = self._normalized_shop_domain(shop_domain)
        name = str(display_name or "").strip()
        try:
            raw = str(
                self.settings.value(self.KEY_SHOP_DISPLAY_NAME_MAP_JSON, "") or ""
            )
            mapping = json.loads(raw) if raw else {}
            if not isinstance(mapping, dict):
                mapping = {}
        except Exception:
            mapping = {}

        if norm_shop:
            if name:
                mapping[norm_shop] = name
            else:
                mapping.pop(norm_shop, None)

        self.settings.setValue(
            self.KEY_SHOP_DISPLAY_NAME_MAP_JSON,
            json.dumps(mapping, ensure_ascii=False),
        )
        self.settings.setValue(self.KEY_SHOP_DISPLAY_NAME, name)

    def _save_browser_settings(self, *, notify: bool = True) -> bool:
        browser = (self.browser_combo.currentText() or "").strip().lower()
        prof = str(self.profile_combo.currentData() or "").strip()
        shop = (self.shop_domain_edit.text() or "").strip()

        self.settings.setValue(self.KEY_PREFERRED_BROWSER, browser)

        if self.chk_profile_per_shop.isChecked() and shop:
            try:
                raw = str(
                    self.settings.value(self.KEY_BROWSER_PROFILE_MAP_JSON, "") or ""
                )
                mp = json.loads(raw) if raw else {}
                if not isinstance(mp, dict):
                    mp = {}
                mp[shop] = prof
                self.settings.setValue(
                    self.KEY_BROWSER_PROFILE_MAP_JSON, json.dumps(mp)
                )
            except Exception:
                pass
        else:
            self.settings.setValue(self.KEY_BROWSER_PROFILE_DEFAULT, prof)

        if notify:
            QMessageBox.information(self, "Browser", "Browser settings opgeslagen.")
        return True

    def _test_open_admin(self) -> None:
        display = self._normalized_shop_domain(
            str(self.settings.value(self.KEY_SHOP_ADMIN_DISPLAY_DOMAIN, "") or "")
        )
        db_shop = ""
        if self.db is not None:
            try:
                db_shop = self._normalized_shop_domain(self.db.get_db_shop_domain())
            except Exception:
                db_shop = ""
        domain_for_admin = display if display else db_shop
        if not domain_for_admin:
            QMessageBox.warning(
                self,
                "Test Open Admin",
                "No admin domain available. Set 'Admin / display domain (optional)' "
                "or bind this database to Shopify first.",
            )
            return

        url = f"https://{domain_for_admin}/admin"
        browser = (self.browser_combo.currentText() or "").strip().lower()
        prof = str(self.profile_combo.currentData() or "").strip()

        try:
            from myshopmadeeasy.ui.browser_utils import open_url_with_profile

            ok = open_url_with_profile(url, browser=browser, profile=prof)
        except Exception:
            ok = QDesktopServices.openUrl(QUrl(url))

        if not ok:
            QMessageBox.warning(
                self,
                "Test Open Admin",
                f"Could not open URL:\n\n{url}",
            )

    # -----------------
    # Tab: App gegevens / Abonnement
    # -----------------
    def _tab_app_data(self) -> None:
        w = QWidget()
        lay = QVBoxLayout(w)

        box = QGroupBox("Abonnement / Licentie")
        form = QFormLayout(box)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.license_email = QLineEdit(
            str(self.settings.value(self.KEY_LICENSE_EMAIL, "") or "")
        )
        self.license_email.setPlaceholderText("email@example.com")

        self.license_key = QLineEdit(
            str(self.settings.value(self.KEY_LICENSE_KEY, "") or "")
        )
        self.license_key.setPlaceholderText("license key / token")
        self.license_key.setEchoMode(QLineEdit.EchoMode.Password)

        self.license_status = QLabel(
            str(self.settings.value(self.KEY_LICENSE_STATUS, "Onbekend") or "Onbekend")
        )
        self.license_last_check = QLabel(
            str(self.settings.value(self.KEY_LICENSE_LAST_CHECK, "—") or "—")
        )

        form.addRow("Account email", self.license_email)
        form.addRow("License key", self.license_key)
        form.addRow("Status", self.license_status)
        form.addRow("Last verified", self.license_last_check)

        lay.addWidget(box)

        btns = QHBoxLayout()
        self.btn_save_license = QPushButton("Opslaan")
        self.btn_verify = QPushButton("Verify now")
        btns.addWidget(self.btn_save_license)
        btns.addWidget(self.btn_verify)
        btns.addStretch(1)
        lay.addLayout(btns)

        self.btn_save_license.clicked.connect(self._save_license)
        self.btn_verify.clicked.connect(self._verify_stub)

        lay.addStretch(1)
        self._add_scroll_tab(w, "App gegevens")

    def _save_license(self, *, notify: bool = True) -> bool:
        self.settings.setValue(
            self.KEY_LICENSE_EMAIL, (self.license_email.text() or "").strip()
        )
        self.settings.setValue(
            self.KEY_LICENSE_KEY, (self.license_key.text() or "").strip()
        )
        if notify:
            QMessageBox.information(self, "Licentie", "Opgeslagen.")
        return True

    def accept(self) -> None:
        if not self._save_general(notify=False):
            self.tabs.setCurrentIndex(0)
            return
        if not self._save_shopify(notify=False):
            self.tabs.setCurrentIndex(1)
            return
        if not self._save_browser_settings(notify=False):
            self.tabs.setCurrentIndex(1)
            return
        if not self._save_shopify_app_creds(notify=False):
            self.tabs.setCurrentIndex(1)
            return
        if not self._save_license(notify=False):
            self.tabs.setCurrentIndex(2)
            return
        super().accept()

    def _verify_stub(self) -> None:
        # Placeholder. Later: call your backend, write status + timestamp.
        from datetime import datetime

        now = datetime.utcnow().isoformat() + "Z"
        self.settings.setValue(self.KEY_LICENSE_STATUS, "Niet geïmplementeerd")
        self.settings.setValue(self.KEY_LICENSE_LAST_CHECK, now)
        self.license_status.setText("Niet geïmplementeerd")
        self.license_last_check.setText(now)
        QMessageBox.information(
            self,
            "Verify",
            "Dit is een placeholder. Koppel hier later je abonnements-/licentiecheck aan je eigen backend.",
        )

    def open_shopify_tab(self) -> None:
        # Tab order: 0=Algemeen, 1=Shopify credentials, 2=App gegevens
        try:
            self.tabs.setCurrentIndex(1)
        except Exception:
            pass

    # Convenience (QSettings getters)
    @classmethod
    def get_default_shop_domain(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return str(s.value(cls.KEY_SHOP_DOMAIN, "") or "").strip()

    @classmethod
    def get_admin_display_domain(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return str(s.value(cls.KEY_SHOP_ADMIN_DISPLAY_DOMAIN, "") or "").strip()

    @classmethod
    def get_shop_display_name(cls, shop_domain: str | None = None) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        shop_norm = cls._normalized_shop_domain(str(shop_domain or ""))
        if shop_norm:
            try:
                raw = str(s.value(cls.KEY_SHOP_DISPLAY_NAME_MAP_JSON, "") or "")
                mapping = json.loads(raw) if raw else {}
                if isinstance(mapping, dict):
                    value = str(mapping.get(shop_norm) or "").strip()
                    if value:
                        return value
            except Exception:
                pass
        return str(s.value(cls.KEY_SHOP_DISPLAY_NAME, "") or "").strip()

    @classmethod
    def get_shopify_app_api_key(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return str(s.value(cls.KEY_SHOPIFY_APP_API_KEY, "") or "").strip()

    @classmethod
    def get_shopify_app_api_secret(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return str(s.value(cls.KEY_SHOPIFY_APP_API_SECRET, "") or "").strip()

    @classmethod
    def get_shopify_app_redirect_url(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return str(s.value(cls.KEY_SHOPIFY_APP_REDIRECT_URL, "") or "").strip()

    @classmethod
    def get_preferred_browser(cls) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        return (
            str(s.value(cls.KEY_PREFERRED_BROWSER, "chrome") or "chrome")
            .strip()
            .lower()
        )

    @classmethod
    def get_browser_profile(cls, shop_domain: str | None = None) -> str:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        # Per-shop override
        if shop_domain:
            try:
                raw = str(s.value(cls.KEY_BROWSER_PROFILE_MAP_JSON, "") or "")
                mp = json.loads(raw) if raw else {}
                if isinstance(mp, dict):
                    prof = str(mp.get(shop_domain) or "").strip()
                    if prof:
                        return prof
            except Exception:
                pass
        # Default
        return str(s.value(cls.KEY_BROWSER_PROFILE_DEFAULT, "") or "").strip()

    @staticmethod
    def get_bulk_auto_enabled(default: bool = True) -> bool:
        s = QSettings(SETTINGS_ORG, SETTINGS_APP)
        v = s.value(SETTINGS_KEY_BULK_AUTO_ENABLED, default)
        if isinstance(v, str):
            return v.strip().lower() in {"1", "true", "yes", "y", "on"}
        return bool(v)

    @staticmethod
    def get_bulk_stale_hours(default: int = 24) -> int:
        from PyQt6.QtCore import QSettings

        s = QSettings("myshopmadeeasy", "myshopmadeeasy")
        v = s.value(SETTINGS_KEY_BULK_STALE_HOURS, default)
        try:
            iv = int(v)
            return max(1, min(iv, 24 * 30))  # 1..720 uur (max 30 dagen)
        except Exception:
            return int(default)
