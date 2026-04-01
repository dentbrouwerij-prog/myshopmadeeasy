from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QTableWidget, QTableWidgetItem,
    QPushButton, QMessageBox, QLabel, QHeaderView, QCheckBox
)
from PyQt6.QtCore import Qt
import sqlite3
from myshopmadeeasy.config import DB_PATH
from myshopmadeeasy.shopify import taxonomy


class TaxonomyRootsDialog(QDialog):
    """
    Dialoog voor het beheren van Shopify taxonomy roots.
    Toon alle root categories met checkbox om ze te activeren/deactiveren.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Shopify Taxonomy Roots beheren")
        self.resize(700, 420)

        lay = QVBoxLayout(self)

        lbl = QLabel("Selecteer welke hoofdgroepen (roots) actief zijn voor gebruik:")
        lay.addWidget(lbl)

        # Tabel
        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(["Actief", "Naam", "Code", "Laatste update"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        lay.addWidget(self.table, 1)

        # Buttons
        btn_row = QHBoxLayout()
        btn_refresh = QPushButton("🔁 Herladen")
        btn_save = QPushButton("💾 Opslaan")
        btn_close = QPushButton("Sluiten")
        btn_row.addWidget(btn_refresh)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_save)
        btn_row.addWidget(btn_close)
        lay.addLayout(btn_row)

        btn_refresh.clicked.connect(self.load_data)
        btn_save.clicked.connect(self.save_data)
        btn_close.clicked.connect(self.accept)

        self.load_data()

    # ----------------------------------------------------------------------

    def _fetch_and_store_roots(self):
        """Haal roots van Shopify en schrijf ze naar de DB."""
        conn = None
        try:
            # importeer helpers (lui) om circular imports te vermijden
            from myshopmadeeasy.shopify.taxonomy import (
                clear_shopify_config_override,
                fetch_root_categories_from_api,
                set_shopify_config_override_from_db,
                store_root_categories_in_db,
            )
            conn = sqlite3.connect(str(DB_PATH))
            conn.row_factory = sqlite3.Row
            set_shopify_config_override_from_db(conn)
            roots = fetch_root_categories_from_api()
            if not roots:
                QMessageBox.warning(self, "Shopify", "Geen root categories ontvangen van Shopify.")
                return
            store_root_categories_in_db(conn, roots)
            QMessageBox.information(self, "Shopify", f"{len(roots)} root categories opgehaald en opgeslagen.")
        except Exception as e:
            QMessageBox.critical(self, "Shopify", f"Ophalen/opslaan van roots mislukt:\n{e}")
        finally:
            try:
                clear_shopify_config_override()
            except Exception:
                pass
            try:
                if conn is not None:
                    conn.close()
            except Exception:
                pass


    def load_data(self):
        """Lees de root categories uit de database (met fallback: ophalen via Shopify)."""
        self.table.setRowCount(0)
        rows = []
        try:
            conn = sqlite3.connect(str(DB_PATH))
            conn.row_factory = sqlite3.Row

            # Probeer met active-kolom; zo niet, val terug zonder active
            try:
                rows = conn.execute("""
                                    SELECT id, name, code, COALESCE(active, 1) AS active, fetched_at
                                    FROM shopify_taxonomy_roots
                                    ORDER BY name
                                    """).fetchall()
            except sqlite3.OperationalError:
                # Kolom active ontbreekt: gebruik default 1 in UI
                rows = conn.execute("""
                                    SELECT id, name, code, fetched_at
                                    FROM shopify_taxonomy_roots
                                    ORDER BY name
                                    """).fetchall()
                # converteer rows naar dict-achtige met active=1
                rows = [dict(r) | {"active": 1} for r in rows]  # Python 3.9+: merge

            conn.close()
        except Exception as e:
            QMessageBox.critical(self, "Fout", f"Kon data niet laden:\n{e}")
            return

        # Als er geen roots staan: vraag of we ze nu willen ophalen
        if not rows:
            ret = QMessageBox.question(
                self,
                "Geen taxonomy roots gevonden",
                "Er zijn nog geen Shopify taxonomy roots in de database.\n"
                "Wil je ze nu ophalen uit Shopify?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes
            )
            if ret == QMessageBox.StandardButton.Yes:
                self._fetch_and_store_roots()
                # daarna opnieuw laden
                self.load_data()
            return

        for r in rows:
            # sqlite3.Row of dict → uniforme toegang
            rid = r["id"] if isinstance(r, sqlite3.Row) else r.get("id")
            name = r["name"] if isinstance(r, sqlite3.Row) else r.get("name", "")
            code = r["code"] if isinstance(r, sqlite3.Row) else r.get("code", "")
            act = r["active"] if isinstance(r, sqlite3.Row) else r.get("active", 1)
            f_at = r["fetched_at"] if isinstance(r, sqlite3.Row) else r.get("fetched_at", "")

            row_idx = self.table.rowCount()
            self.table.insertRow(row_idx)

            # Checkbox
            chk = QCheckBox()
            chk.setChecked(bool(act))
            chk.setStyleSheet("margin-left:10px;")
            self.table.setCellWidget(row_idx, 0, chk)

            # Naam (id bewaren in UserRole)
            name_item = QTableWidgetItem(name or "")
            name_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            name_item.setData(Qt.ItemDataRole.UserRole, rid)
            self.table.setItem(row_idx, 1, name_item)

            # Code
            code_item = QTableWidgetItem(code or "")
            code_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(row_idx, 2, code_item)

            # Laatste update
            dt_item = QTableWidgetItem(f_at or "")
            dt_item.setFlags(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(row_idx, 3, dt_item)

        self.table.resizeColumnsToContents()
        self.table.viewport().update()
    # ----------------------------------------------------------------------

    def save_data(self):
        """Sla actieve/inactieve status op in de database."""
        updated = 0
        try:
            conn = sqlite3.connect(str(DB_PATH))
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 1)
                gid = item.data(Qt.ItemDataRole.UserRole)
                chk = self.table.cellWidget(row, 0)
                active = 1 if chk.isChecked() else 0
                conn.execute(
                    "UPDATE shopify_taxonomy_roots SET active=? WHERE id=?",
                    (active, gid)
                )
                updated += 1

                active_ids = {r[0] for r in
                              conn.execute("SELECT id FROM shopify_taxonomy_roots WHERE COALESCE(active,1)=1")}
                taxonomy.set_active_root_ids(active_ids)

            conn.commit()
            conn.close()
            QMessageBox.information(self, "Opslaan", f"{updated} roots bijgewerkt.")
        except Exception as e:
            QMessageBox.critical(self, "Opslaan mislukt", str(e))
