# src/myshopmadeeasy/ui/bulk_options_dialog.py
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QHeaderView,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.product_picker_dialog import ProductPickerDialog


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _chunks(seq: Sequence[int], size: int) -> Iterable[List[int]]:
    for i in range(0, len(seq), size):
        yield list(seq[i : i + size])


def _norm(s: str) -> str:
    return (s or "").strip()


def _parse_values(raw: str) -> List[str]:
    """
    Values input: comma, newline, pipe supported.
    Dedup case-insensitive, preserve first casing.
    """
    raw = (raw or "").replace("|", ",").replace("\n", ",")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    out: List[str] = []
    seen = set()
    for p in parts:
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _values_to_json(vals: List[str]) -> str:
    return json.dumps(vals, ensure_ascii=False)


def _values_from_json(vj: Any) -> List[str]:
    if vj is None:
        return []
    if isinstance(vj, list):
        return [str(x).strip() for x in vj if str(x).strip()]
    if isinstance(vj, str):
        try:
            obj = json.loads(vj)
            if isinstance(obj, list):
                return [str(x).strip() for x in obj if str(x).strip()]
        except Exception:
            return []
    return []


def _append_changed_column(changed_cols: str, col: str) -> str:
    cols = [c.strip() for c in (changed_cols or "").split(",") if c.strip()]
    lc = {c.lower() for c in cols}
    if col.lower() not in lc:
        cols.append(col)
    return ",".join(cols)


@dataclass
class OptionRec:
    name: str
    position: int
    values: List[str]


@dataclass
class PreviewRow:
    product_id: int
    action: str
    old: str
    new: str



