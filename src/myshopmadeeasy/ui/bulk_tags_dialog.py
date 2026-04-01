from __future__ import annotations

from typing import Dict, List, Set

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


def _dedupe_product_ids(product_ids: List[int]) -> List[int]:
    out: List[int] = []
    seen: Set[int] = set()
    for raw in product_ids:
        try:
            pid = int(raw)
        except Exception:
            continue
        if pid in seen:
            continue
        seen.add(pid)
        out.append(pid)
    return out


def _normalize_tags(parts: List[str]) -> List[str]:
    out: List[str] = []
    seen: Set[str] = set()
    for raw in parts:
        tag = str(raw or "").strip()
        if not tag:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(tag)
    return out


def _parse_tags_csv(csv_text: str) -> List[str]:
    return _normalize_tags([p.strip() for p in str(csv_text or "").split(",") if p.strip()])


def _parse_tag_input(raw: str) -> List[str]:
    text = str(raw or "").replace("\r", "\n").replace(",", "\n")
    return _normalize_tags([p.strip() for p in text.split("\n") if p.strip()])


class _TagStripWidget(QWidget):
    def __init__(self, tags: List[str], on_remove, parent=None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(4)

        if not tags:
            empty = QLabel("No tags")
            empty.setStyleSheet("color:#888;")
            lay.addWidget(empty)
            lay.addStretch(1)
            return

        for tag in tags:
            chip = QFrame()
            chip.setStyleSheet(
                "QFrame { background: rgba(0,0,0,0.08); border-radius: 12px; }"
            )
            chip.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

            chip_l = QHBoxLayout(chip)
            chip_l.setContentsMargins(8, 3, 6, 3)
            chip_l.setSpacing(6)

            lab = QLabel(tag)
            btn_x = QToolButton()
            btn_x.setText("×")
            btn_x.setStyleSheet("QToolButton { border: none; padding: 0px 2px; }")
            btn_x.clicked.connect(lambda _=False, t=tag: on_remove(t))

            chip_l.addWidget(lab)
            chip_l.addWidget(btn_x)
            lay.addWidget(chip)

        lay.addStretch(1)


class BulkTagsDialog(QDialog):
    def __init__(self, db: ProductDatabase, product_ids: List[int], parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.all_product_ids = _dedupe_product_ids(product_ids)
        self.selected_product_ids: Set[int] = set(self.all_product_ids)
        self._products: Dict[int, Dict[str, object]] = {}
        self._product_order: List[int] = []
        self._rebuilding_products = False

        self.setWindowTitle("Manage tags")
        self.resize(1180, 760)

        main_v = QVBoxLayout(self)

        self.summary_label = QLabel("")
        main_v.addWidget(self.summary_label)

        splitter = QSplitter(Qt.Orientation.Vertical, self)
        main_v.addWidget(splitter, 1)

        top_box = QGroupBox("Selected products")
        top_v = QVBoxLayout(top_box)

        top_actions = QHBoxLayout()
        self.selected_count_label = QLabel("")
        self.btn_select_all = QPushButton("Select all")
        self.btn_clear_selected = QPushButton("Clear selected")
        top_actions.addWidget(self.selected_count_label)
        top_actions.addStretch(1)
        top_actions.addWidget(self.btn_select_all)
        top_actions.addWidget(self.btn_clear_selected)
        top_v.addLayout(top_actions)

        self.products_table = QTableWidget(0, 6, self)
        self.products_table.setHorizontalHeaderLabels(["Sel", "ID", "Title", "Tags", "Add tag(s)", ""])
        self.products_table.verticalHeader().setVisible(False)
        self.products_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.products_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.products_table.setAlternatingRowColors(True)
        self.products_table.setWordWrap(False)
        self.products_table.horizontalHeader().setStretchLastSection(False)
        self.products_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.products_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.products_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.products_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.products_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.products_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        top_v.addWidget(self.products_table, 1)

        bottom_box = QGroupBox("All tags")
        bottom_v = QVBoxLayout(bottom_box)

        self.tags_table = QTableWidget(0, 3, self)
        self.tags_table.setHorizontalHeaderLabels(["Tag", "#Products", "#Selected"])
        self.tags_table.verticalHeader().setVisible(False)
        self.tags_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tags_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tags_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tags_table.setAlternatingRowColors(True)
        self.tags_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tags_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tags_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        bottom_v.addWidget(self.tags_table, 1)

        tag_actions = QHBoxLayout()
        self.btn_remove_all = QPushButton("Remove from all")
        self.btn_remove_selected = QPushButton("Remove from selected")
        self.rename_input = QLineEdit()
        self.rename_input.setPlaceholderText("Rename selected tag to…")
        self.btn_rename = QPushButton("Rename")
        tag_actions.addWidget(self.btn_remove_all)
        tag_actions.addWidget(self.btn_remove_selected)
        tag_actions.addSpacing(12)
        tag_actions.addWidget(self.rename_input, 1)
        tag_actions.addWidget(self.btn_rename)
        bottom_v.addLayout(tag_actions)

        add_actions = QHBoxLayout()
        self.add_input = QLineEdit()
        self.add_input.setPlaceholderText("Add tag(s) to selected or all…")
        self.btn_add_selected = QPushButton("Add to selected")
        self.btn_add_all = QPushButton("Add to all")
        add_actions.addWidget(self.add_input, 1)
        add_actions.addWidget(self.btn_add_selected)
        add_actions.addWidget(self.btn_add_all)
        bottom_v.addLayout(add_actions)

        splitter.addWidget(top_box)
        splitter.addWidget(bottom_box)
        splitter.setSizes([460, 260])

        footer = QHBoxLayout()
        self.status_label = QLabel("")
        self.btn_close = QPushButton("Close")
        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.btn_close)
        main_v.addLayout(footer)

        self.btn_select_all.clicked.connect(self._select_all_products)
        self.btn_clear_selected.clicked.connect(self._clear_selected_products)
        self.btn_remove_all.clicked.connect(self._remove_selected_tags_from_all)
        self.btn_remove_selected.clicked.connect(self._remove_selected_tags_from_selected)
        self.btn_rename.clicked.connect(self._rename_selected_tag)
        self.btn_add_selected.clicked.connect(self._add_bottom_tags_to_selected)
        self.btn_add_all.clicked.connect(self._add_bottom_tags_to_all)
        self.btn_close.clicked.connect(self.reject)

        self._load_products()
        self._refresh_all()

    def _load_products(self) -> None:
        self._products = {}
        self._product_order = []
        if not self.all_product_ids:
            return

        q = ",".join("?" for _ in self.all_product_ids)
        rows = self.db.conn.execute(
            f"""
            SELECT id, title, tags
            FROM products
            WHERE id IN ({q})
            ORDER BY lower(COALESCE(title, '')), id
            """,
            tuple(self.all_product_ids),
        ).fetchall()

        for row in rows:
            pid = int(row[0])
            self._products[pid] = {
                "id": pid,
                "title": str(row[1] or ""),
                "tags": _parse_tags_csv(str(row[2] or "")),
            }
            self._product_order.append(pid)

        self.selected_product_ids &= set(self._product_order)
        if not self.selected_product_ids:
            self.selected_product_ids = set(self._product_order)

    def _refresh_all(self) -> None:
        self._refresh_summary()
        self._refresh_products_table()
        self._refresh_tags_table()

    def _refresh_summary(self) -> None:
        total = len(self._product_order)
        selected = len(self.selected_product_ids)
        total_tags = sum(len(self._tags_for_pid(pid)) for pid in self._product_order)
        unique_tags = len(self._tag_stats())
        self.summary_label.setText(
            f"Products in dialog: {total}   Selected products: {selected}   Total tag values: {total_tags}   Unique tags: {unique_tags}"
        )
        self.selected_count_label.setText(f"{selected} of {total} selected")

    def _refresh_products_table(self) -> None:
        self._rebuilding_products = True
        self.products_table.setRowCount(len(self._product_order))

        for row, pid in enumerate(self._product_order):
            prod = self._products[pid]

            chk = QCheckBox()
            chk.setChecked(pid in self.selected_product_ids)
            chk.stateChanged.connect(
                lambda state, product_id=pid: self._on_product_checked(
                    product_id, state == Qt.CheckState.Checked.value
                )
            )
            chk_wrap = QWidget()
            chk_l = QHBoxLayout(chk_wrap)
            chk_l.setContentsMargins(6, 0, 6, 0)
            chk_l.addWidget(chk)
            chk_l.addStretch(1)
            self.products_table.setCellWidget(row, 0, chk_wrap)

            id_item = QTableWidgetItem(str(pid))
            id_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            title_item = QTableWidgetItem(str(prod.get("title") or ""))
            self.products_table.setItem(row, 1, id_item)
            self.products_table.setItem(row, 2, title_item)

            tags_widget = _TagStripWidget(
                self._tags_for_pid(pid),
                lambda tag, product_id=pid: self._remove_tag_from_product(product_id, tag),
                self.products_table,
            )
            self.products_table.setCellWidget(row, 3, tags_widget)

            editor = QLineEdit()
            editor.setPlaceholderText("tag or comma/newline separated tags")
            editor.returnPressed.connect(
                lambda product_id=pid, field=editor: self._add_tags_to_product(product_id, field)
            )
            self.products_table.setCellWidget(row, 4, editor)

            btn_add = QPushButton("+")
            btn_add.clicked.connect(
                lambda _=False, product_id=pid, field=editor: self._add_tags_to_product(product_id, field)
            )
            self.products_table.setCellWidget(row, 5, btn_add)
            self.products_table.setRowHeight(row, 42)

        self._rebuilding_products = False

    def _refresh_tags_table(self) -> None:
        wanted = set(self._selected_tag_names())
        stats = self._tag_stats()

        ordered = sorted(
            stats.items(),
            key=lambda item: (-int(item[1]["count_all"]), str(item[0]).lower()),
        )
        self.tags_table.setRowCount(len(ordered))

        for row, (tag, counts) in enumerate(ordered):
            tag_item = QTableWidgetItem(tag)
            tag_item.setData(Qt.ItemDataRole.UserRole, tag)
            all_item = QTableWidgetItem(str(int(counts["count_all"])))
            sel_item = QTableWidgetItem(str(int(counts["count_selected"])))
            all_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            sel_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.tags_table.setItem(row, 0, tag_item)
            self.tags_table.setItem(row, 1, all_item)
            self.tags_table.setItem(row, 2, sel_item)

        self.tags_table.clearSelection()
        for row in range(self.tags_table.rowCount()):
            item = self.tags_table.item(row, 0)
            tag = str(item.data(Qt.ItemDataRole.UserRole) or "")
            if tag in wanted:
                self.tags_table.selectRow(row)

    def _tags_for_pid(self, pid: int) -> List[str]:
        prod = self._products.get(int(pid)) or {}
        return list(prod.get("tags") or [])

    def _tag_stats(self) -> Dict[str, Dict[str, int]]:
        stats: Dict[str, Dict[str, int]] = {}
        casing: Dict[str, str] = {}

        for pid in self._product_order:
            selected = pid in self.selected_product_ids
            for tag in self._tags_for_pid(pid):
                key = tag.lower()
                casing.setdefault(key, tag)
                rec = stats.setdefault(key, {"count_all": 0, "count_selected": 0})
                rec["count_all"] += 1
                if selected:
                    rec["count_selected"] += 1

        out: Dict[str, Dict[str, int]] = {}
        for key, rec in stats.items():
            out[casing[key]] = rec
        return out

    def _selected_tag_names(self) -> List[str]:
        rows = sorted({idx.row() for idx in self.tags_table.selectionModel().selectedRows()})
        out: List[str] = []
        for row in rows:
            item = self.tags_table.item(row, 0)
            if item is None:
                continue
            tag = str(item.data(Qt.ItemDataRole.UserRole) or item.text() or "").strip()
            if tag:
                out.append(tag)
        return out

    def _set_status(self, text: str) -> None:
        self.status_label.setText(str(text or ""))

    def _on_product_checked(self, pid: int, checked: bool) -> None:
        if self._rebuilding_products:
            return
        pid = int(pid)
        if checked:
            self.selected_product_ids.add(pid)
        else:
            self.selected_product_ids.discard(pid)
        self._refresh_summary()
        self._refresh_tags_table()

    def _select_all_products(self) -> None:
        self.selected_product_ids = set(self._product_order)
        self._refresh_all()

    def _clear_selected_products(self) -> None:
        self.selected_product_ids.clear()
        self._refresh_all()

    def _write_tags(self, updates: Dict[int, List[str]]) -> int:
        if not updates:
            return 0

        changed = 0
        try:
            self.db.conn.execute("BEGIN")
            for pid, tags in updates.items():
                csv = ",".join(_normalize_tags(list(tags)))
                self.db.conn.execute(
                    "UPDATE products SET tags=?, updated_at=datetime('now') WHERE id=?",
                    (csv, int(pid)),
                )
                self.db.conn.execute(
                    """
                    UPDATE products
                    SET
                      changed=1,
                      changed_columns=
                        CASE
                          WHEN changed_columns IS NULL OR changed_columns=''
                            THEN 'tags'
                          WHEN instr(',' || changed_columns || ',', ',tags,') > 0
                            THEN changed_columns
                          ELSE changed_columns || ',tags'
                        END
                    WHERE id=?;
                    """,
                    (int(pid),),
                )
                self._products[int(pid)]["tags"] = _parse_tags_csv(csv)
                changed += 1
            self.db.conn.commit()
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            raise
        return changed

    def _add_tags_to_product(self, pid: int, editor: QLineEdit) -> None:
        tags_to_add = _parse_tag_input(editor.text())
        if not tags_to_add:
            self._set_status("Geen tags ingevoerd voor deze rij.")
            return

        existing = self._tags_for_pid(pid)
        existing_lc = {t.lower() for t in existing}
        merged = existing + [t for t in tags_to_add if t.lower() not in existing_lc]
        if merged == existing:
            self._set_status("Deze tags stonden al op het product.")
            return

        try:
            self._write_tags({int(pid): merged})
        except Exception as e:
            QMessageBox.critical(self, "Add tag(s)", str(e))
            return

        editor.clear()
        self._refresh_all()
        self._set_status(f"Tags toegevoegd aan product {int(pid)}.")

    def _remove_tag_from_product(self, pid: int, tag: str) -> None:
        existing = self._tags_for_pid(pid)
        updated = [t for t in existing if t.lower() != str(tag or "").lower()]
        if updated == existing:
            return

        try:
            self._write_tags({int(pid): updated})
        except Exception as e:
            QMessageBox.critical(self, "Remove tag", str(e))
            return

        self._refresh_all()
        self._set_status(f"Tag verwijderd van product {int(pid)}.")

    def _remove_tags_from_scope(self, tags: List[str], product_ids: Set[int], label: str) -> None:
        if not tags:
            self._set_status("Selecteer eerst één of meer tags.")
            return
        if not product_ids:
            self._set_status("Geen producten in deze scope.")
            return

        remove_keys = {t.lower() for t in tags}
        updates: Dict[int, List[str]] = {}
        for pid in self._product_order:
            if pid not in product_ids:
                continue
            existing = self._tags_for_pid(pid)
            updated = [t for t in existing if t.lower() not in remove_keys]
            if updated != existing:
                updates[pid] = updated

        if not updates:
            self._set_status(f"Geen producten aangepast voor {label}.")
            return

        try:
            changed = self._write_tags(updates)
        except Exception as e:
            QMessageBox.critical(self, "Remove tag(s)", str(e))
            return

        self._refresh_all()
        self._set_status(f"{changed} product(en) aangepast: {label}.")

    def _remove_selected_tags_from_all(self) -> None:
        self._remove_tags_from_scope(self._selected_tag_names(), set(self._product_order), "remove from all")

    def _remove_selected_tags_from_selected(self) -> None:
        self._remove_tags_from_scope(
            self._selected_tag_names(),
            set(self.selected_product_ids),
            "remove from selected",
        )

    def _rename_selected_tag(self) -> None:
        selected_tags = self._selected_tag_names()
        if len(selected_tags) != 1:
            self._set_status("Selecteer precies één tag om te hernoemen.")
            return

        new_tags = _parse_tag_input(self.rename_input.text())
        if len(new_tags) != 1:
            self._set_status("Vul precies één nieuwe tagnaam in.")
            return

        old_tag = selected_tags[0]
        new_tag = new_tags[0]
        if old_tag.lower() == new_tag.lower():
            self._set_status("Oude en nieuwe tag zijn gelijk.")
            return

        updates: Dict[int, List[str]] = {}
        old_key = old_tag.lower()
        new_key = new_tag.lower()

        for pid in self._product_order:
            existing = self._tags_for_pid(pid)
            if old_key not in {t.lower() for t in existing}:
                continue
            updated: List[str] = []
            seen: Set[str] = set()
            for tag in existing:
                key = tag.lower()
                if key == old_key:
                    if new_key not in seen:
                        updated.append(new_tag)
                        seen.add(new_key)
                    continue
                if key in seen:
                    continue
                updated.append(tag)
                seen.add(key)
            if updated != existing:
                updates[pid] = updated

        if not updates:
            self._set_status("Geen producten aangepast door rename.")
            return

        try:
            changed = self._write_tags(updates)
        except Exception as e:
            QMessageBox.critical(self, "Rename tag", str(e))
            return

        self.rename_input.clear()
        self._refresh_all()
        self._set_status(f"Tag hernoemd op {changed} product(en).")

    def _add_tags_to_scope(self, raw: str, product_ids: Set[int], label: str) -> None:
        tags_to_add = _parse_tag_input(raw)
        if not tags_to_add:
            self._set_status("Geen tags ingevoerd.")
            return
        if not product_ids:
            self._set_status("Geen producten in deze scope.")
            return

        updates: Dict[int, List[str]] = {}
        for pid in self._product_order:
            if pid not in product_ids:
                continue
            existing = self._tags_for_pid(pid)
            existing_lc = {t.lower() for t in existing}
            merged = existing + [t for t in tags_to_add if t.lower() not in existing_lc]
            if merged != existing:
                updates[pid] = merged

        if not updates:
            self._set_status(f"Geen producten aangepast voor {label}.")
            return

        try:
            changed = self._write_tags(updates)
        except Exception as e:
            QMessageBox.critical(self, "Add tag(s)", str(e))
            return

        self.add_input.clear()
        self._refresh_all()
        self._set_status(f"{changed} product(en) aangepast: {label}.")

    def _add_bottom_tags_to_selected(self) -> None:
        self._add_tags_to_scope(self.add_input.text(), set(self.selected_product_ids), "add to selected")

    def _add_bottom_tags_to_all(self) -> None:
        self._add_tags_to_scope(self.add_input.text(), set(self._product_order), "add to all")
