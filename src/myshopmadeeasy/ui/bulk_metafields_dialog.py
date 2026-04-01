# src/myshopmadeeasy/ui/bulk_metafields_dialog.py
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from PyQt6.QtCore import QDate, QDateTime, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDateEdit,
    QDateTimeEdit,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QHeaderView,
    QComboBox,
    QSplitter,
    QStackedWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase


SHOPIFY_METAFIELD_TYPES: List[str] = [
    "boolean",
    "color",
    "date",
    "date_time",
    "dimension",
    "id",
    "json",
    "link",
    "money",
    "multi_line_text_field",
    "number_decimal",
    "number_integer",
    "rating",
    "rich_text_field",
    "single_line_text_field",
    "url",
    "volume",
    "weight",
    "article_reference",
    "collection_reference",
    "company_reference",
    "customer_reference",
    "file_reference",
    "metaobject_reference",
    "mixed_reference",
    "page_reference",
    "product_reference",
    "product_taxonomy_value_reference",
    "variant_reference",
    "list.article_reference",
    "list.collection_reference",
    "list.color",
    "list.customer_reference",
    "list.date",
    "list.date_time",
    "list.dimension",
    "list.file_reference",
    "list.id",
    "list.link",
    "list.metaobject_reference",
    "list.mixed_reference",
    "list.number_decimal",
    "list.number_integer",
    "list.page_reference",
    "list.product_reference",
    "list.product_taxonomy_value_reference",
    "list.rating",
    "list.single_line_text_field",
    "list.url",
    "list.variant_reference",
    "list.volume",
    "list.weight",
]

ALLOWED_URL_SCHEMES = {"https", "http", "mailto", "sms", "tel"}
DIMENSION_UNITS = {"in", "ft", "yd", "mm", "cm", "m"}
VOLUME_UNITS = {"ml", "cl", "l", "m3", "us_fl_oz", "us_pt", "us_qt", "us_gal", "imp_fl_oz", "imp_pt", "imp_qt", "imp_gal"}
WEIGHT_UNITS = {"oz", "lb", "g", "kg"}
REFERENCE_PREFIXES = {
    "article_reference": "Article",
    "collection_reference": "Collection",
    "company_reference": "Company",
    "customer_reference": "Customer",
    "page_reference": "Page",
    "product_reference": "Product",
    "product_taxonomy_value_reference": "TaxonomyValue",
    "variant_reference": "ProductVariant",
    "metaobject_reference": "Metaobject",
    "mixed_reference": "Metaobject",
}
TYPE_HELP: Dict[str, str] = {
    "single_line_text_field": "Single line text. Example: Cotton",
    "multi_line_text_field": "Free text with line breaks.",
    "boolean": "Use true or false.",
    "number_integer": "Whole number. Example: 10",
    "number_decimal": "Decimal number. Example: 10.4",
    "color": "Hex color. Example: #FFF123",
    "date": "ISO date. Example: 2022-02-02",
    "date_time": "ISO date-time. Example: 2024-01-01T12:30:00",
    "url": "URL with scheme https, http, mailto, sms, or tel.",
    "json": "Any valid JSON value.",
    "id": "Unique single-line text value.",
    "link": 'JSON object: {"text":"Learn more","url":"https://shopify.com"}',
    "money": 'JSON object: {"amount":"5.99","currency_code":"CAD"}',
    "dimension": 'JSON object: {"value":25.0,"unit":"cm"}',
    "volume": 'JSON object: {"value":20.0,"unit":"ml"}',
    "weight": 'JSON object: {"value":2.5,"unit":"kg"}',
    "rating": 'JSON object: {"value":"3.5","scale_min":"1.0","scale_max":"5.0"}',
    "rich_text_field": 'Rich text JSON root object. Example starts with {"type":"root","children":[...]}',
    "article_reference": "Shopify GID. Example: gid://shopify/Article/1",
    "collection_reference": "Shopify GID. Example: gid://shopify/Collection/1",
    "company_reference": "Shopify GID. Example: gid://shopify/Company/1",
    "customer_reference": "Shopify GID. Example: gid://shopify/Customer/1",
    "file_reference": "Shopify file GID. Example: gid://shopify/MediaImage/123",
    "metaobject_reference": "Metaobject GID. Example: gid://shopify/Metaobject/123",
    "mixed_reference": "Metaobject GID. Example: gid://shopify/Metaobject/123",
    "page_reference": "Shopify GID. Example: gid://shopify/Page/1",
    "product_reference": "Shopify GID. Example: gid://shopify/Product/1",
    "product_taxonomy_value_reference": "TaxonomyValue GID. Example: gid://shopify/TaxonomyValue/1",
    "variant_reference": "Shopify GID. Example: gid://shopify/ProductVariant/1",
}
TYPE_HELP.update({
    "list.single_line_text_field": 'JSON array. Example: ["VIP shipping method","Standard shipping method"]',
    "list.number_integer": 'JSON array. Example: ["10","20","30"]',
    "list.number_decimal": 'JSON array. Example: ["10.4","20.5"]',
    "list.url": 'JSON array. Example: ["https://shopify.com","https://shopify.dev"]',
    "list.product_reference": 'JSON array of Shopify GIDs. Example: ["gid://shopify/Product/1","gid://shopify/Product/2"]',
    "list.variant_reference": 'JSON array of Shopify GIDs. Example: ["gid://shopify/ProductVariant/1","gid://shopify/ProductVariant/2"]',
    "list.collection_reference": 'JSON array of Shopify GIDs. Example: ["gid://shopify/Collection/1","gid://shopify/Collection/2"]',
    "list.article_reference": 'JSON array of Shopify GIDs. Example: ["gid://shopify/Article/1","gid://shopify/Article/2"]',
    "list.customer_reference": 'JSON array of Shopify GIDs. Example: ["gid://shopify/Customer/1","gid://shopify/Customer/2"]',
    "list.file_reference": 'JSON array of Shopify file GIDs.',
    "list.metaobject_reference": 'JSON array of Metaobject GIDs.',
    "list.mixed_reference": 'JSON array of Metaobject GIDs.',
    "list.product_taxonomy_value_reference": 'JSON array of TaxonomyValue GIDs.',
    "list.date": 'JSON array. Example: ["2022-01-01","2022-05-05"]',
    "list.date_time": 'JSON array. Example: ["2024-01-01T12:30:00","2024-05-01T12:30:00"]',
    "list.color": 'JSON array. Example: ["#FFF123","#E6E6FA","#00FF00"]',
    "list.id": 'JSON array. Example: ["1234","5678"]',
    "list.link": 'JSON array. Example: [{"text":"Start","url":"https://shopify.com"}]',
    "list.dimension": 'JSON array. Example: [{"value":25.0,"unit":"cm"}]',
    "list.volume": 'JSON array. Example: [{"value":20.0,"unit":"ml"}]',
    "list.weight": 'JSON array. Example: [{"value":2.5,"unit":"kg"}]',
    "list.rating": 'JSON array. Example: [{"value":"3.5","scale_min":"1.0","scale_max":"5.0"}]',
})

