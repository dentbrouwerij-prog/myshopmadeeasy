from __future__ import annotations

import json
from typing import Any, Dict, List

from PyQt6.QtCore import (
    Qt,
    QSize,
    QAbstractTableModel,
    QModelIndex,
    QSortFilterProxyModel,
    QItemSelectionModel,
)
from PyQt6.QtGui import QBrush, QColor, QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.shopify.client import ShopifyClient
from myshopmadeeasy.ui.collection_details_pane import (
    CollectionDetailsPane,
    _is_smart_collection,
    _match_mode,
    _products_count_from_collection,
)
from myshopmadeeasy.ui.collection_editor_dialog import CollectionEditorDialog
from myshopmadeeasy.ui.thumb_loader import ThumbLoader


class CollectionsListModel(QAbstractTableModel):
    COLUMNS = ["image_thumb", "title", "handle", "type", "match", "rule_matches", "products", "changed"]
    HEADERS = {
        "image_thumb": "Image",
        "title": "Title",
        "handle": "Handle",
        "type": "Type",
        "match": "Match",
        "rule_matches": "Rule Matches",
        "products": "Products",
        "changed": "Changed",
    }

    def __init__(self, thumb_loader: ThumbLoader, parent=None) -> None:
        super().__init__(parent)
        self.thumb_loader = thumb_loader
        self.thumb_loader.updated.connect(self._on_thumbs_updated)
        self.rows: list[dict[str, Any]] = []
        self._image_url_by_cid: dict[str, str] = {}
        self.visible_columns: list[str] = list(self.COLUMNS)

    def set_rows(self, rows: list[dict[str, Any]]) -> None:
        self.beginResetModel()
        self.rows = [dict(r or {}) for r in (rows or [])]
        self._image_url_by_cid = {}
        for rec in self.rows:
            key = self._image_key(rec)
            if not key:
                continue
            url = str(rec.get("_image_url") or "").strip()
            if url:
                self._image_url_by_cid[key] = url
        self.endResetModel()

    def _image_key(self, rec: dict[str, Any]) -> str:
        cid = rec.get("id")
        if cid is not None:
            try:
                return f"id:{int(cid)}"
            except Exception:
                cid_s = str(cid).strip()
                if cid_s:
                    return f"id:{cid_s}"
        gid = str(rec.get("shopify_gid") or "").strip()
        if gid:
            return f"gid:{gid}"
        return ""

    def _image_url_for_rec(self, rec: dict[str, Any]) -> str:
        key = self._image_key(rec)
        if not key:
            return ""
        return str(self._image_url_by_cid.get(key) or "").strip()

    def set_visible_columns(self, columns: list[str]) -> None:
        next_cols: list[str] = []
        seen: set[str] = set()
        for col in (columns or []):
            c = str(col or "").strip()
            if c in self.COLUMNS and c not in seen:
                seen.add(c)
                next_cols.append(c)
        if "title" not in next_cols:
            insert_at = 1 if "image_thumb" in next_cols else 0
            next_cols.insert(insert_at, "title")
        if not next_cols:
            next_cols = list(self.COLUMNS)
        self.beginResetModel()
        self.visible_columns = next_cols
        self.endResetModel()

    def _column_index(self, key: str) -> int | None:
        try:
            return self.visible_columns.index(key)
        except Exception:
            return None

    def _on_thumbs_updated(self) -> None:
        col = self._column_index("image_thumb")
        if col is None or not self.rows:
            return
        tl = self.index(0, int(col))
        br = self.index(len(self.rows) - 1, int(col))
        self.dataChanged.emit(tl, br, [Qt.ItemDataRole.DecorationRole])

    def row_at(self, row: int) -> dict[str, Any] | None:
        if row < 0 or row >= len(self.rows):
            return None
        return self.rows[row]

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.visible_columns)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            key = self.visible_columns[section]
            return self.HEADERS.get(key, key)
        return section + 1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid():
            return None
        rec = self.rows[index.row()]
        key = self.visible_columns[index.column()]

        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if key == "image_thumb":
                return ""
            if key == "changed":
                return "●" if bool(rec.get("is_changed")) else ""
            if key == "rule_matches":
                if str(rec.get("type") or "").strip().lower() != "smart":
                    return ""
                v = rec.get("rule_matches")
                return "" if v is None else str(v)
            if key == "products":
                v = rec.get("products")
                return "" if v is None else str(v)
            return str(rec.get(key) or "")

        if role == Qt.ItemDataRole.DecorationRole and key == "image_thumb":
            url = self._image_url_for_rec(rec)
            if not url:
                return None
            pix = self.thumb_loader.get(url, cache_role="all")
            if pix is None:
                self.thumb_loader.request(url, cache_role="all")
                return self.thumb_loader.placeholder_icon(48)
            return QIcon(pix)

        if role == Qt.ItemDataRole.TextAlignmentRole and key in {
            "image_thumb", "type", "match", "rule_matches", "products", "changed"
        }:
            return Qt.AlignmentFlag.AlignCenter

        if role == Qt.ItemDataRole.ForegroundRole:
            if key == "changed" and bool(rec.get("is_changed")):
                return QBrush(QColor("#B00020"))
            if key == "type":
                return QBrush(QColor("#0B3D91" if str(rec.get("type") or "") == "Smart" else "#444444"))
            if key == "match":
                mode = str(rec.get("match") or "")
                if mode == "ANY":
                    return QBrush(QColor("#8B5A00"))
                if mode == "ALL":
                    return QBrush(QColor("#136F2D"))

        if role == Qt.ItemDataRole.ToolTipRole:
            if key == "image_thumb":
                url = self._image_url_for_rec(rec)
                return url or "No image"
            if key == "rule_matches":
                if str(rec.get("type") or "").strip().lower() != "smart":
                    return "Only smart collections have local rule matches."
                v = rec.get("rule_matches")
                if v is None:
                    return "Local rule match count is unavailable."
                return (
                    "Local count of products in this database that match the smart collection rules."
                )
            if key == "products":
                if str(rec.get("type") or "").strip().lower() == "smart":
                    local_count = rec.get("rule_matches")
                    shopify_count = rec.get("shopify_products_count")
                    if local_count is None and shopify_count is None:
                        return "No product count is available for this smart collection."
                    if local_count is None:
                        return f"Shopify-reported collection count: {shopify_count}"
                    if shopify_count is None:
                        return (
                            "Local count of products in this database that match the smart collection rules."
                        )
                    return (
                        f"Local smart-rule matches: {local_count}\n"
                        f"Shopify-reported collection count: {shopify_count}"
                    )
                shopify_count = rec.get("shopify_products_count")
                pending_add = int(rec.get("pending_add") or 0)
                pending_remove = int(rec.get("pending_remove") or 0)
                displayed = rec.get("products")
                if pending_add or pending_remove:
                    return (
                        f"Displayed manual collection count: {displayed}\n"
                        f"Shopify/cache base count: {shopify_count if shopify_count is not None else '—'}\n"
                        f"Pending membership changes: +{pending_add} / -{pending_remove}"
                    )
                if displayed is not None:
                    return f"Manual collection count: {displayed}"
            if key == "changed" and bool(rec.get("is_changed")):
                pending = int(rec.get("pending_ops") or 0)
                pending_metafields = int(rec.get("pending_metafields") or 0)
                sync_state = str(rec.get("sync_state") or "none").strip().lower()
                if pending > 0 and pending_metafields > 0:
                    msg = (
                        f"Pending membership operations: {pending}\n"
                        f"Pending collection metafields: {pending_metafields}"
                    )
                elif pending > 0:
                    msg = f"Pending membership operations: {pending}"
                elif pending_metafields > 0:
                    msg = f"Pending collection metafields: {pending_metafields}"
                else:
                    msg = "Collection has local changes."
                if sync_state in {"pending", "priority", "error"}:
                    msg += f"\nQueue state: {sync_state.title()}"
                return msg
            return None

        if role == Qt.ItemDataRole.UserRole:
            if key == "image_thumb":
                return self._image_url_for_rec(rec).lower()
            if key == "rule_matches":
                try:
                    return int(rec.get("rule_matches") or 0)
                except Exception:
                    return -1
            if key == "products":
                try:
                    return int(rec.get("products") or 0)
                except Exception:
                    return 0
            if key == "changed":
                return 1 if bool(rec.get("is_changed")) else 0
            return str(rec.get(key) or "").lower()

        if role == Qt.ItemDataRole.UserRole + 1:
            return rec

        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:  # type: ignore[override]
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable


