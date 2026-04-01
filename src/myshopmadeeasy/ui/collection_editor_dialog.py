from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QHeaderView,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient

class CollectionEditorDialog(QDialog):
    """Create or edit a Shopify collection (manual or smart)."""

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

    def __init__(
        self,
        client: ShopifyClient,
        *,
        mode: str,  # "create" | "edit"
        collection_gid: str | None = None,
        initial: dict | None = None,
        db: ProductDatabase | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.db = db
        self.mode = (mode or "edit").strip().lower()
        self.collection_gid = str(collection_gid or "").strip() or None
        self.initial = initial or {}
        self.saved_collection_gid: Optional[str] = None

        self._initial_rule_set = self._extract_rule_set(self.initial)
        self._initial_is_smart = bool((self._initial_rule_set.get("rules") or []))

        self.setWindowTitle("Create collection" if self.mode == "create" else "Edit collection")
        self.resize(900, 650)

        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)

        self._build_basics_tab()
        self._build_smart_tab()
        self._build_manual_tab()

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_save = QPushButton("Save")
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_save)
        outer.addLayout(footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_save.clicked.connect(self._on_save)

        self.type_combo.currentTextChanged.connect(self._sync_type_ui)
        self._sync_type_ui()

    @staticmethod
    def _json_dict(raw: Any) -> Dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if raw in (None, ""):
            return {}
        try:
            obj = json.loads(str(raw))
        except Exception:
            return {}
        return obj if isinstance(obj, dict) else {}

    def _extract_rule_set(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(rec.get("ruleSet"), dict):
            return rec.get("ruleSet") or {}

        raw_obj = self._json_dict(rec.get("raw_json"))
        if isinstance(raw_obj.get("ruleSet"), dict):
            return raw_obj.get("ruleSet") or {}

        for key in ("rule_set_json", "rules_json", "ruleset_json", "rule_set", "ruleset"):
            obj = self._json_dict(rec.get(key))
            if isinstance(obj.get("ruleSet"), dict):
                return obj.get("ruleSet") or {}
            if isinstance(obj.get("rules"), list):
                return obj

        return {}

    def _initial_title(self) -> str:
        return str(self.initial.get("title") or "")

    def _initial_handle(self) -> str:
        return str(self.initial.get("handle") or "")

    def _initial_description_html(self) -> str:
        for key in ("descriptionHtml", "description_html", "bodyHtml", "body_html", "description"):
            if key in self.initial and self.initial.get(key) is not None:
                return str(self.initial.get(key) or "")
        raw_obj = self._json_dict(self.initial.get("raw_json"))
        return str(raw_obj.get("descriptionHtml") or "")

    def _build_basics_tab(self) -> None:
        basics = QWidget()
        b = QVBoxLayout(basics)

        row_type = QHBoxLayout()
        row_type.addWidget(QLabel("Collection type"))
        self.type_combo = QComboBox()
        self.type_combo.addItems(["MANUAL", "SMART"])
        self.type_combo.setCurrentText("SMART" if self._initial_is_smart else "MANUAL")
        if self.mode == "edit":
            self.type_combo.setEnabled(False)
            self.type_combo.setToolTip("Collection type cannot be changed here.")
        row_type.addWidget(self.type_combo, 1)
        b.addLayout(row_type)

        row_title = QHBoxLayout()
        row_title.addWidget(QLabel("Title"))
        self.title_edit = QLineEdit(self._initial_title())
        row_title.addWidget(self.title_edit, 1)
        b.addLayout(row_title)

        row_handle = QHBoxLayout()
        row_handle.addWidget(QLabel("Handle"))
        self.handle_edit = QLineEdit(self._initial_handle())
        self.handle_edit.setPlaceholderText("optional")
        self.handle_edit.setReadOnly(self.mode != "create")
        if self.mode != "create":
            self.handle_edit.setToolTip("Handle editing is disabled for existing collections.")
        row_handle.addWidget(self.handle_edit, 1)
        b.addLayout(row_handle)

        b.addWidget(QLabel("Description HTML"))
        self.desc_edit = QTextEdit()
        self.desc_edit.setAcceptRichText(False)
        self.desc_edit.setPlainText(self._initial_description_html())
        b.addWidget(self.desc_edit, 1)

        self.tabs.addTab(basics, "Basics")

    @classmethod
    def _metafield_owner_type_for_column(cls, column: str) -> str:
        return str(cls.METAFIELD_RULE_COLUMNS.get(str(column or "").strip().upper()) or "")

    @staticmethod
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

    @classmethod
    def _parse_category_rule_condition(cls, raw_condition: str) -> str:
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

    @classmethod
    def _display_condition_for_rule(cls, rule: Dict[str, Any]) -> str:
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
        if column not in cls.METAFIELD_RULE_COLUMNS:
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

    def _rule_payload_from_values(
        self,
        *,
        column: str,
        relation: str,
        condition: str,
    ) -> tuple[Dict[str, Any] | None, str | None]:
        column_name = str(column or "").strip().upper()
        relation_name = str(relation or "").strip().upper()
        condition_text = str(condition or "").strip()
        if not column_name:
            return None, "column"
        if not relation_name:
            return None, "relation"
        if relation_name not in {"IS_SET", "IS_NOT_SET"} and not condition_text:
            return None, "condition"
        if column_name in {"PRODUCT_CATEGORY_ID", "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS", "PRODUCT_TAXONOMY_NODE_ID"}:
            condition_text = self._parse_category_rule_condition(condition_text)
            if relation_name not in {"IS_SET", "IS_NOT_SET"} and not condition_text:
                return None, "condition"
        metafield_owner_type = self._metafield_owner_type_for_column(column_name)
        if metafield_owner_type:
            namespace, key, actual_condition = self._parse_metafield_rule_condition(condition_text)
            if not namespace or not key:
                return None, "condition format namespace.key :: value"
            if relation_name not in {"IS_SET", "IS_NOT_SET"} and not actual_condition:
                return None, "condition"
            return {
                "column": column_name,
                "relation": relation_name,
                "condition": actual_condition,
                "metafield_namespace": namespace,
                "metafield_key": key,
                "conditionObjectMeta": {
                    "namespace": namespace,
                    "key": key,
                    "ownerType": metafield_owner_type,
                },
            }, None
        return {
            "column": column_name,
            "relation": relation_name,
            "condition": condition_text,
        }, None

    def _resolve_rule_set_for_shopify(self, client: ShopifyClient, rule_set: Dict[str, Any] | None) -> Dict[str, Any] | None:
        _ = client
        payload = dict(rule_set or {})
        rules_in = [rule for rule in (payload.get("rules") or []) if isinstance(rule, dict)]
        if not rules_in:
            return None
        return {
            "appliedDisjunctively": bool(payload.get("appliedDisjunctively")),
            "rules": rules_in,
        }

    def _build_smart_tab(self) -> None:
        smart_tab = QWidget()
        lay = QVBoxLayout(smart_tab)

        self.chk_any = QCheckBox("Match ANY rule (otherwise ALL)")
        self.chk_any.setChecked(bool(self._initial_rule_set.get("appliedDisjunctively")))
        lay.addWidget(self.chk_any)

        self.rules_table = QTableWidget(0, 4)
        self.rules_table.setHorizontalHeaderLabels(["Column", "Relation", "Condition", ""])
        self.rules_table.setToolTip(
            "For PRODUCT_METAFIELD_DEFINITION and VARIANT_METAFIELD_DEFINITION, use "
            "'namespace.key :: value' in the condition field."
        )
        self.rules_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.rules_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        hdr = self.rules_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.rules_table, 1)
        self.rules_warning_label = QLabel()
        self.rules_warning_label.setWordWrap(True)
        self.rules_warning_label.setStyleSheet("color: #b45309; font-size: 12px;")
        self.rules_warning_label.hide()
        lay.addWidget(self.rules_warning_label)

        btns = QHBoxLayout()
        self.btn_add_rule = QPushButton("Add rule")
        self.btn_remove_rule = QPushButton("Remove selected")
        btns.addWidget(self.btn_add_rule)
        btns.addWidget(self.btn_remove_rule)
        btns.addStretch(1)
        lay.addLayout(btns)

        for rule in (self._initial_rule_set.get("rules") or []):
            if isinstance(rule, dict):
                self._add_rule_row(
                    column=str(rule.get("column") or "TITLE"),
                    relation=str(rule.get("relation") or "EQUALS"),
                    condition=self._display_condition_for_rule(rule),
                )

        self.btn_add_rule.clicked.connect(self._add_rule_row)
        self.btn_remove_rule.clicked.connect(self._remove_selected_rule)

        self.tabs.addTab(smart_tab, "Smart rules")

    def _build_manual_tab(self) -> None:
        manual_tab = QWidget()
        lay = QVBoxLayout(manual_tab)
        msg = QLabel("Manual collections do not use rules. Manage membership in Collection Details -> Products.")
        msg.setWordWrap(True)
        lay.addWidget(msg)
        lay.addStretch(1)
        self.tabs.addTab(manual_tab, "Manual")

    def _sync_type_ui(self) -> None:
        is_smart = self.type_combo.currentText() == "SMART"
        self.chk_any.setEnabled(is_smart)
        self.rules_table.setEnabled(is_smart)
        self.btn_add_rule.setEnabled(is_smart)
        self.btn_remove_rule.setEnabled(is_smart)

    def _add_rule_row(self, *, column: str = "TITLE", relation: str = "EQUALS", condition: str = "") -> None:
        r = self.rules_table.rowCount()
        self.rules_table.insertRow(r)

        col_cb = QComboBox()
        selectable_columns = [name for name in self.RULE_COLUMNS if name not in self.DEPRECATED_RULE_COLUMNS]
        col_cb.addItems(selectable_columns)
        is_existing_deprecated = column in self.DEPRECATED_RULE_COLUMNS
        if is_existing_deprecated:
            col_cb.insertItem(0, column)
        if column and column in self.RULE_COLUMNS:
            col_cb.setCurrentText(column)
        elif column:
            col_cb.insertItem(0, column)
            col_cb.setCurrentIndex(0)
        col_cb.setProperty("existing_deprecated_rule", is_existing_deprecated)

        rel_cb = QComboBox()

        def allowed_relations(col_name: str) -> list[str]:
            normalized = (col_name or "").strip().upper()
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
            return list(self.RULE_RELATIONS)

        def sync_relations(col_name: str, desired: str | None = None) -> None:
            allowed = allowed_relations(col_name)
            rel_cb.blockSignals(True)
            rel_cb.clear()
            rel_cb.addItems(allowed)
            wanted = (desired or "").strip().upper()
            if (col_name or "").strip().upper() in {
                "TAG",
                "PRODUCT_CATEGORY_ID",
                "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS",
                "PRODUCT_TAXONOMY_NODE_ID",
            } and wanted in {
                "CONTAINS",
                "NOT_CONTAINS",
                "STARTS_WITH",
                "ENDS_WITH",
                "GREATER_THAN",
                "LESS_THAN",
                "IS_SET",
                "IS_NOT_SET",
            }:
                wanted = "EQUALS"
            if wanted and wanted in allowed:
                rel_cb.setCurrentText(wanted)
            else:
                rel_cb.setCurrentIndex(0)
            rel_cb.blockSignals(False)

        sync_relations(column, relation)
        col_cb.currentTextChanged.connect(lambda new_col: sync_relations(new_col, rel_cb.currentText()))
        col_cb.currentTextChanged.connect(lambda *_: self._refresh_deprecated_rule_warning())

        self.rules_table.setCellWidget(r, 0, col_cb)
        self.rules_table.setCellWidget(r, 1, rel_cb)
        self.rules_table.setItem(r, 2, QTableWidgetItem(condition or ""))

        btn_x = QToolButton()
        btn_x.setText("x")

        def remove_row() -> None:
            row = self.rules_table.indexAt(btn_x.pos()).row()
            if row >= 0:
                self.rules_table.removeRow(row)
                self._refresh_deprecated_rule_warning()

        btn_x.clicked.connect(remove_row)
        self.rules_table.setCellWidget(r, 3, btn_x)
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
            if str(col_w.currentText() or "").strip().upper() in self.DEPRECATED_RULE_COLUMNS:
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

    def _validate_and_collect_rules(self) -> List[Dict[str, str]] | None:
        out: List[Dict[str, str]] = []
        for r in range(self.rules_table.rowCount()):
            col_w = self.rules_table.cellWidget(r, 0)
            rel_w = self.rules_table.cellWidget(r, 1)
            col = col_w.currentText().strip() if isinstance(col_w, QComboBox) else ""
            rel = rel_w.currentText().strip() if isinstance(rel_w, QComboBox) else ""
            cond_it = self.rules_table.item(r, 2)
            cond = (cond_it.text() if cond_it else "").strip()
            if (
                isinstance(col_w, QComboBox)
                and col in self.DEPRECATED_RULE_COLUMNS
                and not bool(col_w.property("existing_deprecated_rule"))
            ):
                QMessageBox.warning(
                    self,
                    "Save",
                    "PRODUCT_TAXONOMY_NODE_ID is deprecated. Use PRODUCT_CATEGORY_ID instead for new rules.",
                )
                return None

            row_no = r + 1
            rule_payload, missing = self._rule_payload_from_values(column=col, relation=rel, condition=cond)
            if rule_payload is None:
                QMessageBox.warning(self, "Save", f"Rule {row_no}: {missing} is required.")
                return None

            out.append(rule_payload)

        return out

    def _on_save(self) -> None:
        if self.db is None:
            QMessageBox.warning(self, "Save", "Collection saving requires the local database.")
            return
        title = (self.title_edit.text() or "").strip()
        if not title:
            QMessageBox.warning(self, "Save", "Title is required.")
            return

        handle = (self.handle_edit.text() or "").strip() or None
        description_html = self.desc_edit.toPlainText() or ""

        is_smart = self.type_combo.currentText() == "SMART"
        rules = self._validate_and_collect_rules()
        if rules is None:
            return

        rule_set: Optional[Dict[str, Any]] = None
        if is_smart:
            if not rules:
                QMessageBox.warning(self, "Save", "Smart collections require at least one rule.")
                return
            rule_set = {
                "appliedDisjunctively": bool(self.chk_any.isChecked()),
                "rules": rules,
            }

        try:
            if self.mode == "create":
                created = self.db.create_local_collection_draft(
                    title=title,
                    handle=handle,
                    description_html=description_html,
                    rule_set=rule_set,
                    collection_type="SMART" if is_smart else "MANUAL",
                    sync_state="pending",
                )
                self.saved_collection_gid = str(created.get("shopify_gid") or "").strip()
            else:
                if not self.collection_gid:
                    QMessageBox.warning(self, "Save", "Collection ID is missing.")
                    return
                record = self.db.get_collection_by_gid(self.collection_gid) or {}
                collection_id = int(record.get("id") or 0)
                if collection_id <= 0:
                    QMessageBox.warning(self, "Save", "Collection is not available in the local database.")
                    return

                payloads = {
                    "title": title,
                    "handle": handle,
                    "description_html": description_html,
                    "rule_set_json": json.dumps(rule_set, ensure_ascii=False) if rule_set else None,
                }
                changed = False
                for column, value in payloads.items():
                    current = record.get(column)
                    if current != value:
                        self.db.update_collection_cell(collection_id, column, value)
                        changed = True
                if changed:
                    self.db.mark_items_pending("collections", [self.collection_gid])
                self.saved_collection_gid = self.collection_gid
        except Exception as e:
            QMessageBox.critical(self, "Save failed", str(e))
            return

        self.accept()