TYPE_EXAMPLES: Dict[str, str] = {
    "single_line_text_field": "VIP shipping method",
    "multi_line_text_field": "Ingredients\nFlour\nWater\nMilk\nEggs",
    "boolean": "true",
    "number_integer": "10",
    "number_decimal": "10.4",
    "color": "#FFF123",
    "date": "2022-02-02",
    "date_time": "2024-01-01T12:30:00",
    "url": "https://www.shopify.com",
    "json": '{"ingredient":"flour","amount":0.3}',
    "id": "1234",
    "link": '{"text":"Learn more","url":"https://shopify.com"}',
    "money": '{"amount":"5.99","currency_code":"CAD"}',
    "dimension": '{"value":25.0,"unit":"cm"}',
    "volume": '{"value":20.0,"unit":"ml"}',
    "weight": '{"value":2.5,"unit":"kg"}',
    "rating": '{"value":"3.5","scale_min":"1.0","scale_max":"5.0"}',
    "rich_text_field": '{"type":"root","children":[{"type":"paragraph","children":[{"type":"text","value":"Bold text.","bold":true}]}]}',
    "article_reference": "gid://shopify/Article/1",
    "collection_reference": "gid://shopify/Collection/1",
    "company_reference": "gid://shopify/Company/1",
    "customer_reference": "gid://shopify/Customer/1",
    "file_reference": "gid://shopify/MediaImage/123",
    "metaobject_reference": "gid://shopify/Metaobject/123",
    "mixed_reference": "gid://shopify/Metaobject/123",
    "page_reference": "gid://shopify/Page/1",
    "product_reference": "gid://shopify/Product/1",
    "product_taxonomy_value_reference": "gid://shopify/TaxonomyValue/1",
    "variant_reference": "gid://shopify/ProductVariant/1",
    "list.single_line_text_field": '["VIP shipping method","Standard shipping method"]',
    "list.number_integer": '["10","20","30"]',
    "list.number_decimal": '["10.4","20.5","30.6"]',
    "list.url": '["https://www.shopify.com","https://www.shopify.dev"]',
    "list.product_reference": '["gid://shopify/Product/1","gid://shopify/Product/2"]',
    "list.variant_reference": '["gid://shopify/ProductVariant/1","gid://shopify/ProductVariant/2"]',
    "list.collection_reference": '["gid://shopify/Collection/1","gid://shopify/Collection/2"]',
    "list.article_reference": '["gid://shopify/Article/1","gid://shopify/Article/2"]',
    "list.customer_reference": '["gid://shopify/Customer/1","gid://shopify/Customer/2"]',
    "list.file_reference": '["gid://shopify/MediaImage/123","gid://shopify/MediaImage/456"]',
    "list.metaobject_reference": '["gid://shopify/Metaobject/123","gid://shopify/Metaobject/456"]',
    "list.mixed_reference": '["gid://shopify/Metaobject/123","gid://shopify/Metaobject/456"]',
    "list.product_taxonomy_value_reference": '["gid://shopify/TaxonomyValue/1","gid://shopify/TaxonomyValue/2"]',
    "list.date": '["2022-01-01","2022-05-05"]',
    "list.date_time": '["2024-01-01T12:30:00","2024-05-01T12:30:00"]',
    "list.color": '["#FFF123","#E6E6FA","#00FF00"]',
    "list.id": '["1234","5678"]',
    "list.link": '[{"text":"Start a business","url":"https://shopify.com"},{"text":"Read the docs","url":"https://shopify.dev/docs"}]',
    "list.dimension": '[{"value":25.0,"unit":"cm"},{"value":35.0,"unit":"cm"}]',
    "list.volume": '[{"value":20.0,"unit":"ml"},{"value":40.0,"unit":"ml"}]',
    "list.weight": '[{"value":2.5,"unit":"kg"},{"value":4.5,"unit":"kg"}]',
    "list.rating": '[{"value":"3.5","scale_min":"1.0","scale_max":"5.0"},{"value":"4.5","scale_min":"1.0","scale_max":"5.0"}]',
}


def _json_dumps_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse_json_value(raw_value: str, *, label: str) -> Any:
    try:
        return json.loads(str(raw_value or "").strip())
    except Exception as exc:
        raise ValueError(f"{label} must be valid JSON.") from exc


def _validate_iso_date(value: str) -> str:
    try:
        date.fromisoformat(value)
    except Exception as exc:
        raise ValueError("Value must be a valid ISO date (YYYY-MM-DD).") from exc
    return value


def _validate_iso_datetime(value: str) -> str:
    probe = value.replace("Z", "+00:00")
    try:
        datetime.fromisoformat(probe)
    except Exception as exc:
        raise ValueError("Value must be a valid ISO date-time.") from exc
    return value


def _validate_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in ALLOWED_URL_SCHEMES:
        raise ValueError("URL must use https, http, mailto, sms, or tel.")
    if parsed.scheme in {"https", "http"} and not parsed.netloc:
        raise ValueError("URL must include a host.")
    if parsed.scheme in {"mailto", "sms", "tel"} and not parsed.path:
        raise ValueError("URL must include a target.")
    return value


def _validate_gid(value: str, *, resource: str | None = None) -> str:
    value_s = str(value or "").strip()
    match = re.match(r"^gid://shopify/([A-Za-z][A-Za-z0-9]*)/([^\s/]+)$", value_s)
    if not match:
        raise ValueError("Value must be a valid Shopify GID.")
    if resource and match.group(1) != resource:
        raise ValueError(f"Value must be a Shopify GID for {resource}.")
    return value_s


