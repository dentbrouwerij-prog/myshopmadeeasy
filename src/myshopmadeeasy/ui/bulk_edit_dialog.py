import json
from typing import List, Dict, Any

from PyQt6.QtWidgets import QDialog, QVBoxLayout, QTabWidget, QWidget, QHBoxLayout, QLabel, QLineEdit, QCheckBox, \
    QPushButton

from myshopmadeeasy.db.products_repo import ProductDatabase


class BulkEditDialog(QDialog):
    """
    Bulk edit operations on selected products (DB-first).
    - Tags: add/remove tags
    - Metafields: add/remove (namespace,key)
    - Delete: delete products from DB (optionally Shopify later)
    """

    def __init__(self, db: ProductDatabase, product_ids: List[int], parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.product_ids = list(product_ids)

        self.setWindowTitle(f"Bulk edit ({len(self.product_ids)} products)")
        self.resize(820, 520)

        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        # ---------------- Tags tab ----------------
        tags_tab = QWidget()
        tlay = QVBoxLayout(tags_tab)

        row_add = QHBoxLayout()
        row_add.addWidget(QLabel("Add tag"))
        self.tag_add = QLineEdit()
        row_add.addWidget(self.tag_add, 1)
        tlay.addLayout(row_add)

        row_rem = QHBoxLayout()
        row_rem.addWidget(QLabel("Remove tag"))
        self.tag_remove = QLineEdit()
        row_rem.addWidget(self.tag_remove, 1)
        tlay.addLayout(row_rem)

        tlay.addWidget(QLabel("Notes: case-insensitive matching; tags stored as CSV in products.tags"))
        self.tabs.addTab(tags_tab, "Tags")

        # ---------------- Metafields tab ----------------
        mf_tab = QWidget()
        mlay = QVBoxLayout(mf_tab)

        grid1 = QHBoxLayout()
        grid1.addWidget(QLabel("Namespace"))
        self.mf_ns = QLineEdit()
        grid1.addWidget(self.mf_ns, 1)
        mlay.addLayout(grid1)

        grid2 = QHBoxLayout()
        grid2.addWidget(QLabel("Key"))
        self.mf_key = QLineEdit()
        grid2.addWidget(self.mf_key, 1)
        mlay.addLayout(grid2)

        grid3 = QHBoxLayout()
        grid3.addWidget(QLabel("Type (for add)"))
        self.mf_type = QLineEdit()
        self.mf_type.setPlaceholderText("e.g. single_line_text_field")
        grid3.addWidget(self.mf_type, 1)
        mlay.addLayout(grid3)

        grid4 = QHBoxLayout()
        grid4.addWidget(QLabel("Value (for add)"))
        self.mf_value = QLineEdit()
        grid4.addWidget(self.mf_value, 1)
        mlay.addLayout(grid4)

        self.chk_mf_remove = QCheckBox("Remove metafield (namespace+key) from products")
        mlay.addWidget(self.chk_mf_remove)

        self.tabs.addTab(mf_tab, "Metafields")

        # ---------------- Delete tab ----------------
        del_tab = QWidget()
        dlay = QVBoxLayout(del_tab)
        self.chk_delete_db = QCheckBox("Delete selected products")
        self.chk_delete_db.setChecked(False)
        dlay.addWidget(self.chk_delete_db)
        dlay.addWidget(QLabel("Shopify-backed products become pending deletes. Local-only drafts are removed immediately."))
        self.tabs.addTab(del_tab, "Delete")

        # Footer
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_apply = QPushButton("Apply")
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_apply)
        outer.addLayout(footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_apply.clicked.connect(self.accept)

    # --------- helpers ---------

    @staticmethod
    def _parse_tags(csv_val: str) -> List[str]:
        parts = [t.strip() for t in (csv_val or "").split(",") if t.strip()]
        # dedupe case-insensitive, preserve order
        seen = set()
        out = []
        for t in parts:
            k = t.lower()
            if k in seen:
                continue
            seen.add(k)
            out.append(t)
        return out

    @staticmethod
    def _tags_to_csv(tags: List[str]) -> str:
        return ",".join([t.strip() for t in tags if t.strip()])

    def apply_to_db(self) -> Dict[str, Any]:
        """
        Apply the requested operations to the DB.
        Returns a summary dict.
        """
        summary = {"products": len(self.product_ids), "tags_updated": 0, "metafields_added": 0, "metafields_removed": 0, "deleted": 0}

        # TAGS
        add_tag = (self.tag_add.text() or "").strip()
        rem_tag = (self.tag_remove.text() or "").strip()
        if add_tag or rem_tag:
            for pid in self.product_ids:
                row = self.db.conn.execute("SELECT tags FROM products WHERE id=? LIMIT 1", (pid,)).fetchone()
                current = self._parse_tags(str(row[0] or "") if row else "")
                cur_set = {t.lower() for t in current}

                changed = False
                if add_tag and add_tag.lower() not in cur_set:
                    current.append(add_tag)
                    changed = True
                if rem_tag and rem_tag.lower() in cur_set:
                    current = [t for t in current if t.lower() != rem_tag.lower()]
                    changed = True

                if changed:
                    new_csv = self._tags_to_csv(current)
                    self.db.update_cell(pid, "tags", new_csv)
                    self.db.mark_cell_changed(pid, "tags")
                    summary["tags_updated"] += 1

        # METAFIELDS (add OR remove by (namespace,key))
        ns = (self.mf_ns.text() or "").strip()
        key = (self.mf_key.text() or "").strip()

        if ns and key:
            if self.chk_mf_remove.isChecked():
                # remove metafield rows for all products
                self.db.conn.execute("BEGIN")
                for pid in self.product_ids:
                    self.db.conn.execute(
                        "DELETE FROM product_metafields WHERE product_id=? AND namespace=? AND key=?",
                        (pid, ns, key),
                    )
                    # mark product changed (optional but useful)
                    try:
                        self.db.mark_cell_changed(pid, "raw_json")
                    except Exception:
                        pass
                    summary["metafields_removed"] += 1
                self.db.conn.commit()
            else:
                # add/upsert metafield
                mtype = (self.mf_type.text() or "").strip() or "single_line_text_field"
                mval = (self.mf_value.text() or "")
                raw = json.dumps({"namespace": ns, "key": key, "type": mtype, "value": mval}, ensure_ascii=False)

                self.db.conn.execute("BEGIN")
                for pid in self.product_ids:
                    ts = self.db.conn.execute("SELECT datetime('now')").fetchone()[0]
                    self.db.conn.execute(
                        """
                        INSERT INTO product_metafields (
                          product_id, shopify_gid, namespace, key, type, value, raw_json,
                          changed, changed_columns, created_at, updated_at
                        )
                        VALUES (?, NULL, ?, ?, ?, ?, ?, 1, 'value', ?, ?)
                        ON CONFLICT(product_id, namespace, key) DO UPDATE SET
                          type=excluded.type,
                          value=excluded.value,
                          raw_json=excluded.raw_json,
                          changed=1,
                          changed_columns='value',
                          updated_at=excluded.updated_at
                        """,
                        (pid, ns, key, mtype, mval, raw, ts, ts),
                    )
                    summary["metafields_added"] += 1
                self.db.conn.commit()

        # DELETE
        if self.chk_delete_db.isChecked():
            delete_summary = self.db.mark_products_deleted_local(self.product_ids)
            summary["deleted"] += int(delete_summary.get("marked_deleted") or 0)
            summary["deleted"] += int(delete_summary.get("removed_local") or 0)

        return summary
