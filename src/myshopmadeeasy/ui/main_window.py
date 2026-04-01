from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QGroupBox,
    QMainWindow,
    QMessageBox,
    QProgressDialog,
    QRadioButton,
    QVBoxLayout,
)

from myshopmadeeasy.db.database import (
    IncompatibleDatabaseError,
    ensure_taxonomy_support_objects,
    open_or_create_db,
)
from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.product_editor import ProductEditorDialog
from myshopmadeeasy.ui.filter_builder import FilterClause
from myshopmadeeasy.ui.collections_dialog import CollectionsDialog
from myshopmadeeasy.ui.settings_dialog import SettingsDialog
from myshopmadeeasy.ui.db_explorer_dialog import DatabaseExplorerDialog
from myshopmadeeasy.ui.query_profiler_dialog import QueryProfilerDialog
from myshopmadeeasy.ui.dashboard_widget import DashboardWidget
from myshopmadeeasy.ui.metaobjects_dialog import MetaobjectsDialog
from myshopmadeeasy.ui.error_reporting import classify_bulk_sync_error
from myshopmadeeasy.ui.about_dialog import AboutDialog
from myshopmadeeasy.ui.settings_store import SETTINGS_APP, SETTINGS_ORG, app_settings
from myshopmadeeasy.versioning import get_version

DB_EXT = "sqlite"
SETTINGS_KEY_LAST_DB = "last_db_path"


@dataclass
class AppContext:
    db_path: Path
    db: ProductDatabase
    shopify: Optional[ShopifyClient] = None