class CollectionsSearchProxy(QSortFilterProxyModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._search = ""
        self._type_filter = ""
        self._state_filter = ""
        self.setDynamicSortFilter(True)

    def set_search_text(self, text: str) -> None:
        value = str(text or "").strip().lower()
        if value == self._search:
            return
        self._search = value
        self.invalidateFilter()

    def set_type_filter(self, value: str | None) -> None:
        normalized = str(value or "").strip().upper()
        if normalized == self._type_filter:
            return
        self._type_filter = normalized
        self.invalidateFilter()

    def set_state_filter(self, value: str | None) -> None:
        normalized = str(value or "").strip().lower()
        if normalized == self._state_filter:
            return
        self._state_filter = normalized
        self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # type: ignore[override]
        model = self.sourceModel()
        if not isinstance(model, CollectionsListModel):
            return True
        rec = model.row_at(source_row) or {}
        if self._type_filter:
            if str(rec.get("type") or "").strip().upper() != self._type_filter:
                return False
        if self._state_filter:
            if str(rec.get("sync_state") or "").strip().lower() != self._state_filter:
                return False
        if not self._search:
            return True
        blob = " ".join(
            [
                str(rec.get("title") or ""),
                str(rec.get("handle") or ""),
                str(rec.get("type") or ""),
            ]
        ).lower()
        return self._search in blob


class CollectionsColumnsDialog(QDialog):
    def __init__(self, visible_columns: list[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Columns")
        self.resize(320, 260)

        self._checks: dict[str, QCheckBox] = {}

        lay = QVBoxLayout(self)
        visible = set(visible_columns or [])
        for col in CollectionsListModel.COLUMNS:
            cb = QCheckBox(CollectionsListModel.HEADERS.get(col, col), self)
            cb.setChecked(col in visible)
            if col == "title":
                cb.setEnabled(False)
            lay.addWidget(cb)
            self._checks[col] = cb
        lay.addStretch(1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_cancel = QPushButton("Cancel", self)
        btn_apply = QPushButton("Apply", self)
        btn_cancel.clicked.connect(self.reject)
        btn_apply.clicked.connect(self.accept)
        row.addWidget(btn_cancel)
        row.addWidget(btn_apply)
        lay.addLayout(row)

    def selected_columns(self) -> list[str]:
        return [col for col, cb in self._checks.items() if cb.isChecked()]


class CollectionsDialog(QDialog):
    def __init__(
        self,
        client: ShopifyClient | None,
        db: ProductDatabase,
        parent=None,
        *,
        thumb_ns: str | None = None,
        initial_collection_gid: str | None = None,
        initial_search_text: str | None = None,
        initial_type_filter: str | None = None,
        initial_state_filter: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.client = client
        self.db = db
        self.thumb_ns = str(thumb_ns or "")
        self._initial_collection_gid = str(initial_collection_gid or "").strip()
        self._initial_search_text = str(initial_search_text or "").strip()
        self._initial_type_filter = str(initial_type_filter or "").strip().upper()
        self._initial_state_filter = str(initial_state_filter or "").strip().lower()

        self.setWindowTitle("Collections")
        self.resize(1320, 800)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)

        self.info_line = QLabel("Filtered: 0 / 0 | Selected: 0 | Changed: 0", self)
        self.info_line.setWordWrap(True)
        outer.addWidget(self.info_line)

        toolbar = QWidget(self)
        toolbar_l = QHBoxLayout(toolbar)
        toolbar_l.setContentsMargins(0, 0, 0, 0)
        toolbar_l.setSpacing(4)

        self.btn_reload = self._make_icon_button("refresh", "Reload collections from local database")
        self.btn_mark_pending = self._make_icon_button("upload", "Mark selected collections Pending")
        self.btn_mark_priority = self._make_icon_button("bolt", "Mark selected collections Priority")
        self.btn_clear_state = self._make_icon_button("clear", "Clear selected collection sync state")
        self.btn_new = self._make_icon_button("plus", "New collection")
        self.btn_delete = self._make_icon_button("delete", "Delete selected collections")
        self.btn_columns = self._make_icon_button("columns", "Choose visible columns")

        toolbar_l.addWidget(self.btn_reload)
        toolbar_l.addWidget(self.btn_mark_pending)
        toolbar_l.addWidget(self.btn_mark_priority)
        toolbar_l.addWidget(self.btn_clear_state)
        toolbar_l.addWidget(self.btn_new)
        toolbar_l.addWidget(self.btn_delete)
        toolbar_l.addWidget(self.btn_columns)

        toolbar_l.addSpacing(8)

        self.search = QLineEdit(self)
        self.search.setPlaceholderText("Search title, handle, type…")
        toolbar_l.addWidget(self.search, 1)
        outer.addWidget(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        outer.addWidget(splitter, 1)

        left = QWidget(splitter)
        left.setMinimumWidth(720)
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)

        self.table = QTableView(left)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self.table.horizontalHeader().setStretchLastSection(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setIconSize(QSize(48, 48))
        self.table.verticalHeader().setDefaultSectionSize(56)
        left_l.addWidget(self.table, 1)

        self.details_pane = CollectionDetailsPane(self.db, thumb_ns=self.thumb_ns, parent=splitter)

        splitter.addWidget(left)
        splitter.addWidget(self.details_pane)
        splitter.setStretchFactor(0, 5)
        splitter.setStretchFactor(1, 4)
        splitter.setSizes([840, 680])

        footer = QHBoxLayout()
        footer.addStretch(1)
        btn_close = QPushButton("Close", self)
        btn_close.clicked.connect(self.accept)
        footer.addWidget(btn_close)
        outer.addLayout(footer)

        self.thumb_loader = ThumbLoader(self)
        if self.thumb_ns:
            try:
                self.thumb_loader.set_namespace(self.thumb_ns)
            except Exception:
                pass
        self.model = CollectionsListModel(self.thumb_loader, self)
        self.proxy = CollectionsSearchProxy(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.proxy.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.table.setModel(self.proxy)

        self.search.textChanged.connect(self._on_search_changed)
        self.btn_reload.clicked.connect(self._reload_rows)
        self.btn_mark_pending.clicked.connect(self._mark_selected_pending)
        self.btn_mark_priority.clicked.connect(self._mark_selected_priority)
        self.btn_clear_state.clicked.connect(self._clear_selected_sync_state)
        self.btn_new.clicked.connect(self._on_new_collection)
        self.btn_delete.clicked.connect(self._on_delete_selected)
        self.btn_columns.clicked.connect(self._on_choose_columns)
        if self.table.selectionModel() is not None:
            self.table.selectionModel().selectionChanged.connect(lambda *_: self._on_selection_changed())

        self.details_pane.collection_saved.connect(self._reload_rows)
        self.details_pane.membership_changed.connect(self._reload_rows)

        self._reload_rows()
        if self._initial_search_text:
            self.search.setText(self._initial_search_text)
        if self._initial_type_filter:
            self.proxy.set_type_filter(self._initial_type_filter)
            self._on_selection_changed()
        if self._initial_state_filter:
            self.proxy.set_state_filter(self._initial_state_filter)
            self._on_selection_changed()
        if self._initial_collection_gid:
            self.focus_collection(self._initial_collection_gid)
            self._initial_collection_gid = ""

    def _icons_dir(self):
        from pathlib import Path

        return Path(__file__).resolve().parents[1] / "assets" / "icons"

    def _icon(self, name: str, px: int = 18) -> QIcon:
        icon_name = str(name or "").strip()
        if not icon_name:
            return QIcon()
        p = self._icons_dir() / f"{icon_name}.svg"
        if not p.exists():
            return QIcon()
        icon = QIcon(str(p))
        return icon

    def _make_icon_button(self, icon_name: str, tooltip: str, *, size: int = 32, icon_px: int = 18) -> QPushButton:
        btn = QPushButton("", self)
        icon = self._icon(icon_name, px=icon_px)
        if icon.isNull():
            btn.setText("?")
        else:
            btn.setIcon(icon)
            btn.setText("")
        btn.setToolTip(str(tooltip or ""))
        btn.setAccessibleName(str(tooltip or "").splitlines()[0].strip())
        btn.setFixedSize(int(size), int(size))
        btn.setIconSize(QSize(int(icon_px), int(icon_px)))
        btn.setFlat(True)
        btn.setStyleSheet(
            "QPushButton { border: none; padding: 0; }"
            "QPushButton:hover { background: rgba(0,0,0,0.06); border-radius: 6px; }"
            "QPushButton:pressed { background: rgba(0,0,0,0.10); border-radius: 6px; }"
        )
        return btn

    def _table_exists(self, table: str) -> bool:
        try:
            row = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    def _pending_ops_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        if not self._table_exists("collection_membership_ops"):
            return out
        try:
            rows = self.db.conn.execute(
                """
                SELECT collection_gid, op, COUNT(*)
                FROM collection_membership_ops
                WHERE status='new'
                GROUP BY collection_gid, op
                """
            ).fetchall()
        except Exception:
            return out
        for row in rows:
            gid = str(row[0] or "").strip()
            if not gid:
                continue
            try:
                op = str(row[1] or "").strip().upper()
                cnt = int(row[2] or 0)
            except Exception:
                continue
            bucket = out.setdefault(gid, {"add": 0, "remove": 0})
            if op == "ADD":
                bucket["add"] = cnt
            elif op == "REMOVE":
                bucket["remove"] = cnt
        return out

    def _changed_metafields_counts(self) -> dict[int, int]:
        out: dict[int, int] = {}
        if not self._table_exists("collection_metafields"):
            return out
        try:
            rows = self.db.conn.execute(
                """
                SELECT collection_id, COUNT(*)
                FROM collection_metafields
                WHERE changed=1
                GROUP BY collection_id
                """
            ).fetchall()
        except Exception:
            return out
        for row in rows:
            try:
                out[int(row[0] or 0)] = int(row[1] or 0)
            except Exception:
                continue
        return out

    def _load_collection_rows(self) -> list[dict[str, Any]]:
        try:
            source_rows = self.db.list_collections(limit=2000)
        except Exception as e:
            QMessageBox.critical(self, "Collections", str(e))
            source_rows = []

        smart_rule_counts = self.db.compute_smart_collection_rule_match_counts(source_rows)
        pending_counts = self._pending_ops_counts()
        changed_metafields_counts = self._changed_metafields_counts()
        out: list[dict[str, Any]] = []
        for raw in source_rows:
            rec = dict(raw or {})
            gid = str(rec.get("shopify_gid") or "").strip()
            try:
                collection_id = int(rec.get("id") or 0)
            except Exception:
                collection_id = 0
            smart = _is_smart_collection(rec)
            match = _match_mode(rec)
            shopify_products = _products_count_from_collection(rec)
            cached_products = rec.get("cached_products_count")
            try:
                cached_products = (
                    int(cached_products) if cached_products is not None else None
                )
            except Exception:
                cached_products = None
            rule_matches = smart_rule_counts.get(gid) if smart else None
            if smart and rule_matches is not None:
                products = rule_matches
            elif shopify_products is not None and cached_products is not None:
                products = max(int(shopify_products), int(cached_products))
            elif shopify_products is not None:
                products = shopify_products
            else:
                products = cached_products
            pending_summary = pending_counts.get(gid) or {}
            pending_add = int(pending_summary.get("add") or 0)
            pending_remove = int(pending_summary.get("remove") or 0)
            pending_ops = pending_add + pending_remove
            if not smart and products is not None and pending_ops > 0:
                products = max(int(products) + pending_add - pending_remove, 0)
            pending_metafields = int(changed_metafields_counts.get(collection_id, 0))
            image_url = self._resolve_collection_image_url(rec)
            sync_state = str(rec.get("sync_state") or "none").strip().lower() or "none"

            changed = False
            try:
                changed = int(rec.get("changed") or 0) == 1
            except Exception:
                changed = False
            if str(rec.get("changed_columns") or "").strip():
                changed = True
            if pending_ops > 0:
                changed = True
            if pending_metafields > 0:
                changed = True
            if sync_state in {"pending", "priority", "error"}:
                changed = True

            out.append(
                {
                    "id": rec.get("id"),
                    "shopify_gid": gid,
                    "_image_url": image_url,
                    "title": str(rec.get("title") or "").strip(),
                    "handle": str(rec.get("handle") or "").strip(),
                    "type": "Smart" if smart else "Manual",
                    "match": match,
                    "rule_matches": rule_matches,
                    "products": products,
                    "shopify_products_count": shopify_products,
                    "pending_add": pending_add,
                    "pending_remove": pending_remove,
                    "is_changed": changed,
                    "sync_state": sync_state,
                    "pending_ops": pending_ops,
                    "pending_metafields": pending_metafields,
                    "raw_json": rec.get("raw_json"),
                    "rule_set_json": rec.get("rule_set_json"),
                    "rule_set_value": rec.get("rule_set_value"),
                    "updated_at_shopify": rec.get("updated_at_shopify"),
                    "updated_at": rec.get("updated_at"),
                }
            )
        return out

    def _resolve_collection_image_url(self, rec: dict[str, Any]) -> str:
        url = str(rec.get("image_url") or "").strip()
        if url:
            return url
        raw = rec.get("raw_json")
        if not raw:
            return ""
        obj: dict[str, Any]
        if isinstance(raw, dict):
            obj = raw
        else:
            try:
                obj = json.loads(str(raw))
            except Exception:
                return ""
            if not isinstance(obj, dict):
                return ""
        image_obj = obj.get("image") if isinstance(obj.get("image"), dict) else {}
        if not image_obj:
            return ""
        for key in ("url", "src", "originalSrc"):
            value = str(image_obj.get(key) or "").strip()
            if value:
                return value
        return ""

    def _selected_records(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        sm = self.table.selectionModel()
        idxs = sm.selectedRows() if sm else []
        for idx in idxs:
            src = self.proxy.mapToSource(idx)
            if not src.isValid():
                continue
            rec = self.model.row_at(src.row())
            if rec:
                out.append(rec)
        return out

    def _selected_gids(self) -> list[str]:
        gids: list[str] = []
        seen: set[str] = set()
        for rec in self._selected_records():
            gid = str(rec.get("shopify_gid") or "").strip()
            if gid and gid not in seen:
                seen.add(gid)
                gids.append(gid)
        return gids

    def _selected_collection_ids(self) -> list[int]:
        out: list[int] = []
        seen: set[int] = set()
        for rec in self._selected_records():
            try:
                collection_id = int(rec.get("id") or 0)
            except Exception:
                continue
            if collection_id <= 0 or collection_id in seen:
                continue
            seen.add(collection_id)
            out.append(collection_id)
        return out

    def _set_selected_sync_state(self, state: str) -> None:
        gids = self._selected_gids()
        if not gids:
            QMessageBox.information(self, "Collections", "No collections selected.")
            return
        if state == "pending":
            changed = self.db.mark_items_pending("collections", gids)
            message = f"{changed} collection(s) marked Pending."
        elif state == "priority":
            changed = self.db.mark_items_priority("collections", gids)
            message = f"{changed} collection(s) marked Priority."
        else:
            changed = self.db.clear_sync_state("collections", gids)
            message = f"Sync state cleared for {changed} collection(s)."
        self._reload_rows()
        QMessageBox.information(self, "Collections", message)

    def _mark_selected_pending(self) -> None:
        self._set_selected_sync_state("pending")

    def _mark_selected_priority(self) -> None:
        self._set_selected_sync_state("priority")

    def _clear_selected_sync_state(self) -> None:
        self._set_selected_sync_state("none")

    def _restore_selection(self, gids: list[str]) -> None:
        if not gids or self.table.selectionModel() is None:
            return
        wanted = set(gids)
        sm = self.table.selectionModel()
        sm.blockSignals(True)
        sm.clearSelection()
        for prow in range(self.proxy.rowCount()):
            idx = self.proxy.index(prow, 0)
            src = self.proxy.mapToSource(idx)
            if not src.isValid():
                continue
            rec = self.model.row_at(src.row())
            gid = str((rec or {}).get("shopify_gid") or "").strip()
            if gid and gid in wanted:
                sm.select(
                    idx,
                    QItemSelectionModel.SelectionFlag.Select
                    | QItemSelectionModel.SelectionFlag.Rows,
                )
        sm.blockSignals(False)

    def focus_collection(self, collection_gid: str | None) -> None:
        gid = str(collection_gid or "").strip()
        if not gid:
            return
        self._restore_selection([gid])
        target_idx = QModelIndex()
        for prow in range(self.proxy.rowCount()):
            idx = self.proxy.index(prow, 0)
            src = self.proxy.mapToSource(idx)
            if not src.isValid():
                continue
            rec = self.model.row_at(src.row()) or {}
            if str(rec.get("shopify_gid") or "").strip() == gid:
                target_idx = idx
                break
        if target_idx.isValid():
            self.table.setCurrentIndex(target_idx)
            self.table.scrollTo(target_idx, QAbstractItemView.ScrollHint.PositionAtCenter)
        self._on_selection_changed()

    def _reload_rows(self) -> None:
        selected = self._selected_gids()
        rows = self._load_collection_rows()
        self.model.set_rows(rows)
        self._apply_column_layout()
        self.proxy.set_search_text(str(self.search.text() or ""))
        self._restore_selection(selected)
        self._on_selection_changed()

    def _apply_column_layout(self) -> None:
        hdr = self.table.horizontalHeader()
        for idx in range(self.model.columnCount()):
            key = self.model.visible_columns[idx]
            if key == "image_thumb":
                hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.ResizeToContents)
                self.table.setColumnWidth(idx, 56)
            elif key == "title":
                hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.ResizeToContents)
                self.table.setColumnWidth(idx, max(self.table.columnWidth(idx), 280))
            elif key == "handle":
                hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.ResizeToContents)
                self.table.setColumnWidth(idx, max(self.table.columnWidth(idx), 220))
            else:
                hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.ResizeToContents)

    def _on_search_changed(self, text: str) -> None:
        self.proxy.set_search_text(text)
        self._on_selection_changed()

    def _on_selection_changed(self) -> None:
        total = self.model.rowCount()
        filtered = self.proxy.rowCount()
        selected = self._selected_records()
        changed_visible = 0
        for prow in range(filtered):
            idx = self.proxy.index(prow, 0)
            src = self.proxy.mapToSource(idx)
            if not src.isValid():
                continue
            rec = self.model.row_at(src.row()) or {}
            if bool(rec.get("is_changed")):
                changed_visible += 1

        self.info_line.setText(
            f"Filtered: {filtered} / {total} | Selected: {len(selected)} | Changed: {changed_visible}"
        )
        self.btn_mark_pending.setEnabled(len(selected) > 0)
        self.btn_mark_priority.setEnabled(len(selected) > 0)
        self.btn_clear_state.setEnabled(len(selected) > 0)
        self.btn_delete.setEnabled(len(selected) > 0)

        if len(selected) == 0:
            self.details_pane.set_collection(None)
        elif len(selected) == 1:
            self.details_pane.set_collection(selected[0])
        else:
            self.details_pane.show_multiple_selected(len(selected))

    def _on_new_collection(self) -> None:
        dlg = CollectionEditorDialog(
            self.client,
            mode="create",
            db=self.db,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        new_gid = str(dlg.saved_collection_gid or "").strip()
        self._reload_rows()
        if new_gid:
            self._restore_selection([new_gid])
            self._on_selection_changed()

    def _delete_local_collection(self, collection_gid: str) -> None:
        gid = str(collection_gid or "").strip()
        if not gid:
            return
        try:
            self.db.purge_local_collection(collection_gid=gid)
        except Exception:
            try:
                self.db.conn.rollback()
            except Exception:
                pass

    def _on_delete_selected(self) -> None:
        selected = self._selected_records()
        if not selected:
            return

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Queue collection delete")
        box.setText(f"Delete {len(selected)} collection(s)?")
        box.setInformativeText(
            "Existing Shopify collections will be queued for deletion and removed when you upload from the primary control surface. "
            "Local-only drafts are removed immediately."
        )
        btn_cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        btn_delete = box.addButton("Delete", QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(btn_cancel)
        box.exec()
        if box.clickedButton() is not btn_delete:
            return

        failures: list[str] = []
        for rec in selected:
            gid = str(rec.get("shopify_gid") or "").strip()
            title = str(rec.get("title") or gid or "(unknown)")
            if not gid:
                failures.append(f"{title}: missing Shopify ID")
                continue
            try:
                if self.db.is_local_collection_gid(gid):
                    self._delete_local_collection(gid)
                else:
                    self.db.mark_collection_deleted(gid)
            except Exception as e:
                failures.append(f"{title}: {e}")

        self._reload_rows()
        if failures:
            QMessageBox.warning(
                self,
                "Queue collection delete",
                "Some collections could not be deleted:\n\n" + "\n".join(failures[:20]),
            )

    def _on_upload_selected(self) -> None:
        self._mark_selected_pending()

    def _on_choose_columns(self) -> None:
        dlg = CollectionsColumnsDialog(self.model.visible_columns, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.model.set_visible_columns(dlg.selected_columns())
        self._apply_column_layout()

    def on_bulk_refresh(self) -> None:
        self._reload_rows()

    def set_bulk_status(self, mm: int | None, ss: int | None) -> None:
        _ = (mm, ss)