def _validate_measurement_object(
    obj: Any,
    *,
    allowed_units: set[str],
    label: str,
) -> Dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be a JSON object.")
    if "value" not in obj or "unit" not in obj:
        raise ValueError(f"{label} must contain 'value' and 'unit'.")
    try:
        value_num = float(obj.get("value"))
    except Exception as exc:
        raise ValueError(f"{label}.value must be numeric.") from exc
    unit = str(obj.get("unit") or "").strip()
    if unit not in allowed_units:
        raise ValueError(f"{label}.unit must be one of: {', '.join(sorted(allowed_units))}.")
    return {"value": value_num, "unit": unit}


def _normalize_scalar_metafield_value(meta_type: str, raw_value: Any) -> Any:
    t = str(meta_type or "").strip()
    if t not in SHOPIFY_METAFIELD_TYPES:
        raise ValueError(f"Unsupported metafield type: {t}")

    if t in {"single_line_text_field", "id"}:
        value = str(raw_value if raw_value is not None else "")
        if "\n" in value or "\r" in value:
            raise ValueError("Value must be a single line.")
        return value
    if t == "multi_line_text_field":
        return str(raw_value if raw_value is not None else "")
    if t == "boolean":
        if isinstance(raw_value, bool):
            return "true" if raw_value else "false"
        value = str(raw_value or "").strip().lower()
        if value in {"true", "1", "yes", "y"}:
            return "true"
        if value in {"false", "0", "no", "n"}:
            return "false"
        raise ValueError("Boolean value must be true or false.")
    if t == "color":
        value = str(raw_value or "").strip()
        if not re.fullmatch(r"#[0-9A-Fa-f]{3}([0-9A-Fa-f]{3})?", value):
            raise ValueError("Color must be a hex color like #FFF123.")
        return value.upper()
    if t == "date":
        return _validate_iso_date(str(raw_value or "").strip())
    if t == "date_time":
        return _validate_iso_datetime(str(raw_value or "").strip())
    if t == "number_integer":
        value = str(raw_value or "").strip()
        try:
            int(value)
        except Exception as exc:
            raise ValueError("Value must be an integer.") from exc
        return value
    if t == "number_decimal":
        value = str(raw_value or "").strip()
        try:
            Decimal(value)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Value must be a decimal number.") from exc
        return value
    if t == "url":
        return _validate_url(str(raw_value or "").strip())
    if t == "json":
        return _parse_json_value(str(raw_value or "").strip(), label="Value")
    if t == "link":
        obj = raw_value if isinstance(raw_value, dict) else _parse_json_value(str(raw_value or "").strip(), label="Value")
        if not isinstance(obj, dict):
            raise ValueError("Link value must be a JSON object.")
        text = str(obj.get("text") or "").strip()
        url = _validate_url(str(obj.get("url") or "").strip())
        if not text:
            raise ValueError("Link value must include 'text'.")
        return {"text": text, "url": url}
    if t == "money":
        obj = raw_value if isinstance(raw_value, dict) else _parse_json_value(str(raw_value or "").strip(), label="Value")
        if not isinstance(obj, dict):
            raise ValueError("Money value must be a JSON object.")
        amount = str(obj.get("amount") or "").strip()
        code = str(obj.get("currency_code") or "").strip().upper()
        try:
            Decimal(amount)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("money.amount must be a decimal string.") from exc
        if not re.fullmatch(r"[A-Z]{3}", code):
            raise ValueError("money.currency_code must be a 3-letter currency code.")
        return {"amount": amount, "currency_code": code}
    if t == "dimension":
        return _validate_measurement_object(raw_value, allowed_units=DIMENSION_UNITS, label="Dimension")
    if t == "volume":
        return _validate_measurement_object(raw_value, allowed_units=VOLUME_UNITS, label="Volume")
    if t == "weight":
        return _validate_measurement_object(raw_value, allowed_units=WEIGHT_UNITS, label="Weight")
    if t == "rating":
        obj = raw_value if isinstance(raw_value, dict) else _parse_json_value(str(raw_value or "").strip(), label="Value")
        if not isinstance(obj, dict):
            raise ValueError("Rating value must be a JSON object.")
        value = str(obj.get("value") or "").strip()
        scale_min = str(obj.get("scale_min") or "").strip()
        scale_max = str(obj.get("scale_max") or "").strip()
        try:
            val_d = Decimal(value)
            min_d = Decimal(scale_min)
            max_d = Decimal(scale_max)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("Rating fields must be decimal strings.") from exc
        if min_d >= max_d:
            raise ValueError("rating.scale_min must be smaller than rating.scale_max.")
        if not (min_d <= val_d <= max_d):
            raise ValueError("rating.value must be between scale_min and scale_max.")
        return {"value": value, "scale_min": scale_min, "scale_max": scale_max}
    if t == "rich_text_field":
        obj = raw_value if isinstance(raw_value, dict) else _parse_json_value(str(raw_value or "").strip(), label="Value")
        if not isinstance(obj, dict):
            raise ValueError("Rich text value must be a JSON object.")
        if str(obj.get("type") or "").strip() != "root":
            raise ValueError("Rich text JSON must have type='root'.")
        children = obj.get("children")
        if not isinstance(children, list):
            raise ValueError("Rich text JSON must have a 'children' array.")
        return obj
    if t == "file_reference":
        return _validate_gid(str(raw_value or "").strip())
    if t in REFERENCE_PREFIXES:
        return _validate_gid(str(raw_value or "").strip(), resource=REFERENCE_PREFIXES[t])
    raise ValueError(f"Unsupported metafield type: {t}")


def normalize_metafield_value(meta_type: str, raw_value: str) -> str:
    t = str(meta_type or "").strip()
    if t.startswith("list."):
        item_type = t.split(".", 1)[1]
        parsed = _parse_json_value(raw_value, label="List value")
        if not isinstance(parsed, list):
            raise ValueError("List metafield values must be a JSON array.")
        normalized_items = [_normalize_scalar_metafield_value(item_type, item) for item in parsed]
        return _json_dumps_compact(normalized_items)

    normalized = _normalize_scalar_metafield_value(t, raw_value)
    if isinstance(normalized, (dict, list)):
        return _json_dumps_compact(normalized)
    return str(normalized)


