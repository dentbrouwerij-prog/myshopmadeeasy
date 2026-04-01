# src/prodlink/ui/taxonomy_preview_dialog.py
from __future__ import annotations
import json, sqlite3
from typing import List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox, QComboBox
)

from prodlink.db.util import open_db
from prodlink.importers.taxonomy_infer import (
    rank_shopify_from_json, rank_gpc_from_json,
    upsert_taxonomy_metafields
)

def _build_json_item_from_db(conn: sqlite3.Connection, product_id: int) -> dict:
    """
    Reconstrueer een 'json_item' uit DB-velden voor preview:
      - title, product_type, tags (list), options: [{name, values}]
    """
    row = conn.execute(
        "SELECT title, product_type FROM products WHERE id=?", (product_id,)
    ).fetchone()
    title = (row["title"] if row else "") or ""
    ptype = (row["product_type"] if row else "") or ""

    # tags
    tags = [r[0] for r in conn.execute(
        "SELECT t.name FROM product_tags pt JOIN tags t ON t.id=pt.tag_id WHERE pt.product_id=?",
        (product_id,)
    ).fetchall()]

    # options
    opts = conn.execute(
        "SELECT name, values_json FROM product_options WHERE product_id=? ORDER BY COALESCE(position,999999), id",
        (product_id,)
    ).fetchall()
    options = []
    for o in opts:
        name = (o["name"] or "").strip()
        vals = []
        try:
            vs = json.loads(o["values_json"] or "[]")
            if isinstance(vs, list):
                vals = [str(x) for x in vs]
        except Exception:
            pass
        options.append({"name": name, "values": vals})
    return {"title": title, "product_type": ptype, "tags": tags, "options": options}