class BulkOptionsDialog(QDialog):
    """
    DB-first bulk options editor.

    Actions:
      - Copy options from one product -> selection (Add / Replace)
      - Add option (+values)
      - Remove option
      - Rename option
      - Add values to option
      - Remove values from option

    Notes:
      - Writes only to DB tables (product_options + products.changed flags).
      - Shopify push happens later via your SyncEngine Upload changes.
    """

    def __init__(self, db: ProductDatabase, product_ids: List[int], parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.product_ids = [int(x) for x in product_ids if x is not None]

        self.setWindowTitle("Bulk options (DB-first)")
        self.resize(1100, 720)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        root.addWidget(QLabel(f"Selected products: {len(self.product_ids)}"))

        if not self.product_ids:
            QMessageBox.information(self, "Bulk options", "No products selected.")
            self.reject()
            return

        splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        # ------------------------
        # LEFT: Existing overview
        # ------------------------
        left = QWidget()
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)
        left_l.setSpacing(6)

        top = QHBoxLayout()
        top.addWidget(QLabel("Overview mode:"))
        self.combo_mode = QComboBox()
        self.combo_mode.addItems(["ANY", "ALL"])
        self.combo_mode.setCurrentText("ANY")
        self.combo_mode.setToolTip("ANY: union of options across products\nALL: options present on all selected products")
        top.addWidget(self.combo_mode)

        top.addWidget(QLabel("Filter:"))
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter option name…")
        top.addWidget(self.filter_edit, 1)

        self.btn_refresh = QPushButton("Refresh")
        top.addWidget(self.btn_refresh)
        top.addStretch(1)
        left_l.addLayout(top)

        self.lbl_overview = QLabel("—")
        left_l.addWidget(self.lbl_overview)

        # Overview table: one row per product, columns dynamic (option names)
        self.tbl = QTableWidget(0, 2)
        self.tbl.setHorizontalHeaderLabels(["Product ID", "#options"])
        self.tbl.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.horizontalHeader().setStretchLastSection(True)
        self.tbl.setAlternatingRowColors(True)
        left_l.addWidget(self.tbl, 1)

        splitter.addWidget(left)

        # ------------------------
        # RIGHT: Action panel + preview
        # ------------------------
        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        right_l.setSpacing(8)

        action_title = QLabel("Action")
        action_title.setStyleSheet("font-weight: bold; font-size: 13px;")
        right_l.addWidget(action_title)

        form = QFormLayout()
        form.setVerticalSpacing(6)

        # Copy source product (DB-wide picker)
        src_row = QHBoxLayout()
        self.ed_source_product = QLineEdit()
        self.ed_source_product.setReadOnly(True)
        self.ed_source_product.setPlaceholderText("Select a source product…")

        self.btn_pick_source = QPushButton("Select…")
        self.btn_pick_source.setToolTip("Pick a source product from the full database")

        self.btn_clear_source = QPushButton("Clear")
        self.btn_clear_source.setEnabled(False)

        src_row.addWidget(self.ed_source_product, 1)
        src_row.addWidget(self.btn_pick_source)
        src_row.addWidget(self.btn_clear_source)

        src_widget = QWidget()
        src_widget.setLayout(src_row)
        form.addRow("Copy from product", src_widget)
        self.combo_copy_mode = QComboBox()
        self.combo_copy_mode.addItems(["ADD", "REPLACE"])
        self.combo_copy_mode.setToolTip("ADD: merge into each product\nREPLACE: overwrite all options per product")
        form.addRow("Copy mode", self.combo_copy_mode)

        # State for source product
        self.source_product_id: Optional[int] = None

        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText("Option name (e.g. Size)")
        form.addRow("Option name", self.ed_name)

        self.ed_new_name = QLineEdit()
        self.ed_new_name.setPlaceholderText("New option name (rename)")
        form.addRow("New name", self.ed_new_name)

        self.ed_values = QPlainTextEdit()
        self.ed_values.setPlaceholderText("Values (comma/newline/| separated)")
        self.ed_values.setFixedHeight(80)
        form.addRow("Values", self.ed_values)

        right_l.addLayout(form)

        btn_row = QHBoxLayout()
        self.btn_preview_copy = QPushButton("Preview copy")
        self.btn_apply_copy = QPushButton("Apply copy")
        self.btn_apply_copy.setEnabled(False)

        self.btn_preview_add_opt = QPushButton("Preview add option")
        self.btn_apply_add_opt = QPushButton("Apply add option")
        self.btn_apply_add_opt.setEnabled(False)

        self.btn_preview_rm_opt = QPushButton("Preview remove option")
        self.btn_apply_rm_opt = QPushButton("Apply remove option")
        self.btn_apply_rm_opt.setEnabled(False)

        self.btn_preview_rename = QPushButton("Preview rename")
        self.btn_apply_rename = QPushButton("Apply rename")
        self.btn_apply_rename.setEnabled(False)

        self.btn_preview_add_vals = QPushButton("Preview add values")
        self.btn_apply_add_vals = QPushButton("Apply add values")
        self.btn_apply_add_vals.setEnabled(False)

        self.btn_preview_rm_vals = QPushButton("Preview remove values")
        self.btn_apply_rm_vals = QPushButton("Apply remove values")
        self.btn_apply_rm_vals.setEnabled(False)

        # keep it compact: 2 rows
        r1 = QHBoxLayout()
        r1.addWidget(self.btn_preview_copy)
        r1.addWidget(self.btn_apply_copy)
        r1.addWidget(self.btn_preview_add_opt)
        r1.addWidget(self.btn_apply_add_opt)
        right_l.addLayout(r1)

        r2 = QHBoxLayout()
        r2.addWidget(self.btn_preview_rm_opt)
        r2.addWidget(self.btn_apply_rm_opt)
        r2.addWidget(self.btn_preview_rename)
        r2.addWidget(self.btn_apply_rename)
        right_l.addLayout(r2)

        r3 = QHBoxLayout()
        r3.addWidget(self.btn_preview_add_vals)
        r3.addWidget(self.btn_apply_add_vals)
        r3.addWidget(self.btn_preview_rm_vals)
        r3.addWidget(self.btn_apply_rm_vals)
        right_l.addLayout(r3)

        self.lbl_preview = QLabel("Preview: —")
        self.lbl_preview.setStyleSheet("color:#444;")
        right_l.addWidget(self.lbl_preview)

        self.tbl_preview = QTableWidget(0, 4)
        self.tbl_preview.setHorizontalHeaderLabels(["Product ID", "Action", "Old", "New"])
        self.tbl_preview.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tbl_preview.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tbl_preview.verticalHeader().setVisible(False)
        hdrp = self.tbl_preview.horizontalHeader()
        hdrp.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdrp.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdrp.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdrp.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        right_l.addWidget(self.tbl_preview, 1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_close = QPushButton("Close")
        footer.addWidget(self.btn_close)
        right_l.addLayout(footer)

        splitter.addWidget(right)
        splitter.setSizes([640, 460])

        # ------------------------
        # State
        # ------------------------
        self._options_by_pid: Dict[int, List[OptionRec]] = {}
        self._all_option_names: List[str] = []
        self._visible_option_names: List[str] = []
        self._last_preview_rows: List[PreviewRow] = []
        self._last_apply_kind: Optional[str] = None

        # ------------------------
        # Signals
        # ------------------------
        self.btn_close.clicked.connect(self.reject)
        self.btn_refresh.clicked.connect(self.reload_overview)
        self.combo_mode.currentTextChanged.connect(lambda _v: self.reload_overview())
        self.filter_edit.textChanged.connect(lambda _v: self._apply_overview_filter())

        self.btn_preview_copy.clicked.connect(self._preview_copy)
        self.btn_apply_copy.clicked.connect(self._apply_copy)
        self.btn_pick_source.clicked.connect(self._pick_source_product)
        self.btn_clear_source.clicked.connect(self._clear_source_product)

        self.btn_preview_add_opt.clicked.connect(self._preview_add_option)
        self.btn_apply_add_opt.clicked.connect(self._apply_add_option)

        self.btn_preview_rm_opt.clicked.connect(self._preview_remove_option)
        self.btn_apply_rm_opt.clicked.connect(self._apply_remove_option)

        self.btn_preview_rename.clicked.connect(self._preview_rename_option)
        self.btn_apply_rename.clicked.connect(self._apply_rename_option)

        self.btn_preview_add_vals.clicked.connect(self._preview_add_values)
        self.btn_apply_add_vals.clicked.connect(self._apply_add_values)

        self.btn_preview_rm_vals.clicked.connect(self._preview_remove_values)
        self.btn_apply_rm_vals.clicked.connect(self._apply_remove_values)

        # initial load
        self.reload_overview()

    # ------------------------
    # DB read helpers
    # ------------------------
    def _load_options(self) -> None:
        """
        Load product options (flattened) for selected products.
        """
        self._options_by_pid = {pid: [] for pid in self.product_ids}

        for batch in _chunks(self.product_ids, 900):
            q = ",".join("?" for _ in batch)
            rows = self.db.conn.execute(
                f"""
                SELECT id,
                       option1_name, option1_values_json,
                       option2_name, option2_values_json,
                       option3_name, option3_values_json
                  FROM products
                 WHERE id IN ({q})
                """,
                tuple(batch),
            ).fetchall()

            for r in rows:
                pid = int(r[0])
                opts: List[OptionRec] = []
                for i in range(1, 4):
                    name = str(r[f"option{i}_name"] or "").strip()
                    if not name:
                        continue
                    vj = r[f"option{i}_values_json"]
                    vals = _values_from_json(vj)
                    opts.append(OptionRec(name=name, position=i, values=vals))
                
                self._options_by_pid[pid] = opts

        # Build union/intersection of option names
        mode = str(self.combo_mode.currentText() or "ANY").upper()
        want_all = (mode == "ALL")

        name_sets: List[set[str]] = []
        casemap: Dict[str, str] = {}

        for pid in self.product_ids:
            s: set[str] = set()
            for opt in self._options_by_pid.get(pid, []):
                k = opt.name.lower()
                if k not in casemap:
                    casemap[k] = opt.name
                s.add(k)
            name_sets.append(s)

        union = set().union(*name_sets) if name_sets else set()
        inter = set.intersection(*name_sets) if name_sets else set()
        keys = inter if want_all else union

        self._all_option_names = [casemap[k] for k in sorted(keys)]
        self._visible_option_names = list(self._all_option_names)

    # ------------------------
    # Overview rendering
    # ------------------------
    def reload_overview(self) -> None:
        self._load_options()
        self._apply_overview_filter()
        self._render_overview_table()

    def _apply_overview_filter(self) -> None:
        needle = (_norm(self.filter_edit.text())).lower()
        if not needle:
            self._visible_option_names = list(self._all_option_names)
            return
        self._visible_option_names = [n for n in self._all_option_names if needle in n.lower()]
        # Keep render in sync
        self._render_overview_table()

    def _render_overview_table(self) -> None:
        names = list(self._visible_option_names)

        base_cols = 2
        cols = base_cols + len(names)
        self.tbl.setColumnCount(cols)

        headers = ["Product ID", "#options"] + names
        self.tbl.setHorizontalHeaderLabels(headers)
        hdr = self.tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        for c in range(2, cols):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Stretch)

        self.tbl.setRowCount(0)

        # helper map name->values per product
        for pid in self.product_ids:
            opts = self._options_by_pid.get(pid, [])
            by_name: Dict[str, List[str]] = {}
            for o in opts:
                by_name.setdefault(o.name.lower(), []).extend(o.values)

            # dedupe each list
            for k, v in by_name.items():
                seen = set()
                out = []
                for x in v:
                    lx = x.lower()
                    if lx in seen:
                        continue
                    seen.add(lx)
                    out.append(x)
                by_name[k] = out

            r = self.tbl.rowCount()
            self.tbl.insertRow(r)

            self.tbl.setItem(r, 0, QTableWidgetItem(str(pid)))
            self.tbl.setItem(r, 1, QTableWidgetItem(str(len(opts))))

            for i, nm in enumerate(names, start=2):
                vals = by_name.get(nm.lower(), [])
                txt = ", ".join(vals)
                it = QTableWidgetItem(txt)
                it.setToolTip(txt)
                self.tbl.setItem(r, i, it)

        mode = str(self.combo_mode.currentText() or "ANY").upper()
        self.lbl_overview.setText(
            f"Overview: {len(self.product_ids)} products • {len(self._all_option_names)} option(s) in {mode} set • showing {len(names)} column(s)"
        )

    # ------------------------
    # Preview helpers
    # ------------------------
    def _set_preview(self, kind: str, rows: List[PreviewRow], summary: str) -> None:
        self._last_apply_kind = kind
        self._last_preview_rows = list(rows)

        self.tbl_preview.setRowCount(0)
        for pr in rows:
            r = self.tbl_preview.rowCount()
            self.tbl_preview.insertRow(r)
            self.tbl_preview.setItem(r, 0, QTableWidgetItem(str(pr.product_id)))
            self.tbl_preview.setItem(r, 1, QTableWidgetItem(pr.action))
            self.tbl_preview.setItem(r, 2, QTableWidgetItem(pr.old))
            self.tbl_preview.setItem(r, 3, QTableWidgetItem(pr.new))

        self.lbl_preview.setText(summary)

        # enable correct apply button
        self.btn_apply_copy.setEnabled(kind == "copy" and bool(rows))
        self.btn_apply_add_opt.setEnabled(kind == "add_opt" and bool(rows))
        self.btn_apply_rm_opt.setEnabled(kind == "rm_opt" and bool(rows))
        self.btn_apply_rename.setEnabled(kind == "rename" and bool(rows))
        self.btn_apply_add_vals.setEnabled(kind == "add_vals" and bool(rows))
        self.btn_apply_rm_vals.setEnabled(kind == "rm_vals" and bool(rows))

    def _require_option_name(self) -> Optional[str]:
        nm = _norm(self.ed_name.text())
        if not nm:
            QMessageBox.information(self, "Bulk options", "Option name is required.")
            return None
        return nm

    # ------------------------
    # Actions: PREVIEW
    # ------------------------
    def _preview_copy(self) -> None:
        src_pid = self.source_product_id
        if src_pid is None:
            QMessageBox.information(self, "Bulk options", "Please select a source product.")
            return
        mode = str(self.combo_copy_mode.currentText() or "ADD").upper()
        src_opts = self._load_options_for_product(src_pid)
        if not src_opts:
            QMessageBox.information(self, "Bulk options", "Source product has no options.")
            return

        rows: List[PreviewRow] = []

        for pid in self.product_ids:
            dst_opts = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst_opts)
            new_opts = self._copy_opts(dst_opts, src_opts, mode=mode)
            new_s = self._opts_to_text(new_opts)
            act = "NOCHANGE" if new_s == old_s else ("REPLACE" if mode == "REPLACE" else "MERGE")
            if act != "NOCHANGE":
                rows.append(PreviewRow(pid, act, old_s, new_s))

        self._set_preview(
            "copy",
            rows,
            f"Preview copy ({mode}): will change {len(rows)}/{len(self.product_ids)} products",
        )

    def _preview_add_option(self) -> None:
        nm = self._require_option_name()
        if not nm:
            return
        vals = _parse_values(self.ed_values.toPlainText())

        rows: List[PreviewRow] = []
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst)
            new = self._add_option(dst, nm, vals)
            new_s = self._opts_to_text(new)
            if new_s != old_s:
                rows.append(PreviewRow(pid, "ADD_OPTION", old_s, new_s))
        self._set_preview("add_opt", rows, f"Preview add option '{nm}': will change {len(rows)}/{len(self.product_ids)}")

    def _preview_remove_option(self) -> None:
        nm = self._require_option_name()
        if not nm:
            return
        rows: List[PreviewRow] = []
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst)
            new = [o for o in dst if o.name.lower() != nm.lower()]
            new_s = self._opts_to_text(new)
            if new_s != old_s:
                rows.append(PreviewRow(pid, "REMOVE_OPTION", old_s, new_s))
        self._set_preview("rm_opt", rows, f"Preview remove option '{nm}': will change {len(rows)}/{len(self.product_ids)}")

    def _preview_rename_option(self) -> None:
        nm = self._require_option_name()
        if not nm:
            return
        new_nm = _norm(self.ed_new_name.text())
        if not new_nm:
            QMessageBox.information(self, "Bulk options", "New name is required for rename.")
            return

        rows: List[PreviewRow] = []
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst)
            new = []
            changed = False
            for o in dst:
                if o.name.lower() == nm.lower():
                    new.append(OptionRec(name=new_nm, position=o.position, values=o.values))
                    changed = True
                else:
                    new.append(o)
            # merge duplicates after rename
            new2 = self._merge_same_name(new)
            new_s = self._opts_to_text(new2)
            if changed and new_s != old_s:
                rows.append(PreviewRow(pid, "RENAME_OPTION", old_s, new_s))
        self._set_preview("rename", rows, f"Preview rename '{nm}' → '{new_nm}': will change {len(rows)}/{len(self.product_ids)}")

    def _preview_add_values(self) -> None:
        nm = self._require_option_name()
        if not nm:
            return
        vals = _parse_values(self.ed_values.toPlainText())
        if not vals:
            QMessageBox.information(self, "Bulk options", "Values are required.")
            return

        rows: List[PreviewRow] = []
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst)
            new = self._add_values(dst, nm, vals)
            new_s = self._opts_to_text(new)
            if new_s != old_s:
                rows.append(PreviewRow(pid, "ADD_VALUES", old_s, new_s))
        self._set_preview("add_vals", rows, f"Preview add values to '{nm}': will change {len(rows)}/{len(self.product_ids)}")

    def _preview_remove_values(self) -> None:
        nm = self._require_option_name()
        if not nm:
            return
        vals = _parse_values(self.ed_values.toPlainText())
        if not vals:
            QMessageBox.information(self, "Bulk options", "Values are required.")
            return

        rows: List[PreviewRow] = []
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            old_s = self._opts_to_text(dst)
            new = self._remove_values(dst, nm, vals)
            new_s = self._opts_to_text(new)
            if new_s != old_s:
                rows.append(PreviewRow(pid, "REMOVE_VALUES", old_s, new_s))
        self._set_preview("rm_vals", rows, f"Preview remove values from '{nm}': will change {len(rows)}/{len(self.product_ids)}")

    # ------------------------
    # Actions: APPLY
    # ------------------------
    def _confirm_apply(self, title: str, text: str) -> bool:
        return QMessageBox.question(
            self,
            title,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _apply_copy(self) -> None:
        if self._last_apply_kind != "copy":
            self._preview_copy()
            if self._last_apply_kind != "copy":
                return
        if not self._last_preview_rows:
            return

        if not self._confirm_apply("Apply copy", f"Apply copy to {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        src_pid = self.source_product_id
        if src_pid is None:
            QMessageBox.information(self, "Bulk options", "Please select a source product.")
            return
        mode = str(self.combo_copy_mode.currentText() or "ADD").upper()
        src_opts = self._load_options_for_product(src_pid)

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            new_by_pid[pid] = self._copy_opts(dst, src_opts, mode=mode)

        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Copy applied (DB-first).")

    def _load_options_for_product(self, product_id: int) -> List[OptionRec]:
        """
        Load options (flattened) for a single product.
        """
        row = self.db.conn.execute(
            """
            SELECT option1_name, option1_values_json,
                   option2_name, option2_values_json,
                   option3_name, option3_values_json
              FROM products
             WHERE id = ?
            """,
            (int(product_id),),
        ).fetchone()
        if not row:
            return []
        
        out: List[OptionRec] = []
        for i in range(1, 4):
            name = str(row[f"option{i}_name"] or "").strip()
            if not name:
                continue
            vals = _values_from_json(row[f"option{i}_values_json"])
            out.append(OptionRec(name=name, position=i, values=vals))
        return out

    def _pick_source_product(self) -> None:
        dlg = ProductPickerDialog(self.db, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        if dlg.selected_product_id is None:
            return

        try:
            self.source_product_id = int(dlg.selected_product_id)
        except Exception:
            self.source_product_id = None
            return

        title = ""
        vendor = ""
        try:
            row = self.db.conn.execute(
                "SELECT title, vendor FROM products WHERE id=? LIMIT 1",
                (int(self.source_product_id),),
            ).fetchone()
            if row:
                title = str(row[0] or "")
                vendor = str(row[1] or "")
        except Exception:
            pass

        label = str(self.source_product_id)
        if title:
            label += f" — {title}"
        if vendor:
            label += f" ({vendor})"

        self.ed_source_product.setText(label)
        self.btn_clear_source.setEnabled(True)

    def _clear_source_product(self) -> None:
        self.source_product_id = None
        self.ed_source_product.clear()
        self.btn_clear_source.setEnabled(False)

    def _apply_add_option(self) -> None:
        if self._last_apply_kind != "add_opt":
            self._preview_add_option()
            if self._last_apply_kind != "add_opt":
                return
        if not self._last_preview_rows:
            return
        nm = _norm(self.ed_name.text())
        vals = _parse_values(self.ed_values.toPlainText())

        if not self._confirm_apply("Apply add option", f"Add option '{nm}' to {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            new_by_pid[pid] = self._add_option(dst, nm, vals)
        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Add option applied (DB-first).")

    def _apply_remove_option(self) -> None:
        if self._last_apply_kind != "rm_opt":
            self._preview_remove_option()
            if self._last_apply_kind != "rm_opt":
                return
        if not self._last_preview_rows:
            return
        nm = _norm(self.ed_name.text())

        if not self._confirm_apply("Apply remove option", f"Remove option '{nm}' from {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            new_by_pid[pid] = [o for o in dst if o.name.lower() != nm.lower()]
        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Remove option applied (DB-first).")

    def _apply_rename_option(self) -> None:
        if self._last_apply_kind != "rename":
            self._preview_rename_option()
            if self._last_apply_kind != "rename":
                return
        if not self._last_preview_rows:
            return
        old = _norm(self.ed_name.text())
        new_nm = _norm(self.ed_new_name.text())

        if not self._confirm_apply("Apply rename", f"Rename '{old}' → '{new_nm}' on {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            out = []
            for o in dst:
                if o.name.lower() == old.lower():
                    out.append(OptionRec(name=new_nm, position=o.position, values=o.values))
                else:
                    out.append(o)
            new_by_pid[pid] = self._merge_same_name(out)
        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Rename applied (DB-first).")

    def _apply_add_values(self) -> None:
        if self._last_apply_kind != "add_vals":
            self._preview_add_values()
            if self._last_apply_kind != "add_vals":
                return
        if not self._last_preview_rows:
            return
        nm = _norm(self.ed_name.text())
        vals = _parse_values(self.ed_values.toPlainText())

        if not self._confirm_apply("Apply add values", f"Add values to '{nm}' on {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            new_by_pid[pid] = self._add_values(dst, nm, vals)
        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Add values applied (DB-first).")

    def _apply_remove_values(self) -> None:
        if self._last_apply_kind != "rm_vals":
            self._preview_remove_values()
            if self._last_apply_kind != "rm_vals":
                return
        if not self._last_preview_rows:
            return
        nm = _norm(self.ed_name.text())
        vals = _parse_values(self.ed_values.toPlainText())

        if not self._confirm_apply("Apply remove values", f"Remove values from '{nm}' on {len(self._last_preview_rows)} product(s)?\n\nDB-first. Proceed?"):
            return

        new_by_pid: Dict[int, List[OptionRec]] = {}
        for pid in self.product_ids:
            dst = self._options_by_pid.get(pid, [])
            new_by_pid[pid] = self._remove_values(dst, nm, vals)
        self._write_options(new_by_pid)
        self.reload_overview()
        QMessageBox.information(self, "Bulk options", "Remove values applied (DB-first).")

    # ------------------------
    # Core transforms
    # ------------------------
    def _merge_same_name(self, opts: List[OptionRec]) -> List[OptionRec]:
        """
        Merge options that ended up with same name (case-insensitive): union values, keep lowest position.
        """
        merged: Dict[str, OptionRec] = {}
        for o in opts:
            k = o.name.lower()
            if k not in merged:
                merged[k] = OptionRec(name=o.name, position=o.position, values=list(o.values))
            else:
                m = merged[k]
                m.position = min(m.position, o.position)
                # union values
                seen = {x.lower() for x in m.values}
                for v in o.values:
                    lv = v.lower()
                    if lv in seen:
                        continue
                    seen.add(lv)
                    m.values.append(v)

        out = list(merged.values())
        out.sort(key=lambda x: (x.position, x.name.lower()))
        return out

    def _copy_opts(self, dst: List[OptionRec], src: List[OptionRec], *, mode: str) -> List[OptionRec]:
        if mode == "REPLACE":
            # replace completely with src (but normalize ordering)
            return self._merge_same_name([OptionRec(o.name, o.position, list(o.values)) for o in src])

        # ADD/MERGE:
        out = [OptionRec(o.name, o.position, list(o.values)) for o in dst]
        # merge each src option into out
        for s in src:
            out = self._add_values(out, s.name, s.values, create_if_missing=True, position_hint=s.position)
        return self._merge_same_name(out)

    def _add_option(self, dst: List[OptionRec], name: str, values: List[str]) -> List[OptionRec]:
        # if option exists, treat as add values
        return self._add_values(dst, name, values, create_if_missing=True)

    def _add_values(self, dst: List[OptionRec], name: str, values: List[str], *, create_if_missing: bool = False, position_hint: Optional[int] = None) -> List[OptionRec]:
        if not values and not create_if_missing:
            return list(dst)

        out = [OptionRec(o.name, o.position, list(o.values)) for o in dst]
        idx = None
        for i, o in enumerate(out):
            if o.name.lower() == name.lower():
                idx = i
                break

        if idx is None:
            if not create_if_missing:
                return out
            # create new option at end (position = max+1), or use hint
            pos = position_hint if position_hint is not None else (max([o.position for o in out], default=0) + 1)
            out.append(OptionRec(name=name, position=int(pos), values=[]))
            idx = len(out) - 1

        seen = {x.lower() for x in out[idx].values}
        for v in values:
            lv = v.lower()
            if lv in seen:
                continue
            seen.add(lv)
            out[idx].values.append(v)

        return self._merge_same_name(out)

    def _remove_values(self, dst: List[OptionRec], name: str, values: List[str]) -> List[OptionRec]:
        rm = {v.lower() for v in values}
        out: List[OptionRec] = []
        for o in dst:
            if o.name.lower() != name.lower():
                out.append(OptionRec(o.name, o.position, list(o.values)))
                continue
            kept = [v for v in o.values if v.lower() not in rm]
            out.append(OptionRec(o.name, o.position, kept))
        return self._merge_same_name(out)

    def _opts_to_text(self, opts: List[OptionRec]) -> str:
        if not opts:
            return "(no options)"
        parts = []
        for o in sorted(opts, key=lambda x: (x.position, x.name.lower())):
            parts.append(f"{o.name}[{o.position}]=({', '.join(o.values)})")
        return " | ".join(parts)

    # ------------------------
    # DB write
    # ------------------------
    def _write_options(self, new_by_pid: Dict[int, List[OptionRec]]) -> None:
        """
        Replace the options for each pid with provided list (per pid).
        Flattened implementation: update products table.
        """
        ts = _now_iso()

        # mark products dirty: options
        changed_cols_map: Dict[int, str] = {}
        try:
            for batch in _chunks(list(new_by_pid.keys()), 900):
                q = ",".join("?" for _ in batch)
                rows = self.db.conn.execute(
                    f"SELECT id, changed_columns FROM products WHERE id IN ({q})",
                    tuple(batch),
                ).fetchall()
                for pid, cols in rows:
                    changed_cols_map[int(pid)] = str(cols or "")
        except Exception:
            pass

        try:
            self.db.conn.execute("BEGIN")
            for pid, opts in new_by_pid.items():
                pid_i = int(pid)

                # Prepare flattened data
                opt_data = {}
                for i in range(1, 4):
                    if i <= len(opts):
                        o = opts[i - 1]
                        opt_data[f"option{i}_name"] = o.name
                        opt_data[f"option{i}_values_json"] = _values_to_json(o.values)
                    else:
                        opt_data[f"option{i}_name"] = None
                        opt_data[f"option{i}_values_json"] = None

                prev = changed_cols_map.get(pid_i, "")
                new_cols = _append_changed_column(prev, "options")

                self.db.conn.execute(
                    """
                    UPDATE products 
                       SET option1_name=?, option1_values_json=?,
                           option2_name=?, option2_values_json=?,
                           option3_name=?, option3_values_json=?,
                           changed=1,
                           changed_columns=?,
                           updated_at=?
                     WHERE id=?
                    """,
                    (
                        opt_data["option1_name"], opt_data["option1_values_json"],
                        opt_data["option2_name"], opt_data["option2_values_json"],
                        opt_data["option3_name"], opt_data["option3_values_json"],
                        new_cols,
                        ts, pid_i
                    ),
                )

            self.db.conn.commit()
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            raise