def _chunks(seq: Sequence[int], size: int) -> Iterable[List[int]]:
    for i in range(0, len(seq), size):
        yield list(seq[i : i + size])


def _norm_key(ns: str, key: str) -> Tuple[str, str]:
    return (str(ns or "").strip(), str(key or "").strip())


def _append_changed_column(changed_cols: str, col: str) -> str:
    cols = [c.strip() for c in (changed_cols or "").split(",") if c.strip()]
    lc = {c.lower() for c in cols}
    if col.lower() not in lc:
        cols.append(col)
    return ",".join(cols)


@dataclass
class UpsertPreview:
    will_insert: int
    will_update: int
    no_change: int


@dataclass
class RemovePreview:
    will_remove: int
    absent: int


class BulkMetafieldsDialog(QDialog):
    """
    DB-first bulk metafields editor.

    Single-pane UI:
    - View existing metafields across selected products, with filtering and actions.
    - Add/Upsert metafield (namespace/key/type/value) across selected products.
    - Remove metafield (namespace/key) across selected products.

    SyncEngine 'Upload changes' pushes to Shopify later.
    """

    def __init__(self, db: ProductDatabase, product_ids: List[int], parent=None) -> None:
        super().__init__(parent)
        self.db = db
        self.product_ids = [int(x) for x in product_ids if x is not None]

        self.setWindowTitle("Manage metafields (add, remove, edit)…")
        self.resize(980, 720)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(4)
        # Header: Selected products label
        outer.addWidget(QLabel(f"Selected products: {len(self.product_ids)}"))

        if not self.product_ids:
            QMessageBox.information(self, "Metafields", "No products selected.")
            return

        # --- Existing section ---
        ex_section = QVBoxLayout()

        ex_top = QHBoxLayout()
        ex_top.addWidget(QLabel("Show metafields in:"))
        self.combo_existing_mode = QComboBox()
        self.combo_existing_mode.addItems(["ALL", "ANY"])
        self.combo_existing_mode.setCurrentText("ANY")
        self.combo_existing_mode.setToolTip(
            "ANY: metafields present on any selected product\n"
            "ALL: metafields present on all selected products"
        )
        ex_top.addWidget(self.combo_existing_mode)

        ex_top.addWidget(QLabel("Filter"))
        self.ex_filter = QLineEdit()
        self.ex_filter.setPlaceholderText("Type to filter by namespace or key…")
        ex_top.addWidget(self.ex_filter, 1)

        self.btn_ex_refresh = QPushButton("Refresh")
        ex_top.addWidget(self.btn_ex_refresh)
        ex_top.addStretch(1)
        ex_section.addLayout(ex_top)

        self.ex_summary = QLabel("Existing: —")
        ex_section.addWidget(self.ex_summary)

        self.ex_table = QTableWidget(0, 6)
        self.ex_table.setHorizontalHeaderLabels([
            "Namespace", "Key", "Type", "Sample value", "#Products", "Mode"
        ])
        self.ex_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.ex_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.ex_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        hdr = self.ex_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.ex_table.setMinimumHeight(220)
        ex_section.addWidget(self.ex_table, 3)

        # Help label (grey)
        ex_help = QLabel(
            "Select a row to remove it across products. Double-click copies namespace/key/type into the fields below."
        )
        ex_help.setStyleSheet("color: #666; font-size: 10px;")
        ex_section.addWidget(ex_help)

        # Actions row
        actions_row = QHBoxLayout()
        self.btn_remove_selected = QPushButton("Remove selected")
        self.btn_remove_selected.setEnabled(False)
        self.btn_copy_to_fields = QPushButton("Copy to fields")
        self.btn_copy_to_fields.setEnabled(False)
        actions_row.addWidget(self.btn_remove_selected)
        actions_row.addWidget(self.btn_copy_to_fields)
        actions_row.addStretch(1)
        ex_section.addLayout(actions_row)

        # --- Action (shared) section ---
        action_section = QVBoxLayout()
        action_section.setContentsMargins(0, 4, 0, 0)
        action_label = QLabel("Action")
        action_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        action_section.addWidget(action_label)
        action_form = QFormLayout()
        self.act_ns = QLineEdit(); self.act_ns.setPlaceholderText("namespace")
        self.act_key = QLineEdit(); self.act_key.setPlaceholderText("key")
        self.act_type = QComboBox()
        self.act_type.setEditable(False)
        for meta_type in SHOPIFY_METAFIELD_TYPES:
            self.act_type.addItem(meta_type, meta_type)
        self.act_type.setCurrentText("single_line_text_field")
        self.value_stack = QStackedWidget()
        self.act_val_line = QLineEdit()
        self.act_val_line.setPlaceholderText("value")
        self.value_stack.addWidget(self.act_val_line)
        self.act_val_text = QPlainTextEdit()
        self.act_val_text.setPlaceholderText("value")
        self.act_val_text.setFixedHeight(90)
        self.value_stack.addWidget(self.act_val_text)
        self.act_val_bool = QCheckBox("True")
        self.value_stack.addWidget(self.act_val_bool)
        self.act_val_date = QDateEdit()
        self.act_val_date.setCalendarPopup(True)
        self.act_val_date.setDisplayFormat("yyyy-MM-dd")
        self.act_val_date.setDate(QDate.currentDate())
        self.value_stack.addWidget(self.act_val_date)
        self.act_val_datetime = QDateTimeEdit()
        self.act_val_datetime.setCalendarPopup(True)
        self.act_val_datetime.setDisplayFormat("yyyy-MM-ddTHH:mm:ss")
        self.act_val_datetime.setDateTime(QDateTime.currentDateTime())
        self.value_stack.addWidget(self.act_val_datetime)
        value_row = QWidget()
        value_row_layout = QHBoxLayout(value_row)
        value_row_layout.setContentsMargins(0, 0, 0, 0)
        value_row_layout.setSpacing(6)
        value_row_layout.addWidget(self.value_stack, 1)
        self.btn_fill_example = QPushButton("→")
        self.btn_fill_example.setFixedWidth(30)
        self.btn_fill_example.setToolTip("Fill example value for the selected type")
        value_row_layout.addWidget(self.btn_fill_example, 0)
        action_form.addRow("Namespace", self.act_ns)
        action_form.addRow("Key", self.act_key)
        action_form.addRow("Type", self.act_type)
        action_form.addRow("Value", value_row)
        action_section.addLayout(action_form)
        self.act_type_help = QLabel("")
        self.act_type_help.setWordWrap(True)
        self.act_type_help.setStyleSheet("color: #666; font-size: 10px;")
        action_section.addWidget(self.act_type_help)

        # --- Action preview/apply section (Upsert + Remove combined) ---
        act_section = QVBoxLayout()
        act_section.setContentsMargins(0, 4, 0, 0)

        act_label = QLabel("Preview / Apply")
        act_label.setStyleSheet("font-weight: bold; font-size: 13px;")
        act_section.addWidget(act_label)

        self.action_preview_label = QLabel("Preview: —")
        act_section.addWidget(self.action_preview_label)

        act_btns = QHBoxLayout()
        self.btn_up_preview = QPushButton("Preview upsert")
        self.btn_up_apply = QPushButton("Apply upsert")
        self.btn_up_apply.setEnabled(False)

        self.btn_rm_preview = QPushButton("Preview remove")
        self.btn_rm_apply = QPushButton("Apply remove")
        self.btn_rm_preview.setEnabled(True)
        self.btn_rm_apply.setEnabled(False)

        act_btns.addWidget(self.btn_up_preview)
        act_btns.addWidget(self.btn_up_apply)
        act_btns.addWidget(self.btn_rm_preview)
        act_btns.addWidget(self.btn_rm_apply)
        act_btns.addStretch(1)
        act_section.addLayout(act_btns)

        self.action_table = QTableWidget(0, 4)
        self.action_table.setHorizontalHeaderLabels(["Product ID", "Action", "Old", "New"])
        self.action_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.action_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.action_table.horizontalHeader().setStretchLastSection(True)
        self.action_table.setMinimumHeight(160)
        act_section.addWidget(self.action_table, 1)

        # Compose sections in a splitter so the Existing area can take most space
        ex_widget = QWidget()
        ex_widget.setLayout(ex_section)

        action_widget = QWidget()
        action_v = QVBoxLayout(action_widget)
        action_v.setContentsMargins(0, 0, 0, 0)
        action_v.setSpacing(4)
        action_v.addLayout(action_section)
        action_v.addLayout(act_section)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(ex_widget)
        splitter.addWidget(action_widget)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        # Give the existing table most of the initial space
        try:
            splitter.setSizes([520, 200])
        except Exception:
            pass

        outer.addWidget(splitter, 1)

        # Footer row
        footer = QHBoxLayout()
        footer.addStretch(1)
        self.btn_close = QPushButton("Close")
        footer.addWidget(self.btn_close)
        outer.addLayout(footer)

        # Signals
        self.btn_close.clicked.connect(self.reject)
        self.btn_up_preview.clicked.connect(self._preview_upsert)
        self.btn_up_apply.clicked.connect(self._apply_upsert)
        self.btn_rm_preview.clicked.connect(self._preview_remove)
        self.btn_rm_apply.clicked.connect(self._apply_remove)
        self.btn_ex_refresh.clicked.connect(self._reload_existing_metafields)
        self.combo_existing_mode.currentTextChanged.connect(lambda _v: self._reload_existing_metafields())
        self.ex_filter.textChanged.connect(lambda _v: self._apply_existing_filter())
        self.ex_table.cellDoubleClicked.connect(self._on_existing_double_clicked)
        self.ex_table.itemSelectionChanged.connect(self._on_existing_selection_changed)
        self.act_type.currentIndexChanged.connect(self._on_type_changed)
        self.btn_fill_example.clicked.connect(self._fill_example_value)
        self.btn_remove_selected.clicked.connect(self._remove_selected_existing_key)
        self.btn_copy_to_fields.clicked.connect(self._copy_selected_existing_to_fields)

        # initial load
        self._reload_existing_metafields()
        self._on_type_changed()

        # Latest preview state
        self._last_upsert_key: Optional[Tuple[str, str]] = None
        self._last_upsert_type: Optional[str] = None
        self._last_upsert_value: str = ""
        self._last_upsert_actions: Dict[int, str] = {}

        self._last_remove_key: Optional[Tuple[str, str]] = None
        self._last_remove_actions: Dict[int, str] = {}

    def _selected_type(self) -> str:
        value = self.act_type.currentData()
        if value is None:
            value = self.act_type.currentText()
        return str(value or "").strip()

    def _set_selected_type(self, meta_type: str | None) -> None:
        target = str(meta_type or "").strip()
        if not target:
            target = "single_line_text_field"
        idx = self.act_type.findData(target)
        if idx >= 0:
            self.act_type.setCurrentIndex(idx)
            return
        idx = self.act_type.findText(target)
        if idx >= 0:
            self.act_type.setCurrentIndex(idx)
            return
        self.act_type.setCurrentText("single_line_text_field")

    def _editor_kind_for_type(self, meta_type: str) -> str:
        t = str(meta_type or "").strip()
        if t == "boolean":
            return "bool"
        if t == "date":
            return "date"
        if t == "date_time":
            return "datetime"
        if t.startswith("list.") or t in {
            "multi_line_text_field",
            "json",
            "link",
            "money",
            "dimension",
            "volume",
            "weight",
            "rating",
            "rich_text_field",
        }:
            return "text"
        return "line"

    def _example_value_for_type(self, meta_type: str) -> str:
        return str(TYPE_EXAMPLES.get(str(meta_type or "").strip(), "") or "")

    def _current_value_text(self) -> str:
        idx = int(self.value_stack.currentIndex())
        if idx == 0:
            return str(self.act_val_line.text() or "")
        if idx == 1:
            return str(self.act_val_text.toPlainText() or "")
        if idx == 2:
            return "true" if self.act_val_bool.isChecked() else "false"
        if idx == 3:
            return self.act_val_date.date().toString("yyyy-MM-dd")
        if idx == 4:
            return self.act_val_datetime.dateTime().toString("yyyy-MM-ddTHH:mm:ss")
        return ""

    def _clear_value_for_type(self, meta_type: str) -> None:
        kind = self._editor_kind_for_type(meta_type)
        if kind == "line":
            self.value_stack.setCurrentIndex(0)
            self.act_val_line.clear()
            return
        if kind == "text":
            self.value_stack.setCurrentIndex(1)
            self.act_val_text.clear()
            return
        if kind == "bool":
            self.value_stack.setCurrentIndex(2)
            self.act_val_bool.setChecked(False)
            return
        if kind == "date":
            self.value_stack.setCurrentIndex(3)
            self.act_val_date.setDate(QDate.currentDate())
            return
        if kind == "datetime":
            self.value_stack.setCurrentIndex(4)
            self.act_val_datetime.setDateTime(QDateTime.currentDateTime())

    def _set_value_text_for_type(self, meta_type: str, raw_value: str) -> None:
        kind = self._editor_kind_for_type(meta_type)
        raw = str(raw_value or "")
        if kind == "line":
            self.value_stack.setCurrentIndex(0)
            self.act_val_line.setText(raw)
            return
        if kind == "text":
            self.value_stack.setCurrentIndex(1)
            self.act_val_text.setPlainText(raw)
            return
        if kind == "bool":
            self.value_stack.setCurrentIndex(2)
            self.act_val_bool.setChecked(str(raw).strip().lower() in {"true", "1", "yes", "y", "on"})
            return
        if kind == "date":
            self.value_stack.setCurrentIndex(3)
            qd = QDate.fromString(str(raw).strip(), "yyyy-MM-dd")
            if not qd.isValid():
                qd = QDate.fromString(str(raw).strip(), Qt.DateFormat.ISODate)
            if not qd.isValid():
                qd = QDate.currentDate()
            self.act_val_date.setDate(qd)
            return
        if kind == "datetime":
            self.value_stack.setCurrentIndex(4)
            qdt = QDateTime.fromString(str(raw).strip(), "yyyy-MM-ddTHH:mm:ss")
            if not qdt.isValid():
                qdt = QDateTime.fromString(str(raw).strip(), Qt.DateFormat.ISODate)
            if not qdt.isValid():
                qdt = QDateTime.currentDateTime()
            self.act_val_datetime.setDateTime(qdt)

    def _update_value_placeholder(self, meta_type: str) -> None:
        help_text = TYPE_HELP.get(meta_type, "Enter a value that matches the selected Shopify metafield type.")
        self.act_val_line.setPlaceholderText(help_text)
        self.act_val_text.setPlaceholderText(help_text)
        self.act_val_line.setToolTip(help_text)
        self.act_val_text.setToolTip(help_text)
        self.value_stack.setToolTip(help_text)

    def _update_type_help(self) -> None:
        meta_type = self._selected_type()
        help_text = TYPE_HELP.get(meta_type, "")
        if not help_text:
            help_text = "Enter a value that matches the selected Shopify metafield type."
        self.act_type_help.setText(help_text)
        self._update_value_placeholder(meta_type)

    def _on_type_changed(self) -> None:
        meta_type = self._selected_type()
        self._clear_value_for_type(meta_type)
        self._update_type_help()

    def _fill_example_value(self) -> None:
        meta_type = self._selected_type()
        self._set_value_text_for_type(meta_type, self._example_value_for_type(meta_type))

    def _validated_upsert_inputs(self) -> tuple[str, str, str, str]:
        ns, key = _norm_key(self.act_ns.text(), self.act_key.text())
        if not ns or not key:
            raise ValueError("Namespace and key are required.")
        meta_type = self._selected_type()
        if not meta_type:
            raise ValueError("Type is required.")
        raw_value = self._current_value_text()
        normalized_value = normalize_metafield_value(meta_type, raw_value)
        return ns, key, meta_type, normalized_value

    # ---------------- DB helpers ----------------

    def _fetch_existing_metafields_for_key(self, ns: str, key: str) -> Dict[int, Dict[str, Any]]:
        ns_s, key_s = _norm_key(ns, key)
        if not ns_s or not key_s or not self.product_ids:
            return {}

        out: Dict[int, Dict[str, Any]] = {}
        try:
            for batch in _chunks(self.product_ids, 900):
                q = ",".join("?" for _ in batch)
                rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, id, type, value
                      FROM product_metafields
                     WHERE namespace=? AND key=?
                       AND product_id IN ({q})
                    """,
                    (ns_s, key_s, *batch),
                ).fetchall()
                for r in rows:
                    pid = int(r[0])
                    out[pid] = {"id": r[1], "type": r[2], "value": r[3]}
        except Exception:
            return {}
        return out

    def _fetch_products_changed_cols(self) -> Dict[int, Tuple[int, str]]:
        out: Dict[int, Tuple[int, str]] = {}
        if not self.product_ids:
            return out
        try:
            for batch in _chunks(self.product_ids, 900):
                q = ",".join("?" for _ in batch)
                rows = self.db.conn.execute(
                    f"SELECT id, changed, changed_columns FROM products WHERE id IN ({q})",
                    tuple(batch),
                ).fetchall()
                for r in rows:
                    out[int(r[0])] = (int(r[1] or 0), str(r[2] or ""))
        except Exception:
            pass
        return out

    def _mark_products_dirty_metafields(self, product_ids: List[int]) -> None:
        if not product_ids:
            return
        current = self._fetch_products_changed_cols()
        try:
            self.db.conn.execute("BEGIN")
            for pid in product_ids:
                _, cols = current.get(int(pid), (0, ""))
                new_cols = _append_changed_column(cols, "metafields")
                self.db.conn.execute(
                    "UPDATE products SET changed=1, changed_columns=? WHERE id=?",
                    (new_cols, int(pid)),
                )
            self.db.conn.commit()
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass

    # ---------------- Preview ----------------

    def _preview_upsert(self) -> None:
        try:
            ns, key, new_type, new_value = self._validated_upsert_inputs()
        except ValueError as exc:
            QMessageBox.information(self, "Metafields", str(exc))
            return

        existing = self._fetch_existing_metafields_for_key(ns, key)

        will_insert = 0
        will_update = 0
        no_change = 0
        actions: Dict[int, str] = {}

        self.action_table.setRowCount(0)
        for pid in self.product_ids:
            cur = existing.get(int(pid))
            if cur is None:
                will_insert += 1
                actions[int(pid)] = "INSERT"
                old_s = "—"
            else:
                old_type = (cur.get("type") or "").strip() or None
                old_val = str(cur.get("value") or "")
                if old_type == new_type and old_val == new_value:
                    no_change += 1
                    actions[int(pid)] = "NOCHANGE"
                else:
                    will_update += 1
                    actions[int(pid)] = "UPDATE"
                old_s = f"type={old_type or ''} value={old_val}"

            new_s = f"type={new_type or ''} value={new_value}"

            r = self.action_table.rowCount()
            self.action_table.insertRow(r)
            self.action_table.setItem(r, 0, QTableWidgetItem(str(pid)))
            self.action_table.setItem(r, 1, QTableWidgetItem(actions[int(pid)]))
            self.action_table.setItem(r, 2, QTableWidgetItem(old_s))
            self.action_table.setItem(r, 3, QTableWidgetItem(new_s))

        prev = UpsertPreview(will_insert=will_insert, will_update=will_update, no_change=no_change)
        self.action_preview_label.setText(
            f"Preview (upsert): INSERT {prev.will_insert} | UPDATE {prev.will_update} | no-change {prev.no_change}"
        )

        self._last_upsert_key = (ns, key)
        self._last_upsert_type = new_type
        self._last_upsert_value = new_value
        self._last_upsert_actions = actions
        self.btn_up_apply.setEnabled(True)

    def _preview_remove(self) -> None:
        ns, key = _norm_key(self.act_ns.text(), self.act_key.text())
        if not ns or not key:
            QMessageBox.information(self, "Metafields", "Namespace and key are required.")
            return

        existing = self._fetch_existing_metafields_for_key(ns, key)

        will_remove = 0
        absent = 0
        actions: Dict[int, str] = {}

        self.action_table.setRowCount(0)

        for pid in self.product_ids:
            cur = existing.get(int(pid))
            if cur is None:
                absent += 1
                actions[int(pid)] = "ABSENT"
                old_s = "—"
            else:
                will_remove += 1
                actions[int(pid)] = "REMOVE"
                old_type = (cur.get("type") or "").strip() or None
                old_val = str(cur.get("value") or "")
                old_s = f"type={old_type or ''} value={old_val}"

            r = self.action_table.rowCount()
            self.action_table.insertRow(r)
            self.action_table.setItem(r, 0, QTableWidgetItem(str(pid)))
            self.action_table.setItem(r, 1, QTableWidgetItem(actions[int(pid)]))
            self.action_table.setItem(r, 2, QTableWidgetItem(old_s))
            self.action_table.setItem(r, 3, QTableWidgetItem("—"))

        prev = RemovePreview(will_remove=will_remove, absent=absent)
        self.action_preview_label.setText(f"Preview (remove): REMOVE {prev.will_remove} | absent {prev.absent}")
        self._last_remove_key = (ns, key)
        self._last_remove_actions = actions
        self.btn_rm_apply.setEnabled(True)

    # ---------------- Apply ----------------

    def _apply_upsert(self) -> None:
        if not self._last_upsert_key:
            self._preview_upsert()
            if not self._last_upsert_key:
                return

        ns, key = self._last_upsert_key
        new_type = self._last_upsert_type or self._selected_type()
        new_value = self._last_upsert_value

        ins = sum(1 for a in self._last_upsert_actions.values() if a == "INSERT")
        upd = sum(1 for a in self._last_upsert_actions.values() if a == "UPDATE")

        msg = (
            f"Upsert metafield {ns}.{key} on {len(self.product_ids)} products.\n\n"
            f"INSERT: {ins}\nUPDATE: {upd}\n\n"
            "This is DB-first. Use 'Upload changes' to push to Shopify.\n\nProceed?"
        )
        if QMessageBox.question(
            self, "Confirm upsert", msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return

        changed_products: List[int] = []

        try:
            self.db.conn.execute("BEGIN")
            for pid in self.product_ids:
                raw_json = json.dumps(
                    {"namespace": ns, "key": key, "type": new_type, "value": new_value},
                    ensure_ascii=False,
                )
                self.db.conn.execute(
                    """
                    INSERT INTO product_metafields (
                      product_id, shopify_gid, namespace, key, type, value, raw_json,
                      changed, changed_columns, created_at, updated_at
                    )
                    VALUES (?, NULL, ?, ?, ?, ?, ?, 1, 'value', datetime('now'), datetime('now'))
                    ON CONFLICT(product_id, namespace, key) DO UPDATE SET
                      type=excluded.type,
                      value=excluded.value,
                      raw_json=excluded.raw_json,
                      changed=1,
                      changed_columns='value',
                      updated_at=datetime('now');
                    """,
                    (int(pid), ns, key, new_type, new_value, raw_json),
                )
                changed_products.append(int(pid))
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Upsert metafields", str(e))
            return

        self._mark_products_dirty_metafields(changed_products)

        QMessageBox.information(self, "Metafields", f"Upsert complete for {len(changed_products)} product(s).")
        self.btn_up_apply.setEnabled(False)
        self._preview_upsert()

    def _apply_remove(self) -> None:
        if not self._last_remove_key:
            self._preview_remove()
            if not self._last_remove_key:
                return

        ns, key = self._last_remove_key
        will_remove = sum(1 for a in self._last_remove_actions.values() if a == "REMOVE")

        msg = (
            f"Remove metafield {ns}.{key} from {len(self.product_ids)} products.\n\n"
            f"Will remove from: {will_remove}\n\n"
            "This is DB-first. Use 'Upload changes' to push to Shopify.\n\nProceed?"
        )
        if QMessageBox.question(
            self, "Confirm remove", msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No
        ) != QMessageBox.StandardButton.Yes:
            return

        changed_products: List[int] = []

        try:
            self.db.conn.execute("BEGIN")
            for batch in _chunks(self.product_ids, 900):
                q = ",".join("?" for _ in batch)

                rows = self.db.conn.execute(
                    f"""
                    SELECT DISTINCT product_id
                      FROM product_metafields
                     WHERE namespace=? AND key=?
                       AND product_id IN ({q})
                    """,
                    (ns, key, *batch),
                ).fetchall()
                changed_products.extend([int(r[0]) for r in rows])

                self.db.conn.execute(
                    f"DELETE FROM product_metafields WHERE namespace=? AND key=? AND product_id IN ({q})",
                    (ns, key, *batch),
                )
            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Remove metafields", str(e))
            return

        self._mark_products_dirty_metafields(list(sorted(set(changed_products))))

        QMessageBox.information(
            self, "Metafields", f"Remove complete. Removed from {len(set(changed_products))} product(s)."
        )
        self.btn_rm_apply.setEnabled(False)
        self._preview_remove()
    # ---------------- Existing metafields (ANY/ALL) ----------------

    def _apply_existing_filter(self) -> None:
        """Client-side filter for the existing metafields table."""
        try:
            needle = (self.ex_filter.text() or "").strip().lower()
        except Exception:
            needle = ""

        for r in range(self.ex_table.rowCount()):
            ns_item = self.ex_table.item(r, 0)
            key_item = self.ex_table.item(r, 1)
            ns = (ns_item.text() if ns_item else "").lower()
            key = (key_item.text() if key_item else "").lower()
            show = True
            if needle:
                show = (needle in ns) or (needle in key)
            self.ex_table.setRowHidden(r, not show)

    def _reload_existing_metafields(self) -> None:
        """Load existing metafields for selected products.

        ANY: union of (namespace,key) across products.
        ALL: intersection (must appear on all selected products).

        We show one row per (namespace,key) with a sample type/value and a count of products.
        """
        if not getattr(self, "product_ids", None):
            self.ex_table.setRowCount(0)
            self.ex_summary.setText("Existing: —")
            return

        mode = "ANY"
        try:
            mode = str(self.combo_existing_mode.currentText() or "ANY").upper()
        except Exception:
            mode = "ANY"

        want_all = (mode == "ALL")
        total = len(self.product_ids)

        rows_out: List[Tuple[str, str, str, str, int]] = []
        try:
            # Parameter-limit safe batching for the IN clause.
            # We aggregate counts in Python to keep logic simple and stable.
            agg: Dict[Tuple[str, str], Dict[str, Any]] = {}

            for batch in _chunks(self.product_ids, 900):
                q = ",".join("?" for _ in batch)
                rows = self.db.conn.execute(
                    f"""
                    SELECT namespace, key, type, value, product_id
                      FROM product_metafields
                     WHERE product_id IN ({q})
                    """,
                    tuple(batch),
                ).fetchall()

                for ns, k, t, v, pid in rows:
                    ns_s = str(ns or "").strip()
                    k_s = str(k or "").strip()
                    if not ns_s or not k_s:
                        continue
                    kk = (ns_s, k_s)
                    rec = agg.get(kk)
                    if rec is None:
                        rec = {
                            "count": 0,
                            "seen_pids": set(),
                            "type": str(t or ""),
                            "value": str(v or ""),
                        }
                        agg[kk] = rec

                    pid_i = int(pid)
                    if pid_i not in rec["seen_pids"]:
                        rec["seen_pids"].add(pid_i)
                        rec["count"] += 1
                        # keep first non-empty sample type/value
                        if not rec["type"] and t:
                            rec["type"] = str(t)
                        if not rec["value"] and v:
                            rec["value"] = str(v)

            for (ns_s, k_s), rec in agg.items():
                cnt = int(rec.get("count") or 0)
                if want_all and cnt != total:
                    continue
                rows_out.append((
                    ns_s,
                    k_s,
                    str(rec.get("type") or ""),
                    str(rec.get("value") or ""),
                    cnt,
                ))

            # stable sort
            rows_out.sort(key=lambda r: (r[0].lower(), r[1].lower()))

        except Exception:
            rows_out = []

        self.ex_table.setRowCount(0)
        for ns_s, k_s, t_s, v_s, cnt in rows_out:
            r = self.ex_table.rowCount()
            self.ex_table.insertRow(r)
            self.ex_table.setItem(r, 0, QTableWidgetItem(ns_s))
            self.ex_table.setItem(r, 1, QTableWidgetItem(k_s))
            self.ex_table.setItem(r, 2, QTableWidgetItem(t_s))
            self.ex_table.setItem(r, 3, QTableWidgetItem(v_s))
            self.ex_table.setItem(r, 4, QTableWidgetItem(str(cnt)))
            self.ex_table.setItem(r, 5, QTableWidgetItem("ALL" if want_all else "ANY"))

        self.ex_summary.setText(
            f"Existing: {len(rows_out)} unique metafields ({'ALL' if want_all else 'ANY'} across {total} products)"
        )

        # apply current filter text
        self._apply_existing_filter()

    def _on_existing_double_clicked(self, row: int, _col: int) -> None:
        """Copy selected existing metafield to the Upsert fields below."""
        try:
            self.ex_table.selectRow(row)
            self._copy_selected_existing_to_fields()
        except Exception:
            return

    def _on_existing_selection_changed(self) -> None:
        """Enable/disable Remove selected and Copy to fields buttons based on selection."""
        selected = self.ex_table.selectionModel().selectedRows() if self.ex_table.selectionModel() else []
        enable = bool(selected)
        self.btn_remove_selected.setEnabled(enable)
        self.btn_copy_to_fields.setEnabled(enable)

    def _copy_selected_existing_to_fields(self) -> None:
        """Copy selected row in ex_table to act_ns, act_key, act_type fields."""
        sel = self.ex_table.selectionModel().selectedRows() if self.ex_table.selectionModel() else []
        if not sel:
            return
        row = sel[0].row()
        ns_item = self.ex_table.item(row, 0)
        key_item = self.ex_table.item(row, 1)
        type_item = self.ex_table.item(row, 2)
        if not ns_item or not key_item:
            return
        ns = ns_item.text()
        key = key_item.text()
        tp = type_item.text() if type_item else ""
        self.act_ns.setText(ns)
        self.act_key.setText(key)
        self._set_selected_type(tp)
        # do not overwrite value

    def _remove_selected_existing_key(self) -> None:
        """Fill remove fields from selected row and preview remove (user can then apply)."""
        sel = self.ex_table.selectionModel().selectedRows() if self.ex_table.selectionModel() else []
        if not sel:
            return
        row = sel[0].row()
        ns_item = self.ex_table.item(row, 0)
        key_item = self.ex_table.item(row, 1)
        if not ns_item or not key_item:
            return
        ns = ns_item.text()
        key = key_item.text()
        self.act_ns.setText(ns)
        self.act_key.setText(key)
        # Preview remove; do not auto-apply
        self._preview_remove()
