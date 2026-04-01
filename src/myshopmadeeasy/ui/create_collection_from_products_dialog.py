from __future__ import annotations

from itertools import combinations
from typing import Any, Dict, List, Optional, Sequence

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.filter_builder import FilterClause

class CreateCollectionFromProductsDialog(QDialog):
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
        *,
        db: ProductDatabase,
        selected_product_gids: Sequence[str] | None,
        visible_product_gids: Sequence[str] | None,
        effective_filters: Sequence[FilterClause] | None,
        opened_focus_entries: Sequence[Dict[str, Any]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.created_collection_gid: Optional[str] = None
        self.created_collection_type: str = "MANUAL"
        self._submitting = False

        self._selected_product_gids = self._normalize_gids(selected_product_gids)
        self._visible_product_gids = self._normalize_gids(visible_product_gids)
        self._effective_filters = [
            clause for clause in (effective_filters or [])
            if isinstance(clause, FilterClause)
        ]
        self._opened_focus_entries = [
            dict(entry or {})
            for entry in (opened_focus_entries or [])
            if isinstance(entry, dict)
        ]
        self._all_product_rows = self._load_product_rows()
        self._row_by_gid = {
            str(row.get("shopify_gid") or "").strip(): row
            for row in self._all_product_rows
            if str(row.get("shopify_gid") or "").strip()
        }
        self._gid_by_product_id = {
            int(row.get("id") or 0): str(row.get("shopify_gid") or "").strip()
            for row in self._all_product_rows
            if int(row.get("id") or 0) > 0 and str(row.get("shopify_gid") or "").strip()
        }
        self._category_gids_by_name: Dict[str, set[str]] = {}
        self._category_name_by_gid: Dict[str, str] = {}
        for row in self._all_product_rows:
            category_name = str(row.get("category") or "").strip()
            category_gid = str(row.get("category_gid") or "").strip()
            if category_name and category_gid:
                self._category_gids_by_name.setdefault(category_name.casefold(), set()).add(category_gid)
                self._category_name_by_gid[category_gid] = category_name
        self._current_smart_rule_set: Dict[str, Any] | None = None
        self._current_smart_rule_set_exact = False
        self._smart_rules_initialized = False
        self._last_unconvertible_filter_columns: List[str] = []

        self.setWindowTitle("Make collection")
        self.resize(860, 620)

        outer = QVBoxLayout(self)
        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(10)
        outer.addLayout(form)

        row = 0
        form.addWidget(QLabel("Title"), row, 0)
        self.title_edit = QLineEdit(self)
        form.addWidget(self.title_edit, row, 1)

        row += 1
        form.addWidget(QLabel("Handle"), row, 0)
        self.handle_edit = QLineEdit(self)
        self.handle_edit.setPlaceholderText("optional")
        form.addWidget(self.handle_edit, row, 1)

        row += 1
        form.addWidget(QLabel("Products"), row, 0)
        source_host = QWidget(self)
        source_layout = QVBoxLayout(source_host)
        source_layout.setContentsMargins(0, 0, 0, 0)
        source_layout.setSpacing(6)
        self.selected_radio = QRadioButton(source_host)
        self.all_radio = QRadioButton(source_host)
        source_layout.addWidget(self.selected_radio)
        source_layout.addWidget(self.all_radio)
        form.addWidget(source_host, row, 1)

        row += 1
        form.addWidget(QLabel("Collection type"), row, 0)
        type_host = QWidget(self)
        type_layout = QVBoxLayout(type_host)
        type_layout.setContentsMargins(0, 0, 0, 0)
        type_layout.setSpacing(4)
        self.type_combo = QComboBox(type_host)
        self.smart_hint = QLabel(type_host)
        self.smart_hint.setWordWrap(True)
        self.smart_hint.setStyleSheet("color: #6f5d49; font-size: 12px;")
        type_layout.addWidget(self.type_combo)
        type_layout.addWidget(self.smart_hint)
        self.smart_preview_label = QLabel(type_host)
        self.smart_preview_label.setWordWrap(True)
        self.smart_preview_label.setStyleSheet("color: #64748b; font-size: 12px;")
        type_layout.addWidget(self.smart_preview_label)
        form.addWidget(type_host, row, 1)

        row += 1
        form.addWidget(QLabel("Smart rules"), row, 0)
        smart_host = QWidget(self)
        smart_layout = QVBoxLayout(smart_host)
        smart_layout.setContentsMargins(0, 0, 0, 0)
        smart_layout.setSpacing(6)
        self.chk_any = QCheckBox("Match ANY rule (otherwise ALL)", smart_host)
        smart_layout.addWidget(self.chk_any)
        self.rules_table = QTableWidget(0, 4, smart_host)
        self.rules_table.setHorizontalHeaderLabels(["Column", "Relation", "Condition", ""])
        self.rules_table.setToolTip(
            "For PRODUCT_METAFIELD_DEFINITION and VARIANT_METAFIELD_DEFINITION, use "
            "'namespace.key :: value' in the condition field."
        )
        hdr = self.rules_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        smart_layout.addWidget(self.rules_table)
        self.rules_warning_label = QLabel(smart_host)
        self.rules_warning_label.setWordWrap(True)
        self.rules_warning_label.setStyleSheet("color: #b45309; font-size: 12px;")
        self.rules_warning_label.hide()
        smart_layout.addWidget(self.rules_warning_label)
        rule_btns = QHBoxLayout()
        self.btn_add_rule = QPushButton("Add rule", smart_host)
        self.btn_remove_rule = QPushButton("Remove selected", smart_host)
        rule_btns.addWidget(self.btn_add_rule)
        rule_btns.addWidget(self.btn_remove_rule)
        rule_btns.addStretch(1)
        smart_layout.addLayout(rule_btns)
        form.addWidget(smart_host, row, 1)

        row += 1
        form.addWidget(QLabel("Image"), row, 0)
        image_row = QHBoxLayout()
        self.image_path_edit = QLineEdit(self)
        self.image_path_edit.setPlaceholderText("optional")
        self.btn_browse_image = QPushButton("Browse…", self)
        self.btn_clear_image = QPushButton("Clear", self)
        image_row.addWidget(self.image_path_edit, 1)
        image_row.addWidget(self.btn_browse_image)
        image_row.addWidget(self.btn_clear_image)
        form.addLayout(image_row, row, 1)

        outer.addWidget(QLabel("Collection metafields"))
        self.metafields_table = QTableWidget(0, 5, self)
        self.metafields_table.setHorizontalHeaderLabels(
            ["Namespace", "Key", "Type", "Value", ""]
        )
        hdr = self.metafields_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        outer.addWidget(self.metafields_table, 1)

        meta_btns = QHBoxLayout()
        self.btn_add_metafield = QPushButton("Add metafield", self)
        meta_btns.addWidget(self.btn_add_metafield)
        meta_btns.addStretch(1)
        outer.addLayout(meta_btns)

        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_cancel = QPushButton("Cancel", self)
        self.btn_create = QPushButton("Make collection", self)
        footer.addWidget(self.btn_cancel)
        footer.addWidget(self.btn_create)
        outer.addLayout(footer)

        self.btn_cancel.clicked.connect(self.reject)
        self.btn_create.clicked.connect(self._on_create)
        self.btn_browse_image.clicked.connect(self._browse_image)
        self.btn_clear_image.clicked.connect(self.image_path_edit.clear)
        self.btn_add_metafield.clicked.connect(self._add_metafield_row)
        self.selected_radio.toggled.connect(self._update_collection_mode_options)
        self.all_radio.toggled.connect(self._update_collection_mode_options)
        self.type_combo.currentTextChanged.connect(self._sync_collection_type_ui)
        self.type_combo.currentTextChanged.connect(lambda *_: self._refresh_smart_rule_preview())
        self.btn_add_rule.clicked.connect(self._add_rule_row)
        self.btn_remove_rule.clicked.connect(self._remove_selected_rule)
        self.chk_any.toggled.connect(lambda *_: self._refresh_smart_rule_preview())
        self.rules_table.itemChanged.connect(lambda *_: self._refresh_smart_rule_preview())

        self._sync_source_labels()
        if self._selected_product_gids:
            self.selected_radio.setChecked(True)
        else:
            self.all_radio.setChecked(True)
        self._update_collection_mode_options()
        self._sync_collection_type_ui()

    @staticmethod
    def _normalize_gids(values: Sequence[str] | None) -> List[str]:
        out: List[str] = []
        seen: set[str] = set()
        for raw in values or []:
            gid = str(raw or "").strip()
            if not gid or gid in seen:
                continue
            seen.add(gid)
            out.append(gid)
        return out

    def _sync_source_labels(self) -> None:
        selected_count = len(self._selected_product_gids)
        visible_count = len(self._visible_product_gids)
        self.selected_radio.setText(f"Selected products ({selected_count})")
        self.all_radio.setText(f"All products in current view ({visible_count})")
        self.selected_radio.setEnabled(selected_count > 0)

    def _browse_image(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Choose collection image",
            "",
            "Images (*.png *.jpg *.jpeg *.webp)",
        )
        if path:
            self.image_path_edit.setText(path)

    def _add_metafield_row(
        self,
        *,
        namespace: str = "",
        key: str = "",
        mtype: str = "single_line_text_field",
        value: str = "",
    ) -> None:
        row = self.metafields_table.rowCount()
        self.metafields_table.insertRow(row)
        self.metafields_table.setItem(row, 0, QTableWidgetItem(namespace))
        self.metafields_table.setItem(row, 1, QTableWidgetItem(key))

        type_combo = QComboBox(self.metafields_table)
        type_combo.addItems(
            [
                "single_line_text_field",
                "multi_line_text_field",
                "number_integer",
                "number_decimal",
                "boolean",
                "url",
            ]
        )
        if mtype:
            idx = type_combo.findText(mtype)
            if idx >= 0:
                type_combo.setCurrentIndex(idx)
        self.metafields_table.setCellWidget(row, 2, type_combo)
        self.metafields_table.setItem(row, 3, QTableWidgetItem(value))

        btn_remove = QToolButton(self.metafields_table)
        btn_remove.setText("x")
        btn_remove.clicked.connect(lambda: self._remove_metafield_row(btn_remove))
        self.metafields_table.setCellWidget(row, 4, btn_remove)

    def _remove_metafield_row(self, btn: QToolButton) -> None:
        row = self.metafields_table.indexAt(btn.pos()).row()
        if row >= 0:
            self.metafields_table.removeRow(row)

    def _target_product_gids(self) -> List[str]:
        if self.selected_radio.isChecked() and self._selected_product_gids:
            return list(self._selected_product_gids)
        return list(self._visible_product_gids)

    def _load_product_rows(self) -> List[Dict[str, Any]]:
        try:
            rows = self.db.conn.execute(
                """
                SELECT
                    id,
                    shopify_gid,
                    title,
                    vendor,
                    product_type,
                    category,
                    category_gid,
                    tags,
                    total_inventory
                FROM products
                WHERE COALESCE(shopify_gid, '') <> ''
                """
            ).fetchall()
        except Exception:
            return []
        return [dict(row) for row in rows]

    def _matching_gid_set(self, clauses: Sequence[FilterClause]) -> set[str]:
        target: set[str] = set()
        valid_clauses = [clause for clause in clauses if isinstance(clause, FilterClause)]
        if not valid_clauses:
            return target
        for row in self._all_product_rows:
            try:
                if all(clause.matches(row) for clause in valid_clauses):
                    gid = str(row.get("shopify_gid") or "").strip()
                    if gid:
                        target.add(gid)
            except Exception:
                continue
        return target

    def _matching_gid_set_for_rule_set(self, rule_set: Dict[str, Any] | None) -> set[str]:
        if self.db is None:
            return set()
        try:
            product_ids = self.db.get_product_ids_matching_rule_set(rule_set)
        except Exception:
            return set()
        return {
            gid
            for product_id in product_ids
            for gid in [self._gid_by_product_id.get(int(product_id or 0), "").strip()]
            if gid
        }

    def _rule_for_clause(self, clause: FilterClause) -> Dict[str, str] | None:
        column = str(clause.column or "").strip()
        op = str(clause.op or "").strip()
        value = str(clause.value or "").strip()
        if not column or not op:
            return None

        if column == "tags":
            if op in {"csv_contains", "="} and value:
                return {"column": "TAG", "relation": "EQUALS", "condition": value}
            if op in {"csv_not_contains", "!="} and value:
                return {"column": "TAG", "relation": "NOT_EQUALS", "condition": value}
            return None

        if column == "category":
            category_gid = self._category_gid_for_filter_value(value)
            if op == "=" and category_gid:
                return {
                    "column": "PRODUCT_CATEGORY_ID",
                    "relation": "EQUALS",
                    "condition": category_gid,
                }
            if op == "!=" and category_gid:
                return {
                    "column": "PRODUCT_CATEGORY_ID",
                    "relation": "NOT_EQUALS",
                    "condition": category_gid,
                }
            return None

        mapping = {
            "title": "TITLE",
            "vendor": "VENDOR",
            "product_type": "TYPE",
            "price": "VARIANT_PRICE",
            "compare_at_price": "VARIANT_COMPARE_AT_PRICE",
            "total_inventory": "VARIANT_INVENTORY",
        }
        rule_column = mapping.get(column)
        if not rule_column:
            return None

        relation_map = {
            "contains": "CONTAINS",
            "=": "EQUALS",
            "!=": "NOT_EQUALS",
            "starts": "STARTS_WITH",
            "ends": "ENDS_WITH",
            ">": "GREATER_THAN",
            "<": "LESS_THAN",
        }
        relation = relation_map.get(op)
        if relation and value:
            return {"column": rule_column, "relation": relation, "condition": value}

        if rule_column == "VARIANT_INVENTORY":
            try:
                numeric_value = int(float(value))
            except Exception:
                return None
            if op == ">=":
                return {
                    "column": rule_column,
                    "relation": "GREATER_THAN",
                    "condition": str(numeric_value - 1),
                }
            if op == "<=":
                return {
                    "column": rule_column,
                    "relation": "LESS_THAN",
                    "condition": str(numeric_value + 1),
                }
        return None

    @staticmethod
    def _rule_signature(rule: Dict[str, Any]) -> tuple[str, ...]:
        return (
            str(rule.get("column") or "").strip().upper(),
            str(rule.get("relation") or "").strip().upper(),
            str(rule.get("condition") or "").strip(),
            str(rule.get("metafield_namespace") or "").strip().lower(),
            str(rule.get("metafield_key") or "").strip(),
        )

    def _rule_for_opened_focus_entry(self, entry: Dict[str, Any]) -> Dict[str, Any] | None:
        mode = str(entry.get("mode") or "").strip().lower()
        clause = entry.get("clause")
        if mode == "product_category_id":
            category_gid = str(entry.get("category_gid") or "").strip()
            if category_gid:
                return {
                    "column": "PRODUCT_CATEGORY_ID",
                    "relation": "EQUALS",
                    "condition": category_gid,
                }
            return None
        if mode == "product_category_id_with_descendants":
            category_gid = str(entry.get("category_gid") or "").strip()
            if category_gid:
                return {
                    "column": "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS",
                    "relation": "EQUALS",
                    "condition": category_gid,
                }
            return None
        if mode == "product_title_search":
            value = ""
            if isinstance(clause, dict):
                value = str(clause.get("value") or "").strip()
            if not value:
                value = str(entry.get("value") or "").strip()
            if value:
                return {
                    "column": "TITLE",
                    "relation": "CONTAINS",
                    "condition": value,
                }
            return None
        if mode == "variant_title_search":
            value = ""
            if isinstance(clause, dict):
                value = str(clause.get("value") or "").strip()
            if not value:
                value = str(entry.get("value") or "").strip()
            if value:
                return {
                    "column": "VARIANT_TITLE",
                    "relation": "CONTAINS",
                    "condition": value,
                }
            return None
        if mode in {"product_metafield_definition", "variant_metafield_definition"}:
            namespace = str(entry.get("namespace") or "").strip().lower()
            key = str(entry.get("key") or "").strip()
            relation = str(entry.get("relation") or "").strip().upper()
            condition_text = str(entry.get("condition_text") or "").strip()
            if not namespace or not key or not relation:
                return None
            return {
                "column": (
                    "PRODUCT_METAFIELD_DEFINITION"
                    if mode == "product_metafield_definition"
                    else "VARIANT_METAFIELD_DEFINITION"
                ),
                "relation": relation,
                "condition": condition_text,
                "metafield_namespace": namespace,
                "metafield_key": key,
            }
        if mode == "variant_inventory_rule":
            relation = str(entry.get("relation") or "").strip().upper()
            condition_text = str(entry.get("condition_text") or "").strip()
            if relation and condition_text:
                return {
                    "column": "VARIANT_INVENTORY",
                    "relation": relation,
                    "condition": condition_text,
                }
            return None
        if mode == "variant_weight_rule":
            relation = str(entry.get("relation") or "").strip().upper()
            condition_text = str(entry.get("condition_text") or "").strip()
            if relation and condition_text:
                return {
                    "column": "VARIANT_WEIGHT",
                    "relation": relation,
                    "condition": condition_text,
                }
            return None
        if mode == "price_reduced_rule":
            relation = str(entry.get("relation") or "").strip().upper()
            if relation in {"IS_SET", "IS_NOT_SET"}:
                return {
                    "column": "IS_PRICE_REDUCED",
                    "relation": relation,
                    "condition": "",
                }
            return None
        return None

    def _category_gid_for_filter_value(self, value: str) -> str:
        raw_value = str(value or "").strip()
        if not raw_value:
            return ""
        if raw_value.startswith("gid://shopify/TaxonomyCategory/"):
            return raw_value
        matches = self._category_gids_by_name.get(raw_value.casefold()) or set()
        if len(matches) == 1:
            return next(iter(matches))
        return ""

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
        if not column_name or not relation_name:
            return None, "column and relation"
        if relation_name not in {"IS_SET", "IS_NOT_SET"} and not condition_text:
            return None, "condition"

        if column_name in {"PRODUCT_CATEGORY_ID", "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS", "PRODUCT_TAXONOMY_NODE_ID"}:
            normalized_condition = self._parse_category_rule_condition(condition_text)
            if normalized_condition and not normalized_condition.startswith("gid://shopify/TaxonomyCategory/"):
                resolved_gid = self._category_gid_for_filter_value(normalized_condition)
                if resolved_gid:
                    normalized_condition = resolved_gid
            if relation_name not in {"IS_SET", "IS_NOT_SET"} and not normalized_condition:
                return None, "condition"
            return {
                "column": column_name,
                "relation": relation_name,
                "condition": normalized_condition,
            }, None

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

    def _resolve_rule_set_for_shopify(self, client: Any, rule_set: Dict[str, Any] | None) -> Dict[str, Any] | None:
        _ = client
        payload = dict(rule_set or {})
        rules_in = [rule for rule in (payload.get("rules") or []) if isinstance(rule, dict)]
        if not rules_in:
            return None
        return {
            "appliedDisjunctively": bool(payload.get("appliedDisjunctively")),
            "rules": rules_in,
        }

    @staticmethod
    def _single_category_gid_from_target_rows(
        target_rows: Sequence[Dict[str, Any]],
        filter_value: str,
    ) -> str:
        raw_value = str(filter_value or "").strip()
        if not raw_value:
            return ""
        category_pairs = {
            (
                str(row.get("category_gid") or "").strip(),
                str(row.get("category") or "").strip(),
            )
            for row in target_rows
            if str(row.get("category_gid") or "").strip()
        }
        if len(category_pairs) != 1:
            return ""
        category_gid, category_name = next(iter(category_pairs))
        if raw_value.startswith("gid://shopify/TaxonomyCategory/"):
            return category_gid if raw_value == category_gid else ""
        if category_name and category_name.casefold() == raw_value.casefold():
            return category_gid
        return ""

    def _build_common_candidate_clauses(
        self, target_rows: Sequence[Dict[str, Any]]
    ) -> List[tuple[FilterClause, Dict[str, str]]]:
        candidates: List[tuple[FilterClause, Dict[str, str]]] = []
        seen: set[tuple[str, str, str]] = set()

        def add_clause(clause: FilterClause) -> None:
            rule = self._rule_for_clause(clause)
            key = (str(clause.column), str(clause.op), str(clause.value))
            if rule is None or key in seen:
                return
            seen.add(key)
            candidates.append((clause, rule))

        vendors = {str(row.get("vendor") or "").strip() for row in target_rows if str(row.get("vendor") or "").strip()}
        if len(vendors) == 1:
            add_clause(FilterClause(column="vendor", op="=", value=next(iter(vendors))))

        product_types = {
            str(row.get("product_type") or "").strip()
            for row in target_rows
            if str(row.get("product_type") or "").strip()
        }
        if len(product_types) == 1:
            add_clause(FilterClause(column="product_type", op="=", value=next(iter(product_types))))

        category_pairs = {
            (
                str(row.get("category_gid") or "").strip(),
                str(row.get("category") or "").strip(),
            )
            for row in target_rows
            if str(row.get("category_gid") or "").strip() and str(row.get("category") or "").strip()
        }
        if len(category_pairs) == 1:
            _category_gid, category_name = next(iter(category_pairs))
            add_clause(FilterClause(column="category", op="=", value=category_name))

        titles = {str(row.get("title") or "").strip() for row in target_rows if str(row.get("title") or "").strip()}
        if len(titles) == 1:
            add_clause(FilterClause(column="title", op="=", value=next(iter(titles))))

        tag_sets = []
        for row in target_rows:
            tags = {
                part.strip()
                for part in str(row.get("tags") or "").split(",")
                if part.strip()
            }
            tag_sets.append(tags)
        common_tags = set.intersection(*tag_sets) if tag_sets else set()
        for tag in sorted(common_tags)[:5]:
            add_clause(FilterClause(column="tags", op="csv_contains", value=tag))

        return candidates

    def _clear_rule_rows(self) -> None:
        while self.rules_table.rowCount():
            self.rules_table.removeRow(0)

    def _set_smart_rule_rows(self, rule_set: Dict[str, Any] | None) -> None:
        self._clear_rule_rows()
        payload = dict(rule_set or {})
        self.chk_any.setChecked(bool(payload.get("appliedDisjunctively")))
        for rule in (payload.get("rules") or []):
            if isinstance(rule, dict):
                self._add_rule_row(
                    column=str(rule.get("column") or "TITLE"),
                    relation=str(rule.get("relation") or "EQUALS"),
                    condition=self._display_condition_for_rule(rule),
                )

    def _allowed_relations_for_column(self, column: str) -> list[str]:
        column_name = str(column or "").strip().upper()
        if column_name in {
            "TAG",
            "PRODUCT_CATEGORY_ID",
            "PRODUCT_CATEGORY_ID_WITH_DESCENDANTS",
            "PRODUCT_TAXONOMY_NODE_ID",
        }:
            return ["EQUALS", "NOT_EQUALS"]
        if column_name == "IS_PRICE_REDUCED":
            return ["IS_SET", "IS_NOT_SET"]
        if column_name in {"VARIANT_PRICE", "VARIANT_COMPARE_AT_PRICE", "VARIANT_WEIGHT"}:
            return ["EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN"]
        if column_name == "VARIANT_INVENTORY":
            return ["EQUALS", "GREATER_THAN", "LESS_THAN"]
        return list(self.RULE_RELATIONS)

    def _add_rule_row(self, *, column: str = "TITLE", relation: str = "EQUALS", condition: str = "") -> None:
        row = self.rules_table.rowCount()
        self.rules_table.insertRow(row)

        col_cb = QComboBox(self.rules_table)
        selectable_columns = [name for name in self.RULE_COLUMNS if name not in self.DEPRECATED_RULE_COLUMNS]
        col_cb.addItems(selectable_columns)
        is_existing_deprecated = column in self.DEPRECATED_RULE_COLUMNS
        if is_existing_deprecated:
            col_cb.insertItem(0, column)
        if column in self.RULE_COLUMNS:
            col_cb.setCurrentText(column)
        col_cb.setProperty("existing_deprecated_rule", is_existing_deprecated)

        rel_cb = QComboBox(self.rules_table)

        def sync_relations(col_name: str, desired: str | None = None) -> None:
            allowed = self._allowed_relations_for_column(col_name)
            rel_cb.blockSignals(True)
            rel_cb.clear()
            rel_cb.addItems(allowed)
            wanted = str(desired or "").strip().upper()
            if wanted in allowed:
                rel_cb.setCurrentText(wanted)
            else:
                rel_cb.setCurrentIndex(0)
            rel_cb.blockSignals(False)

        sync_relations(column, relation)
        col_cb.currentTextChanged.connect(lambda new_col: sync_relations(new_col, rel_cb.currentText()))
        col_cb.currentTextChanged.connect(lambda *_: self._refresh_deprecated_rule_warning())

        self.rules_table.setCellWidget(row, 0, col_cb)
        self.rules_table.setCellWidget(row, 1, rel_cb)
        self.rules_table.setItem(row, 2, QTableWidgetItem(condition or ""))

        btn_remove = QToolButton(self.rules_table)
        btn_remove.setText("x")

        def remove_row() -> None:
            target_row = self.rules_table.indexAt(btn_remove.pos()).row()
            if target_row >= 0:
                self.rules_table.removeRow(target_row)
                self._refresh_deprecated_rule_warning()

        btn_remove.clicked.connect(remove_row)
        self.rules_table.setCellWidget(row, 3, btn_remove)
        self._refresh_deprecated_rule_warning()

    def _remove_selected_rule(self) -> None:
        row = self.rules_table.currentRow()
        if row >= 0:
            self.rules_table.removeRow(row)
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
        rules: List[Dict[str, str]] = []
        for row in range(self.rules_table.rowCount()):
            col_w = self.rules_table.cellWidget(row, 0)
            rel_w = self.rules_table.cellWidget(row, 1)
            cond_item = self.rules_table.item(row, 2)
            column = col_w.currentText().strip() if isinstance(col_w, QComboBox) else ""
            relation = rel_w.currentText().strip() if isinstance(rel_w, QComboBox) else ""
            condition = (cond_item.text() if cond_item else "").strip()
            if (
                isinstance(col_w, QComboBox)
                and column in self.DEPRECATED_RULE_COLUMNS
                and not bool(col_w.property("existing_deprecated_rule"))
            ):
                QMessageBox.warning(
                    self,
                    "Make collection",
                    "PRODUCT_TAXONOMY_NODE_ID is deprecated. Use PRODUCT_CATEGORY_ID instead for new rules.",
                )
                return None
            rule_payload, missing = self._rule_payload_from_values(
                column=column,
                relation=relation,
                condition=condition,
            )
            if rule_payload is None:
                QMessageBox.warning(
                    self,
                    "Make collection",
                    f"Smart rule {row + 1} requires {missing}.",
                )
                return None
            rules.append(rule_payload)
        return rules

    def _sync_collection_type_ui(self) -> None:
        is_smart = str(self.type_combo.currentData() or "MANUAL").strip().upper() == "SMART"
        self.chk_any.setEnabled(is_smart)
        self.rules_table.setEnabled(is_smart)
        self.btn_add_rule.setEnabled(is_smart)
        self.btn_remove_rule.setEnabled(is_smart)
        self.smart_preview_label.setVisible(is_smart)

    def _current_rule_set_from_ui(self) -> Dict[str, Any] | None:
        rules: List[Dict[str, str]] = []
        for row in range(self.rules_table.rowCount()):
            col_w = self.rules_table.cellWidget(row, 0)
            rel_w = self.rules_table.cellWidget(row, 1)
            cond_item = self.rules_table.item(row, 2)
            column = col_w.currentText().strip() if isinstance(col_w, QComboBox) else ""
            relation = rel_w.currentText().strip() if isinstance(rel_w, QComboBox) else ""
            condition = (cond_item.text() if cond_item else "").strip()
            rule_payload, _missing = self._rule_payload_from_values(
                column=column,
                relation=relation,
                condition=condition,
            )
            if rule_payload is None:
                return None
            rules.append(rule_payload)
        if not rules:
            return None
        return {
            "appliedDisjunctively": bool(self.chk_any.isChecked()),
            "rules": rules,
        }

    def _refresh_smart_rule_preview(self) -> None:
        is_smart = str(self.type_combo.currentData() or "MANUAL").strip().upper() == "SMART"
        if not is_smart:
            self.smart_preview_label.clear()
            return
        rule_set = self._current_rule_set_from_ui()
        if rule_set is None:
            self.smart_preview_label.setText("Local preview appears when all smart rules are complete.")
            return
        target_set = {str(gid or "").strip() for gid in self._target_product_gids() if str(gid or "").strip()}
        matched_set = self._matching_gid_set_for_rule_set(rule_set)
        if not matched_set:
            self.smart_preview_label.setText("Local preview: 0 products would match these rules.")
            return
        matched_count = len(matched_set)
        target_count = len(target_set)
        extra_count = len(matched_set - target_set)
        missing_count = len(target_set - matched_set)
        if matched_set == target_set:
            self.smart_preview_label.setText(
                f"Local preview: exact match, {matched_count} products."
            )
            return
        parts = [f"Local preview: {matched_count} products."]
        if extra_count > 0:
            parts.append(f"{extra_count} extra")
        if missing_count > 0:
            parts.append(f"{missing_count} missing from current target ({target_count})")
        self.smart_preview_label.setText(" ".join(parts))

    def _infer_smart_rule_set(self, target_gids: Sequence[str]) -> tuple[Dict[str, Any] | None, bool]:
        target_set = {str(gid or "").strip() for gid in target_gids if str(gid or "").strip()}
        self._last_unconvertible_filter_columns = []
        if not target_set:
            return None, False

        target_rows = [self._row_by_gid[gid] for gid in target_set if gid in self._row_by_gid]
        if len(target_rows) != len(target_set):
            target_rows = []

        converted_effective_rules = []
        unconvertible_columns: List[str] = []
        if self._effective_filters:
            for clause in self._effective_filters:
                rule = self._rule_for_clause(clause)
                if (
                    rule is None
                    and str(getattr(clause, "column", "") or "").strip() == "category"
                    and target_rows
                ):
                    fallback_category_gid = self._single_category_gid_from_target_rows(target_rows, clause.value)
                    if fallback_category_gid and str(clause.op or "").strip() == "=":
                        rule = {
                            "column": "PRODUCT_CATEGORY_ID",
                            "relation": "EQUALS",
                            "condition": fallback_category_gid,
                        }
                    elif fallback_category_gid and str(clause.op or "").strip() == "!=":
                        rule = {
                            "column": "PRODUCT_CATEGORY_ID",
                            "relation": "NOT_EQUALS",
                            "condition": fallback_category_gid,
                        }
                if rule is None:
                    column_name = str(getattr(clause, "column", "") or "").strip()
                    if column_name and column_name not in unconvertible_columns:
                        unconvertible_columns.append(column_name)
                    continue
                converted_effective_rules.append(rule)
            if not converted_effective_rules:
                self._last_unconvertible_filter_columns = list(unconvertible_columns)

        converted_focus_rules: List[Dict[str, Any]] = []
        unconvertible_focus_modes: List[str] = []
        if self._opened_focus_entries:
            for entry in self._opened_focus_entries:
                rule = self._rule_for_opened_focus_entry(entry)
                if rule is None:
                    mode_name = str(entry.get("mode") or "").strip()
                    if mode_name and mode_name not in unconvertible_focus_modes:
                        unconvertible_focus_modes.append(mode_name)
                    continue
                converted_focus_rules.append(rule)

        combined_rules: List[Dict[str, Any]] = []
        seen_rule_signatures: set[tuple[str, ...]] = set()
        for rule in [*converted_effective_rules, *converted_focus_rules]:
            signature = self._rule_signature(rule)
            if signature in seen_rule_signatures:
                continue
            seen_rule_signatures.add(signature)
            combined_rules.append(rule)

        if combined_rules:
            combined_rule_set = {
                "appliedDisjunctively": False,
                "rules": combined_rules,
            }
            combined_match_set = self._matching_gid_set_for_rule_set(combined_rule_set)
            unsupported_context = [
                *unconvertible_columns,
                *[
                    mode
                    for mode in unconvertible_focus_modes
                    if mode not in unconvertible_columns
                ],
            ]
            self._last_unconvertible_filter_columns = list(unsupported_context)
            if combined_match_set == target_set:
                return combined_rule_set, True
            if target_set.issubset(combined_match_set):
                return combined_rule_set, False
        elif unconvertible_columns or unconvertible_focus_modes:
            self._last_unconvertible_filter_columns = [
                *unconvertible_columns,
                *[
                    mode
                    for mode in unconvertible_focus_modes
                    if mode not in unconvertible_columns
                ],
            ]

        if len(target_rows) != len(target_set):
            return None, False

        candidates = self._build_common_candidate_clauses(target_rows)
        if not candidates:
            return None, False

        for size in range(1, min(3, len(candidates)) + 1):
            for combo in combinations(candidates, size):
                clauses = [clause for clause, _rule in combo]
                if self._matching_gid_set(clauses) != target_set:
                    continue
                return {
                    "appliedDisjunctively": False,
                    "rules": [rule for _clause, rule in combo],
                }, True
        return None, False

    def _update_collection_mode_options(self) -> None:
        target_gids = self._target_product_gids()
        self._current_smart_rule_set, self._current_smart_rule_set_exact = self._infer_smart_rule_set(target_gids)
        current_type = str(self.type_combo.currentData() or "MANUAL").strip().upper()

        self.type_combo.blockSignals(True)
        self.type_combo.clear()
        self.type_combo.addItem("Manual", "MANUAL")
        self.type_combo.addItem("Smart", "SMART")
        if self._current_smart_rule_set is not None:
            rules_count = len(self._current_smart_rule_set.get("rules") or [])
            if current_type == "SMART":
                self.type_combo.setCurrentText("Smart")
            elif self._current_smart_rule_set_exact:
                self.type_combo.setCurrentIndex(1)
            else:
                self.type_combo.setCurrentIndex(0)
            if self._current_smart_rule_set_exact:
                hint = f"Smart collection possible. Suggested rules: {rules_count}."
            else:
                hint = (
                    f"Smart collection is available from the current filters. Suggested rules: {rules_count}. "
                    "It may include more products than the current selection."
                )
            if self._last_unconvertible_filter_columns:
                unsupported = ", ".join(self._last_unconvertible_filter_columns)
                hint += f" Unsupported filters skipped: {unsupported}."
            self.smart_hint.setText(hint)
            if self._current_smart_rule_set is not None and (
                not self._smart_rules_initialized or self.rules_table.rowCount() == 0
            ):
                self._set_smart_rule_rows(self._current_smart_rule_set)
                self._smart_rules_initialized = True
        else:
            if current_type == "SMART":
                self.type_combo.setCurrentText("Smart")
            else:
                self.type_combo.setCurrentIndex(0)
            unsupported = ", ".join(self._last_unconvertible_filter_columns)
            if unsupported:
                self.smart_hint.setText(
                    "No smart rules were inferred automatically. "
                    f"Unsupported current filters: {unsupported}. "
                    "You can still choose Smart and enter rules manually."
                )
            else:
                self.smart_hint.setText(
                    "No smart rules were inferred automatically. You can still choose Smart and enter rules manually."
                )
            if not self._smart_rules_initialized:
                self._set_smart_rule_rows(None)
                self._smart_rules_initialized = True
        self.type_combo.blockSignals(False)
        self._sync_collection_type_ui()
        self._refresh_smart_rule_preview()

    def _collect_metafields(self) -> List[Dict[str, str]] | None:
        rows: List[Dict[str, str]] = []
        for row_idx in range(self.metafields_table.rowCount()):
            namespace_item = self.metafields_table.item(row_idx, 0)
            key_item = self.metafields_table.item(row_idx, 1)
            value_item = self.metafields_table.item(row_idx, 3)
            type_widget = self.metafields_table.cellWidget(row_idx, 2)

            namespace = str(namespace_item.text() if namespace_item else "").strip()
            key = str(key_item.text() if key_item else "").strip()
            value = str(value_item.text() if value_item else "")
            mtype = (
                type_widget.currentText().strip()
                if isinstance(type_widget, QComboBox)
                else "single_line_text_field"
            )

            if not namespace and not key and not value:
                continue
            if not namespace or not key:
                QMessageBox.warning(
                    self,
                    "Metafields",
                    f"Metafield row {row_idx + 1} requires both namespace and key.",
                )
                return None
            rows.append(
                {
                    "namespace": namespace,
                    "key": key,
                    "type": mtype,
                    "value": value,
                }
            )
        return rows

    def _cache_manual_collection_products(
        self,
        collection_gid: str,
        product_gids: Sequence[str],
    ) -> None:
        gids = self._normalize_gids(product_gids)
        if not gids:
            return
        for gid in gids:
            row = self._row_by_gid.get(gid) or {}
            self.db.upsert_collection_product(
                collection_gid,
                gid,
                str(row.get("title") or ""),
                "",
                str(row.get("vendor") or ""),
                str(row.get("product_type") or ""),
                "",
            )
        self.db.mark_collection_sync_complete(collection_gid, len(gids))

    def _apply_local_collection_metafields(
        self,
        collection_gid: str,
        metafields: Sequence[Dict[str, str]],
    ) -> None:
        if not metafields:
            return
        record = self.db.get_collection_by_gid(collection_gid) or {}
        collection_id = int(record.get("id") or 0)
        if collection_id <= 0:
            return
        for item in metafields:
            self.db.upsert_collection_metafield(
                collection_id,
                str(item.get("namespace") or ""),
                str(item.get("key") or ""),
                str(item.get("type") or "single_line_text_field"),
                str(item.get("value") or ""),
            )

    def _on_create(self) -> None:
        if self._submitting:
            return
        title = str(self.title_edit.text() or "").strip()
        if not title:
            QMessageBox.warning(self, "Make collection", "Title is required.")
            return

        target_gids = self._target_product_gids()
        if not target_gids:
            QMessageBox.warning(
                self,
                "Make collection",
                "No Shopify-backed products are available for the chosen source.",
            )
            return

        metafields = self._collect_metafields()
        if metafields is None:
            return

        image_path = str(self.image_path_edit.text() or "").strip()
        handle = str(self.handle_edit.text() or "").strip() or None
        collection_type = str(self.type_combo.currentData() or "MANUAL").strip().upper()
        rule_set = None
        if collection_type == "SMART":
            rules = self._validate_and_collect_rules()
            if rules is None:
                return
            if not rules:
                QMessageBox.warning(self, "Make collection", "Smart collections require at least one rule.")
                return
            rule_set = {
                "appliedDisjunctively": bool(self.chk_any.isChecked()),
                "rules": rules,
            }

        self._submitting = True
        self.btn_create.setEnabled(False)
        self.btn_cancel.setEnabled(False)

        warnings: List[str] = []
        try:
            created = self.db.create_local_collection_draft(
                title=title,
                handle=handle,
                rule_set=rule_set,
                collection_type=collection_type,
                products_count=len(target_gids),
                sync_state="pending",
            )
        except Exception as e:
            self._submitting = False
            self.btn_create.setEnabled(True)
            self.btn_cancel.setEnabled(True)
            QMessageBox.critical(self, "Make collection", str(e))
            return

        new_gid = str(created.get("shopify_gid") or "").strip()
        if not new_gid:
            self._submitting = False
            self.btn_create.setEnabled(True)
            self.btn_cancel.setEnabled(True)
            QMessageBox.critical(self, "Make collection", "Local collection draft creation returned no local collection ID.")
            return

        if collection_type == "MANUAL":
            try:
                self.db.add_collection_membership_ops(new_gid, list(target_gids), "ADD")
            except Exception as e:
                warnings.append(f"Products could not be queued for the manual collection: {e}")

        if image_path:
            warnings.append(
                "Collection image is not uploaded from this dialog anymore; queue the collection first and add the image later from the central collection flow."
            )
        if collection_type == "MANUAL":
            try:
                self._cache_manual_collection_products(new_gid, target_gids)
            except Exception:
                pass
        try:
            self._apply_local_collection_metafields(new_gid, metafields)
        except Exception:
            pass

        self.created_collection_gid = new_gid
        self.created_collection_type = collection_type

        if warnings:
            QMessageBox.warning(
                self,
                "Collection created with warnings",
                "\n\n".join(warnings),
            )
        self.accept()
