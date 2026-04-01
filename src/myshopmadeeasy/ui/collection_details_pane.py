from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.product_browser_widget import ProductBrowserWidget
from myshopmadeeasy.ui.collection_metaobjects_dialog import CollectionMetaobjectsDialog
from myshopmadeeasy.ui.thumb_loader import ThumbLoader


RULE_COLUMNS = [
    "TITLE",
    "TYPE",
    "TAG",
    "VENDOR",
    "PRODUCT_CATEGORY_ID",
    "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS",
    "PRODUCT_TAXONOMY_NODE_ID",
    "PRODUCT_METAFIELD_DEFINITION",
    "VARIANT_METAFIELD_DEFINITION",
    "VARIANT_TITLE",
    "VARIANT_PRICE",
    "VARIANT_COMPARE_AT_PRICE",
    "VARIANT_WEIGHT",
    "VARIANT_INVENTORY",
    "IS_PRICE_REDUCED",
]

RULE_RELATIONS = [
    "EQUALS",
    "NOT_EQUALS",
    "CONTAINS",
    "NOT_CONTAINS",
    "STARTS_WITH",
    "ENDS_WITH",
    "GREATER_THAN",
    "LESS_THAN",
    "IS_SET",
    "IS_NOT_SET",
]
METAFIELD_RULE_COLUMNS = {
    "PRODUCT_METAFIELD_DEFINITION": "PRODUCT",
    "VARIANT_METAFIELD_DEFINITION": "PRODUCTVARIANT",
}
DEPRECATED_RULE_COLUMNS = {"PRODUCT_TAXONOMY_NODE_ID"}


def _allowed_relations_for_rule_column(column: str) -> list[str]:
    normalized = str(column or "").strip().upper()
    if normalized in {
        "TAG",
        "PRODUCT_CATEGORY_ID",
        "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS",
        "PRODUCT_TAXONOMY_NODE_ID",
    }:
        return ["EQUALS", "NOT_EQUALS"]
    if normalized == "IS_PRICE_REDUCED":
        return ["IS_SET", "IS_NOT_SET"]
    if normalized in {"VARIANT_PRICE", "VARIANT_COMPARE_AT_PRICE", "VARIANT_WEIGHT"}:
        return ["EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN"]
    if normalized == "VARIANT_INVENTORY":
        return ["EQUALS", "GREATER_THAN", "LESS_THAN"]
    return list(RULE_RELATIONS)


def _parse_metafield_rule_condition(raw_condition: str) -> tuple[str, str, str]:
    text = str(raw_condition or "").strip()
    left, sep, right = text.partition("::")
    if not sep:
        return "", "", text
    definition_ref = left.strip()
    condition = right.strip()
    if "." not in definition_ref:
        return "", "", condition
    namespace, key = definition_ref.split(".", 1)
    return namespace.strip().lower(), key.strip(), condition


def _parse_category_rule_condition(raw_condition: str) -> str:
    text = str(raw_condition or "").strip()
    if not text:
        return ""
    if text.startswith("gid://shopify/TaxonomyCategory/"):
        return text
    left, sep, right = text.partition("::")
    if sep:
        candidate = right.strip()
        if candidate.startswith("gid://shopify/TaxonomyCategory/"):
            return candidate
        fallback = left.strip()
        if fallback.startswith("gid://shopify/TaxonomyCategory/"):
            return fallback
    return text


def _display_condition_for_rule(rule: dict[str, Any]) -> str:
    column = str(rule.get("column") or "").strip().upper()
    if column in {"PRODUCT_CATEGORY_ID", "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS", "PRODUCT_TAXONOMY_NODE_ID"}:
        condition_text = str(rule.get("condition") or "").strip()
        condition_object = rule.get("conditionObject")
        if isinstance(condition_object, dict):
            category_value = condition_object.get("value")
            if isinstance(category_value, dict):
                category_name = (
                    str(category_value.get("fullName") or "").strip()
                    or str(category_value.get("name") or "").strip()
                )
                category_gid = str(category_value.get("id") or "").strip() or condition_text
                if category_name and category_gid:
                    return f"{category_name} :: {category_gid}"
        return condition_text
    if column not in METAFIELD_RULE_COLUMNS:
        return str(rule.get("condition") or "")
    condition_object = rule.get("conditionObject")
    if isinstance(condition_object, dict):
        definition = condition_object.get("metafieldDefinition")
        if isinstance(definition, dict):
            namespace = str(definition.get("namespace") or "").strip()
            key = str(definition.get("key") or "").strip()
            if namespace and key:
                return f"{namespace}.{key} :: {str(rule.get('condition') or '').strip()}"
    namespace = str(rule.get("metafield_namespace") or "").strip()
    key = str(rule.get("metafield_key") or "").strip()
    if namespace and key:
        return f"{namespace}.{key} :: {str(rule.get('condition') or '').strip()}"
    return str(rule.get("condition") or "")