class TaxonomyPreviewDialog(QDialog):
    """
    Preview + Apply best match voor Shopify/GPC taxonomy.
    - Optional init product_id: als meegegeven, geen input meer nodig.
    """
    def __init__(self, parent=None, *, product_id: Optional[int] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Taxonomy preview")
        self.resize(980, 600)
        self._fixed_pid = product_id  # als gezet, dialoog vraagt niet meer om id
        self._last_shopify: list[dict] = []
        self._last_gpc: list[dict] = []

        root = QVBoxLayout(self)

        # bovenbalk
        row = QHBoxLayout()
        row.addWidget(QLabel("Product ID:"))
        self.edit_id = QLineEdit()
        self.edit_id.setPlaceholderText("bv. 12345")
        row.addWidget(self.edit_id)

        row.addSpacing(12)
        row.addWidget(QLabel("GPC locale:"))
        self.cmb_locale = QComboBox()
        self.cmb_locale.addItems(["en-US","nl-NL","de-DE","fr-FR"])
        row.addWidget(self.cmb_locale)

        self.btn_preview = QPushButton("Preview")
        self.btn_apply   = QPushButton("Apply best")
        row.addWidget(self.btn_preview)
        row.addWidget(self.btn_apply)
        root.addLayout(row)

        # tables
        self.tbl_shopify = QTableWidget(0, 4)
        self.tbl_shopify.setHorizontalHeaderLabels(["score","level","id","path"])
        self.tbl_shopify.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tbl_shopify.horizontalHeader().setStretchLastSection(True)

        self.tbl_gpc = QTableWidget(0, 3)
        self.tbl_gpc.setHorizontalHeaderLabels(["score","id","path"])
        self.tbl_gpc.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.tbl_gpc.horizontalHeader().setStretchLastSection(True)

        root.addWidget(QLabel("Shopify candidates (top 10):"))
        root.addWidget(self.tbl_shopify, 1)
        root.addWidget(QLabel("GPC candidates (top 10):"))
        root.addWidget(self.tbl_gpc, 1)

        # events
        self.btn_preview.clicked.connect(self._on_preview)
        self.btn_apply.clicked.connect(self._on_apply)

        # als product_id is meegegeven: prefill en lock
        if self._fixed_pid is not None:
            self.edit_id.setText(str(self._fixed_pid))
            self.edit_id.setReadOnly(True)

    # ---------------- intern ----------------

    def _get_pid(self) -> Optional[int]:
        txt = (self.edit_id.text() or "").strip()
        return int(txt) if txt.isdigit() else None

    def _fetch_shop_display(self, conn: sqlite3.Connection, product_id: int) -> str:
        row = conn.execute("SELECT shop_id FROM v_products WHERE id=?", (product_id,)).fetchone()
        if not row or row[0] is None:
            return ""
        sid = int(row[0])
        r2 = conn.execute("SELECT COALESCE(schermnaam, name) FROM shops WHERE id=?", (sid,)).fetchone()
        return (r2[0] or "") if r2 else ""

    def _preview_core(self, product_id: int, locale: str):
        with open_db(row_factory=True) as conn:
            conn.execute("PRAGMA foreign_keys=ON;")
            shop_display = self._fetch_shop_display(conn, product_id)
            json_item = _build_json_item_from_db(conn, product_id)

            s_candidates = rank_shopify_from_json(conn, json_item=json_item, shop_display=shop_display, top_k=10)
            g_candidates = rank_gpc_from_json(conn, json_item=json_item, locale=locale, top_k=10)

            self._last_shopify = s_candidates
            self._last_gpc = g_candidates

            # render shopify
            self.tbl_shopify.setRowCount(len(s_candidates))
            for r, cnd in enumerate(s_candidates):
                vals = [f"{cnd['score']:.3f}", str(cnd.get("level","")), cnd["id"], cnd["path"]]
                for i, v in enumerate(vals):
                    it = QTableWidgetItem(v)
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.tbl_shopify.setItem(r, i, it)

            # render gpc
            self.tbl_gpc.setRowCount(len(g_candidates))
            for r, cnd in enumerate(g_candidates):
                vals = [f"{cnd['score']:.3f}", cnd["id"], cnd["path"]]
                for i, v in enumerate(vals):
                    it = QTableWidgetItem(v)
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    self.tbl_gpc.setItem(r, i, it)

    # ---------------- slots -----------------

    def _on_preview(self):
        pid = self._get_pid()
        if pid is None:
            QMessageBox.information(self, "Preview", "Voer een geldig product ID in.")
            return
        self._preview_core(pid, self.cmb_locale.currentText())

    def _on_apply(self):
        pid = self._get_pid()
        if pid is None:
            QMessageBox.information(self, "Apply", "Voer een geldig product ID in.")
            return
        if not (self._last_shopify or self._last_gpc):
            # nog geen preview gedaan → doe eerst preview (zodat we dezelfde scoring/drempels gebruiken)
            self._preview_core(pid, self.cmb_locale.currentText())

        # kies beste boven drempel (zelfde drempel als infer: 0.15)
        s_best = self._last_shopify[0] if self._last_shopify and self._last_shopify[0]["score"] >= 0.15 else None
        g_best = self._last_gpc[0]     if self._last_gpc     and self._last_gpc[0]["score"]     >= 0.15 else None

        if not (s_best or g_best):
            QMessageBox.information(self, "Apply", "Geen kandidaat boven drempel (0.15) om te schrijven.")
            return

        try:
            with open_db(row_factory=True) as conn:
                conn.execute("PRAGMA foreign_keys=ON;")
                upsert_taxonomy_metafields(
                    conn,
                    product_id=pid,
                    shopify=(s_best["id"], s_best["path"]) if s_best else None,
                    gpc=(g_best["id"], g_best["path"]) if g_best else None
                )
                conn.commit()
            QMessageBox.information(self, "Apply", "Taxonomy-metafields zijn bijgewerkt.")
        except Exception as e:
            QMessageBox.critical(self, "Apply", f"Schrijven mislukt:\n{e}")