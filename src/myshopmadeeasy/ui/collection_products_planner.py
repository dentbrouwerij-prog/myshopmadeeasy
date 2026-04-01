from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Set, Tuple

from PyQt6.QtCore import (
    Qt,
    QAbstractListModel,
    QAbstractTableModel,
    QModelIndex,
    QSize,
    QSortFilterProxyModel,
)
from PyQt6.QtGui import QColor, QFontMetrics, QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListView,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QStyledItemDelegate,
    QTableView,
    QVBoxLayout,
    QWidget,
    QHeaderView,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.filter_builder import FilterClause, clauses_from_json
from myshopmadeeasy.ui.saved_filters_dialog import SavedFiltersDialog
from myshopmadeeasy.ui.settings_store import app_settings
from myshopmadeeasy.ui.thumb_loader import ThumbLoader


class MembershipState:
    IN_COLLECTION = "IN_COLLECTION"
    NOT_IN_COLLECTION = "NOT_IN_COLLECTION"
    PENDING_ADD = "PENDING_ADD"
    PENDING_REMOVE = "PENDING_REMOVE"
    UNKNOWN = "UNKNOWN"


STATE_SHORT = {
    MembershipState.IN_COLLECTION: "IN",
    MembershipState.NOT_IN_COLLECTION: "OUT",
    MembershipState.PENDING_ADD: "+ADD",
    MembershipState.PENDING_REMOVE: "-DEL",
    MembershipState.UNKNOWN: "?",
}


STATE_LABEL = {
    MembershipState.IN_COLLECTION: "In collection",
    MembershipState.NOT_IN_COLLECTION: "Not in collection",
    MembershipState.PENDING_ADD: "Pending add",
    MembershipState.PENDING_REMOVE: "Pending remove",
    MembershipState.UNKNOWN: "Unknown",
}


STATE_COLORS = {
    MembershipState.IN_COLLECTION: QColor("#3FAF4D"),
    MembershipState.NOT_IN_COLLECTION: QColor("#FFFFFF"),
    MembershipState.PENDING_ADD: QColor("#9CCC65"),
    MembershipState.PENDING_REMOVE: QColor("#F39C12"),
    MembershipState.UNKNOWN: QColor("#B0B0B0"),
}


FRIENDLY_HEADERS = {
    "shopify_gid": "Shopify ID",
    "product_type": "Product Type",
    "body_html": "Description HTML",
    "seo_title": "SEO Title",
    "seo_description": "SEO Description",
    "template_suffix": "Template",
    "featured_thumb": "Thumb",
    "state": "State",
}