class MainWindow(QMainWindow):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.ctx: Optional[AppContext] = None
        self._app_version = get_version()

        self._set_main_title()
        self.resize(1200, 800)

        self.settings = app_settings()
        try:
            print("[settings] using org/app:", SETTINGS_ORG, SETTINGS_APP)
        except Exception:
            pass

        self.dashboard = DashboardWidget(
            db=None,
            db_path=None,
            callbacks={
                "open_products": self.open_product_editor,
                "open_products_focus": self.open_products_from_dashboard_focus,
                "open_collections": self.open_collections_dialog,
                "open_collections_focus": self.open_collections_from_dashboard_focus,
                "open_shopify_download_dialog": self.open_shopify_download_dialog,
                "open_shopify_upload_dialog": self.open_shopify_upload_dialog,
                "run_full_sync_control": self.run_full_sync_control,
            },
            parent=self,
        )
        self.setCentralWidget(self.dashboard)

        # references to open dialogs for refresh callbacks
        self._product_editor = None
        self._collections_dialog = None
        self._bulk_progress_dialog = None

        # bulk worker instance
        self._bulk_worker = None
        self._bulk_backup_path: Optional[Path] = None
        self._bulk_restore_pending: bool = False
        self._post_bulk_queue_uploads: list[tuple[str, str]] = []

        self._build_menus()
        self._try_auto_open_last_db()

    def _set_main_title(self, db_name: str | None = None) -> None:
        title = f"MyShopMadeEasy v{self._app_version}"
        if db_name:
            title = f"{title} — {db_name}"
        self.setWindowTitle(title)

    # ---------------- menus ----------------

    def _build_menus(self) -> None:
        menubar = self.menuBar()

        # Bestand
        file_menu = menubar.addMenu("Bestand")

        self.act_new = QAction("Nieuw…", self)
        self.act_open = QAction("Open…", self)
        self.act_save_as = QAction("Opslaan als…", self)
        self.act_close = QAction("Sluit database", self)
        self.act_exit = QAction("Afsluiten", self)

        self.act_new.triggered.connect(self.new_db)
        self.act_open.triggered.connect(self.open_db)
        self.act_save_as.triggered.connect(self.save_db_as)
        self.act_close.triggered.connect(self.close_db)
        self.act_exit.triggered.connect(self.close)

        file_menu.addAction(self.act_new)
        file_menu.addAction(self.act_open)
        file_menu.addSeparator()
        file_menu.addAction(self.act_save_as)
        file_menu.addSeparator()
        file_menu.addAction(self.act_close)
        file_menu.addSeparator()
        file_menu.addAction(self.act_exit)

        # Data
        data_menu = menubar.addMenu("Data")

        self.act_products = QAction("Producten beheren…", self)
        self.act_collections = QAction("Collecties…", self)
        self.act_reload_taxonomy = QAction("Shopify taxonomy herladen…", self)
        self.act_db_explorer = QAction("Database Explorer…", self)
        self.act_query_profiler = QAction("Query Profiler…", self)

        self.act_products.triggered.connect(self.open_product_editor)
        self.act_collections.triggered.connect(self.open_collections_dialog)
        self.act_reload_taxonomy.triggered.connect(self.reload_shopify_taxonomy)
        self.act_db_explorer.triggered.connect(self.open_database_explorer)
        self.act_query_profiler.triggered.connect(self.open_query_profiler)

        data_menu.addAction(self.act_products)
        data_menu.addAction(self.act_collections)
        data_menu.addSeparator()
        data_menu.addAction(self.act_reload_taxonomy)
        data_menu.addAction(self.act_db_explorer)
        data_menu.addAction(self.act_query_profiler)

        # Instellingen
        settings_menu = menubar.addMenu("Instellingen")
        self.act_settings = QAction("Instellingen…", self)
        self.act_settings.triggered.connect(self.open_settings_dialog)
        settings_menu.addAction(self.act_settings)

        # Help
        help_menu = menubar.addMenu("Help")
        self.act_about = QAction("About MyShopMadeEasy…", self)
        self.act_about.triggered.connect(self._show_about_dialog)
        help_menu.addAction(self.act_about)
        self._refresh_menu_actions_enabled()

    def _refresh_menu_actions_enabled(self) -> None:
        has_db = self.ctx is not None
        act = getattr(self, "act_query_profiler", None)
        if act is not None:
            act.setEnabled(has_db)
        act = getattr(self, "act_reload_taxonomy", None)
        if act is not None:
            act.setEnabled(has_db)

    # ---------------- helpers ----------------

    def _ensure_ctx(self) -> Optional[AppContext]:
        if not self.ctx:
            QMessageBox.information(
                self,
                "Geen database",
                "Open of maak eerst een databasebestand aan.",
            )
            return None
        return self.ctx

    def _open_or_create_ctx(self, path: Path, *, silent: bool = False) -> bool:
        """Open or create DB context.

        Returns True on success, False on failure.
        If silent=True, failures are swallowed (used for auto-open).
        """
        try:
            conn = open_or_create_db(path)
        except IncompatibleDatabaseError as e:
            if not silent:
                QMessageBox.critical(
                    self,
                    "Database niet compatibel",
                    str(e)
                    + "\n\nTip: kies een nieuwe (lege) database-locatie, of hernoem/verplaats het bestaande bestand zodat de app een nieuwe database kan aanmaken.",
                )
            return False
        except Exception as e:
            if not silent:
                QMessageBox.critical(self, "Database openen mislukt", str(e))
            return False

        pdb = ProductDatabase(conn)

        # Optional cache cleanup (safe if method exists)
        try:
            removed = pdb.cleanup_collection_product_cache(older_than_days=30)
            if removed:
                print(f"[cleanup] removed {removed} stale collection caches")
        except Exception:
            pass

        # Build Shopify client from stored config (silent)
        shopify = None
        cfg = pdb.get_shopify_config()
        if cfg:
            try:
                shopify = ShopifyClient(
                    shop_url=cfg["shop_domain"],
                    admin_token=cfg["access_token"],
                    api_version=cfg["api_version"],
                )
            except Exception:
                shopify = None

        self.ctx = AppContext(db_path=path, db=pdb, shopify=shopify)
        self._set_main_title(path.name)
        self._refresh_menu_actions_enabled()
        try:
            self.dashboard.set_context(self.ctx.db, self.ctx.db_path)
            self.dashboard.refresh()
        except Exception:
            pass

        try:
            self.settings.setValue(SETTINGS_KEY_LAST_DB, str(path))
        except Exception:
            pass

        return True

    def _refresh_shopify_client_from_db(self) -> None:
        ctx = self.ctx
        if not ctx:
            return

        try:
            cfg = ctx.db.get_shopify_config()
        except Exception:
            ctx.shopify = None
            try:
                self.dashboard.refresh()
            except Exception:
                pass
            return

        shop = str((cfg or {}).get("shop_domain") or "").strip()
        token = str((cfg or {}).get("access_token") or "").strip()
        ver = str((cfg or {}).get("api_version") or "").strip() or "2025-10"

        if not shop or not token:
            ctx.shopify = None
            try:
                self.dashboard.refresh()
            except Exception:
                pass
            return

        try:
            ctx.shopify = ShopifyClient(
                shop_url=shop,
                admin_token=token,
                api_version=ver,
            )
        except Exception:
            ctx.shopify = None
        try:
            self.dashboard.refresh()
        except Exception:
            pass

    def _try_auto_open_last_db(self) -> None:
        last = self.settings.value(SETTINGS_KEY_LAST_DB, "")
        if not last:
            return

        try:
            path = Path(str(last))
        except Exception:
            return

        if not path.exists() or not path.is_file():
            return

        self._open_or_create_ctx(path, silent=True)

    def _is_bulk_running(self) -> bool:
        try:
            w = getattr(self, "_bulk_worker", None)
            return bool(w is not None and w.isRunning())
        except Exception:
            return False

    def _backup_db_before_bulk(self) -> None:
        """Create a consistent snapshot of the currently opened DB before bulk ingest.

        Uses SQLite backup API, safe with WAL.
        Snapshot path: <db>.bulk.bak
        """
        ctx = self._ensure_ctx()
        if not ctx:
            return

        bak = Path(str(ctx.db_path) + ".bulk.bak")

        # If a previous backup exists, keep one level of rotation.
        try:
            old = Path(str(ctx.db_path) + ".bulk.bak.prev")
            if bak.exists():
                try:
                    if old.exists():
                        old.unlink(missing_ok=True)
                except Exception:
                    pass
                try:
                    bak.replace(old)
                except Exception:
                    # If replace fails (cross-device), fall back to copy.
                    try:
                        shutil.copy2(bak, old)
                    except Exception:
                        pass
        except Exception:
            pass

        # Create backup via sqlite backup API.
        try:
            dst = sqlite3.connect(str(bak))
            try:
                # Backup from the live connection.
                ctx.db.conn.backup(dst)
                dst.commit()
            finally:
                try:
                    dst.close()
                except Exception:
                    pass

            self._bulk_backup_path = bak
        except Exception as e:
            # Backup is strongly recommended for safe abort/restore.
            QMessageBox.warning(
                self,
                "Bulk sync",
                "Kon geen database-backup maken vóór bulk sync.\n\n"
                "Je kunt nog steeds syncen, maar 'Abort & restore' is dan niet veilig.\n\n"
                f"Details: {e}",
            )
            self._bulk_backup_path = None

    def _restore_db_after_abort(self) -> bool:
        """Restore DB from snapshot created by _backup_db_before_bulk().

        Returns True if restore succeeded.
        """
        ctx = self._ensure_ctx()
        if not ctx:
            return False

        bak = self._bulk_backup_path
        if not bak or not bak.exists():
            QMessageBox.warning(
                self,
                "Abort & restore",
                "Geen backup gevonden om te herstellen.\n\n"
                "Herstel is afgebroken om dataverlies te voorkomen.",
            )
            return False

        # Close any open dialogs that might hold references.
        try:
            if self._product_editor is not None:
                self._product_editor.close()
        except Exception:
            pass
        try:
            if self._collections_dialog is not None:
                self._collections_dialog.close()
        except Exception:
            pass

        # Close DB connection.
        try:
            ctx.db.close()
        except Exception:
            pass

        target = ctx.db_path

        # Remove WAL/SHM companions if they exist.
        for ext in ("-wal", "-shm"):
            try:
                p = Path(str(target) + ext)
                if p.exists():
                    p.unlink(missing_ok=True)
            except Exception:
                pass

        # Replace DB file with backup atomically.
        try:
            broken = Path(str(target) + ".broken")
            try:
                if broken.exists():
                    broken.unlink(missing_ok=True)
            except Exception:
                pass

            # Move current target aside.
            if target.exists():
                try:
                    target.replace(broken)
                except Exception:
                    # fallback copy+delete
                    shutil.copy2(target, broken)
                    try:
                        target.unlink(missing_ok=True)
                    except Exception:
                        pass

            # Restore backup to target.
            bak.replace(target)

            # Re-open context
            self.ctx = None
            if not self._open_or_create_ctx(target):
                return False

            # If restore succeeded, remove broken file.
            try:
                if broken.exists():
                    broken.unlink(missing_ok=True)
            except Exception:
                pass

            self.statusBar().showMessage("Bulk sync aborted. Database restored.", 6000)
            return True

        except Exception as e:
            QMessageBox.critical(
                self,
                "Abort & restore",
                "Herstellen van de database is mislukt.\n\n"
                "Je kunt mogelijk handmatig herstellen via de backup-bestanden in dezelfde map.\n\n"
                f"Details: {e}",
            )
            return False

    def _abort_bulk_sync_with_restore(self) -> None:
        """Request cancel on worker; when it stops, restore DB from snapshot."""
        if not self._is_bulk_running():
            # Nothing to abort
            return

        self._bulk_restore_pending = True

        try:
            self.statusBar().showMessage("Aborting bulk sync…", 4000)
        except Exception:
            pass

        try:
            self._bulk_worker.cancel()
        except Exception:
            # If cancel is not supported, we cannot safely proceed.
            QMessageBox.warning(
                self,
                "Abort bulk sync",
                "Deze bulk worker ondersteunt geen cancel().\n\n"
                "Sluit het venster niet geforceerd; wacht tot sync klaar is.",
            )
            self._bulk_restore_pending = False

    # ---------------- bulk sync ----------------

    def _on_bulk_timer_tick(self, mm: int, ss: int) -> None:
        # Central UI feedback
        msg = f"Bulk sync running… {mm:02d}:{ss:02d}"
        self.statusBar().showMessage(msg)

        # Forward to open dialogs (if they implement set_bulk_status)
        try:
            if self._product_editor is not None:
                self._product_editor.set_bulk_status(mm, ss)
        except Exception:
            pass

        try:
            if self._collections_dialog is not None:
                self._collections_dialog.set_bulk_status(mm, ss)
        except Exception:
            pass

    def _last_product_sync_anchor(self, db: ProductDatabase) -> str | None:
        jobs = []
        for job_type in ("products_incremental", "products", "products_metafields_variants_media"):
            try:
                job = db.get_last_bulk_job(job_type)
            except Exception:
                job = None
            if job:
                jobs.append(job)
        if not jobs:
            return None

        def _job_key(job: dict) -> tuple[int, str]:
            try:
                jid = int(job.get("id") or 0)
            except Exception:
                jid = 0
            ts = str(job.get("finished_at") or job.get("started_at") or "")
            return jid, ts

        latest = max(jobs, key=_job_key)
        anchor = str(latest.get("finished_at") or latest.get("started_at") or "").strip()
        return anchor or None

    def _ensure_bulk_sync(self, *, force: bool = False, mode: str = "full") -> bool:
        """
        Sync Shopify data into the local DB.

        Modes:
        - full: exact Shopify mirror for products + variant media + collections metadata
        - incremental: changed products only since the last recorded product sync
        """
        mode_norm = str(mode or "full").strip().lower()
        incremental = mode_norm == "incremental"

        ctx = self._ensure_ctx()
        if not ctx:
            return False

        if getattr(self, "_bulk_worker", None) is not None and self._bulk_worker.isRunning():
            self.statusBar().showMessage("Bulk sync is al bezig…", 4000)
            return True

        cfg = ctx.db.get_shopify_config()
        if not cfg:
            QMessageBox.information(self, "Shopify niet ingesteld", "Vul Shopify credentials in via Instellingen.")
            return False

        shop = str(cfg.get("shop_domain") or "").strip()
        token = str(cfg.get("access_token") or "").strip()
        ver = str(cfg.get("api_version") or "2025-10").strip()

        if not shop or not token:
            QMessageBox.information(
                self,
                "Shopify niet ingesteld",
                "Shop domain en Admin token zijn vereist voor bulk sync.",
            )
            return False

        stale_hours = SettingsDialog.get_bulk_stale_hours()
        # Respect auto-sync toggle unless this call is forced.
        if not force and not incremental:
            try:
                if not SettingsDialog.get_bulk_auto_enabled(True):
                    return True
            except Exception:
                # If settings read fails, proceed with normal behavior.
                pass

        # Single source of truth: products bulk freshness/completeness
        if not force and not incremental:
            if not ctx.db.needs_bulk_index_products(stale_hours=stale_hours):
                return True

        products_query_filter: str | None = None
        effective_mode = mode_norm
        if incremental:
            anchor = self._last_product_sync_anchor(ctx.db)
            if not anchor:
                effective_mode = "full"
                self.statusBar().showMessage(
                    "Quick sync heeft nog geen baseline; full mirror sync gestart.",
                    5000,
                )
            else:
                products_query_filter = f"updated_at:>'{anchor}'"

        from myshopmadeeasy.sync.bulk_worker import BulkSyncWorker, BulkPlan
        from myshopmadeeasy.ui.bulk_progress_dialog import BulkProgressDialog

        # Create a snapshot so the user can safely abort & restore.
        # Only do this when we're actually going to run a bulk job.
        self._backup_db_before_bulk()

        # Full sync includes collections metadata and variant-media;
        # quick sync keeps scope intentionally narrow and only refreshes changed products.
        plan = BulkPlan(
            do_products=True,
            do_collections=(effective_mode != "incremental"),
            products_mode=effective_mode,
            products_query_filter=products_query_filter,
        )

        self._bulk_worker = BulkSyncWorker(
            db_path=ctx.db_path,
            shop_domain=shop,
            access_token=token,
            api_version=ver,
            plan=plan,
        )

        self.statusBar().showMessage(
            "Quick sync gestart…" if effective_mode == "incremental" else "Bulk sync started…"
        )

        if self._bulk_progress_dialog is not None:
            try:
                self._bulk_progress_dialog.close()
            except Exception:
                pass

        self._bulk_progress_dialog = BulkProgressDialog(self)
        self._bulk_progress_dialog.show()

        def _clear_bulk_progress(_result: int) -> None:
            self._bulk_progress_dialog = None

        try:
            self._bulk_progress_dialog.finished.connect(_clear_bulk_progress)
        except Exception:
            pass

        def _on_status(msg: str) -> None:
            self.statusBar().showMessage(msg)

        def _on_ok(msg: str) -> None:
            self.statusBar().showMessage(msg, 5000)
            if self._bulk_progress_dialog is not None:
                self._bulk_progress_dialog.mark_complete(True, msg)

        def _on_err(msg: str) -> None:
            self.statusBar().showMessage("Bulk sync failed", 8000)
            if self._bulk_progress_dialog is not None:
                self._bulk_progress_dialog.mark_complete(False, msg)
            info = classify_bulk_sync_error(Exception(msg))
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Critical)
            box.setWindowTitle(str(info.get("title") or "Bulk sync failed"))
            box.setText(str(info.get("summary") or "Bulk sync failed."))
            box.setInformativeText(str(info.get("action") or ""))
            box.setDetailedText(str(info.get("details") or msg))
            box.setStandardButtons(QMessageBox.StandardButton.Ok)
            box.exec()
            if str(info.get("category") or "") == "credentials":
                self._open_settings_shopify_tab()

        # Timer ticks come from the worker (single time source)
        try:
            self._bulk_worker.timer_tick.connect(self._on_bulk_timer_tick)
        except Exception:
            pass

        self._bulk_worker.status.connect(_on_status)
        self._bulk_worker.finished_ok.connect(_on_ok)
        self._bulk_worker.finished_error.connect(_on_err)
        try:
            self._bulk_worker.progress_update.connect(self._bulk_progress_dialog.update_progress)
        except Exception:
            pass

        try:
            self._bulk_worker.bulk_finished.connect(self._on_bulk_finished)
        except Exception:
            pass

        self._bulk_worker.start()
        return True

    def _on_bulk_finished(self) -> None:
        """Refresh open dialogs after bulk sync completion (or after abort).

        If an abort+restore was requested, perform restore instead of refreshing.
        """
        # If we are aborting, restore and skip normal refresh.
        if getattr(self, "_bulk_restore_pending", False):
            self._bulk_restore_pending = False
            try:
                self.statusBar().showMessage("Bulk sync aborted. Restoring DB…")
            except Exception:
                pass
            self._restore_db_after_abort()
            return

        self.statusBar().showMessage("Bulk sync completed.", 5000)

        try:
            if self._product_editor is not None:
                self._product_editor.on_bulk_refresh()
                self._product_editor.set_bulk_status(None, None)
        except Exception:
            pass

        try:
            if self._collections_dialog is not None:
                self._collections_dialog.on_bulk_refresh()
                self._collections_dialog.set_bulk_status(None, None)
        except Exception:
            pass
        try:
            self.dashboard.refresh()
        except Exception:
            pass

        queued_uploads = list(getattr(self, "_post_bulk_queue_uploads", []) or [])
        self._post_bulk_queue_uploads = []
        for scope, state in queued_uploads:
            self._run_dashboard_state_upload(
                scope=scope,
                state=state,
                show_preview=False,
                quiet_if_empty=True,
            )

    # ---------------- file actions ----------------

    def new_db(self) -> None:
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Nieuwe database",
            str(Path.home()),
            f"Shopify DB (*.{DB_EXT});;All files (*.*)",
        )
        if not file_path:
            return

        chosen_path = Path(file_path)
        path = chosen_path
        if path.suffix.lower() != f".{DB_EXT}":
            path = path.with_suffix(f".{DB_EXT}")

        # QFileDialog may create an empty placeholder file immediately.
        # Ensure we start from a truly new DB file.
        for p in {chosen_path, path}:
            try:
                if p.exists() and p.is_file():
                    p.unlink(missing_ok=True)
            except Exception:
                pass
            # Also remove potential WAL/SHM companions.
            for ext in ("-wal", "-shm"):
                try:
                    c = Path(str(p) + ext)
                    if c.exists():
                        c.unlink(missing_ok=True)
                except Exception:
                    pass

        self._open_or_create_ctx(path)

    def open_db(self) -> None:
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Open database",
            str(Path.home()),
            f"Shopify DB (*.{DB_EXT});;All files (*.*)",
        )
        if not file_path:
            return
        self._open_or_create_ctx(Path(file_path))

    def save_db_as(self) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return

        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Opslaan als",
            str(ctx.db_path),
            f"Shopify DB (*.{DB_EXT});;All files (*.*)",
        )
        if not file_path:
            return

        new_path = Path(file_path)
        if new_path.suffix.lower() != f".{DB_EXT}":
            new_path = new_path.with_suffix(f".{DB_EXT}")

        try:
            ctx.db.close()
        except Exception:
            pass

        self._open_or_create_ctx(new_path)

    def close_db(self) -> None:
        if self.ctx:
            try:
                self.ctx.db.close()
            except Exception:
                pass
        self.ctx = None
        self._set_main_title()
        self._refresh_menu_actions_enabled()
        try:
            self.dashboard.set_context(None, None)
            self.dashboard.refresh()
        except Exception:
            pass

    # ---------------- data actions ----------------
    def _force_bulk_sync_from_ui(self) -> None:
        self._ensure_bulk_sync(force=True, mode="full")

    def _incremental_product_sync_from_ui(self) -> None:
        self._ensure_bulk_sync(force=True, mode="incremental")

    def run_bulk_shopify_to_db(self) -> None:
        self._force_bulk_sync_from_ui()

    def run_quick_shopify_to_db(self) -> None:
        self._incremental_product_sync_from_ui()

    def open_shopify_download_dialog(self) -> None:
        if not self._ensure_ctx():
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Download from Shopify")
        layout = QVBoxLayout(dlg)

        chk_products = QCheckBox("Products", dlg)
        chk_products.setChecked(True)
        chk_collections = QCheckBox("Collections", dlg)
        chk_collections.setChecked(True)
        layout.addWidget(chk_products)
        layout.addWidget(chk_collections)

        products_box = QGroupBox("Products mode", dlg)
        products_layout = QVBoxLayout(products_box)
        radio_bulk = QRadioButton("Bulk", products_box)
        radio_bulk.setChecked(True)
        radio_quick = QRadioButton("Quick", products_box)
        products_layout.addWidget(radio_bulk)
        products_layout.addWidget(radio_quick)
        layout.addWidget(products_box)

        chk_products.toggled.connect(products_box.setEnabled)
        products_box.setEnabled(chk_products.isChecked())

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dlg,
        )
        layout.addWidget(buttons)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        do_products = chk_products.isChecked()
        do_collections = chk_collections.isChecked()
        if not do_products and not do_collections:
            QMessageBox.information(self, "Download from Shopify", "Select at least one download target.")
            return

        if do_collections:
            if do_products and radio_quick.isChecked():
                self.statusBar().showMessage(
                    "Collections download uses the full bulk route; quick mode was ignored.",
                    5000,
                )
            self.run_bulk_shopify_to_db()
            return

        if radio_quick.isChecked():
            self.run_quick_shopify_to_db()
        else:
            self.run_bulk_shopify_to_db()

    def open_shopify_upload_dialog(self) -> None:
        if not self._ensure_ctx():
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Upload to Shopify")
        layout = QVBoxLayout(dlg)

        chk_all_pending_products = QCheckBox("Upload All Pending Products", dlg)
        chk_all_pending_products.setChecked(True)
        chk_priority_only_products = QCheckBox("Upload Priority Only Products", dlg)
        chk_all_pending_collections = QCheckBox("Upload All Pending Collections", dlg)
        chk_priority_only_collections = QCheckBox("Upload Priority Only Collections", dlg)

        for widget in (
            chk_all_pending_products,
            chk_priority_only_products,
            chk_all_pending_collections,
            chk_priority_only_collections,
        ):
            layout.addWidget(widget)

        chk_all_pending_products.toggled.connect(
            lambda checked: chk_priority_only_products.setChecked(False) if checked else None
        )
        chk_priority_only_products.toggled.connect(
            lambda checked: chk_all_pending_products.setChecked(False) if checked else None
        )
        chk_all_pending_collections.toggled.connect(
            lambda checked: chk_priority_only_collections.setChecked(False) if checked else None
        )
        chk_priority_only_collections.toggled.connect(
            lambda checked: chk_all_pending_collections.setChecked(False) if checked else None
        )

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=dlg,
        )
        layout.addWidget(buttons)
        buttons.accepted.connect(dlg.accept)
        buttons.rejected.connect(dlg.reject)

        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        selected = []
        if chk_all_pending_products.isChecked():
            selected.append(("products", "all_pending"))
        if chk_priority_only_products.isChecked():
            selected.append(("products", "priority"))
        if chk_all_pending_collections.isChecked():
            selected.append(("collections", "all_pending"))
        if chk_priority_only_collections.isChecked():
            selected.append(("collections", "priority"))

        if not selected:
            QMessageBox.information(self, "Upload to Shopify", "Select at least one upload target.")
            return

        self._run_dashboard_multi_upload(selected)

    def run_full_sync_control(self) -> None:
        if getattr(self, "_bulk_worker", None) is not None and self._bulk_worker.isRunning():
            QMessageBox.information(self, "Full Sync", "A bulk sync is already running.")
            return
        self._post_bulk_queue_uploads = [("products", "all_pending"), ("collections", "all_pending")]
        started = self._ensure_bulk_sync(force=True, mode="full")
        if not started:
            self._post_bulk_queue_uploads = []

    def reload_collections_from_local_db(self) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return
        try:
            if self._collections_dialog is not None:
                self._collections_dialog.on_bulk_refresh()
            self.dashboard.refresh()
        except Exception:
            pass
        self.statusBar().showMessage("Collections reloaded from local DB.", 4000)

    def upload_pending_products(self) -> None:
        self._run_dashboard_state_upload(scope="products", state="all_pending")

    def upload_pending_collections(self) -> None:
        self._run_dashboard_state_upload(scope="collections", state="all_pending")

    def upload_priority_products(self) -> None:
        self._run_dashboard_state_upload(scope="products", state="priority")

    def upload_priority_collections(self) -> None:
        self._run_dashboard_state_upload(scope="collections", state="priority")

    def _state_upload_selection(self, scope: str, state: str) -> tuple[dict[str, list], list]:
        ctx = self._ensure_ctx()
        if not ctx:
            return {}, []
        if scope == "products":
            if state == "all_pending":
                refs = []
                seen: set[int] = set()
                for raw in (
                    ctx.db.list_product_ids_by_sync_state("pending")
                    + ctx.db.list_product_ids_by_sync_state("priority")
                ):
                    try:
                        pid = int(raw)
                    except Exception:
                        continue
                    if pid in seen:
                        continue
                    seen.add(pid)
                    refs.append(pid)
                return {"product_ids": refs}, refs
            refs = ctx.db.list_product_ids_by_sync_state(state)
            return {"product_ids": refs}, refs
        if state == "all_pending":
            refs = []
            seen: set[str] = set()
            for gid in (
                ctx.db.list_collection_gids_by_sync_state("pending")
                + ctx.db.list_collection_gids_by_sync_state("priority")
            ):
                gid_s = str(gid or "").strip()
                if not gid_s or gid_s in seen:
                    continue
                seen.add(gid_s)
                refs.append(gid_s)
            return {"collection_gids": refs}, refs
        refs = ctx.db.list_collection_gids_by_sync_state(state)
        return {"collection_gids": refs}, refs

    def _combine_state_upload_selection(
        self,
        requests: list[tuple[str, str]],
    ) -> tuple[dict[str, list], dict[str, list]]:
        product_ids: list[int] = []
        collection_gids: list[str] = []
        seen_products: set[int] = set()
        seen_collections: set[str] = set()
        resolved: dict[str, list] = {"products": [], "collections": []}

        for scope, state in requests:
            _selection, refs = self._state_upload_selection(scope, state)
            if scope == "products":
                for raw in refs:
                    try:
                        pid = int(raw)
                    except Exception:
                        continue
                    if pid in seen_products:
                        continue
                    seen_products.add(pid)
                    product_ids.append(pid)
                    resolved["products"].append(pid)
            elif scope == "collections":
                for raw in refs:
                    gid = str(raw or "").strip()
                    if not gid or gid in seen_collections:
                        continue
                    seen_collections.add(gid)
                    collection_gids.append(gid)
                    resolved["collections"].append(gid)

        selection: dict[str, list] = {}
        if product_ids:
            selection["product_ids"] = product_ids
        if collection_gids:
            selection["collection_gids"] = collection_gids
        return selection, resolved

    def _queued_upload_empty_message(self, scope: str, state: str) -> str:
        if state == "all_pending":
            label = "all pending"
        elif state == "priority":
            label = "priority only"
        else:
            label = str(state or "").strip().title()
        if scope == "products":
            return f"No {str(label).lower()} products are queued."
        return f"No {label.lower()} collections are queued."

    def _sync_refs_for_apply_result(self, scope: str, plan, apply_result) -> tuple[list, list]:
        op_ref_map: dict[str, object] = {}
        for op in getattr(plan, "operations", []) or []:
            ref = None
            if scope == "products":
                try:
                    ref = int(op.payload.get("product_id") or 0)
                except Exception:
                    ref = None
            else:
                ref = str(op.payload.get("collection_gid") or op.target_gid or "").strip()
            if ref:
                op_ref_map[str(op.op_id)] = ref

        success_refs: set[object] = set()
        failed_refs: set[object] = set()
        for result in getattr(apply_result, "op_results", []) or []:
            ref = op_ref_map.get(str(result.op_id))
            if scope == "collections":
                result_ref = str(getattr(result, "target_gid", "") or "").strip()
                if result_ref:
                    ref = result_ref
            if not ref:
                continue
            if bool(result.ok):
                success_refs.add(ref)
            else:
                failed_refs.add(ref)
        success_refs = {ref for ref in success_refs if ref not in failed_refs}
        success_list = sorted(success_refs)
        failed_list = sorted(failed_refs)
        return success_list, failed_list

    def _sync_refs_for_apply_result_all(self, plan, apply_result) -> dict[str, tuple[list, list]]:
        op_ref_map: dict[str, tuple[str, object]] = {}
        for op in getattr(plan, "operations", []) or []:
            scope = None
            ref = None
            op_type = str(op.op_type or "")
            if op_type.startswith("PRODUCT") or op_type in {"METAFIELDS_UPSERT", "VARIANTS_UPDATE", "MEDIA_CREATE"}:
                scope = "products"
                try:
                    ref = int(op.payload.get("product_id") or 0)
                except Exception:
                    ref = None
            elif op_type.startswith("COLLECTION"):
                scope = "collections"
                ref = str(op.payload.get("collection_gid") or op.target_gid or "").strip()
            if scope and ref:
                op_ref_map[str(op.op_id)] = (scope, ref)

        success: dict[str, set] = {"products": set(), "collections": set()}
        failed: dict[str, set] = {"products": set(), "collections": set()}
        for result in getattr(apply_result, "op_results", []) or []:
            mapped = op_ref_map.get(str(result.op_id))
            if not mapped:
                continue
            scope, ref = mapped
            if scope == "collections":
                result_ref = str(getattr(result, "target_gid", "") or "").strip()
                if result_ref:
                    ref = result_ref
            if bool(result.ok):
                success[scope].add(ref)
            else:
                failed[scope].add(ref)

        out: dict[str, tuple[list, list]] = {}
        for scope in ("products", "collections"):
            success_refs = {ref for ref in success[scope] if ref not in failed[scope]}
            out[scope] = (sorted(success_refs), sorted(failed[scope]))
        return out

    def _refresh_after_queue_upload(self, scope: str) -> None:
        try:
            if scope in {"products", "all"} and self._product_editor is not None:
                self._product_editor.on_bulk_refresh()
            if scope in {"collections", "all"} and self._collections_dialog is not None:
                self._collections_dialog.on_bulk_refresh()
            self.dashboard.refresh()
        except Exception:
            pass

    def _run_dashboard_multi_upload(self, requests: list[tuple[str, str]]) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return

        from myshopmadeeasy.sync.sync_plan import SyncEngine
        from myshopmadeeasy.ui.sync_preview_dialog import SyncPreviewDialog

        selection, resolved = self._combine_state_upload_selection(requests)
        if not selection:
            QMessageBox.information(
                self,
                "Upload to Shopify",
                "No queued products or collections matched the selected upload options.",
            )
            return

        engine = SyncEngine(db=ctx.db, client=ctx.shopify)
        plan = engine.plan_apply(scope="all", selection=selection)
        if plan.is_empty():
            QMessageBox.information(
                self,
                "Upload to Shopify",
                "The selected queued items currently have no local changes to apply.",
            )
            return

        preview_text = engine.render_apply_plan(plan)
        dlg = SyncPreviewDialog(preview_text, self, dry_run_default=True)
        dlg.setWindowTitle("Upload Preview")
        dlg.btn_apply.setText("Start upload")
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        dry_run = bool(dlg.is_dry_run())
        apply_engine = engine
        if not dry_run:
            write_client = ctx.db.build_shopify_client_from_db()
            apply_engine = SyncEngine(db=ctx.db, client=write_client)

        try:
            apply_result = apply_engine.run_apply(plan, dry_run=dry_run)
        except Exception as e:
            QMessageBox.critical(self, "Upload to Shopify", str(e))
            return

        if dry_run:
            QMessageBox.information(self, "Upload Dry Run", preview_text)
            return

        verify_result = apply_engine.run_verify(apply_result.verify_plan)
        results_by_scope = self._sync_refs_for_apply_result_all(plan, apply_result)
        for scope in ("products", "collections"):
            success_refs, failed_refs = results_by_scope.get(scope, ([], []))
            if success_refs:
                ctx.db.clear_sync_state(scope, success_refs)
            if failed_refs:
                ctx.db.mark_items_error(scope, failed_refs)
        self._refresh_after_queue_upload("all")

        lines = [
            f"Applied: {apply_result.ok_count}",
            f"Failed: {apply_result.failed_count}",
            f"Products queued: {len(resolved['products'])}",
            f"Collections queued: {len(resolved['collections'])}",
            f"Products verified: {verify_result.products_verified}",
            f"Collections verified: {verify_result.collections_verified}",
        ]
        if verify_result.errors:
            lines.append("")
            lines.extend(verify_result.errors[:10])
        if apply_result.failed_count:
            QMessageBox.warning(self, "Upload to Shopify", "\n".join(lines))
        else:
            QMessageBox.information(self, "Upload to Shopify", "\n".join(lines))

    def _run_dashboard_state_upload(
        self,
        *,
        scope: str,
        state: str,
        show_preview: bool = True,
        quiet_if_empty: bool = False,
    ) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return

        from myshopmadeeasy.sync.sync_plan import SyncEngine
        from myshopmadeeasy.ui.sync_preview_dialog import SyncPreviewDialog

        selection, refs = self._state_upload_selection(scope, state)
        if not refs:
            if not quiet_if_empty:
                QMessageBox.information(
                    self,
                    "Queue upload",
                    self._queued_upload_empty_message(scope, state),
                )
            return

        engine = SyncEngine(db=ctx.db, client=ctx.shopify)
        plan = engine.plan_apply(scope=scope, selection=selection)
        if plan.is_empty():
            if not quiet_if_empty:
                QMessageBox.information(
                    self,
                    "Queue upload",
                    "The queued items currently have no local changes to apply.",
                )
            return

        preview_text = engine.render_apply_plan(plan)
        dry_run = False
        if show_preview:
            dlg = SyncPreviewDialog(preview_text, self, dry_run_default=True)
            dlg.setWindowTitle(f"{str(state).title()} {str(scope).title()} Upload")
            dlg.btn_apply.setText("Apply")
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return
            dry_run = bool(dlg.is_dry_run())
        apply_engine = engine
        if not dry_run:
            write_client = ctx.db.build_shopify_client_from_db()
            apply_engine = SyncEngine(db=ctx.db, client=write_client)

        try:
            apply_result = apply_engine.run_apply(plan, dry_run=dry_run)
        except Exception as e:
            QMessageBox.critical(self, "Queue upload", str(e))
            return

        if dry_run:
            QMessageBox.information(self, "Queue upload dry run", preview_text)
            return

        verify_result = apply_engine.run_verify(apply_result.verify_plan)
        success_refs, failed_refs = self._sync_refs_for_apply_result(scope, plan, apply_result)
        if success_refs:
            ctx.db.clear_sync_state(scope, success_refs)
        if failed_refs:
            ctx.db.mark_items_error(scope, failed_refs)
        self._refresh_after_queue_upload(scope)

        lines = [
            f"Applied: {apply_result.ok_count}",
            f"Failed: {apply_result.failed_count}",
            f"Products verified: {verify_result.products_verified}",
            f"Collections verified: {verify_result.collections_verified}",
        ]
        if verify_result.errors:
            lines.append("")
            lines.extend(verify_result.errors[:10])
        if apply_result.failed_count:
            QMessageBox.warning(self, "Queue upload", "\n".join(lines))
        else:
            QMessageBox.information(self, "Queue upload", "\n".join(lines))

    def _product_count_for_loading(self) -> int:
        ctx = self.ctx
        if not ctx:
            return 0
        try:
            row = ctx.db.execute("SELECT COUNT(*) FROM products").fetchone()
            return int(row[0] or 0) if row else 0
        except Exception:
            return 0

    def _build_products_loading_dialog(self, product_count: int) -> QProgressDialog:
        count_txt = f"{product_count:,}".replace(",", ".") if product_count > 0 else "many"
        dlg = QProgressDialog(
            f"Loading {count_txt} products…",
            "",
            0,
            3,
            self,
        )
        dlg.setWindowTitle("Products")
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setValue(0)
        return dlg

    def _update_products_loading_dialog(
        self,
        dlg: QProgressDialog,
        *,
        value: int,
        label: str,
    ) -> None:
        dlg.setLabelText(label)
        dlg.setValue(value)
        QApplication.processEvents()

    def _build_taxonomy_reload_dialog(self) -> QProgressDialog:
        dlg = QProgressDialog(
            "Preparing Shopify taxonomy reload…",
            "",
            0,
            0,
            self,
        )
        dlg.setWindowTitle("Shopify taxonomy")
        dlg.setCancelButton(None)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.show()
        QApplication.processEvents()
        return dlg

    def _update_taxonomy_reload_dialog(
        self,
        dlg: QProgressDialog,
        *,
        label: str,
    ) -> None:
        dlg.setLabelText(label)
        QApplication.processEvents()

    def _format_taxonomy_progress_label(self, ev: dict) -> str:
        event = str(ev.get("event") or "").strip()
        if event == "tx.precheck":
            total_now = int(ev.get("total_now") or 0)
            return f"Checking local taxonomy cache ({total_now:,} nodes)…".replace(",", ".")
        if event == "tx.guard_override":
            roots = ", ".join(str(x) for x in (ev.get("roots") or []))
            return f"Local taxonomy incomplete. Rebuilding missing roots: {roots}" if roots else "Local taxonomy incomplete. Rebuilding…"
        if event == "root_begin":
            name = str(ev.get("name") or "taxonomy root").strip()
            return f"Loading taxonomy branch: {name}…"
        if event == "tx.desc_page":
            total = int(ev.get("total") or 0)
            return f"Fetching Shopify categories… {total:,} loaded".replace(",", ".")
        if event == "root_empty":
            name = str(ev.get("name") or "root").strip()
            return f"Adding root-only category: {name}…"
        if event == "root_done":
            name = str(ev.get("name") or "taxonomy root").strip()
            nodes = int(ev.get("nodes") or 0)
            return f"Loaded {name} ({nodes:,} categories)".replace(",", ".")
        if event == "tx.build.done":
            roots = int(ev.get("roots") or 0)
            return f"Built taxonomy tree for {roots} roots…"
        if event == "tx.store":
            written = int(ev.get("written") or 0)
            return f"Writing {written:,} taxonomy nodes to database…".replace(",", ".")
        if event == "cvc.begin":
            return "Refreshing category value cache…"
        if event == "cvc.done":
            rows = int(ev.get("rows_upserted") or 0)
            return f"Category value cache refreshed ({rows:,} rows)…".replace(",", ".")
        if event == "defs.begin":
            return "Refreshing category definitions…"
        if event == "defs.done":
            defs = int(ev.get("defs") or 0)
            return f"Category definitions refreshed ({defs:,} definitions)…".replace(",", ".")
        if event == "warn":
            stage = str(ev.get("stage") or "taxonomy").strip()
            reason = str(ev.get("reason") or "").strip()
            return f"Warning during {stage}: {reason}" if reason else f"Warning during {stage}…"
        if event == "done":
            total = int(ev.get("total_in_db") or 0)
            updated = bool(ev.get("updated"))
            if updated:
                return f"Shopify taxonomy updated ({total:,} nodes in DB)…".replace(",", ".")
            return f"Shopify taxonomy already up to date ({total:,} nodes)…".replace(",", ".")
        return "Reloading Shopify taxonomy…"

    def open_product_editor(
        self,
        filter_column: str | None = None,
        filter_value: str | None = None,
        initial_filters: list[FilterClause] | None = None,
        initial_product_ids: list[int] | None = None,
        initial_selected_product_ids: list[int] | None = None,
        opened_focus_entries: list[dict[str, object]] | None = None,
        apply_saved_filters: bool = True,
        show_hidden_options_products: bool | None = None,
    ) -> None:
        if isinstance(filter_column, bool):
            filter_column = None
        if isinstance(filter_value, bool):
            filter_value = None
        ctx = self._ensure_ctx()
        if not ctx:
            return
        if not ctx.shopify:
            QMessageBox.information(
                self,
                "Shopify niet ingesteld",
                "Stel eerst Shopify-credentials in via Instellingen → Shopify credentials…",
            )
            return

        try:
            product_count = self._product_count_for_loading()
            loading = self._build_products_loading_dialog(product_count)
            loading.show()
            QApplication.processEvents()

            # auto bulk sync only if enabled in settings
            self._update_products_loading_dialog(
                loading,
                value=1,
                label=(
                    f"Checking sync state for {product_count:,}".replace(",", ".") + " products…"
                    if product_count > 0
                    else "Checking sync state for products…"
                ),
            )
            try:
                if SettingsDialog.get_bulk_auto_enabled(True):
                    self._ensure_bulk_sync()
            except Exception:
                # safe default: keep current behavior if settings accessor breaks
                self._ensure_bulk_sync()

            self._update_products_loading_dialog(
                loading,
                value=2,
                label=(
                    f"Building product browser for {product_count:,}".replace(",", ".") + " products…"
                    if product_count > 0
                    else "Building product browser…"
                ),
            )
            dlg = ProductEditorDialog(
                ctx.shopify,
                ctx.db,
                ctx.db_path,
                self,
                initial_filter_column=filter_column,
                initial_filter_value=filter_value,
                initial_filters=initial_filters,
                initial_product_ids=initial_product_ids,
                initial_selected_product_ids=initial_selected_product_ids,
                opened_focus_entries=opened_focus_entries,
                apply_saved_filters=apply_saved_filters,
                show_hidden_options_products=show_hidden_options_products,
            )
            dlg.request_force_bulk_sync.connect(self._force_bulk_sync_from_ui)
            dlg.request_incremental_sync.connect(self._incremental_product_sync_from_ui)
            dlg.collection_created.connect(self._on_collection_created_from_ui)
            self._product_editor = dlg

            self._update_products_loading_dialog(
                loading,
                value=3,
                label="Opening product editor…",
            )
            loading.close()
            dlg.exec()
        finally:
            try:
                loading.close()
            except Exception:
                pass
            self._product_editor = None

    def _on_collection_created_from_ui(self, collection_gid: str) -> None:
        _ = str(collection_gid or "").strip()
        try:
            if self._collections_dialog is not None:
                self._collections_dialog.on_bulk_refresh()
        except Exception:
            pass
        try:
            self.dashboard.refresh()
        except Exception:
            pass

    def open_products_from_dashboard_focus(self, payload: dict | None = None) -> None:
        focus = dict(payload or {})
        mode = str(focus.get("mode") or "").strip().lower()
        value = str(focus.get("value") or "").strip()
        dashboard_focus_entries = [
            dict(item or {})
            for item in (focus.get("dashboard_focus") or [])
            if isinstance(item, dict)
        ]
        dashboard_focus_mode_counts: dict[str, int] = {}
        for item in dashboard_focus_entries:
            entry_mode = str(item.get("mode") or "").strip().lower()
            if entry_mode:
                dashboard_focus_mode_counts[entry_mode] = dashboard_focus_mode_counts.get(entry_mode, 0) + 1
        dashboard_focus_needs_subset = bool(focus.get("dashboard_focus_requires_subset")) or any(
            not isinstance(item.get("clause"), dict)
            for item in dashboard_focus_entries
        ) or any(count > 1 for count in dashboard_focus_mode_counts.values())
        has_explicit_product_ids = "product_ids" in focus
        product_ids = [
            int(v) for v in (focus.get("product_ids") or [])
            if str(v).strip()
        ]
        selected_product_ids = [
            int(v) for v in (focus.get("selected_product_ids") or [])
            if str(v).strip()
        ]
        raw_filters = [dict(v or {}) for v in (focus.get("filters") or []) if isinstance(v, dict)]
        initial_filters = [
            FilterClause(
                column=str(item.get("column") or "").strip(),
                op=str(item.get("op") or "").strip(),
                value=str(item.get("value") or "").strip(),
                case_sensitive=bool(item.get("case_sensitive")),
            )
            for item in raw_filters
            if str(item.get("column") or "").strip() and str(item.get("op") or "").strip()
        ]

        kwargs: dict[str, object] = {}
        if dashboard_focus_entries:
            kwargs["opened_focus_entries"] = dashboard_focus_entries
        if selected_product_ids:
            kwargs["initial_selected_product_ids"] = selected_product_ids
            kwargs["apply_saved_filters"] = False
        if has_explicit_product_ids and not (
            initial_filters
            and dashboard_focus_entries
            and not dashboard_focus_needs_subset
        ):
            kwargs["initial_product_ids"] = product_ids
            kwargs["apply_saved_filters"] = False
        if initial_filters:
            kwargs["initial_filters"] = initial_filters
            kwargs["apply_saved_filters"] = False
        elif mode == "all_products":
            kwargs["apply_saved_filters"] = False
        elif mode == "tags" and value:
            kwargs["initial_filters"] = [FilterClause(column="tags", op="csv_contains", value=value)]
            kwargs["apply_saved_filters"] = False
        elif mode == "vendor" and value:
            kwargs["initial_filters"] = [FilterClause(column="vendor", op="=", value=value)]
            kwargs["apply_saved_filters"] = False
        elif mode == "status" and value:
            kwargs["initial_filters"] = [FilterClause(column="status", op="=", value=value)]
            kwargs["apply_saved_filters"] = False
        elif mode == "product_type" and value:
            kwargs["initial_filters"] = [FilterClause(column="product_type", op="=", value=value)]
            kwargs["apply_saved_filters"] = False
        elif mode == "category" and value:
            kwargs["initial_filters"] = [FilterClause(column="category", op="=", value=value)]
            kwargs["apply_saved_filters"] = False
        elif mode == "price_bucket":
            if not product_ids and value:
                product_ids = self._dashboard_product_ids_for_price_bucket(value)
            if product_ids:
                kwargs["initial_product_ids"] = product_ids
                kwargs["apply_saved_filters"] = False

        self.open_product_editor(**kwargs)

    def _dashboard_product_ids_for_price_bucket(self, bucket: str) -> list[int]:
        ctx = self._ensure_ctx()
        if not ctx:
            return []

        matches: list[int] = []
        try:
            rows = ctx.db.conn.execute(
                "SELECT id, price_range_v2_json FROM products WHERE COALESCE(price_range_v2_json, '') <> ''"
            ).fetchall()
        except Exception:
            return matches

        for row in rows:
            try:
                raw = row[1]
                obj = json.loads(str(raw or ""))
                if not isinstance(obj, dict):
                    continue
                amount = None
                for key in ("minVariantPrice", "maxVariantPrice"):
                    node = obj.get(key)
                    if isinstance(node, dict):
                        try:
                            amount = float(node.get("amount"))
                            break
                        except Exception:
                            continue
                if amount is None:
                    continue
                bucket_name = ""
                if amount < 25:
                    bucket_name = "0-24"
                elif amount < 50:
                    bucket_name = "25-49"
                elif amount < 100:
                    bucket_name = "50-99"
                elif amount < 250:
                    bucket_name = "100-249"
                else:
                    bucket_name = "250+"
                if bucket_name == bucket:
                    matches.append(int(row[0]))
            except Exception:
                continue
        return matches

    def open_collections_from_dashboard_focus(self, payload: dict | None = None) -> None:
        focus = dict(payload or {})
        mode = str(focus.get("mode") or "").strip().lower()
        kwargs: dict[str, object] = {}
        collection_gid = str(focus.get("collection_gid") or "").strip()
        if collection_gid:
            kwargs["collection_gid"] = collection_gid
        if mode == "smart":
            kwargs["initial_type_filter"] = "SMART"
        elif mode == "manual":
            kwargs["initial_type_filter"] = "MANUAL"
        elif mode in {"pending", "priority", "error"}:
            kwargs["initial_state_filter"] = mode
        self.open_collections_dialog(**kwargs)

    def open_collections_dialog(
        self,
        collection_gid: str | None = None,
        *,
        initial_search_text: str | None = None,
        initial_type_filter: str | None = None,
        initial_state_filter: str | None = None,
    ) -> None:
        if isinstance(collection_gid, bool):
            collection_gid = None
        ctx = self._ensure_ctx()
        if not ctx:
            return
        dlg = CollectionsDialog(
            ctx.shopify,
            ctx.db,
            self,
            initial_collection_gid=collection_gid,
            initial_search_text=initial_search_text,
            initial_type_filter=initial_type_filter,
            initial_state_filter=initial_state_filter,
        )
        self._collections_dialog = dlg
        try:
            dlg.exec()
        finally:
            self._collections_dialog = None

    def open_metaobjects_dialog(self) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return
        dlg = MetaobjectsDialog(ctx.db, ctx.shopify, self)
        dlg.exec()

    def open_database_explorer(self, table_name: str | None = None) -> None:
        if not self.ctx:
            QMessageBox.information(self, "Database Explorer", "Open a database first.")
            return
        dlg = DatabaseExplorerDialog(
            self.ctx.db,
            self,
            initial_table=str(table_name or "").strip() or None,
        )
        dlg.exec()

    def open_db_explorer_dialog(self, table_name: str | None = None) -> None:
        self.open_database_explorer(table_name)

    def open_query_profiler(self) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return
        dlg = QueryProfilerDialog(ctx.db, self)
        dlg.exec()

    def open_settings_dialog(self) -> None:
        db = self.ctx.db if self.ctx else None
        dlg = SettingsDialog(db, self, on_bulk_sync_requested=lambda: self._ensure_bulk_sync(force=True))
        dlg.shopify_saved.connect(self._refresh_shopify_client_from_db)
        dlg.exec()
        try:
            self.dashboard.refresh()
        except Exception:
            pass

    def _open_settings_shopify_tab(self) -> None:
        db = self.ctx.db if self.ctx else None
        dlg = SettingsDialog(db, self, on_bulk_sync_requested=lambda: self._ensure_bulk_sync(force=True))
        dlg.shopify_saved.connect(self._refresh_shopify_client_from_db)
        try:
            dlg.open_shopify_tab()
        except Exception:
            pass
        dlg.exec()
        try:
            self.dashboard.refresh()
        except Exception:
            pass

    def reload_shopify_taxonomy(self) -> None:
        ctx = self._ensure_ctx()
        if not ctx:
            return
        if self._is_bulk_running():
            QMessageBox.information(
                self,
                "Shopify taxonomy",
                "Wacht tot de bulk sync klaar is voordat je de taxonomy herlaadt.",
            )
            return

        try:
            cfg = ctx.db.get_shopify_config() or {}
        except Exception:
            cfg = {}

        shop_url = str(cfg.get("shop_domain") or getattr(ctx.shopify, "shop_url", "") or "").strip()
        access_token = str(cfg.get("access_token") or getattr(ctx.shopify, "admin_token", "") or "").strip()
        api_version = str(cfg.get("api_version") or getattr(ctx.shopify, "api_version", "2025-10") or "2025-10").strip()

        if not shop_url or not access_token:
            QMessageBox.information(
                self,
                "Shopify taxonomy",
                "Stel eerst Shopify-credentials in via Instellingen → Shopify credentials.",
            )
            return

        dlg = self._build_taxonomy_reload_dialog()
        try:
            from myshopmadeeasy.shopify import taxonomy

            ensure_taxonomy_support_objects(ctx.db.conn)
            taxonomy.set_shopify_config_override(
                shop_url=shop_url,
                api_version=api_version,
                access_token=access_token,
            )

            def progress(ev: dict) -> None:
                try:
                    self._update_taxonomy_reload_dialog(
                        dlg,
                        label=self._format_taxonomy_progress_label(ev),
                    )
                except Exception:
                    pass

            result = taxonomy.fetch_and_store_taxonomy_db(
                ctx.db.conn,
                force=True,
                max_age_days=0,
                progress=progress,
            )

            total_nodes_row = ctx.db.conn.execute(
                "SELECT COUNT(*) FROM shopify_taxonomy_nodes"
            ).fetchone()
            total_nodes = int(total_nodes_row[0] or 0) if total_nodes_row else 0
            missing_roots_row = ctx.db.conn.execute(
                """
                SELECT COUNT(*)
                  FROM shopify_taxonomy_roots r
                  LEFT JOIN shopify_taxonomy_nodes n
                    ON n.id = r.id
                 WHERE COALESCE(r.active,1)=1
                   AND n.id IS NULL
                """
            ).fetchone()
            missing_roots = int(missing_roots_row[0] or 0) if missing_roots_row else 0

            try:
                self.dashboard.refresh()
            except Exception:
                pass

            self.statusBar().showMessage(
                f"Shopify taxonomy reloaded ({total_nodes:,} nodes).".replace(",", "."),
                6000,
            )
            QMessageBox.information(
                self,
                "Shopify taxonomy",
                (
                    f"Taxonomy reload completed.\n\n"
                    f"Updated: {'yes' if result.get('updated') else 'no'}\n"
                    f"Nodes in DB: {total_nodes:,}\n"
                    f"Missing active roots: {missing_roots}"
                ).replace(",", "."),
            )
        except Exception as e:
            QMessageBox.critical(
                self,
                "Shopify taxonomy",
                f"Reloading the Shopify taxonomy failed.\n\n{e}",
            )
        finally:
            try:
                from myshopmadeeasy.shopify import taxonomy

                taxonomy.clear_shopify_config_override()
            except Exception:
                pass
            try:
                dlg.close()
            except Exception:
                pass

    def _show_about_dialog(self) -> None:
        dlg = AboutDialog(self)
        dlg.exec()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._is_bulk_running():
            msg = (
                "Bulk sync is bezig. Sluiten kan de database onvolledig achterlaten.\n\n"
                "Kies wat je wilt doen:\n"
                "• Wachten: laat de sync doorlopen en sluit later\n"
                "• Abort & restore: breek af en herstel DB naar snapshot\n"
                "• Annuleren: blijf in de applicatie\n"
            )

            box = QMessageBox(self)
            box.setWindowTitle("Bulk sync actief")
            box.setText(msg)
            btn_wait = box.addButton("Wachten", QMessageBox.ButtonRole.AcceptRole)
            btn_abort = box.addButton("Abort & restore", QMessageBox.ButtonRole.DestructiveRole)
            btn_cancel = box.addButton("Annuleren", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(btn_wait)
            box.exec()

            clicked = box.clickedButton()
            if clicked == btn_wait:
                event.ignore()
                return
            if clicked == btn_abort:
                # If no snapshot exists, warn and fall back to waiting.
                if not self._bulk_backup_path or not Path(self._bulk_backup_path).exists():
                    QMessageBox.warning(
                        self,
                        "Abort & restore",
                        "Geen snapshot beschikbaar.\n\n"
                        "Wacht tot bulk sync klaar is om dataverlies te voorkomen.",
                    )
                    event.ignore()
                    return

                self._abort_bulk_sync_with_restore()
                event.ignore()
                return

            # Cancel
            event.ignore()
            return

        super().closeEvent(event)