def _json_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    raw = str(value or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _parse_collection_raw_json(rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {}
    return _json_dict(rec.get("raw_json"))


def _extract_rule_set(rec: dict[str, Any] | None) -> dict[str, Any]:
    if not rec:
        return {}
    for key in ("rule_set_json", "rules_json", "ruleset_json", "rule_set_value"):
        obj = _json_dict(rec.get(key))
        if isinstance(obj.get("ruleSet"), dict):
            return obj.get("ruleSet") or {}
        if isinstance(obj.get("rules"), list):
            return obj
    raw_obj = _parse_collection_raw_json(rec)
    if isinstance(raw_obj.get("ruleSet"), dict):
        return raw_obj.get("ruleSet") or {}
    if isinstance(raw_obj.get("rules"), list):
        return raw_obj

    for key in ("ruleSet", "rule_set", "ruleset"):
        val = rec.get(key)
        if isinstance(val, dict):
            if isinstance(val.get("ruleSet"), dict):
                return val.get("ruleSet") or {}
            if isinstance(val.get("rules"), list):
                return val
    return {}


def _rules_list(rec: dict[str, Any] | None) -> list[dict[str, Any]]:
    rs = _extract_rule_set(rec)
    rules = rs.get("rules") if isinstance(rs, dict) else []
    if not isinstance(rules, list):
        return []
    return [r for r in rules if isinstance(r, dict)]


def _is_smart_collection(rec: dict[str, Any] | None) -> bool:
    if not rec:
        return False
    rules = _rules_list(rec)
    if rules:
        return True
    hint = str(rec.get("collection_type") or rec.get("type") or "").strip().upper()
    return hint == "SMART"


def _match_mode(rec: dict[str, Any] | None) -> str:
    if not rec:
        return "—"
    rules = _rules_list(rec)
    if not rules:
        return "—"
    rs = _extract_rule_set(rec)
    if "appliedDisjunctively" in rs:
        return "ANY" if bool(rs.get("appliedDisjunctively")) else "ALL"
    return "ALL"


def _products_count_from_collection(rec: dict[str, Any] | None) -> int | None:
    if not rec:
        return None
    direct = rec.get("products_count")
    if direct is not None:
        try:
            return int(direct)
        except Exception:
            pass

    raw_obj = _parse_collection_raw_json(rec)
    pc = raw_obj.get("productsCount")
    if isinstance(pc, dict):
        try:
            return int(pc.get("count"))
        except Exception:
            return None
    try:
        return int(pc)
    except Exception:
        return None


class CollectionDetailsPane(QWidget):
    collection_saved = pyqtSignal()
    collection_deleted = pyqtSignal()
    membership_changed = pyqtSignal()

    def __init__(self, db: ProductDatabase, *, thumb_ns: str | None = None, parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.thumb_ns = str(thumb_ns or "")

        self._current: dict[str, Any] = {}
        self._collection_gid: str = ""
        self._collection_id: int | None = None
        self._is_smart: bool = False

        self._base_in_collection: set[str] = set()
        self._pending_add: set[str] = set()
        self._pending_remove: set[str] = set()

        self._products_browser: ProductBrowserWidget | None = None
        self._thumb_loader = ThumbLoader(self)
        if self.thumb_ns:
            try:
                self._thumb_loader.set_namespace(self.thumb_ns)
            except Exception:
                pass
        self._thumb_loader.updated.connect(self._refresh_image_preview)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.stack = QStackedWidget(self)
        root.addWidget(self.stack, 1)

        self.none_page = self._make_placeholder("No collection selected")
        self.multi_page = self._make_placeholder("Multiple collections selected")
        self.content_page = QWidget(self)
        self.stack.addWidget(self.none_page)
        self.stack.addWidget(self.multi_page)
        self.stack.addWidget(self.content_page)

        content_layout = QVBoxLayout(self.content_page)
        content_layout.setContentsMargins(8, 8, 8, 8)
        content_layout.setSpacing(8)

        self.tabs = QTabWidget(self.content_page)
        content_layout.addWidget(self.tabs, 1)

        self._build_basics_tab()
        self._build_rules_tab()
        self._build_products_tab()
        self._build_metafields_tab()
        self._build_image_tab()

        self.set_collection(None)

    def _make_placeholder(self, text: str) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(8, 8, 8, 8)
        lbl = QLabel(text, page)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet("QLabel { color: rgba(0,0,0,0.55); }")
        lay.addStretch(1)
        lay.addWidget(lbl)
        lay.addStretch(1)
        return page

    def show_multiple_selected(self, count: int) -> None:
        lbl = self.multi_page.findChild(QLabel)
        if lbl is not None:
            lbl.setText(f"Multiple collections selected ({int(count)})")
        self.stack.setCurrentWidget(self.multi_page)

    def set_collection(self, collection_row_dict: dict[str, Any] | None) -> None:
        if not collection_row_dict:
            self._current = {}
            self._collection_gid = ""
            self._collection_id = None
            self._is_smart = False
            self._apply_tab_mode()
            self.stack.setCurrentWidget(self.none_page)
            return

        rec = self._resolve_collection_record(collection_row_dict)
        self._current = rec
        self._collection_gid = str(rec.get("shopify_gid") or "").strip()
        self._collection_id = self._resolve_collection_id(rec)
        self._is_smart = _is_smart_collection(rec)

        self._refresh_basics_tab()
        self._refresh_rules_tab()
        self._refresh_products_tab()
        self._refresh_metafields_tab()
        self._refresh_image_tab()
        self._apply_tab_mode()

        self.stack.setCurrentWidget(self.content_page)

    def _resolve_collection_record(self, rec: dict[str, Any]) -> dict[str, Any]:
        gid = str(rec.get("shopify_gid") or "").strip()
        if gid:
            try:
                db_rec = self.db.get_collection_by_gid(gid)
                if db_rec:
                    return dict(db_rec)
            except Exception:
                pass
        cid = rec.get("id")
        if cid is not None:
            try:
                return dict(self.db.get_collection_by_id(int(cid)) or {})
            except Exception:
                pass
        return dict(rec or {})

    def _resolve_collection_id(self, rec: dict[str, Any]) -> int | None:
        value = rec.get("id")
        if value is not None:
            try:
                return int(value)
            except Exception:
                return None
        gid = str(rec.get("shopify_gid") or "").strip()
        if not gid:
            return None
        try:
            db_rec = self.db.get_collection_by_gid(gid)
        except Exception:
            db_rec = None
        if not db_rec:
            return None
        try:
            return int(db_rec.get("id"))
        except Exception:
            return None

    # ---------------- Basics ----------------

    def _build_basics_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)

        form = QFormLayout()
        self.title_edit = QLineEdit(tab)
        self.handle_edit = QLineEdit(tab)
        self.handle_edit.setReadOnly(True)
        self.type_label = QLabel("—", tab)
        self.match_label = QLabel("—", tab)
        self.local_matches_label = QLabel("—", tab)

        form.addRow("Title", self.title_edit)
        form.addRow("Handle", self.handle_edit)
        form.addRow("Type", self.type_label)
        form.addRow("Match", self.match_label)
        form.addRow("Local rule matches", self.local_matches_label)
        lay.addLayout(form)

        lay.addWidget(QLabel("Description HTML", tab))
        self.description_edit = QTextEdit(tab)
        self.description_edit.setAcceptRichText(False)
        lay.addWidget(self.description_edit, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_save_basics = QPushButton("Save basics locally", tab)
        row.addWidget(self.btn_save_basics)
        lay.addLayout(row)

        self.btn_save_basics.clicked.connect(self._save_basics_to_shopify)

        self._tab_basics_idx = self.tabs.addTab(tab, "Basics")

    def _refresh_basics_tab(self) -> None:
        self.title_edit.setText(str(self._current.get("title") or ""))
        self.handle_edit.setText(str(self._current.get("handle") or ""))
        self.type_label.setText("Smart" if self._is_smart else "Manual")
        self.match_label.setText(_match_mode(self._current))
        if self._is_smart and self._collection_gid:
            try:
                local_matches = self.db.get_local_smart_collection_match_count(self._collection_gid)
            except Exception:
                local_matches = None
            self.local_matches_label.setText("—" if local_matches is None else str(int(local_matches)))
        else:
            self.local_matches_label.setText("—")

        desc = ""
        for key in ("description_html", "descriptionHtml", "body_html", "description"):
            if self._current.get(key) is not None:
                desc = str(self._current.get(key) or "")
                break
        if not desc:
            raw_obj = _parse_collection_raw_json(self._current)
            if raw_obj:
                desc = str(raw_obj.get("descriptionHtml") or "")
        self.description_edit.setPlainText(desc)

    def _save_basics_to_shopify(self) -> None:
        collection_id = self._collection_id
        if collection_id is None:
            QMessageBox.information(self, "Save basics", "Collection is not available in the local database.")
            return

        title = (self.title_edit.text() or "").strip()
        if not title:
            QMessageBox.warning(self, "Save basics", "Title is required.")
            return
        desc = self.description_edit.toPlainText()
        try:
            self.db.update_collection_cell(int(collection_id), "title", title)
            self.db.update_collection_cell(int(collection_id), "description_html", desc)
        except Exception as e:
            QMessageBox.critical(self, "Save basics", str(e))
            return

        refreshed = self.db.get_collection_by_id(int(collection_id)) or self._current
        self.set_collection(dict(refreshed or {}))
        self.collection_saved.emit()

    # ---------------- Rules ----------------

    def _build_rules_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)

        self.rules_manual_info = QLabel("Rules are available only for smart collections.", tab)
        self.rules_manual_info.setWordWrap(True)
        lay.addWidget(self.rules_manual_info)

        row = QHBoxLayout()
        row.addWidget(QLabel("Match mode", tab))
        self.match_mode_combo = QComboBox(tab)
        self.match_mode_combo.addItems(["ALL", "ANY"])
        row.addWidget(self.match_mode_combo)
        row.addStretch(1)
        lay.addLayout(row)

        self.rules_table = QTableWidget(0, 3, tab)
        self.rules_table.setHorizontalHeaderLabels(["Column", "Relation", "Condition"])
        self.rules_table.setToolTip(
            "For PRODUCT_METAFIELD_DEFINITION and VARIANT_METAFIELD_DEFINITION, use "
            "'namespace.key :: value' in the condition field."
        )
        self.rules_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rules_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.rules_table.verticalHeader().setVisible(False)
        lay.addWidget(self.rules_table, 1)
        self.rules_warning_label = QLabel(tab)
        self.rules_warning_label.setWordWrap(True)
        self.rules_warning_label.setStyleSheet("color: #b45309; font-size: 12px;")
        self.rules_warning_label.hide()
        lay.addWidget(self.rules_warning_label)

        btn_row = QHBoxLayout()
        self.btn_add_rule = QPushButton("Add rule", tab)
        self.btn_remove_rule = QPushButton("Remove selected", tab)
        self.btn_save_rules = QPushButton("Save rules locally", tab)
        btn_row.addWidget(self.btn_add_rule)
        btn_row.addWidget(self.btn_remove_rule)
        btn_row.addStretch(1)
        btn_row.addWidget(self.btn_save_rules)
        lay.addLayout(btn_row)

        self.btn_add_rule.clicked.connect(self._add_rule_row)
        self.btn_remove_rule.clicked.connect(self._remove_selected_rule)
        self.btn_save_rules.clicked.connect(self._save_rules_to_shopify)

        self._tab_rules_idx = self.tabs.addTab(tab, "Rules")

    def _add_rule_row(self, column: str = "TITLE", relation: str = "EQUALS", condition: str = "") -> None:
        row = self.rules_table.rowCount()
        self.rules_table.insertRow(row)

        col_combo = QComboBox(self.rules_table)
        selectable_columns = [name for name in RULE_COLUMNS if name not in DEPRECATED_RULE_COLUMNS]
        col_combo.addItems(selectable_columns)
        is_existing_deprecated = column in DEPRECATED_RULE_COLUMNS
        if is_existing_deprecated:
            col_combo.insertItem(0, column)
        if column in RULE_COLUMNS:
            col_combo.setCurrentText(column)
        col_combo.setProperty("existing_deprecated_rule", is_existing_deprecated)
        self.rules_table.setCellWidget(row, 0, col_combo)

        rel_combo = QComboBox(self.rules_table)

        def sync_relations(col_name: str, desired: str | None = None) -> None:
            allowed = _allowed_relations_for_rule_column(col_name)
            rel_combo.blockSignals(True)
            rel_combo.clear()
            rel_combo.addItems(allowed)
            wanted = str(desired or "").strip().upper()
            if wanted in allowed:
                rel_combo.setCurrentText(wanted)
            else:
                rel_combo.setCurrentIndex(0)
            rel_combo.blockSignals(False)

        sync_relations(column, relation)
        col_combo.currentTextChanged.connect(lambda new_col: sync_relations(new_col, rel_combo.currentText()))
        col_combo.currentTextChanged.connect(lambda *_: self._refresh_deprecated_rule_warning())
        self.rules_table.setCellWidget(row, 1, rel_combo)

        self.rules_table.setItem(row, 2, QTableWidgetItem(str(condition or "")))
        self._refresh_deprecated_rule_warning()

    def _remove_selected_rule(self) -> None:
        sel = self.rules_table.selectionModel().selectedRows()
        if not sel:
            return
        self.rules_table.removeRow(sel[0].row())
        self._refresh_deprecated_rule_warning()

    def _refresh_deprecated_rule_warning(self) -> None:
        has_deprecated = False
        for row in range(self.rules_table.rowCount()):
            col_w = self.rules_table.cellWidget(row, 0)
            if not isinstance(col_w, QComboBox):
                continue
            if str(col_w.currentText() or "").strip().upper() in DEPRECATED_RULE_COLUMNS:
                has_deprecated = True
                break
        self.rules_warning_label.setVisible(has_deprecated)
        if has_deprecated:
            self.rules_warning_label.setText(
                "PRODUCT_TAXONOMY_NODE_ID is deprecated in Shopify. Existing rules remain supported, "
                "but use PRODUCT_CATEGORY_ID for new rules."
            )
        else:
            self.rules_warning_label.clear()

    def _refresh_rules_tab(self) -> None:
        rules = _rules_list(self._current)
        is_smart = bool(self._is_smart)
        self.rules_manual_info.setVisible(not is_smart)

        self.match_mode_combo.setEnabled(is_smart)
        self.rules_table.setEnabled(is_smart)
        self.btn_add_rule.setEnabled(is_smart)
        self.btn_remove_rule.setEnabled(is_smart)
        self.btn_save_rules.setEnabled(is_smart)

        self.rules_table.setRowCount(0)
        if is_smart:
            mode = _match_mode(self._current)
            self.match_mode_combo.setCurrentText(mode if mode in {"ALL", "ANY"} else "ALL")
            for rule in rules:
                self._add_rule_row(
                    column=str(rule.get("column") or "TITLE"),
                    relation=str(rule.get("relation") or "EQUALS"),
                    condition=_display_condition_for_rule(rule),
                )
        self._refresh_deprecated_rule_warning()

    def _collect_rules_payload(self) -> list[dict[str, str]] | None:
        out: list[dict[str, str]] = []
        for row in range(self.rules_table.rowCount()):
            col_w = self.rules_table.cellWidget(row, 0)
            rel_w = self.rules_table.cellWidget(row, 1)
            col = col_w.currentText().strip() if isinstance(col_w, QComboBox) else ""
            rel = rel_w.currentText().strip() if isinstance(rel_w, QComboBox) else ""
            cond_item = self.rules_table.item(row, 2)
            cond = (cond_item.text() if cond_item else "").strip()
            if not col or not rel or (not cond and rel not in {"IS_SET", "IS_NOT_SET"}):
                continue
            if (
                isinstance(col_w, QComboBox)
                and col in DEPRECATED_RULE_COLUMNS
                and not bool(col_w.property("existing_deprecated_rule"))
            ):
                QMessageBox.warning(
                    self,
                    "Save rules",
                    "PRODUCT_TAXONOMY_NODE_ID is deprecated. Use PRODUCT_CATEGORY_ID instead for new rules.",
                )
                return None
            if col in {"PRODUCT_CATEGORY_ID", "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS", "PRODUCT_TAXONOMY_NODE_ID"}:
                cond = _parse_category_rule_condition(cond)
            payload = {"column": col, "relation": rel, "condition": cond}
            if col in METAFIELD_RULE_COLUMNS:
                namespace, key, actual_condition = _parse_metafield_rule_condition(cond)
                if not namespace or not key:
                    continue
                payload["condition"] = actual_condition
                payload["metafield_namespace"] = namespace
                payload["metafield_key"] = key
                payload["conditionObjectMeta"] = {
                    "namespace": namespace,
                    "key": key,
                    "ownerType": METAFIELD_RULE_COLUMNS.get(col),
                }
            out.append(payload)
        return out

    def _save_rules_to_shopify(self) -> None:
        collection_id = self._collection_id
        if collection_id is None:
            QMessageBox.information(self, "Save rules", "Collection is not available in the local database.")
            return
        if not self._is_smart:
            return

        rules = self._collect_rules_payload()
        if rules is None:
            return
        if not rules:
            QMessageBox.warning(self, "Save rules", "Smart collection requires at least one rule.")
            return

        match_mode = str(self.match_mode_combo.currentText() or "ALL").strip().upper()
        rule_set = {
            "appliedDisjunctively": (match_mode == "ANY"),
            "rules": rules,
        }
        try:
            self.db.update_collection_cell(
                int(collection_id),
                "rule_set_json",
                json.dumps(rule_set, ensure_ascii=False),
            )
            self.db.update_collection_cell(int(collection_id), "collection_type", "SMART")
        except Exception as e:
            QMessageBox.critical(self, "Save rules", str(e))
            return

        refreshed = self.db.get_collection_by_id(int(collection_id)) or self._current
        self.set_collection(dict(refreshed or {}))
        self.collection_saved.emit()

    # ---------------- Products ----------------

    def _build_products_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)

        self.products_info = QLabel("", tab)
        self.products_info.setWordWrap(True)
        lay.addWidget(self.products_info)

        controls = QHBoxLayout()
        self.pending_label = QLabel("Pending: +0 / -0", tab)
        controls.addWidget(self.pending_label)
        self.chk_show_all_products = QCheckBox("Browse all products", tab)
        controls.addWidget(self.chk_show_all_products)
        controls.addStretch(1)
        self.btn_add_selected = QPushButton("Add selected", tab)
        self.btn_apply_pending = QPushButton("Queue pending upload", tab)
        self.btn_clear_pending = QPushButton("Clear pending", tab)
        controls.addWidget(self.btn_add_selected)
        controls.addWidget(self.btn_apply_pending)
        controls.addWidget(self.btn_clear_pending)
        lay.addLayout(controls)

        self.products_host = QWidget(tab)
        self.products_host_l = QVBoxLayout(self.products_host)
        self.products_host_l.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.products_host, 1)

        self.chk_show_all_products.toggled.connect(self._sync_products_scope)
        self.btn_add_selected.clicked.connect(self._add_selected_products_to_collection)
        self.btn_apply_pending.clicked.connect(self._apply_pending_membership)
        self.btn_clear_pending.clicked.connect(self._clear_pending_membership)

        self._tab_products_idx = self.tabs.addTab(tab, "Products")

    def _ensure_products_browser(self) -> ProductBrowserWidget:
        if self._products_browser is not None:
            return self._products_browser
        browser = ProductBrowserWidget(
            db=self.db,
            thumb_ns=self.thumb_ns,
            mode="collection_planner",
            product_gid_whitelist=[],
            ui_flags={
                "show_status_label": False,
                "show_saved_filters": True,
                "show_columns_button": True,
                "show_reload_button": False,
                "show_clear_button": False,
                "show_ad_hoc_filter": False,
                "show_upload_button": False,
                "show_show_hidden_options_checkbox": True,
                "show_collections_button": False,
                "show_metaobjects_button": False,
                "show_view_toggle_button": True,
                "show_filters_status_label": False,
                "show_last_index_label": False,
            },
            parent=self,
        )
        browser.set_membership_state_provider(self._membership_state_for_row)
        browser.membership_toggled.connect(self._on_membership_toggled)
        self.products_host_l.addWidget(browser, 1)
        self._products_browser = browser
        return browser

    def _refresh_products_tab(self) -> None:
        gid = str(self._collection_gid or "").strip()
        if not gid:
            self.products_info.setText("Products are unavailable until the collection exists in Shopify.")
            self.products_host.setVisible(False)
            self.btn_add_selected.setEnabled(False)
            self.btn_apply_pending.setEnabled(False)
            self.btn_clear_pending.setEnabled(False)
            return

        if self._is_smart:
            self.products_info.setText(
                "Smart collection: membership is rule-driven. Edit rules in the Rules tab."
            )
            self.products_host.setVisible(False)
            self.btn_add_selected.setEnabled(False)
            self.btn_apply_pending.setEnabled(False)
            self.btn_clear_pending.setEnabled(False)
            return

        self.products_host.setVisible(True)

        self._base_in_collection = set()
        try:
            self._base_in_collection = set(self.db.list_collection_product_gids_from_cache(gid) or [])
        except Exception:
            self._base_in_collection = set()

        self._pending_add = set()
        self._pending_remove = set()
        try:
            pending = self.db.list_pending_collection_ops(gid)
            self._pending_add = set(pending.get("add") or set())
            self._pending_remove = set(pending.get("remove") or set())
        except Exception:
            pass

        browser = self._ensure_products_browser()
        scope = self._scope_gids()
        if not scope and not self.chk_show_all_products.isChecked():
            # Newly created manual collections start empty; show all products so
            # users can plan membership immediately.
            self.chk_show_all_products.setChecked(True)
        else:
            browser.set_product_whitelist_gids(scope)
        browser.refresh()

        self._refresh_pending_label()
        self._refresh_products_info()
        self._sync_products_scope()
        self.btn_add_selected.setEnabled(True)
        self.btn_apply_pending.setEnabled(True)
        self.btn_clear_pending.setEnabled(True)

    def _scope_gids(self) -> list[str]:
        return sorted(self._base_in_collection | self._pending_add | self._pending_remove)

    def _membership_state_for_row(self, row: dict[str, Any]) -> str:
        gid = str(row.get("shopify_gid") or "").strip()
        if not gid:
            return "UNKNOWN"
        if gid in self._pending_remove:
            return "PENDING_REMOVE"
        if gid in self._pending_add:
            return "PENDING_ADD"
        if gid in self._base_in_collection:
            return "IN_COLLECTION"
        return "NOT_IN_COLLECTION"

    def _on_membership_toggled(self, product_gid: str, new_state: str) -> None:
        gid = str(product_gid or "").strip()
        if not gid:
            return
        if new_state == "PENDING_REMOVE":
            self._pending_remove.add(gid)
            self._pending_add.discard(gid)
        elif new_state == "IN_COLLECTION":
            self._pending_remove.discard(gid)
        elif new_state == "PENDING_ADD":
            self._pending_add.add(gid)
            self._pending_remove.discard(gid)
        elif new_state == "NOT_IN_COLLECTION":
            self._pending_add.discard(gid)
            self._pending_remove.discard(gid)
        self._refresh_manual_membership_view()

    def _refresh_pending_label(self) -> None:
        self.pending_label.setText(f"Pending: +{len(self._pending_add)} / -{len(self._pending_remove)}")

    def _effective_collection_count(self) -> int:
        return max(
            int(len(self._base_in_collection) + len(self._pending_add) - len(self._pending_remove)),
            0,
        )

    def _persist_pending_membership_ops(self) -> None:
        gid = str(self._collection_gid or "").strip()
        if not gid:
            return
        try:
            self.db.clear_pending_collection_ops(gid)
            if self._pending_add:
                self.db.add_collection_membership_ops(gid, sorted(self._pending_add), "ADD")
            if self._pending_remove:
                self.db.add_collection_membership_ops(gid, sorted(self._pending_remove), "REMOVE")
        except Exception:
            pass

    def _refresh_products_info(self) -> None:
        base_count = len(self._base_in_collection)
        effective_count = self._effective_collection_count()
        scope_label = (
            "Browsing all products for planning."
            if self.chk_show_all_products.isChecked()
            else "Showing collection products only."
        )
        if effective_count == base_count:
            count_label = f"{effective_count} product(s) currently in the collection."
        else:
            count_label = f"{base_count} current, {effective_count} after pending changes."
        self.products_info.setText(
            f"Manual collection membership planner. {count_label} {scope_label} Upload queued changes from the primary control surface."
        )

    def _refresh_manual_membership_view(self, *, focus_collection_scope: bool = False) -> None:
        if focus_collection_scope and self.chk_show_all_products.isChecked():
            self.chk_show_all_products.blockSignals(True)
            self.chk_show_all_products.setChecked(False)
            self.chk_show_all_products.blockSignals(False)
        self._persist_pending_membership_ops()
        self._refresh_pending_label()
        self._refresh_products_info()
        self._sync_products_scope()
        if self._products_browser is not None:
            self._products_browser.refresh()
        self.membership_changed.emit()

    def _add_selected_products_to_collection(self) -> None:
        if self._products_browser is None:
            return
        selected_gids = [
            str(gid or "").strip()
            for gid in self._products_browser.get_selected_product_gids()
            if str(gid or "").strip()
        ]
        if not selected_gids:
            QMessageBox.information(self, "Add selected", "No products selected.")
            return

        changed = 0
        for gid in selected_gids:
            if gid in self._pending_remove:
                self._pending_remove.discard(gid)
                changed += 1
                continue
            if gid in self._base_in_collection or gid in self._pending_add:
                continue
            self._pending_add.add(gid)
            changed += 1

        if changed <= 0:
            QMessageBox.information(self, "Add selected", "Selected products are already in the collection.")
            return

        self._refresh_manual_membership_view()

    def _sync_products_scope(self) -> None:
        if self._products_browser is None:
            return
        if self.chk_show_all_products.isChecked():
            self._products_browser.set_product_whitelist_gids(None)
        else:
            self._products_browser.set_product_whitelist_gids(self._scope_gids())
        self._refresh_products_info()

    def _cache_upsert_product(self, collection_gid: str, product_gid: str) -> None:
        try:
            row = self.db.conn.execute(
                """
                SELECT title, handle, vendor, product_type, status
                FROM products
                WHERE shopify_gid=?
                LIMIT 1
                """,
                (product_gid,),
            ).fetchone()
        except Exception:
            row = None
        if row is None:
            self.db.upsert_collection_product(collection_gid, product_gid)
            return
        self.db.upsert_collection_product(
            collection_gid,
            product_gid,
            str(row[0] or ""),
            str(row[1] or ""),
            str(row[2] or ""),
            str(row[3] or ""),
            str(row[4] or ""),
        )

    def _apply_pending_membership(self) -> None:
        gid = str(self._collection_gid or "").strip()
        if not gid:
            return
        adds = sorted(self._pending_add)
        removes = sorted(self._pending_remove)
        if not adds and not removes:
            return

        try:
            self.db.clear_pending_collection_ops(gid)
            if adds:
                self.db.add_collection_membership_ops(gid, adds, "ADD")
            if removes:
                self.db.add_collection_membership_ops(gid, removes, "REMOVE")
            self.db.mark_items_pending("collections", [gid])
        except Exception as e:
            QMessageBox.critical(self, "Queue pending upload", str(e))
            return

        self._refresh_manual_membership_view()
        self.collection_saved.emit()
        QMessageBox.information(
            self,
            "Queue pending upload",
            "Manual collection membership changes are queued locally. Upload them from the primary control surface.",
        )

    def _clear_pending_membership(self) -> None:
        gid = str(self._collection_gid or "").strip()
        if not gid:
            return
        self._pending_add.clear()
        self._pending_remove.clear()
        try:
            self.db.clear_pending_collection_ops(gid)
        except Exception:
            pass
        self._refresh_manual_membership_view()

    # ---------------- Metafields ----------------

    def _build_metafields_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)

        top = QHBoxLayout()
        self.metafields_info = QLabel("", tab)
        self.metafields_info.setWordWrap(True)
        top.addWidget(self.metafields_info, 1)
        self.btn_collection_metaobjects = QPushButton("Metaobjects...", tab)
        self.btn_collection_metaobjects.clicked.connect(self._open_collection_metaobjects_dialog)
        top.addWidget(self.btn_collection_metaobjects)
        lay.addLayout(top)

        self.metafields_table = QTableWidget(0, 4, tab)
        self.metafields_table.setHorizontalHeaderLabels(["Namespace", "Key", "Type", "Value"])
        self.metafields_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.metafields_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        lay.addWidget(self.metafields_table, 1)

        row = QHBoxLayout()
        self.btn_add_metafield = QPushButton("Add row", tab)
        self.btn_remove_metafield = QPushButton("Remove selected", tab)
        self.btn_save_metafields = QPushButton("Save metafields", tab)
        row.addWidget(self.btn_add_metafield)
        row.addWidget(self.btn_remove_metafield)
        row.addStretch(1)
        row.addWidget(self.btn_save_metafields)
        lay.addLayout(row)

        self.btn_add_metafield.clicked.connect(self._add_metafield_row)
        self.btn_remove_metafield.clicked.connect(self._remove_selected_metafields)
        self.btn_save_metafields.clicked.connect(self._save_metafields_local)

        self._tab_metafields_idx = self.tabs.addTab(tab, "Metafields")

    def _refresh_metafields_tab(self) -> None:
        has_table = False
        try:
            has_table = bool(self.db._table_exists("collection_metafields"))
        except Exception:
            has_table = False

        if not has_table:
            self.metafields_info.setText("This database has no collection_metafields table.")
            self.metafields_table.setRowCount(0)
            self.metafields_table.setEnabled(False)
            self.btn_add_metafield.setEnabled(False)
            self.btn_remove_metafield.setEnabled(False)
            self.btn_save_metafields.setEnabled(False)
            self.btn_collection_metaobjects.setEnabled(False)
            return

        cid = self._collection_id
        if cid is None:
            self.metafields_info.setText("Collection must exist locally before editing metafields.")
            self.metafields_table.setRowCount(0)
            self.metafields_table.setEnabled(False)
            self.btn_add_metafield.setEnabled(False)
            self.btn_remove_metafield.setEnabled(False)
            self.btn_save_metafields.setEnabled(False)
            self.btn_collection_metaobjects.setEnabled(False)
            return

        self.metafields_info.setText("")
        self.metafields_table.setEnabled(True)
        self.btn_add_metafield.setEnabled(True)
        self.btn_remove_metafield.setEnabled(True)
        self.btn_save_metafields.setEnabled(True)
        self.btn_collection_metaobjects.setEnabled(True)

        self.metafields_table.setRowCount(0)
        try:
            rows = self.db.conn.execute(
                """
                SELECT namespace, key, type, value
                FROM collection_metafields
                WHERE collection_id=?
                ORDER BY namespace, key
                """,
                (int(cid),),
            ).fetchall()
        except Exception:
            rows = []

        for row in rows:
            self._add_metafield_row(
                namespace=str(row[0] or ""),
                key=str(row[1] or ""),
                mtype=str(row[2] or ""),
                value=str(row[3] or ""),
            )

    def _add_metafield_row(
        self,
        namespace: str = "",
        key: str = "",
        mtype: str = "",
        value: str = "",
    ) -> None:
        row = self.metafields_table.rowCount()
        self.metafields_table.insertRow(row)
        self.metafields_table.setItem(row, 0, QTableWidgetItem(namespace))
        self.metafields_table.setItem(row, 1, QTableWidgetItem(key))
        self.metafields_table.setItem(row, 2, QTableWidgetItem(mtype))
        self.metafields_table.setItem(row, 3, QTableWidgetItem(value))

    def _remove_selected_metafields(self) -> None:
        selected_rows = sorted({idx.row() for idx in self.metafields_table.selectedIndexes()}, reverse=True)
        for row in selected_rows:
            self.metafields_table.removeRow(row)

    def _save_metafields_local(self) -> None:
        cid = self._collection_id
        if cid is None:
            return

        desired: list[tuple[str, str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in range(self.metafields_table.rowCount()):
            ns_item = self.metafields_table.item(row, 0)
            key_item = self.metafields_table.item(row, 1)
            type_item = self.metafields_table.item(row, 2)
            value_item = self.metafields_table.item(row, 3)

            ns = (ns_item.text() if ns_item else "").strip()
            key = (key_item.text() if key_item else "").strip()
            mtype = (type_item.text() if type_item else "").strip()
            value = value_item.text() if value_item else ""

            if not ns and not key:
                continue
            if not ns or not key:
                QMessageBox.warning(self, "Metafields", "Namespace and key are required for each row.")
                return
            lower_key = (ns.lower(), key.lower())
            if lower_key in seen:
                QMessageBox.warning(self, "Metafields", "Duplicate namespace/key pairs are not allowed.")
                return
            seen.add(lower_key)
            desired.append((ns, key, mtype, value))

        try:
            self.db.conn.execute("BEGIN")
            self.db.conn.execute(
                "DELETE FROM collection_metafields WHERE collection_id=?",
                (int(cid),),
            )
            for ns, key, mtype, value in desired:
                raw_json = json.dumps(
                    {"namespace": ns, "key": key, "type": mtype or None, "value": value},
                    ensure_ascii=False,
                )
                self.db.conn.execute(
                    """
                    INSERT INTO collection_metafields (
                        collection_id, shopify_gid, namespace, key, type, value, raw_json,
                        changed, changed_columns, created_at, updated_at
                    ) VALUES (?, NULL, ?, ?, ?, ?, ?, 1, 'value', datetime('now'), datetime('now'))
                    """,
                    (int(cid), ns, key, mtype or None, value, raw_json),
                )
            self.db.mark_collection_changed(int(cid), "metafields", commit=False)
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Metafields", str(e))
            return

        self.collection_saved.emit()
        QMessageBox.information(self, "Metafields", "Metafields saved locally.")

    def _open_collection_metaobjects_dialog(self) -> None:
        cid = self._collection_id
        if cid is None:
            QMessageBox.information(self, "Metaobjects", "Collection must exist locally first.")
            return
        dlg = CollectionMetaobjectsDialog(
            self.db,
            collection_id=int(cid),
            collection_gid=self._collection_gid,
            thumb_ns=self.thumb_ns,
            parent=self,
        )
        dlg.exec()
        self._refresh_metafields_tab()
        self.collection_saved.emit()

    # ---------------- Image ----------------

    def _build_image_tab(self) -> None:
        tab = QWidget(self)
        lay = QVBoxLayout(tab)

        self.image_info = QLabel("", tab)
        self.image_info.setWordWrap(True)
        lay.addWidget(self.image_info)

        self.image_preview = QLabel("No image", tab)
        self.image_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_preview.setFixedSize(260, 260)
        self.image_preview.setStyleSheet("QLabel { border: 1px solid #ddd; }")
        lay.addWidget(self.image_preview, 0, Qt.AlignmentFlag.AlignLeft)

        row = QHBoxLayout()
        self.btn_set_image = QPushButton("Set image...", tab)
        self.btn_clear_image = QPushButton("Clear image", tab)
        row.addWidget(self.btn_set_image)
        row.addWidget(self.btn_clear_image)
        row.addStretch(1)
        lay.addLayout(row)

        self.btn_set_image.clicked.connect(self._set_collection_image)
        self.btn_clear_image.clicked.connect(self._clear_collection_image)

        lay.addStretch(1)
        self._tab_image_idx = self.tabs.addTab(tab, "Image")

    def _apply_tab_mode(self) -> None:
        is_smart = bool(self._is_smart)
        self.tabs.setTabEnabled(int(self._tab_rules_idx), is_smart)
        self.tabs.setTabEnabled(int(self._tab_products_idx), not is_smart)
        current = self.tabs.currentIndex()
        if is_smart and current == int(self._tab_products_idx):
            self.tabs.setCurrentIndex(int(self._tab_basics_idx))
        if (not is_smart) and current == int(self._tab_rules_idx):
            self.tabs.setCurrentIndex(int(self._tab_basics_idx))

    def _refresh_image_tab(self) -> None:
        self.btn_set_image.setEnabled(False)
        self.btn_clear_image.setEnabled(False)
        self.image_info.setText(
            "Collection image writes are not available here. Use the primary control surface for Shopify communication."
        )
        self._refresh_image_preview()

    def _current_image_url(self) -> str:
        raw_obj = _parse_collection_raw_json(self._current)
        image_obj = raw_obj.get("image") if isinstance(raw_obj.get("image"), dict) else {}
        if image_obj:
            return str(image_obj.get("url") or "").strip()
        return str(self._current.get("image_url") or "").strip()

    def _refresh_image_preview(self) -> None:
        url = self._current_image_url()
        if not url:
            self.image_preview.setPixmap(QPixmap())
            self.image_preview.setText("No image")
            return
        pix = self._thumb_loader.get(url, cache_role="all")
        if pix is None:
            self._thumb_loader.request(url, cache_role="all")
            self.image_preview.setPixmap(QPixmap())
            self.image_preview.setText("Loading...")
            return
        scaled = pix.scaled(
            self.image_preview.width(),
            self.image_preview.height(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image_preview.setText("")
        self.image_preview.setPixmap(scaled)

    def _set_collection_image(self) -> None:
        QMessageBox.information(
            self,
            "Set image",
            "Collection image writes are disabled here. Use the primary control surface for Shopify communication.",
        )

    def _clear_collection_image(self) -> None:
        QMessageBox.information(
            self,
            "Clear image",
            "Collection image writes are disabled here. Use the primary control surface for Shopify communication.",
        )