class PlannerColumnsDialog(QDialog):
    def __init__(self, available_cols: List[str], visible_cols: List[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Columns")
        self.resize(520, 620)

        self._checks: Dict[str, QCheckBox] = {}
        visible = set(visible_cols)

        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        outer.addWidget(scroll, 1)

        inner = QWidget()
        v = QVBoxLayout(inner)

        for col in available_cols:
            cb = QCheckBox(col)
            cb.setChecked(col in visible)
            self._checks[col] = cb
            v.addWidget(cb)

        v.addStretch(1)
        scroll.setWidget(inner)

        btns = QHBoxLayout()
        btn_ok = QPushButton("OK")
        btn_cancel = QPushButton("Cancel")
        btn_ok.clicked.connect(self.accept)
        btn_cancel.clicked.connect(self.reject)
        btns.addWidget(btn_cancel)
        btns.addWidget(btn_ok)
        outer.addLayout(btns)

    def selected_columns(self) -> List[str]:
        return [c for c, cb in self._checks.items() if cb.isChecked()]


class MembershipBorderDelegate(QStyledItemDelegate):
    def __init__(self, planner: "CollectionProductsPlannerWidget", parent=None) -> None:
        super().__init__(parent)
        self.planner = planner

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:  # type: ignore[override]
        super().paint(painter, option, index)
        if index.column() != 0:
            return
        row = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(row, dict):
            return
        state = row.get("membership_state")
        color = self.planner.state_color(state)
        if color is None:
            return
        painter.save()
        painter.setPen(QPen(color, 4))
        rect = option.rect
        painter.drawLine(rect.left(), rect.top(), rect.left(), rect.bottom())
        painter.restore()


class MembershipCardDelegate(QStyledItemDelegate):
    def __init__(self, planner: "CollectionProductsPlannerWidget", parent=None) -> None:
        super().__init__(parent)
        self.planner = planner

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:  # type: ignore[override]
        if self.planner.is_grid_thumb_only():
            icon = index.data(Qt.ItemDataRole.DecorationRole)
            if isinstance(icon, QIcon):
                size = option.decorationSize
                if not size.isValid():
                    size = option.rect.size()
                pix = icon.pixmap(size)
                if not pix.isNull():
                    rect = option.rect
                    x = rect.x() + (rect.width() - pix.width()) // 2
                    y = rect.y() + (rect.height() - pix.height()) // 2
                    painter.drawPixmap(x, y, pix)
            return
        super().paint(painter, option, index)
        row = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(row, dict):
            return
        state = row.get("membership_state")
        color = self.planner.state_color(state)
        if color is None:
            return
        painter.save()
        painter.setPen(QPen(color, 3))
        rect = option.rect.adjusted(1, 1, -1, -1)
        painter.drawRect(rect)
        painter.restore()


class CollectionProductsTableModel(QAbstractTableModel):
    def __init__(self, planner: "CollectionProductsPlannerWidget", parent=None) -> None:
        super().__init__(parent)
        self.planner = planner
        self.rows: List[Dict[str, Any]] = []
        self.visible_cols: List[str] = []

    def set_rows(self, rows: List[Dict[str, Any]]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def set_visible_columns(self, cols: List[str]) -> None:
        self.visible_cols = list(cols or [])
        self.layoutChanged.emit()

    def row_at(self, row: int) -> Optional[Dict[str, Any]]:
        if row < 0 or row >= len(self.rows):
            return None
        return self.rows[row]

    def refresh_thumbnails(self) -> None:
        if not self.rows:
            return
        col_idx = -1
        try:
            col_idx = self.visible_cols.index("featured_thumb")
        except ValueError:
            col_idx = -1
        if col_idx < 0:
            return
        top = self.index(0, col_idx)
        bottom = self.index(len(self.rows) - 1, col_idx)
        self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.DecorationRole])

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.visible_cols)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            try:
                col = self.visible_cols[section]
            except Exception:
                return None
            return FRIENDLY_HEADERS.get(col, col)
        return section + 1

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid():
            return None
        row = self.rows[index.row()]
        col_name = self.visible_cols[index.column()]

        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if col_name == "featured_thumb":
                return ""
            if col_name == "state":
                return row.get("state_short") or ""
            val = row.get(col_name)
            return "" if val is None else str(val)

        if role == Qt.ItemDataRole.DecorationRole and col_name == "featured_thumb":
            url = row.get("_thumb_url") or ""
            if not url:
                return None
            pix = self.planner.thumb_loader.get(url, cache_role="primary_thumb")
            if pix is None:
                self.planner.thumb_loader.request(url, cache_role="primary_thumb")
                return self.planner.thumb_loader.placeholder_icon(28)
            scaled = pix.scaled(28, 28, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            return QIcon(scaled)

        if role == Qt.ItemDataRole.ToolTipRole:
            return row.get("state_label") or ""

        if role == Qt.ItemDataRole.TextAlignmentRole and col_name == "state":
            return int(Qt.AlignmentFlag.AlignCenter)

        if role == Qt.ItemDataRole.UserRole:
            return row

        return None


class CollectionProductsGridModel(QAbstractListModel):
    def __init__(self, planner: "CollectionProductsPlannerWidget", parent=None) -> None:
        super().__init__(parent)
        self.planner = planner
        self.rows: List[Dict[str, Any]] = []
        self.visible_cols: List[str] = []
        self._thumb_only_mode = False

    def set_rows(self, rows: List[Dict[str, Any]]) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def set_visible_columns(self, cols: List[str]) -> None:
        self.visible_cols = list(cols or [])
        self.layoutChanged.emit()

    def _card_text_columns(self) -> List[str]:
        exclude = {
            "id",
            "shopify_gid",
            "raw_json",
            "featured_thumb",
            "changed",
            "changed_columns",
            "details_loaded",
            "variants_count",
            "images_count",
            "metafields_count",
            "options_count",
            "state",
        }
        return [c for c in self.visible_cols if c not in exclude]

    def set_thumb_only_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if self._thumb_only_mode == enabled:
            return
        self._thumb_only_mode = enabled
        if self.rows:
            top = self.index(0, 0)
            bottom = self.index(len(self.rows) - 1, 0)
            self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole])

    def is_thumb_only_mode(self) -> bool:
        return bool(self._thumb_only_mode)

    def row_at(self, row: int) -> Optional[Dict[str, Any]]:
        if row < 0 or row >= len(self.rows):
            return None
        return self.rows[row]

    def refresh_thumbnails(self) -> None:
        if not self.rows:
            return
        top = self.index(0, 0)
        bottom = self.index(len(self.rows) - 1, 0)
        self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.DecorationRole])

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid():
            return None
        row = self.rows[index.row()]

        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            if self._thumb_only_mode:
                return ""
            display_cols = self._card_text_columns()
            if not display_cols:
                return ""
            lines: List[str] = []
            for col in display_cols[:3]:
                val = row.get(col)
                if val is None:
                    continue
                text = str(val).strip()
                if text:
                    lines.append(text)
            return "\n".join(lines)

        if role == Qt.ItemDataRole.DecorationRole:
            icon_px = 64
            try:
                size = self.planner.grid.iconSize()
                if size.isValid():
                    icon_px = max(32, min(size.width(), size.height()))
            except Exception:
                pass
            url = row.get("_thumb_url") or ""
            if not url:
                return self.planner.thumb_loader.placeholder_icon(icon_px)
            pix = self.planner.thumb_loader.get(url, cache_role="primary_thumb")
            if pix is None:
                self.planner.thumb_loader.request(url, cache_role="primary_thumb")
                return self.planner.thumb_loader.placeholder_icon(icon_px)
            scaled = pix.scaled(icon_px, icon_px, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            return QIcon(scaled)

        if role == Qt.ItemDataRole.ToolTipRole:
            return row.get("state_label") or ""

        if role == Qt.ItemDataRole.UserRole:
            return row

        return None


class CollectionProductsPlannerWidget(QWidget):
    def __init__(
        self,
        db: ProductDatabase,
        *,
        collection_gid: str,
        thumb_ns: Optional[str] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.db = db
        self.collection_gid = collection_gid or ""
        self._settings = app_settings()
        self._db_error_shown: Set[str] = set()

        self._has_collection_cache = self._table_exists("collection_products_cache", "Collection cache")
        self._has_pending_ops = self._table_exists("collection_membership_ops", "Pending ops")

        self._product_cols = self._load_product_columns()
        self._available_cols = ["state", "featured_thumb"] + self._product_cols

        self._cols_settings_key = self._build_columns_settings_key(thumb_ns)
        self._visible_cols = self._load_visible_columns()

        self._filters: List[FilterClause] = []
        self._safe_db("Saved filters", lambda: self.db.ensure_default_ui_filters(), None, key="filters_default")
        self._load_saved_filters()

        self._base_in_collection_gids: Set[str] = set()
        self._membership_known = False

        self._pending_add_db: Set[str] = set()
        self._pending_remove_db: Set[str] = set()
        self._pending_add_ui: Set[str] = set()
        self._pending_remove_ui: Set[str] = set()

        self._page_index = 0
        self._page_size = 200
        self._total_count = 0
        self._rows: List[Dict[str, Any]] = []

        self.thumb_loader = ThumbLoader(self)
        self.thumb_loader.updated.connect(self._on_thumbs_updated)
        self._configure_thumb_namespace(thumb_ns)

        self._build_ui()
        self._refresh_membership_sources()
        self._reload_pending_from_db()
        self._reload_page()

    def _load_product_columns(self) -> List[str]:
        cols = self._safe_db(
            "Products",
            lambda: list(self.db.get_products_table_columns()),
            ["id", "shopify_gid", "title", "handle", "vendor", "status"],
            key="products_cols",
        )
        return list(cols or ["id", "shopify_gid", "title", "handle", "vendor", "status"])

    def _build_columns_settings_key(self, thumb_ns: Optional[str]) -> str:
        key_source = self.collection_gid or thumb_ns or "global"
        try:
            ns = hashlib.sha1(str(key_source).encode("utf-8"), usedforsecurity=False).hexdigest()
        except Exception:
            ns = "global"
        return f"ui/collection_products_planner/visible_columns/{ns}"

    def _configure_thumb_namespace(self, thumb_ns: Optional[str]) -> None:
        if thumb_ns:
            try:
                self.thumb_loader.set_namespace(str(thumb_ns))
                return
            except Exception:
                pass
        try:
            coll_hash = hashlib.sha1(self.collection_gid.encode("utf-8"), usedforsecurity=False).hexdigest()
        except Exception:
            coll_hash = "collection"
        self.thumb_loader.set_namespace(f"collection_planner/{coll_hash}")

    def _load_visible_columns(self) -> List[str]:
        raw = self._settings.value(self._cols_settings_key, "")
        if raw:
            try:
                cols = json.loads(str(raw))
                if isinstance(cols, list):
                    return [c for c in cols if c in self._available_cols]
            except Exception:
                pass
        default_cols = ["state", "featured_thumb", "title", "vendor", "status"]
        return [c for c in default_cols if c in self._available_cols]

    def _save_visible_columns(self, cols: List[str]) -> None:
        self._settings.setValue(self._cols_settings_key, json.dumps(cols))

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)

        top = QHBoxLayout()

        legend = QVBoxLayout()
        legend.addWidget(self._legend_label("Green border: In collection", STATE_COLORS[MembershipState.IN_COLLECTION]))
        legend.addWidget(self._legend_label("Orange border: Pending remove", STATE_COLORS[MembershipState.PENDING_REMOVE]))
        legend.addWidget(self._legend_label("Light green border: Pending add", STATE_COLORS[MembershipState.PENDING_ADD]))
        legend.addWidget(self._legend_label("White: Not in collection", STATE_COLORS[MembershipState.NOT_IN_COLLECTION]))
        legend.addWidget(self._legend_label("Gray: Unknown (run bulk sync)", STATE_COLORS[MembershipState.UNKNOWN]))

        legend_wrap = QFrame()
        legend_wrap.setLayout(legend)
        top.addWidget(legend_wrap)

        self.chk_show_all = QCheckBox("Show all products")
        self.chk_show_all.setChecked(False)
        top.addWidget(self.chk_show_all)

        top.addWidget(QLabel("Page size"))
        self.page_size = QSpinBox()
        self.page_size.setRange(25, 2000)
        self.page_size.setValue(self._page_size)
        top.addWidget(self.page_size)

        self.btn_prev = QPushButton("Prev")
        self.btn_next = QPushButton("Next")
        self.page_label = QLabel("Page 1 / 1")
        top.addWidget(self.btn_prev)
        top.addWidget(self.btn_next)
        top.addWidget(self.page_label)

        top.addStretch(1)

        self.btn_columns = QPushButton("Columns...")
        self.btn_saved_filters = QPushButton("Saved filters...")
        self.btn_view_toggle = QPushButton("Table/Grid")
        self.btn_apply = QPushButton("Apply pending changes")
        self.btn_clear = QPushButton("Clear pending")

        top.addWidget(self.btn_columns)
        top.addWidget(self.btn_saved_filters)
        top.addWidget(self.btn_view_toggle)
        top.addWidget(self.btn_apply)
        top.addWidget(self.btn_clear)

        outer.addLayout(top)

        counts_row = QHBoxLayout()
        self.pending_label = QLabel("Pending: +0 / -0")
        self.counts_label = QLabel("In collection: 0 | Shown: 0")
        counts_row.addWidget(self.pending_label)
        counts_row.addStretch(1)
        counts_row.addWidget(self.counts_label)
        outer.addLayout(counts_row)

        self.warning_label = QLabel("")
        self.warning_label.setStyleSheet("QLabel { color: #a26b00; }")
        self.warning_label.setVisible(False)
        outer.addWidget(self.warning_label)

        self.stack = QStackedWidget()
        outer.addWidget(self.stack, 1)

        self.table = QTableView()
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setSortingEnabled(True)
        self.table.doubleClicked.connect(self._on_table_double_click)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._on_table_context_menu)
        self.table.setItemDelegate(MembershipBorderDelegate(self, self.table))

        self.table_model = CollectionProductsTableModel(self, self.table)
        self.table_model.set_visible_columns(self._visible_cols)
        self.table_proxy = QSortFilterProxyModel(self.table)
        self.table_proxy.setSourceModel(self.table_model)
        self.table_proxy.setSortCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.table.setModel(self.table_proxy)
        self._configure_table_header()

        self.stack.addWidget(self.table)

        self.grid = QListView()
        self.grid.setViewMode(QListView.ViewMode.IconMode)
        self.grid.setFlow(QListView.Flow.LeftToRight)
        self.grid.setWrapping(True)
        self.grid.setResizeMode(QListView.ResizeMode.Adjust)
        self.grid.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.grid.setSpacing(6)
        self.grid.setWordWrap(True)
        self.grid.setUniformItemSizes(True)
        self.grid.doubleClicked.connect(self._on_grid_double_click)
        self.grid.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.grid.customContextMenuRequested.connect(self._on_grid_context_menu)
        self.grid.setItemDelegate(MembershipCardDelegate(self, self.grid))

        self.grid_model = CollectionProductsGridModel(self, self.grid)
        self.grid_model.set_visible_columns(self._visible_cols)
        self.grid.setModel(self.grid_model)
        self._grid_base_stylesheet = self.grid.styleSheet()
        self._apply_grid_thumb_only()

        self.stack.addWidget(self.grid)

        self.chk_show_all.toggled.connect(self._on_show_all_toggled)
        self.page_size.valueChanged.connect(self._on_page_size_changed)
        self.btn_prev.clicked.connect(self._on_prev_page)
        self.btn_next.clicked.connect(self._on_next_page)
        self.btn_columns.clicked.connect(self._on_columns)
        self.btn_saved_filters.clicked.connect(self._on_saved_filters)
        self.btn_view_toggle.clicked.connect(self._on_view_toggle)
        self.btn_apply.clicked.connect(self._on_apply_pending)
        self.btn_clear.clicked.connect(self._on_clear_pending)

        self._sync_pending_buttons()
        self._sync_warnings()

    def _legend_label(self, text: str, color: QColor) -> QLabel:
        lbl = QLabel(text)
        lbl.setStyleSheet(
            f"QLabel {{ border-left: 5px solid {color.name()}; padding-left: 6px; color: #333; }}"
        )
        return lbl

    def _report_db_error(self, key: str, title: str, err: Exception) -> None:
        if key in self._db_error_shown:
            return
        self._db_error_shown.add(key)
        QMessageBox.critical(self, title, str(err))

    def _safe_db(self, title: str, fn, default, *, key: str) -> Any:
        try:
            return fn()
        except Exception as e:
            self._report_db_error(key, title, e)
            return default

    def _table_exists(self, name: str, title: str) -> bool:
        try:
            row = self.db.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1;",
                (name,),
            ).fetchone()
            return row is not None
        except Exception as e:
            self._report_db_error(f"table_{name}", title, e)
            return False

    def state_color(self, state: Optional[str]) -> Optional[QColor]:
        if not state:
            return None
        return STATE_COLORS.get(state)

    def _configure_table_header(self) -> None:
        try:
            hdr = self.table.horizontalHeader()
            for idx, col in enumerate(self._visible_cols):
                if col in {"state", "featured_thumb", "id"}:
                    hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.ResizeToContents)
                else:
                    hdr.setSectionResizeMode(idx, QHeaderView.ResizeMode.Stretch)
        except Exception:
            pass

    def _compute_thumb_only(self) -> bool:
        visible_set = set(self._visible_cols)
        if "featured_thumb" not in visible_set:
            return False
        text_fields = {"title", "vendor", "status", "tags", "product_type"}
        return not bool(visible_set & text_fields)

    def is_grid_thumb_only(self) -> bool:
        try:
            return self.grid_model.is_thumb_only_mode()
        except Exception:
            return False

    def _apply_grid_thumb_only(self) -> None:
        thumb_only = self._compute_thumb_only()
        try:
            self.grid_model.set_thumb_only_mode(thumb_only)
        except Exception:
            pass
        base = getattr(self, "_grid_base_stylesheet", "")
        if thumb_only:
            self.grid.setStyleSheet(f"{base} QListView::item {{ color: transparent; }}")
            self.grid.setWordWrap(False)
        else:
            self.grid.setStyleSheet(base)
            self.grid.setWordWrap(True)
        self._apply_grid_layout(thumb_only=thumb_only)
        self.grid.viewport().update()

    def _apply_grid_layout(self, *, thumb_only: Optional[bool] = None) -> None:
        if thumb_only is None:
            thumb_only = self._compute_thumb_only()

        if thumb_only:
            viewport_w = max(320, self.grid.viewport().width())
            target = 240
            cols = max(1, viewport_w // target)
            card_w = max(180, viewport_w // cols)
            card_h = card_w

            padding = 6
            icon_w = max(96, card_w - padding * 2)
            icon_h = max(96, card_h - padding * 2)
            self.grid.setIconSize(QSize(icon_w, icon_h))
        else:
            padding = 6
            gap = 4
            icon_px = 72
            fm = QFontMetrics(self.grid.font())
            exclude = {
                "id",
                "shopify_gid",
                "raw_json",
                "featured_thumb",
                "changed",
                "changed_columns",
                "details_loaded",
                "variants_count",
                "images_count",
                "metafields_count",
                "options_count",
                "state",
            }
            text_cols = [c for c in self._visible_cols if c not in exclude]
            lines = min(3, len(text_cols))
            text_h = lines * fm.lineSpacing()

            card_w = 270
            card_h = padding + max(icon_px, 64) + gap + text_h + padding
            self.grid.setIconSize(QSize(icon_px, icon_px))

        self.grid.setGridSize(QSize(card_w, card_h))

    def _on_thumbs_updated(self) -> None:
        self.table_model.refresh_thumbnails()
        self.grid_model.refresh_thumbnails()

    def _load_saved_filters(self) -> None:
        self._filters = []
        rows = self._safe_db(
            "Saved filters",
            lambda: self.db.list_ui_filters("products"),
            [],
            key="filters_list",
        )
        for rec in rows:
            if not rec.get("is_enabled"):
                continue
            clauses = clauses_from_json(str(rec.get("definition_json") or ""))
            self._filters.extend(clauses)

    def _refresh_membership_sources(self) -> None:
        self._base_in_collection_gids = set()
        self._membership_known = False
        if not self.collection_gid:
            return
        if not self._has_collection_cache:
            self._membership_known = False
            return

        gids = self._safe_db(
            "Collection cache",
            lambda: self.db.list_collection_product_gids_from_cache(self.collection_gid),
            [],
            key="cache_gids",
        )
        self._base_in_collection_gids = set(gids or [])
        self._membership_known = bool(self._base_in_collection_gids)

        sync = self._safe_db(
            "Collection cache",
            lambda: self.db.get_collection_products_sync(self.collection_gid),
            {},
            key="cache_sync",
        )
        if sync and sync.get("updated_at"):
            self._membership_known = True

    def _reload_pending_from_db(self) -> None:
        if not self._has_pending_ops:
            pending = {"add": set(), "remove": set()}
        else:
            pending = self._safe_db(
                "Pending ops",
                lambda: self.db.list_pending_collection_ops(self.collection_gid),
                {"add": set(), "remove": set()},
                key="pending_list",
            )
        self._pending_add_db = set(pending.get("add") or set())
        self._pending_remove_db = set(pending.get("remove") or set())
        self._pending_add_ui = set(self._pending_add_db)
        self._pending_remove_ui = set(self._pending_remove_db)
        self._update_pending_label()
        self._sync_pending_buttons()
        self._sync_warnings()

    def _update_pending_label(self) -> None:
        self.pending_label.setText(
            f"Pending: +{len(self._pending_add_ui)} / -{len(self._pending_remove_ui)}"
        )

    def _update_counts_label(self, shown_total: int) -> None:
        self.counts_label.setText(
            f"In collection: {len(self._base_in_collection_gids)} | Shown: {shown_total}"
        )

    def _sync_pending_buttons(self) -> None:
        has_any = bool(
            self._pending_add_ui
            or self._pending_remove_ui
            or self._pending_add_db
            or self._pending_remove_db
        )
        has_changes = (
            self._pending_add_ui != self._pending_add_db
            or self._pending_remove_ui != self._pending_remove_db
        )
        self.btn_apply.setEnabled(has_changes and self._has_pending_ops)
        self.btn_clear.setEnabled(has_any and self._has_pending_ops)

    def _sync_warnings(self) -> None:
        messages: List[str] = []
        if not self._has_collection_cache:
            messages.append("Collection cache is missing; membership is unknown.")
        if not self._has_pending_ops:
            messages.append("Pending ops table is missing; apply/clear is disabled.")
        if not messages:
            self.warning_label.setVisible(False)
            self.warning_label.setText("")
            return
        self.warning_label.setText(" ".join(messages))
        self.warning_label.setVisible(True)

    def _collect_select_columns(self) -> List[str]:
        cols: List[str] = ["id", "shopify_gid", "title"]
        for c in self._visible_cols:
            if c in self._product_cols and c not in cols:
                cols.append(c)
        for f in self._filters:
            if f.column in self._product_cols and f.column not in cols:
                cols.append(f.column)
        return cols

    def _build_filter_sql(self) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        for f in self._filters:
            col = f.column
            if col not in self._product_cols:
                continue
            col_expr = f"p.{col}"

            if f.op == "is_empty":
                clauses.append(f"({col_expr} IS NULL OR TRIM({col_expr})='')")
                continue
            if f.op == "not_empty":
                clauses.append(f"({col_expr} IS NOT NULL AND TRIM({col_expr})!='')")
                continue

            if f.op in {">", ">=", "<", "<="}:
                try:
                    val = float(f.value)
                except Exception:
                    clauses.append("1=0")
                    continue
                clauses.append(f"CAST({col_expr} AS REAL) {f.op} ?")
                params.append(val)
                continue

            case_sensitive = bool(getattr(f, "case_sensitive", False))
            if case_sensitive:
                left = col_expr
                val = str(f.value or "")
            else:
                left = f"LOWER({col_expr})"
                val = str(f.value or "").lower()

            if f.op == "contains":
                clauses.append(f"{left} LIKE ?")
                params.append(f"%{val}%")
            elif f.op == "starts":
                clauses.append(f"{left} LIKE ?")
                params.append(f"{val}%")
            elif f.op == "ends":
                clauses.append(f"{left} LIKE ?")
                params.append(f"%{val}")
            elif f.op == "=":
                clauses.append(f"{left} = ?")
                params.append(val)
            elif f.op == "!=":
                clauses.append(f"{left} != ?")
                params.append(val)

        return " AND ".join(clauses), params

    def _build_base_where(self) -> Tuple[str, List[Any]]:
        if self.chk_show_all.isChecked():
            return "", []

        if not self._has_collection_cache:
            return "", []

        if not self.collection_gid:
            return "1=0", []

        extra_gids = (self._pending_add_ui | self._pending_remove_ui) - self._base_in_collection_gids
        base_parts: List[str] = []
        params: List[Any] = []

        base_parts.append(
            "p.shopify_gid IN (SELECT product_gid FROM collection_products_cache WHERE collection_gid=?)"
        )
        params.append(self.collection_gid)

        if extra_gids:
            placeholders = ",".join("?" for _ in extra_gids)
            base_parts.append(f"p.shopify_gid IN ({placeholders})")
            params.extend(sorted(extra_gids))

        if not base_parts:
            return "1=0", []

        return "(" + " OR ".join(base_parts) + ")", params

    def _fetch_page(self) -> Tuple[List[Dict[str, Any]], int]:
        select_cols = self._collect_select_columns()
        filter_sql, filter_params = self._build_filter_sql()
        base_where, base_params = self._build_base_where()

        where_parts: List[str] = []
        params: List[Any] = []
        if base_where:
            where_parts.append(base_where)
            params.extend(base_params)
        if filter_sql:
            where_parts.append(filter_sql)
            params.extend(filter_params)
        where_sql = " AND ".join(where_parts)

        count_sql = f"SELECT COUNT(1) FROM products p"
        if where_sql:
            count_sql += f" WHERE {where_sql}"

        def _count() -> int:
            row = self.db.conn.execute(count_sql, tuple(params)).fetchone()
            return int(row[0]) if row else 0

        total = self._safe_db("Products", _count, 0, key="count_products")

        total_pages = max(1, math.ceil(total / max(1, self._page_size)))
        if self._page_index >= total_pages:
            self._page_index = max(0, total_pages - 1)

        sql = f"SELECT {', '.join(select_cols)} FROM products p"
        if where_sql:
            sql += f" WHERE {where_sql}"
        sql += " ORDER BY p.id DESC LIMIT ? OFFSET ?"
        params_page = list(params) + [int(self._page_size), int(self._page_index * self._page_size)]

        def _select() -> List[Dict[str, Any]]:
            rows = self.db.conn.execute(sql, tuple(params_page)).fetchall()
            return [dict(r) for r in rows]

        data = self._safe_db("Products", _select, [], key="select_products")
        if data is None:
            data = []
        return data, total

    def _attach_thumbnails(self, rows: List[Dict[str, Any]]) -> None:
        ids: List[int] = []
        for r in rows:
            try:
                pid = int(r.get("id"))
            except Exception:
                continue
            ids.append(pid)
        if not ids:
            for r in rows:
                r["_thumb_url"] = ""
            return

        thumb_map: Dict[int, str] = {}
        def _fetch_media() -> Dict[int, str]:
            local_map: Dict[int, str] = {}
            for i in range(0, len(ids), 800):
                batch = ids[i:i + 800]
                q = ",".join("?" for _ in batch)
                rows_media = self.db.conn.execute(
                    f"""
                    SELECT product_id, url
                      FROM product_media
                     WHERE product_id IN ({q})
                       AND url IS NOT NULL
                       AND url != ''
                       AND (media_type IS NULL OR media_type='' OR LOWER(media_type) IN ('mediaimage','image'))
                     ORDER BY product_id, COALESCE(position, 999999), id
                    """,
                    tuple(batch),
                ).fetchall()
                for pid, url in rows_media:
                    if pid in local_map:
                        continue
                    u = (str(url) if url is not None else "").strip()
                    if not u:
                        continue
                    local_map[int(pid)] = u
            return local_map

        thumb_map = self._safe_db("Thumbnails", _fetch_media, {}, key="thumbs_media")
        if thumb_map is None:
            thumb_map = {}

        for r in rows:
            try:
                pid = int(r.get("id"))
            except Exception:
                pid = None
            r["_thumb_url"] = thumb_map.get(pid, "") if pid is not None else ""

    def _apply_membership_state(self, row: Dict[str, Any]) -> None:
        gid = str(row.get("shopify_gid") or "")
        state = self._state_for_gid(gid)
        row["membership_state"] = state
        row["state_short"] = STATE_SHORT.get(state, "?")
        row["state_label"] = STATE_LABEL.get(state, "")

    def _state_for_gid(self, gid: str) -> str:
        if gid in self._pending_remove_ui:
            return MembershipState.PENDING_REMOVE
        if gid in self._pending_add_ui:
            return MembershipState.PENDING_ADD
        if gid in self._base_in_collection_gids:
            return MembershipState.IN_COLLECTION
        if self._membership_known:
            return MembershipState.NOT_IN_COLLECTION
        return MembershipState.UNKNOWN

    def _reload_page(self) -> None:
        rows, total = self._fetch_page()
        for r in rows:
            self._apply_membership_state(r)
        self._attach_thumbnails(rows)
        self._rows = rows
        self._total_count = total
        self.table_model.set_rows(self._rows)
        self.grid_model.set_rows(self._rows)
        self._update_paging_controls()
        self._update_counts_label(total)
        self._update_pending_label()
        self._sync_pending_buttons()

    def _update_paging_controls(self) -> None:
        total_pages = max(1, math.ceil(self._total_count / max(1, self._page_size)))
        self.page_label.setText(f"Page {self._page_index + 1} / {total_pages}")
        self.btn_prev.setEnabled(self._page_index > 0)
        self.btn_next.setEnabled(self._page_index + 1 < total_pages)

    def _on_show_all_toggled(self, checked: bool) -> None:
        self._page_index = 0
        self._reload_page()

    def _on_page_size_changed(self, value: int) -> None:
        self._page_size = int(value)
        self._page_index = 0
        self._reload_page()

    def _on_prev_page(self) -> None:
        if self._page_index <= 0:
            return
        self._page_index -= 1
        self._reload_page()

    def _on_next_page(self) -> None:
        self._page_index += 1
        self._reload_page()

    def _on_columns(self) -> None:
        dlg = PlannerColumnsDialog(self._available_cols, self._visible_cols, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        cols = dlg.selected_columns()
        if not cols:
            QMessageBox.information(self, "Columns", "Please select at least one column.")
            return
        self._visible_cols = [c for c in cols if c in self._available_cols]
        self._save_visible_columns(self._visible_cols)
        self.table_model.set_visible_columns(self._visible_cols)
        self.grid_model.set_visible_columns(self._visible_cols)
        self._configure_table_header()
        self._apply_grid_thumb_only()
        self._reload_page()

    def _on_saved_filters(self) -> None:
        dlg = SavedFiltersDialog(self.db, "products", self._product_cols, self)
        dlg.filters_changed.connect(self._on_filters_changed)
        dlg.exec()

    def _on_filters_changed(self) -> None:
        self._load_saved_filters()
        self._page_index = 0
        self._reload_page()

    def _on_view_toggle(self) -> None:
        next_idx = 1 if self.stack.currentIndex() == 0 else 0
        self.stack.setCurrentIndex(next_idx)
        if next_idx == 1:
            self._apply_grid_thumb_only()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if self.stack.currentIndex() == 1:
            self._apply_grid_layout()

    def _current_row_from_index(self, index: QModelIndex, *, table: bool) -> Optional[Dict[str, Any]]:
        if not index.isValid():
            return None
        if table:
            src_idx = self.table_proxy.mapToSource(index)
            return self.table_model.row_at(src_idx.row())
        return self.grid_model.row_at(index.row())

    def _on_table_double_click(self, index: QModelIndex) -> None:
        row = self._current_row_from_index(index, table=True)
        if not row:
            return
        self._toggle_gid(str(row.get("shopify_gid") or ""))

    def _on_grid_double_click(self, index: QModelIndex) -> None:
        row = self._current_row_from_index(index, table=False)
        if not row:
            return
        self._toggle_gid(str(row.get("shopify_gid") or ""))

    def _toggle_gid(self, gid: str) -> None:
        if not self._has_collection_cache:
            QMessageBox.information(
                self,
                "Membership",
                "Collection cache is missing. Run Bulk Sync first.",
            )
            return
        if not gid:
            return
        state = self._state_for_gid(gid)
        if state == MembershipState.UNKNOWN:
            QMessageBox.information(
                self,
                "Membership",
                "Membership is unknown for this collection. Run Bulk Sync first.",
            )
            return
        if state == MembershipState.IN_COLLECTION:
            self._pending_remove_ui.add(gid)
            self._pending_add_ui.discard(gid)
        elif state == MembershipState.PENDING_REMOVE:
            self._pending_remove_ui.discard(gid)
        elif state == MembershipState.NOT_IN_COLLECTION:
            self._pending_add_ui.add(gid)
            self._pending_remove_ui.discard(gid)
        elif state == MembershipState.PENDING_ADD:
            self._pending_add_ui.discard(gid)

        self._refresh_rows_for_gids({gid})

    def _refresh_rows_for_gids(self, gids: Set[str]) -> None:
        if not gids:
            return
        row_indices: List[int] = []
        for idx, row in enumerate(self._rows):
            gid = str(row.get("shopify_gid") or "")
            if gid in gids:
                self._apply_membership_state(row)
                row_indices.append(idx)

        if row_indices:
            top = min(row_indices)
            bottom = max(row_indices)
            self.table_model.dataChanged.emit(
                self.table_model.index(top, 0),
                self.table_model.index(bottom, max(0, self.table_model.columnCount() - 1)),
                [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.UserRole],
            )
            self.grid_model.dataChanged.emit(
                self.grid_model.index(top, 0),
                self.grid_model.index(bottom, 0),
                [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.DecorationRole, Qt.ItemDataRole.UserRole],
            )

        self._update_pending_label()
        self._sync_pending_buttons()

        if not self.chk_show_all.isChecked():
            for gid in gids:
                if (
                    gid not in self._base_in_collection_gids
                    and gid not in self._pending_add_ui
                    and gid not in self._pending_remove_ui
                ):
                    self._reload_page()
                    break

    def _selection_gids(self, *, table: bool) -> Set[str]:
        gids: Set[str] = set()
        if table:
            sel = self.table.selectionModel()
            if sel is None:
                return gids
            for idx in sel.selectedRows():
                row = self._current_row_from_index(idx, table=True)
                if not row:
                    continue
                gid = str(row.get("shopify_gid") or "")
                if gid:
                    gids.add(gid)
            return gids

        sel = self.grid.selectionModel()
        if sel is None:
            return gids
        for idx in sel.selectedIndexes():
            row = self._current_row_from_index(idx, table=False)
            if not row:
                continue
            gid = str(row.get("shopify_gid") or "")
            if gid:
                gids.add(gid)
        return gids

    def _on_table_context_menu(self, pos) -> None:
        self._show_context_menu(pos, table=True)

    def _on_grid_context_menu(self, pos) -> None:
        self._show_context_menu(pos, table=False)

    def _show_context_menu(self, pos, *, table: bool) -> None:
        if not self._has_collection_cache:
            QMessageBox.information(
                self,
                "Membership",
                "Collection cache is missing. Run Bulk Sync first.",
            )
            return
        gids = self._selection_gids(table=table)
        if not gids:
            return
        states = {gid: self._state_for_gid(gid) for gid in gids}

        any_add = any(state == MembershipState.NOT_IN_COLLECTION for state in states.values())
        any_remove = any(state == MembershipState.IN_COLLECTION for state in states.values())
        any_undo = any(
            state in {MembershipState.PENDING_ADD, MembershipState.PENDING_REMOVE}
            for state in states.values()
        )

        menu = QMenu(self)
        act_add = menu.addAction("Mark for add")
        act_remove = menu.addAction("Mark for remove")
        act_undo = menu.addAction("Undo pending change")

        act_add.setEnabled(any_add)
        act_remove.setEnabled(any_remove)
        act_undo.setEnabled(any_undo)

        view = self.table if table else self.grid
        action = menu.exec(view.viewport().mapToGlobal(pos))
        if action is None:
            return
        if action == act_add:
            self._mark_for_add(gids)
        elif action == act_remove:
            self._mark_for_remove(gids)
        elif action == act_undo:
            self._undo_pending(gids)

    def _mark_for_add(self, gids: Set[str]) -> None:
        changed: Set[str] = set()
        for gid in gids:
            if self._state_for_gid(gid) != MembershipState.NOT_IN_COLLECTION:
                continue
            self._pending_add_ui.add(gid)
            self._pending_remove_ui.discard(gid)
            changed.add(gid)
        self._refresh_rows_for_gids(changed)

    def _mark_for_remove(self, gids: Set[str]) -> None:
        changed: Set[str] = set()
        for gid in gids:
            if self._state_for_gid(gid) != MembershipState.IN_COLLECTION:
                continue
            self._pending_remove_ui.add(gid)
            self._pending_add_ui.discard(gid)
            changed.add(gid)
        self._refresh_rows_for_gids(changed)

    def _undo_pending(self, gids: Set[str]) -> None:
        changed: Set[str] = set()
        for gid in gids:
            if gid in self._pending_add_ui or gid in self._pending_remove_ui:
                self._pending_add_ui.discard(gid)
                self._pending_remove_ui.discard(gid)
                changed.add(gid)
        self._refresh_rows_for_gids(changed)

    def _on_apply_pending(self) -> None:
        if not self._has_pending_ops:
            QMessageBox.information(
                self,
                "Pending ops",
                "Pending ops table is missing in this database.",
            )
            return
        if (
            self._pending_add_ui == self._pending_add_db
            and self._pending_remove_ui == self._pending_remove_db
        ):
            return
        try:
            self.db.conn.execute("BEGIN")

            remove_add = self._pending_add_db - self._pending_add_ui
            remove_remove = self._pending_remove_db - self._pending_remove_ui

            for gid in remove_add:
                self.db.remove_pending_collection_ops(self.collection_gid, gid, "ADD", commit=False)
            for gid in remove_remove:
                self.db.remove_pending_collection_ops(self.collection_gid, gid, "REMOVE", commit=False)

            to_add = self._pending_add_ui - self._pending_add_db
            to_remove = self._pending_remove_ui - self._pending_remove_db

            for gid in to_add:
                self.db.remove_pending_collection_ops(self.collection_gid, gid, "REMOVE", commit=False)
            for gid in to_remove:
                self.db.remove_pending_collection_ops(self.collection_gid, gid, "ADD", commit=False)

            if to_add:
                self.db.add_collection_membership_ops(
                    self.collection_gid,
                    sorted(to_add),
                    "ADD",
                    commit=False,
                )
            if to_remove:
                self.db.add_collection_membership_ops(
                    self.collection_gid,
                    sorted(to_remove),
                    "REMOVE",
                    commit=False,
                )

            self.db.conn.commit()
        except Exception as e:
            try:
                self.db.conn.rollback()
            except Exception:
                pass
            QMessageBox.critical(self, "Apply pending changes", str(e))
            return

        self._reload_pending_from_db()
        self._reload_page()

    def _on_clear_pending(self) -> None:
        if not self._has_pending_ops:
            QMessageBox.information(
                self,
                "Pending ops",
                "Pending ops table is missing in this database.",
            )
            return
        try:
            self.db.clear_pending_collection_ops(self.collection_gid)
        except Exception as e:
            QMessageBox.critical(self, "Clear pending", str(e))
            return
        self._reload_pending_from_db()
        self._reload_page()


# Backwards-compatible alias (if any older imports remain).
CollectionProductsPlanner = CollectionProductsPlannerWidget
