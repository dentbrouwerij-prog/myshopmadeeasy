from __future__ import annotations

import hashlib
import json
import math
import random
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from PyQt6.QtCore import QEvent, QPointF, QRectF, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QFont, QIcon, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QComboBox,
)

from myshopmadeeasy.db.products_repo import ProductDatabase
from myshopmadeeasy.ui.flow_layout import FlowLayout
from myshopmadeeasy.ui.settings_dialog import SettingsDialog
from myshopmadeeasy.ui.thumb_loader import ThumbLoader


def _fmt_count(value: int | None) -> str:
    try:
        return f"{int(value or 0):,}".replace(",", ".")
    except Exception:
        return "0"


def _parse_count(value: Any) -> int:
    try:
        text = str(value or "").strip()
        if not text:
            return 0
        return int(text.replace(".", "").replace(",", "").replace(" ", ""))
    except Exception:
        return 0


def _fmt_sync_timestamp(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return "Never"
    iso = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local_dt = dt.astimezone()
    return local_dt.strftime("%d-%m-%Y %H:%M")


def _fmt_bytes(value: int | None) -> str:
    try:
        amount = float(value or 0)
    except Exception:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    idx = 0
    while amount >= 1024 and idx < len(units) - 1:
        amount /= 1024.0
        idx += 1
    if idx == 0:
        return f"{int(amount)} {units[idx]}"
    return f"{amount:.1f} {units[idx]}"


def _shop_display_name(shop_domain: str | None) -> str:
    domain = str(shop_domain or "").strip()
    if not domain:
        return "Dashboard"
    if domain.endswith(".myshopify.com"):
        domain = domain[: -len(".myshopify.com")]
    return domain or "Dashboard"


def _preferred_shop_title(shop_domain: str | None) -> str:
    custom_name = SettingsDialog.get_shop_display_name(shop_domain)
    if custom_name:
        return custom_name
    return _shop_display_name(shop_domain)


def _truncate_text(value: str, max_len: int) -> str:
    text = str(value or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max(1, max_len - 1)].rstrip() + "…"


def _fmt_price_value(value: float | int | None) -> str:
    try:
        amount = float(value or 0)
    except Exception:
        return "0"
    if amount >= 1000:
        return f"{int(round(amount))}"
    if amount >= 100:
        return f"{amount:.0f}"
    if amount >= 10:
        return f"{amount:.1f}".rstrip("0").rstrip(".")
    return f"{amount:.2f}".rstrip("0").rstrip(".")


def _quantile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    pos = max(0.0, min(1.0, q)) * (len(values) - 1)
    lower = int(math.floor(pos))
    upper = int(math.ceil(pos))
    if lower == upper:
        return float(values[lower])
    weight = pos - lower
    return float(values[lower] * (1.0 - weight) + values[upper] * weight)


def _nice_step(value: float) -> float:
    if value <= 0:
        return 1.0
    exponent = math.floor(math.log10(value))
    base = 10**exponent
    fraction = value / base
    if fraction <= 1:
        nice = 1
    elif fraction <= 2:
        nice = 2
    elif fraction <= 2.5:
        nice = 2.5
    elif fraction <= 5:
        nice = 5
    else:
        nice = 10
    return float(nice * base)


def _build_price_frequency(points: list[dict[str, Any]]) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    none_points: list[dict[str, Any]] = []
    for point in points or []:
        try:
            product_id = int(point.get("id") or 0)
        except Exception:
            continue
        raw_price = point.get("price")
        if raw_price is None:
            none_points.append({"id": product_id, "price": None})
            continue
        try:
            amount = float(raw_price)
        except Exception:
            none_points.append({"id": product_id, "price": None})
            continue
        normalized.append({"id": product_id, "price": amount})

    if not normalized and not none_points:
        return {"items": [], "boundaries": [], "bins": []}

    zero_points = [point for point in normalized if float(point["price"]) <= 0]
    positive_points = [point for point in normalized if float(point["price"]) > 0]
    none_bucket_points = list(none_points) + zero_points
    if not positive_points:
        return {
            "items": [("None", len(none_bucket_points))] if none_bucket_points else [],
            "boundaries": [],
            "bins": [
                {
                    "label": "None",
                    "range_label": "None",
                    "product_ids": [int(point["id"]) for point in none_bucket_points],
                }
            ]
            if none_bucket_points
            else [],
        }

    prices = sorted(point["price"] for point in positive_points)
    p05 = _quantile(prices, 0.05)
    p95 = _quantile(prices, 0.95)
    if p95 <= p05:
        p05 = min(prices)
        p95 = max(prices)
    raw_step = max((p95 - p05) / 10.0, 0.01)
    step = _nice_step(raw_step)
    start = math.floor(p05 / step) * step
    end = start + step * 10
    if end < p95:
        end = math.ceil(p95 / step) * step
        start = end - step * 10

    counts = [0] * 12
    bucket_ids: list[list[int]] = [[] for _ in range(12)]
    for point in positive_points:
        price = float(point["price"])
        if price < start:
            idx = 0
        elif price >= end:
            idx = 11
        else:
            idx = 1 + max(0, min(9, int((price - start) // step)))
        counts[idx] += 1
        bucket_ids[idx].append(int(point["id"]))

    labels = ["<"] + [str(i + 1) for i in range(10)] + [">"]
    boundaries = [_fmt_price_value(start + step * i) for i in range(11)]
    bins: list[dict[str, Any]] = []
    for idx, label in enumerate(labels):
        if idx == 0:
            range_label = f"< {boundaries[0]}"
        elif idx == len(labels) - 1:
            range_label = f">= {boundaries[-1]}"
        else:
            range_label = f"{boundaries[idx - 1]} - {boundaries[idx]}"
        bins.append(
            {
                "label": label,
                "range_label": range_label,
                "product_ids": list(bucket_ids[idx]),
            }
        )

    items = list(zip(labels, counts))
    if none_bucket_points:
        items = [("None", len(none_bucket_points))] + items
        bins = [
            {
                "label": "None",
                "range_label": "None",
                "product_ids": [int(point["id"]) for point in none_bucket_points],
            }
        ] + bins

    return {"items": items, "boundaries": boundaries, "bins": bins}


def _build_age_frequency(points: list[dict[str, Any]]) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    none_points: list[dict[str, Any]] = []
    for point in points or []:
        try:
            product_id = int(point.get("id") or 0)
        except Exception:
            continue
        raw_age = point.get("age_days")
        if raw_age is None:
            none_points.append({"id": product_id, "age_days": None})
            continue
        try:
            age_days = max(0, int(raw_age))
        except Exception:
            none_points.append({"id": product_id, "age_days": None})
            continue
        normalized.append({"id": product_id, "age_days": age_days})

    if not normalized and not none_points:
        return {"items": [], "boundaries": [], "bins": []}

    if not normalized:
        return {
            "items": [("None", len(none_points))] if none_points else [],
            "boundaries": [],
            "bins": [
                {
                    "label": "None",
                    "range_label": "None",
                    "product_ids": [int(point["id"]) for point in none_points],
                    "mode": "age_bucket",
                }
            ]
            if none_points
            else [],
        }

    ages = sorted(int(point["age_days"]) for point in normalized)
    p05 = _quantile(ages, 0.05)
    p95 = _quantile(ages, 0.95)
    if p95 <= p05:
        p05 = min(ages)
        p95 = max(ages)
    raw_step = max((p95 - p05) / 10.0, 1.0)
    step = max(1.0, round(_nice_step(raw_step)))
    start = math.floor(p05 / step) * step
    end = start + step * 10
    if end < p95:
        end = math.ceil(p95 / step) * step
        start = end - step * 10

    counts = [0] * 12
    bucket_ids: list[list[int]] = [[] for _ in range(12)]
    for point in normalized:
        age_days = int(point["age_days"])
        if age_days < start:
            idx = 0
        elif age_days >= end:
            idx = 11
        else:
            idx = 1 + max(0, min(9, int((age_days - start) // step)))
        counts[idx] += 1
        bucket_ids[idx].append(int(point["id"]))

    labels = ["<"] + [str(i + 1) for i in range(10)] + [">"]
    boundaries = [str(int(start + step * i)) for i in range(11)]
    bins: list[dict[str, Any]] = []
    for idx, label in enumerate(labels):
        if idx == 0:
            range_label = f"< {boundaries[0]} days"
        elif idx == len(labels) - 1:
            range_label = f">= {boundaries[-1]} days"
        else:
            range_label = f"{boundaries[idx - 1]} - {boundaries[idx]} days"
        bins.append(
            {
                "label": label,
                "range_label": range_label,
                "product_ids": list(bucket_ids[idx]),
                "mode": "age_bucket",
            }
        )

    items = list(zip(labels, counts))
    if none_points:
        items = [("None", len(none_points))] + items
        bins = [
            {
                "label": "None",
                "range_label": "None",
                "product_ids": [int(point["id"]) for point in none_points],
                "mode": "age_bucket",
            }
        ] + bins

    return {"items": items, "boundaries": boundaries, "bins": bins}


def _build_discount_frequency(points: list[dict[str, Any]]) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    none_points: list[dict[str, Any]] = []
    zero_points: list[dict[str, Any]] = []
    for point in points or []:
        try:
            product_id = int(point.get("id") or 0)
        except Exception:
            continue
        raw_discount = point.get("discount_pct")
        if raw_discount is None:
            none_points.append({"id": product_id, "discount_pct": None})
            continue
        try:
            discount_pct = max(0.0, float(raw_discount))
        except Exception:
            none_points.append({"id": product_id, "discount_pct": None})
            continue
        if discount_pct <= 0:
            zero_points.append({"id": product_id, "discount_pct": 0.0})
            continue
        normalized.append({"id": product_id, "discount_pct": discount_pct})

    if not normalized and not none_points and not zero_points:
        return {"items": [], "boundaries": [], "bins": []}

    if not normalized:
        items: list[tuple[str, int]] = []
        bins: list[dict[str, Any]] = []
        if none_points:
            items.append(("None", len(none_points)))
            bins.append(
                {
                    "label": "None",
                    "range_label": "None",
                    "product_ids": [int(point["id"]) for point in none_points],
                    "mode": "discount_bucket",
                }
            )
        if zero_points:
            items.append(("0", len(zero_points)))
            bins.append(
                {
                    "label": "0",
                    "range_label": "0%",
                    "product_ids": [int(point["id"]) for point in zero_points],
                    "mode": "discount_bucket",
                }
            )
        return {
            "items": items,
            "boundaries": [],
            "bins": bins,
        }

    counts = [0] * 12
    bucket_ids: list[list[int]] = [[] for _ in range(12)]
    for point in normalized:
        value = float(point["discount_pct"])
        if value <= 10.0:
            idx = 0
        elif value >= 100.0:
            idx = 10 if value <= 100.0000001 else 11
        else:
            idx = max(1, min(9, int(math.ceil(value / 10.0)) - 1))
        counts[idx] += 1
        bucket_ids[idx].append(int(point["id"]))

    labels = ["<"] + [str(i + 1) for i in range(10)] + [">"]
    boundaries = [str(v) for v in range(0, 101, 10)]
    bins: list[dict[str, Any]] = []
    for idx, label in enumerate(labels):
        if idx == 0:
            range_label = f"0 - {boundaries[1]}%"
        elif idx == len(labels) - 2:
            range_label = f"{boundaries[-2]} - {boundaries[-1]}%"
        elif idx == len(labels) - 1:
            range_label = f"> {boundaries[-1]}%"
        else:
            range_label = f"{boundaries[idx]} - {boundaries[idx + 1]}%"
        bins.append(
            {
                "label": label,
                "range_label": range_label,
                "product_ids": list(bucket_ids[idx]),
                "mode": "discount_bucket",
            }
        )

    items = list(zip(labels, counts))
    leading_items: list[tuple[str, int]] = []
    leading_bins: list[dict[str, Any]] = []
    if none_points:
        leading_items.append(("None", len(none_points)))
        leading_bins.append(
            {
                "label": "None",
                "range_label": "None",
                "product_ids": [int(point["id"]) for point in none_points],
                "mode": "discount_bucket",
            }
        )
    if zero_points:
        leading_items.append(("0", len(zero_points)))
        leading_bins.append(
            {
                "label": "0",
                "range_label": "0%",
                "product_ids": [int(point["id"]) for point in zero_points],
                "mode": "discount_bucket",
            }
        )
    if leading_items:
        items = leading_items + items
        bins = leading_bins + bins

    return {"items": items, "boundaries": boundaries, "bins": bins}


def _humanize_token(value: str) -> str:
    text = str(value or "").strip().replace("_", " ").replace("-", " ")
    if not text:
        return "None"
    return " ".join(part.capitalize() for part in text.split())


def _build_bucket_frequency(
    points: list[dict[str, Any]],
    *,
    value_key: str,
    mode: str,
    bucket_defs: list[tuple[str, str, Callable[[float], bool]]],
    none_label: str | None = None,
) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    none_points: list[dict[str, Any]] = []
    for point in points or []:
        try:
            product_id = int(point.get("id") or 0)
        except Exception:
            continue
        raw_value = point.get(value_key)
        if raw_value is None:
            if none_label:
                none_points.append({"id": product_id, value_key: None})
            continue
        try:
            numeric_value = float(raw_value)
        except Exception:
            if none_label:
                none_points.append({"id": product_id, value_key: None})
            continue
        normalized.append({"id": product_id, value_key: numeric_value})

    counts = [0] * len(bucket_defs)
    bucket_ids: list[list[int]] = [[] for _ in bucket_defs]
    for point in normalized:
        numeric_value = float(point[value_key])
        bucket_idx = next(
            (
                idx
                for idx, (_label, _range_label, predicate) in enumerate(bucket_defs)
                if predicate(numeric_value)
            ),
            len(bucket_defs) - 1,
        )
        counts[bucket_idx] += 1
        bucket_ids[bucket_idx].append(int(point["id"]))

    items: list[tuple[str, int]] = []
    bins: list[dict[str, Any]] = []
    if none_label:
        items.append((none_label, len(none_points)))
        bins.append(
            {
                "label": none_label,
                "range_label": none_label,
                "product_ids": [int(point["id"]) for point in none_points],
                "mode": mode,
            }
        )

    for idx, (label, range_label, _predicate) in enumerate(bucket_defs):
        items.append((label, counts[idx]))
        bins.append(
            {
                "label": label,
                "range_label": range_label,
                "product_ids": list(bucket_ids[idx]),
                "mode": mode,
            }
        )

    if not any(count for _label, count in items):
        return {"items": [], "boundaries": [], "bins": []}
    return {"items": items, "boundaries": [], "bins": bins}


def _build_inventory_frequency(points: list[dict[str, Any]]) -> dict[str, Any]:
    return _build_bucket_frequency(
        points,
        value_key="inventory",
        mode="inventory_bucket",
        none_label="None",
        bucket_defs=[
            ("0", "0", lambda value: value <= 0),
            ("1", "1", lambda value: 0 < value <= 1),
            ("2-5", "2-5", lambda value: 1 < value <= 5),
            ("6-20", "6-20", lambda value: 5 < value <= 20),
            ("21-100", "21-100", lambda value: 20 < value <= 100),
            ("100+", "100+", lambda value: value > 100),
        ],
    )


def _build_variant_count_frequency(points: list[dict[str, Any]]) -> dict[str, Any]:
    return _build_bucket_frequency(
        points,
        value_key="variant_count",
        mode="variant_count_bucket",
        bucket_defs=[
            ("0", "0", lambda value: value <= 0),
            ("1", "1", lambda value: 0 < value <= 1),
            ("2", "2", lambda value: 1 < value <= 2),
            ("3-5", "3-5", lambda value: 2 < value <= 5),
            ("6-10", "6-10", lambda value: 5 < value <= 10),
            ("10+", "10+", lambda value: value > 10),
        ],
    )


class DashboardPanel(QFrame):
    def __init__(
        self, parent=None, *, accent: str = "#334155", allow_detach: bool = True
    ) -> None:
        super().__init__(parent)
        self._detach_callback: Callable[[], None] | None = None
        self._allow_detach = bool(allow_detach)
        self._is_detached = False
        self.setObjectName("DashboardPanel")
        self.setProperty("accent", accent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(32)
        shadow.setOffset(0, 10)
        shadow.setColor(QColor(0, 0, 0, 110))
        self.setGraphicsEffect(shadow)
        self.setStyleSheet(
            f"""
            QFrame#DashboardPanel {{
                background: #111827;
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 28px;
            }}
            QFrame#DashboardPanel[accent="{accent}"] {{
                border: 1px solid {accent};
            }}
            """
        )
        self.detach_button = QToolButton(self)
        self.detach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.detach_button.setAutoRaise(False)
        self.detach_button.setFixedSize(24, 24)
        self.detach_button.clicked.connect(self._toggle_detached)
        self.detach_button.setStyleSheet(
            """
            QToolButton {
                background: rgba(15, 23, 42, 0.92);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 8px;
                color: #f8fafc;
                font-size: 12px;
                font-weight: 700;
                padding: 0;
            }
            QToolButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.48);
                background: rgba(30, 41, 59, 0.96);
            }
            """
        )
        self._update_detach_button()
        self.detach_button.setVisible(self._allow_detach)

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if not self._allow_detach:
            return
        self.detach_button.move(max(12, self.width() - 40), 16)
        self.detach_button.raise_()

    def set_detach_callback(self, callback: Callable[[], None] | None) -> None:
        self._detach_callback = callback

    def set_detached(self, detached: bool) -> None:
        self._is_detached = bool(detached)
        self._update_detach_button()

    def _toggle_detached(self) -> None:
        if callable(self._detach_callback):
            self._detach_callback()

    def _update_detach_button(self) -> None:
        if self._is_detached:
            self.detach_button.setText("↩")
            self.detach_button.setToolTip("Dock\nReturn this tile to the dashboard.")
        else:
            self.detach_button.setText("↗")
            self.detach_button.setToolTip(
                "Undock\nOpen this tile in a separate window."
            )


class ShrinkableTextBrowser(QTextBrowser):
    def minimumSizeHint(self) -> QSize:  # type: ignore[override]
        hint = super().minimumSizeHint()
        return QSize(0, max(0, hint.height()))

    def sizeHint(self) -> QSize:  # type: ignore[override]
        hint = super().sizeHint()
        return QSize(0, max(0, hint.height()))


class DashboardTileWindow(QWidget):
    def __init__(
        self,
        *,
        title: str,
        close_callback: Callable[[], None] | None,
        parent=None,
    ) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self._close_callback = close_callback
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setWindowTitle(title)
        self.setMinimumSize(280, 240)
        self.setObjectName("DashboardTileWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(
            """
            QWidget#DashboardTileWindow {
                background: #ececec;
                border-radius: 28px;
            }
            """
        )
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(6, 6, 6, 6)
        self._layout.setSpacing(0)

    def set_tile(self, tile: QWidget) -> None:
        self._layout.addWidget(tile, 1)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if callable(self._close_callback):
            self._close_callback()
            event.ignore()
            return
        super().closeEvent(event)


class DashboardTileHost(QWidget):
    def __init__(self, *, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("DashboardTileHost")
        self._title = str(title or "Tile")
        self._tile: DashboardPanel | None = None
        self._floating_window: DashboardTileWindow | None = None
        self._floating_geometry = None
        self._detached = False

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        self._placeholder = QFrame(self)
        self._placeholder.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.42);
                border: 1px dashed rgba(148, 163, 184, 0.24);
                border-radius: 24px;
            }
            """
        )
        placeholder_layout = QVBoxLayout(self._placeholder)
        placeholder_layout.setContentsMargins(20, 20, 20, 20)
        placeholder_layout.setSpacing(10)
        placeholder_layout.addStretch(1)

        placeholder_title = QLabel(f"{self._title} losgemaakt", self._placeholder)
        placeholder_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder_title.setStyleSheet(
            "color: #f8fafc; font-size: 16px; font-weight: 800;"
        )
        placeholder_layout.addWidget(placeholder_title)

        placeholder_text = QLabel(
            "Deze tile staat in een los venster en behoudt daar zijn huidige state.",
            self._placeholder,
        )
        placeholder_text.setWordWrap(True)
        placeholder_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder_text.setStyleSheet("color: #94a3b8; font-size: 12px;")
        placeholder_layout.addWidget(placeholder_text)

        self._dock_button = QPushButton("Terugzetten", self._placeholder)
        self._dock_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dock_button.setFixedHeight(30)
        self._dock_button.clicked.connect(self.dock_tile)
        self._dock_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 12px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        placeholder_layout.addWidget(
            self._dock_button, 0, Qt.AlignmentFlag.AlignHCenter
        )
        placeholder_layout.addStretch(1)
        self._placeholder.hide()
        self._layout.addWidget(self._placeholder, 1)

    def set_tile(self, tile: DashboardPanel) -> None:
        self._tile = tile
        self._layout.addWidget(tile, 1)
        self.setMinimumHeight(max(240, tile.minimumHeight()))
        tile.set_detach_callback(self.toggle_detached)
        tile.set_detached(False)

    def toggle_detached(self) -> None:
        if self._detached:
            self.dock_tile()
            return
        self.undock_tile()

    def undock_tile(self) -> None:
        tile = self._tile
        if tile is None or self._detached:
            return
        if self._floating_window is None:
            self._floating_window = DashboardTileWindow(
                title=self._title,
                close_callback=self.dock_tile,
                parent=self,
            )
        self._layout.removeWidget(tile)
        tile.setParent(self._floating_window)
        self._floating_window.set_tile(tile)
        if self._floating_geometry is not None:
            self._floating_window.setGeometry(self._floating_geometry)
        else:
            self._floating_window.resize(
                max(560, self.width()), max(420, self.height())
            )
        self._placeholder.show()
        self._detached = True
        tile.set_detached(True)
        self._floating_window.show()
        self._floating_window.raise_()
        self._floating_window.activateWindow()

    def dock_tile(self) -> None:
        tile = self._tile
        if tile is None or not self._detached:
            return
        if self._floating_window is not None:
            self._floating_geometry = self._floating_window.geometry()
            self._floating_window.hide()
        tile.setParent(self)
        self._layout.addWidget(tile, 1)
        tile.show()
        self._placeholder.hide()
        self._detached = False
        tile.set_detached(False)


class CompactCollagePreview(QWidget):
    item_left_clicked = pyqtSignal(object)

    def __init__(
        self,
        items: list[dict[str, Any]] | None,
        thumb_loader: ThumbLoader | None,
        *,
        randomize: bool = False,
        selected_product_ids: list[int] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._items = [
            {
                "url": str(item.get("url") or "").strip(),
                "title": str(item.get("title") or "").strip(),
                "product_id": int(item.get("product_id") or 0),
            }
            for item in (items or [])
            if int(item.get("product_id") or 0) > 0
        ]
        self._thumb_loader = thumb_loader
        self._randomize = bool(randomize)
        self._local_source_mode = bool(self._items) and all(
            Path(str(item.get("url") or "")).exists() for item in self._items
        )
        self._selected_product_ids = {
            int(v) for v in (selected_product_ids or []) if str(v).strip()
        }
        self._display_items = (
            random.sample(self._items, len(self._items))
            if self._randomize and len(self._items) > 1
            else list(self._items)
        )
        self._grid_sig: tuple[int, int, int, int] | None = None
        self._visible_items: list[dict[str, Any]] = []
        self._tile_frames: list[QFrame] = []
        self._thumb_labels: list[QLabel] = []
        self._cell_payloads: dict[QWidget, dict[str, Any]] = {}
        self._cell_indexes: dict[QWidget, int] = {}
        self._pending_selection_mode = "replace"
        self._selection_anchor_index: int | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._surface = QFrame(self)
        self._surface.setObjectName("CollageSurface")
        self._surface.setStyleSheet(
            """
            QFrame#CollageSurface {
                background: #f5f5f4;
                border: 1px solid rgba(203, 213, 225, 0.92);
                border-radius: 16px;
            }
            """
        )
        surface_layout = QVBoxLayout(self._surface)
        surface_layout.setContentsMargins(10, 10, 10, 10)
        surface_layout.setSpacing(0)
        outer.addWidget(self._surface, 1)

        self._scroll_area = QScrollArea(self._surface)
        self._scroll_area.setWidgetResizable(False)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._scroll_area.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._scroll_area.setStyleSheet(
            """
            QScrollArea {
                background: transparent;
                border: none;
            }
            QScrollArea > QWidget > QWidget {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 4px;
                margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(148, 163, 184, 0.38);
                border-radius: 2px;
                min-height: 18px;
            }
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical,
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical {
                background: transparent;
                height: 0px;
            }
            """
        )
        self._scroll_area.verticalScrollBar().valueChanged.connect(
            lambda _value: self._refresh_tiles()
        )
        surface_layout.addWidget(self._scroll_area, 1)

        self._content = QWidget(self._scroll_area)
        self._content.setStyleSheet("background: transparent;")
        self._scroll_area.setWidget(self._content)
        if self._thumb_loader is not None and not self._local_source_mode:
            self._thumb_loader.updated.connect(self._refresh_tiles)
        self._refresh_tiles()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._refresh_tiles()

    def showEvent(self, event) -> None:  # type: ignore[override]
        super().showEvent(event)
        self._refresh_tiles()

    def _clear_layout(self) -> None:
        for frame in self._tile_frames:
            frame.deleteLater()
        self._cell_payloads = {}
        self._cell_indexes = {}
        self._tile_frames = []
        self._thumb_labels = []

    def _refresh_tiles(self) -> None:
        width = max(1, self._scroll_area.viewport().width())
        viewport_height = max(1, self._scroll_area.viewport().height())
        cols = max(2, width // 78)
        tile_size = max(
            52, min(118, (width - max(0, (cols - 1) * 6) - 2) // max(1, cols))
        )
        cell_extent = tile_size + 10
        content_width = cols * tile_size + max(0, (cols - 1) * 6) + 4
        total_rows = max(1, math.ceil(len(self._display_items) / max(1, cols)))
        content_height = max(viewport_height, 2 + total_rows * cell_extent)
        self._content.setMinimumSize(max(width, content_width), content_height)
        self._content.resize(max(width, content_width), content_height)
        start_row = min(
            max(
                0, self._scroll_area.verticalScrollBar().value() // max(1, cell_extent)
            ),
            max(0, total_rows - 1),
        )
        visible_rows = max(2, math.ceil(viewport_height / max(1, cell_extent)) + 2)
        start_idx = start_row * cols
        end_idx = min(len(self._display_items), (start_row + visible_rows) * cols)
        self._visible_items = list(self._display_items[start_idx:end_idx])
        grid_sig = (cols, tile_size, start_idx, end_idx)
        if self._grid_sig != grid_sig or len(self._thumb_labels) != len(
            self._visible_items
        ):
            self._grid_sig = grid_sig
            self._clear_layout()
            for idx, item in enumerate(self._visible_items):
                frame = QFrame(self._content)
                frame.setCursor(Qt.CursorShape.PointingHandCursor)
                frame.setToolTip(
                    str(
                        item.get("title") or f"Product {item.get('product_id') or ''}"
                    ).strip()
                )
                frame.installEventFilter(self)
                frame_layout = QVBoxLayout(frame)
                frame_layout.setContentsMargins(2, 2, 2, 2)
                frame_layout.setSpacing(0)
                label = QLabel(frame)
                label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                label.setStyleSheet("background: transparent; border: none;")
                frame_layout.addWidget(label, 1)
                self._tile_frames.append(frame)
                self._thumb_labels.append(label)
                self._cell_payloads[frame] = self._payload_for_item(item)
                self._cell_indexes[frame] = start_idx + idx
        for idx, label in enumerate(self._thumb_labels):
            label.setFixedSize(tile_size, tile_size)
            if idx < len(self._tile_frames):
                item = (
                    self._visible_items[idx] if idx < len(self._visible_items) else {}
                )
                global_index = start_idx + idx
                global_row = global_index // cols
                global_col = global_index % cols
                left = 2 + global_col * (tile_size + 6)
                top = 2 + global_row * cell_extent
                self._tile_frames[idx].setGeometry(
                    left, top, tile_size + 4, tile_size + 4
                )
                self._tile_frames[idx].show()
                self._tile_frames[idx].setToolTip(
                    str(
                        item.get("title") or f"Product {item.get('product_id') or ''}"
                    ).strip()
                )
                self._tile_frames[idx].setStyleSheet(
                    self._frame_stylesheet(int(item.get("product_id") or 0))
                )
                self._cell_payloads[self._tile_frames[idx]] = self._payload_for_item(
                    item
                )
                self._cell_indexes[self._tile_frames[idx]] = global_index
            item = self._visible_items[idx] if idx < len(self._visible_items) else {}
            url = str(item.get("url") or "").strip()
            pix = self._load_pixmap(url)
            if (
                pix is None
                and url
                and self._thumb_loader is not None
                and not self._local_source_mode
            ):
                self._thumb_loader.request(url, cache_role="primary_thumb")
                pix = self._thumb_loader.placeholder_icon(
                    max(18, tile_size - 6)
                ).pixmap(max(18, tile_size - 6), max(18, tile_size - 6))
            elif pix is None and self._thumb_loader is not None:
                pix = self._thumb_loader.placeholder_icon(
                    max(18, tile_size - 6)
                ).pixmap(max(18, tile_size - 6), max(18, tile_size - 6))
            if pix is not None and not pix.isNull():
                label.setPixmap(
                    pix.scaled(
                        max(18, tile_size - 2),
                        max(18, tile_size - 2),
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            else:
                label.clear()

    def _payload_for_item(self, item: dict[str, Any]) -> dict[str, Any]:
        product_id = int(item.get("product_id") or 0)
        title = str(item.get("title") or f"Product {product_id}").strip()
        return {
            "mode": "product",
            "label": title,
            "value": title,
            "product_ids": [product_id] if product_id > 0 else [],
        }

    def set_selected_product_ids(self, product_ids: list[int] | None) -> None:
        self._selected_product_ids = {
            int(v) for v in (product_ids or []) if str(v).strip()
        }
        for idx, frame in enumerate(self._tile_frames):
            item = self._visible_items[idx] if idx < len(self._visible_items) else {}
            frame.setStyleSheet(
                self._frame_stylesheet(int(item.get("product_id") or 0))
            )

    def _frame_stylesheet(self, product_id: int) -> str:
        if int(product_id or 0) in self._selected_product_ids:
            return """
                QFrame {
                    background: rgba(37, 99, 235, 0.14);
                    border: 2px solid rgba(37, 99, 235, 0.72);
                    border-radius: 10px;
                }
            """
        return """
            QFrame {
                background: transparent;
                border: none;
                border-radius: 0px;
            }
            QFrame:hover {
                border: none;
            }
        """

    def _event_is_combine_click(self, event) -> bool:
        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(
            modifiers
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )

    def _event_has_shift_modifier(self, event) -> bool:
        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(modifiers & Qt.KeyboardModifier.ShiftModifier)

    def _selection_mode_for_event(self, event) -> str:
        combine = self._event_is_combine_click(event)
        shift = self._event_has_shift_modifier(event)
        if combine and shift:
            return "range_add"
        if shift:
            return "range"
        if combine:
            return "toggle"
        return "replace"

    def _selection_payload(self, obj: QWidget, selection_mode: str) -> dict[str, Any]:
        payload = dict(self._cell_payloads.get(obj) or {})
        payload["selection_mode"] = str(selection_mode or "replace")
        if selection_mode in {"range", "range_add"}:
            current_index = self._cell_indexes.get(obj)
            anchor_index = self._selection_anchor_index
            if current_index is not None and anchor_index is not None:
                start = min(anchor_index, current_index)
                end = max(anchor_index, current_index)
                payload["product_ids"] = [
                    int(item.get("product_id") or 0)
                    for item in self._display_items[start : end + 1]
                    if int(item.get("product_id") or 0) > 0
                ]
        return payload

    def eventFilter(self, obj, event):  # type: ignore[override]
        if obj in self._cell_payloads and event.type() == QEvent.Type.MouseButtonPress:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._pending_selection_mode = self._selection_mode_for_event(event)
        if (
            obj in self._cell_payloads
            and event.type() == QEvent.Type.MouseButtonRelease
        ):
            button = getattr(event, "button", lambda: None)()
            selection_mode = str(
                self._pending_selection_mode or self._selection_mode_for_event(event)
            )
            self._pending_selection_mode = "replace"
            if button == Qt.MouseButton.LeftButton:
                payload = self._selection_payload(obj, selection_mode)
                current_index = self._cell_indexes.get(obj)
                if (
                    selection_mode not in {"range", "range_add"}
                    and current_index is not None
                ):
                    self._selection_anchor_index = current_index
                self.item_left_clicked.emit(payload)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def _load_pixmap(self, source: str) -> QPixmap | None:
        src = str(source or "").strip()
        if not src:
            return None
        if self._local_source_mode:
            try:
                data = Path(src).read_bytes()
            except Exception:
                return None
            pix = QPixmap()
            if pix.loadFromData(data):
                return pix
            return None
        if self._thumb_loader is None:
            return None
        return self._thumb_loader.get(src, cache_role="primary_thumb")


class TinyTagsPreview(QWidget):
    chip_left_clicked = pyqtSignal(object)

    def __init__(
        self,
        items: list[tuple[str, int]],
        *,
        payloads: list[dict[str, Any]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._items = [
            (str(name), int(count))
            for name, count in (items or [])
            if str(name).strip()
        ]
        self._payloads = [dict(v or {}) for v in (payloads or [])]
        self._layout = FlowLayout(self, margin=0, hspacing=4, vspacing=4)
        self._chip_payloads: dict[QWidget, dict[str, Any]] = {}
        self._pending_combine_click = False
        self._refresh_chips()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._refresh_chips()

    def _event_is_combine_click(self, event) -> bool:
        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(
            modifiers
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )

    def _clear_layout(self) -> None:
        self._chip_payloads = {}
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _make_chip(self, text: str, payload: dict[str, Any] | None = None) -> QLabel:
        chip = QLabel(text, self)
        if payload is not None:
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.installEventFilter(self)
            self._chip_payloads[chip] = dict(payload)
        chip.setStyleSheet(
            """
            QLabel {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 8px;
                color: #dbeafe;
                padding: 2px 5px;
                font-size: 10px;
                font-weight: 600;
            }
            """
        )
        return chip

    def eventFilter(self, obj, event):  # type: ignore[override]
        if obj in self._chip_payloads and event.type() == QEvent.Type.MouseButtonPress:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self._pending_combine_click = self._event_is_combine_click(event)
        if (
            obj in self._chip_payloads
            and event.type() == QEvent.Type.MouseButtonRelease
        ):
            button = getattr(event, "button", lambda: None)()
            drilldown_click = bool(
                self._pending_combine_click
            ) or self._event_is_combine_click(event)
            self._pending_combine_click = False
            if button == Qt.MouseButton.LeftButton:
                payload = dict(self._chip_payloads.get(obj) or {})
                if drilldown_click and not payload.get("drilldown_items"):
                    event.accept()
                    return True
                payload["drilldown_requested"] = drilldown_click
                self.chip_left_clicked.emit(payload)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def _refresh_chips(self) -> None:
        self._clear_layout()
        if not self._items:
            empty = QLabel("No tags", self)
            empty.setStyleSheet("color: #94a3b8; font-size: 11px;")
            self._layout.addWidget(empty)
            return

        width = max(80, self.width())
        height = max(40, self.height())
        visible_count = 0

        for idx, (name, count) in enumerate(self._items):
            payload = (
                self._payloads[idx]
                if idx < len(self._payloads)
                else {"label": name, "value": name, "count": count}
            )
            chip = self._make_chip(f"{name} {count}", payload)
            self._layout.addWidget(chip)
            if self._layout.heightForWidth(width) > height and idx > 0:
                self._layout.takeAt(self._layout.count() - 1)
                chip.deleteLater()
                self._chip_payloads.pop(chip, None)
                break
            visible_count = idx + 1

        if visible_count < len(self._items):
            hidden_total = sum(count for _name, count in self._items[visible_count:])
            hidden_payloads = [dict(v or {}) for v in self._payloads[visible_count:]]
            hidden_ids: list[int] = []
            hidden_mode = ""
            for payload in hidden_payloads:
                hidden_mode = hidden_mode or str(payload.get("mode") or "").strip()
                hidden_ids.extend(
                    int(v) for v in (payload.get("product_ids") or []) if str(v).strip()
                )
            overige = self._make_chip(
                f"Overige {hidden_total}",
                {
                    "label": "Overige",
                    "value": "Overige",
                    "count": hidden_total,
                    "product_ids": hidden_ids,
                    "mode": hidden_mode,
                },
            )
            self._layout.addWidget(overige)
            while (
                self._layout.heightForWidth(width) > height and self._layout.count() > 1
            ):
                item_before_last = self._layout.takeAt(self._layout.count() - 2)
                widget = (
                    item_before_last.widget() if item_before_last is not None else None
                )
                if widget is not None:
                    widget.deleteLater()
                    self._chip_payloads.pop(widget, None)
                visible_count = max(0, visible_count - 1)
                hidden_total = sum(
                    count for _name, count in self._items[visible_count:]
                )
                hidden_payloads = [
                    dict(v or {}) for v in self._payloads[visible_count:]
                ]
                hidden_ids = [
                    int(v)
                    for payload in hidden_payloads
                    for v in (payload.get("product_ids") or [])
                    if str(v).strip()
                ]
                overige.setText(f"Overige {hidden_total}")
                self._chip_payloads[overige] = {
                    "label": "Overige",
                    "value": "Overige",
                    "count": hidden_total,
                    "product_ids": hidden_ids,
                    "mode": hidden_mode,
                }


class DonutPreview(QWidget):
    slice_left_clicked = pyqtSignal(object)
    view_count_changed = pyqtSignal(int, int)
    breadcrumb_changed = pyqtSignal(object)

    def __init__(
        self,
        items: list[tuple[str, int]],
        *,
        payloads: list[dict[str, Any]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._items = [
            (str(name), max(0, int(count)))
            for name, count in (items or [])
            if str(name).strip()
        ]
        self._payloads = [dict(v or {}) for v in (payloads or [])]
        self._base_items = list(self._items)
        self._base_payloads = list(self._payloads)
        self._overall_total = sum(count for _name, count in self._items)
        self._history: list[tuple[str, list[tuple[str, int]], list[dict[str, Any]]]] = [
            ("", list(self._base_items), list(self._base_payloads))
        ]
        self._legend_hit_regions: list[tuple[QRectF, dict[str, Any]]] = []
        self._segment_hit_regions: list[tuple[float, float, dict[str, Any]]] = []
        self._donut_rect = QRectF()
        self._pending_combine_click = False
        self.setMinimumHeight(156)
        self._emit_state()

    def _event_is_combine_click(self, event) -> bool:
        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(
            modifiers
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )

    def _segment_spans(self, total: int) -> list[int]:
        if total <= 0 or not self._items:
            return [0] * len(self._items)
        full_units = 360 * 16
        min_visible_span = 8 * 16
        raw_spans = [
            (full_units * count / total) if count > 0 else 0.0
            for _label, count in self._items
        ]
        small_indices = [
            idx for idx, value in enumerate(raw_spans) if 0.0 < value < min_visible_span
        ]
        adjusted = list(raw_spans)
        if small_indices:
            locked_units = min_visible_span * len(small_indices)
            remaining_units = max(0, full_units - locked_units)
            scalable_indices = [
                idx for idx, value in enumerate(raw_spans) if value >= min_visible_span
            ]
            scalable_total = sum(raw_spans[idx] for idx in scalable_indices)
            for idx in small_indices:
                adjusted[idx] = float(min_visible_span)
            if scalable_indices and scalable_total > 0:
                scale = remaining_units / scalable_total
                for idx in scalable_indices:
                    adjusted[idx] = raw_spans[idx] * scale

        spans = [0] * len(adjusted)
        positive_indices = [idx for idx, value in enumerate(adjusted) if value > 0]
        if not positive_indices:
            return spans

        floors = {idx: int(math.floor(adjusted[idx])) for idx in positive_indices}
        used_units = sum(floors.values())
        remainder = max(0, full_units - used_units)
        ranked = sorted(
            positive_indices,
            key=lambda idx: (adjusted[idx] - floors[idx], adjusted[idx]),
            reverse=True,
        )
        for idx in ranked[:remainder]:
            floors[idx] += 1
        if used_units > full_units:
            overflow = used_units - full_units
            ranked_desc = sorted(
                positive_indices,
                key=lambda idx: (floors[idx] - adjusted[idx], floors[idx]),
                reverse=True,
            )
            for idx in ranked_desc:
                if overflow <= 0:
                    break
                removable = min(overflow, max(0, floors[idx] - 1))
                floors[idx] -= removable
                overflow -= removable
        for idx in positive_indices:
            spans[idx] = floors[idx]
        return spans

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(4, 4, -4, -4)
        self._legend_hit_regions = []
        self._segment_hit_regions = []
        legend_cols = 2 if len(self._items) > 6 else 1
        legend_rows = max(1, math.ceil(len(self._items) / max(1, legend_cols)))
        legend_width = 184 if len(self._items) > 0 else 0
        donut_area = (
            rect.adjusted(0, 0, -legend_width, 0)
            if rect.width() > legend_width + 80
            else rect
        )
        donut_size = min(donut_area.width(), donut_area.height(), 122)
        donut_left = donut_area.left() + max(
            0.0, (donut_area.width() - donut_size) / 2.0
        )
        donut_top = donut_area.top() + max(
            0.0, (donut_area.height() - donut_size) / 2.0
        )
        donut_rect = QRectF(donut_left, donut_top, donut_size, donut_size)
        self._donut_rect = donut_rect
        total = sum(count for _, count in self._items)
        if total <= 0:
            painter.setPen(QPen(QColor("#334155"), 16))
            painter.drawArc(donut_rect, 0, 360 * 16)
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(donut_rect, int(Qt.AlignmentFlag.AlignCenter), "No data")
            return

        spans = self._segment_spans(total)
        segments: list[dict[str, Any]] = []
        start = 90 * 16
        for idx, (label, count) in enumerate(self._items):
            span_units = spans[idx] if idx < len(spans) else 0
            if span_units <= 0:
                continue
            payload = (
                self._payloads[idx]
                if idx < len(self._payloads)
                else {"label": label, "value": label, "product_ids": []}
            )
            span = -span_units
            self._segment_hit_regions.append(
                (start / 16.0, (start + span) / 16.0, dict(payload))
            )
            segments.append(
                {
                    "idx": idx,
                    "start": start,
                    "span": span,
                    "span_units": span_units,
                    "color": self._series_color(idx, len(self._items)),
                }
            )
            start += span

        for segment in sorted(
            segments, key=lambda item: int(item["span_units"]), reverse=True
        ):
            cap_style = (
                Qt.PenCapStyle.FlatCap
                if int(segment["span_units"]) <= 12 * 16
                else Qt.PenCapStyle.RoundCap
            )
            painter.setPen(QPen(segment["color"], 16, Qt.PenStyle.SolidLine, cap_style))
            painter.drawArc(donut_rect, int(segment["start"]), int(segment["span"]))

        painter.setPen(QColor("#f8fafc"))
        center_font = QFont()
        center_font.setPointSize(16)
        center_font.setBold(True)
        painter.setFont(center_font)
        painter.drawText(
            donut_rect, int(Qt.AlignmentFlag.AlignCenter), _fmt_count(total)
        )

        legend_x = int(donut_rect.right()) + 12
        legend_y = int(rect.top()) + 8
        label_font = QFont()
        label_font.setPointSize(9)
        painter.setFont(label_font)
        for idx, (label, count) in enumerate(self._items):
            col = idx // legend_rows if legend_rows > 0 else 0
            row = idx % legend_rows if legend_rows > 0 else 0
            base_x = legend_x + col * 92
            top = legend_y + row * 18
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(self._series_color(idx, len(self._items)))
            painter.drawEllipse(base_x, top + 2, 8, 8)
            payload = (
                self._payloads[idx]
                if idx < len(self._payloads)
                else {"label": label, "value": label, "product_ids": []}
            )
            self._legend_hit_regions.append(
                (QRectF(base_x, top, 86, 18), dict(payload))
            )
            painter.setPen(QColor("#e2e8f0"))
            painter.drawText(base_x + 14, top + 10, _truncate_text(label, 10))
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(base_x + 14, top + 18, _fmt_count(count))

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        drilldown_click = bool(
            self._pending_combine_click
        ) or self._event_is_combine_click(event)
        self._pending_combine_click = False
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
        for rect, payload in self._legend_hit_regions:
            if rect.contains(pos):
                if drilldown_click and not payload.get("drilldown_items"):
                    event.accept()
                    return
                if drilldown_click and payload.get("drilldown_items"):
                    self._apply_drilldown(payload)
                else:
                    data = dict(payload)
                    data["drilldown_requested"] = drilldown_click
                    self.slice_left_clicked.emit(data)
                event.accept()
                return
        payload = self._payload_for_donut_pos(pos)
        if payload is not None:
            if drilldown_click and not payload.get("drilldown_items"):
                event.accept()
                return
            if drilldown_click and payload.get("drilldown_items"):
                self._apply_drilldown(payload)
            else:
                data = dict(payload)
                data["drilldown_requested"] = drilldown_click
                self.slice_left_clicked.emit(data)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._pending_combine_click = self._event_is_combine_click(event)
        super().mousePressEvent(event)

    def _payload_for_donut_pos(self, pos: QPointF) -> dict[str, Any] | None:
        if self._donut_rect.isNull() or not self._donut_rect.contains(pos):
            return None
        center = self._donut_rect.center()
        dx = float(pos.x() - center.x())
        dy = float(pos.y() - center.y())
        distance = math.hypot(dx, dy)
        outer_radius = (self._donut_rect.width() / 2.0) + 8.0
        inner_radius = max(0.0, (self._donut_rect.width() / 2.0) - 8.0)
        if distance < inner_radius or distance > outer_radius:
            return None
        angle = math.degrees(math.atan2(-dy, dx))
        angle = angle if angle >= 0 else angle + 360.0
        for start_deg, end_deg, payload in self._segment_hit_regions:
            if self._angle_in_segment(angle, start_deg, end_deg):
                return dict(payload)
        return None

    def _angle_in_segment(self, angle: float, start_deg: float, end_deg: float) -> bool:
        start_norm = start_deg % 360.0
        end_norm = end_deg % 360.0
        if start_norm >= end_norm:
            return end_norm <= angle <= start_norm
        return angle >= start_norm or angle <= end_norm

    def _apply_drilldown(self, payload: dict[str, Any]) -> None:
        drilldown_items = [
            dict(v or {}) for v in (payload.get("drilldown_items") or [])
        ]
        if not drilldown_items:
            return
        self._items, self._payloads = self._build_drilldown_view(drilldown_items)
        self._history.append(
            (
                str(payload.get("label") or payload.get("value") or "Overige"),
                list(self._items),
                list(self._payloads),
            )
        )
        self._emit_state()
        self.update()

    def _build_drilldown_view(
        self,
        payloads: list[dict[str, Any]],
        *,
        max_visible: int = 10,
    ) -> tuple[list[tuple[str, int]], list[dict[str, Any]]]:
        normalized = [
            dict(item or {})
            for item in (payloads or [])
            if str(item.get("label") or item.get("value") or "").strip()
        ]
        if len(normalized) <= max_visible:
            return (
                [
                    (
                        str(item.get("label") or item.get("value") or ""),
                        max(0, int(item.get("count") or 0)),
                    )
                    for item in normalized
                ],
                normalized,
            )

        visible = list(normalized[:max_visible])
        hidden = list(normalized[max_visible:])
        none_idx = next(
            (
                idx
                for idx, item in enumerate(normalized)
                if str(item.get("label") or item.get("value") or "").strip().casefold()
                == "none"
            ),
            -1,
        )
        if none_idx >= max_visible and visible:
            none_item = dict(normalized[none_idx])
            hidden = [
                dict(item)
                for idx, item in enumerate(normalized[max_visible:], start=max_visible)
                if idx != none_idx
            ]
            visible = list(normalized[: max_visible - 1]) + [none_item]
        hidden_ids: list[int] = []
        hidden_total = 0
        for item in hidden:
            hidden_total += max(0, int(item.get("count") or 0))
            hidden_ids.extend(
                int(v) for v in (item.get("product_ids") or []) if str(v).strip()
            )
        overige_payload = {
            "label": "Overige",
            "value": "Overige",
            "count": hidden_total,
            "product_ids": hidden_ids,
            "mode": str(visible[0].get("mode") or hidden[0].get("mode") or ""),
            "drilldown_items": hidden,
        }
        collapsed_payloads = visible + [overige_payload]
        collapsed_items = [
            (
                str(item.get("label") or item.get("value") or ""),
                max(0, int(item.get("count") or 0)),
            )
            for item in collapsed_payloads
        ]
        return collapsed_items, collapsed_payloads

    def breadcrumbs(self) -> list[str]:
        return [
            label
            for label, _items, _payloads in self._history[1:]
            if str(label).strip()
        ]

    def navigate_breadcrumb(self, level: int) -> None:
        target = max(0, min(int(level), len(self._history) - 1))
        self._history = self._history[: target + 1]
        _label, items, payloads = self._history[-1]
        self._items = list(items)
        self._payloads = list(payloads)
        self._emit_state()
        self.update()

    def _emit_state(self) -> None:
        self.view_count_changed.emit(
            sum(count for _name, count in self._items), self._overall_total
        )
        self.breadcrumb_changed.emit(self.breadcrumbs())

    def _series_color(self, idx: int, total: int) -> QColor:
        if total <= 0:
            return QColor("#60a5fa")
        hue = (idx / max(1, total)) * 0.92
        color = QColor()
        color.setHsvF(hue, 0.65, 0.95)
        return color


class FrequencyPreview(QWidget):
    bin_left_clicked = pyqtSignal(object)
    background_left_clicked = pyqtSignal()
    view_count_changed = pyqtSignal(int, int)
    breadcrumb_changed = pyqtSignal(object)

    def __init__(
        self,
        items: list[tuple[str, int]],
        *,
        boundaries: list[str] | None = None,
        bins: list[dict[str, Any]] | None = None,
        source_points: list[dict[str, Any]] | None = None,
        distribution_builder: Callable[[list[dict[str, Any]]], dict[str, Any]]
        | None = None,
        filter_active: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._items = [
            (str(name), max(0, int(count)))
            for name, count in (items or [])
            if str(name).strip()
        ]
        self._boundaries = [
            str(v or "").strip() for v in (boundaries or []) if str(v or "").strip()
        ]
        self._bins = [dict(v or {}) for v in (bins or [])]
        self._all_source_points = [dict(v or {}) for v in (source_points or [])]
        self._source_points = list(self._all_source_points)
        self._distribution_builder = distribution_builder or _build_price_frequency
        self._history: list[tuple[str, list[dict[str, Any]]]] = [
            ("", list(self._all_source_points))
        ]
        self._hit_regions: list[tuple[QRectF, dict[str, Any]]] = []
        self._pending_combine_click = False
        self._filter_active = bool(filter_active)
        self.setMinimumHeight(156)
        if self._source_points:
            self._apply_distribution(self._distribution_builder(self._source_points))
        else:
            self.view_count_changed.emit(0, 0)
            self.breadcrumb_changed.emit([])

    def _event_is_combine_click(self, event) -> bool:
        modifiers = (
            event.modifiers()
            if hasattr(event, "modifiers")
            else Qt.KeyboardModifier.NoModifier
        )
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(
            modifiers
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )

    def _apply_distribution(self, payload: dict[str, Any]) -> None:
        self._items = [
            (str(name), max(0, int(count)))
            for name, count in (payload.get("items") or [])
            if str(name).strip()
        ]
        self._boundaries = [
            str(v or "").strip()
            for v in (payload.get("boundaries") or [])
            if str(v or "").strip()
        ]
        self._bins = [dict(v or {}) for v in (payload.get("bins") or [])]
        self.view_count_changed.emit(
            len(self._source_points), len(self._all_source_points)
        )
        self.breadcrumb_changed.emit(self.breadcrumbs())
        self.update()

    def paintEvent(self, _event) -> None:  # type: ignore[override]
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.rect().adjusted(8, 8, -8, -8)
        self._hit_regions = []
        painter.setPen(QColor("#223047"))
        painter.drawLine(rect.left(), rect.bottom(), rect.right(), rect.bottom())
        if not self._items:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignCenter), "No price data")
            return

        counts = [count for _label, count in self._items]
        max_count = max(counts) or 1
        scale_max = self._visual_scale_max(counts) or max_count
        gap = 4
        label_band = 28
        count_band = 22
        count_gap = 4
        graph_height = max(24, rect.height() - label_band - count_band)
        bar_width = max(
            10,
            int(
                (rect.width() - gap * (len(self._items) - 1)) / max(1, len(self._items))
            ),
        )
        for idx, (label, count) in enumerate(self._items):
            capped = count > scale_max
            height = int(graph_height * (min(count, scale_max) / max(1, scale_max)))
            if count > 0 and height < 4:
                height = 4
            left = rect.left() + idx * (bar_width + gap)
            hit_rect = QRectF(left, rect.top(), bar_width, rect.height())
            payload = (
                self._bins[idx]
                if idx < len(self._bins)
                else {"label": label, "product_ids": []}
            )
            self._hit_regions.append((hit_rect, payload))
            bar_rect = QRectF(
                left, rect.bottom() - height - label_band, bar_width, height
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(
                QColor("#34d399") if self._filter_active else QColor("#60a5fa")
            )
            painter.drawRoundedRect(bar_rect, 8, 8)
            if capped:
                self._draw_capped_bar_break(painter, bar_rect)
            painter.setPen(QColor("#94a3b8"))
            count_top = max(
                float(rect.top()), float(bar_rect.top()) - count_band - count_gap
            )
            count_rect = QRectF(left - 6, count_top, bar_width + 12, count_band)
            painter.drawText(
                count_rect,
                int(Qt.AlignmentFlag.AlignCenter | Qt.AlignmentFlag.AlignVCenter),
                _fmt_count(count),
            )
        if self._boundaries:
            boundary_font = QFont()
            boundary_font.setPointSize(7)
            painter.setFont(boundary_font)
            leading_labels_count = max(0, len(self._items) - len(self._boundaries) - 1)
            if leading_labels_count > 0:
                painter.setPen(QColor("#dbeafe"))
                for idx in range(min(leading_labels_count, len(self._items))):
                    left = rect.left() + idx * (bar_width + gap)
                    painter.drawText(
                        QRectF(left - 6, rect.bottom() - 18, bar_width + 12, 16),
                        int(Qt.AlignmentFlag.AlignCenter),
                        str(self._items[idx][0]),
                    )
                for idx, label in enumerate(self._boundaries):
                    x = (
                        rect.left()
                        + (leading_labels_count + 1) * bar_width
                        + leading_labels_count * gap
                        + idx * (bar_width + gap)
                    )
                    painter.setPen(QColor("#cbd5e1"))
                    painter.drawText(
                        QRectF(x - 20, rect.bottom() - 20, 40, 14),
                        int(Qt.AlignmentFlag.AlignHCenter),
                        label,
                    )
            else:
                for idx, label in enumerate(self._boundaries):
                    x = rect.left() + bar_width + idx * (bar_width + gap)
                    painter.setPen(QColor("#cbd5e1"))
                    painter.drawText(
                        QRectF(x - 20, rect.bottom() - 20, 40, 14),
                        int(Qt.AlignmentFlag.AlignHCenter),
                        label,
                    )
        else:
            painter.setPen(QColor("#dbeafe"))
            for idx, (label, _count) in enumerate(self._items):
                left = rect.left() + idx * (bar_width + gap)
                painter.drawText(
                    QRectF(left - 6, rect.bottom() - 18, bar_width + 12, 16),
                    int(Qt.AlignmentFlag.AlignCenter),
                    label,
                )

    def _visual_scale_max(self, counts: list[int]) -> int:
        ranked = sorted((max(0, int(v)) for v in counts), reverse=True)
        if len(ranked) < 2 or ranked[0] <= 0:
            return ranked[0] if ranked else 1
        highest = ranked[0]
        second = ranked[1]
        if second <= 0:
            return max(1, int(math.ceil(highest * 0.35)))
        if highest >= second * 1.8:
            return max(second, int(math.ceil(second * 1.15)))
        return highest

    def _draw_capped_bar_break(self, painter: QPainter, bar_rect: QRectF) -> None:
        if bar_rect.height() < 14:
            return
        break_y = bar_rect.top() + max(8.0, bar_rect.height() * 0.28)
        break_pen = QPen(
            QColor("#0f172a"), 3.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap
        )
        painter.setPen(break_pen)
        painter.drawLine(
            QPointF(bar_rect.left() + 2.0, break_y + 3.0),
            QPointF(bar_rect.right() - 2.0, break_y - 1.0),
        )
        painter.drawLine(
            QPointF(bar_rect.left() + 2.0, break_y + 8.0),
            QPointF(bar_rect.right() - 2.0, break_y + 4.0),
        )

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        pos = event.position() if hasattr(event, "position") else QPointF(event.pos())
        hit_payload = None
        for rect, payload in self._hit_regions:
            if rect.contains(pos):
                hit_payload = payload
                break

        drilldown_click = bool(
            self._pending_combine_click
        ) or self._event_is_combine_click(event)
        self._pending_combine_click = False
        if event.button() == Qt.MouseButton.LeftButton:
            if hit_payload is not None and drilldown_click:
                product_ids = [
                    int(v)
                    for v in (hit_payload.get("product_ids") or [])
                    if str(v).strip()
                ]
                if product_ids and self._source_points:
                    product_id_set = set(product_ids)
                    subset = [
                        point
                        for point in self._source_points
                        if int(point.get("id") or 0) in product_id_set
                    ]
                    if subset:
                        self._source_points = subset
                        self._history.append(
                            (
                                str(
                                    hit_payload.get("range_label")
                                    or hit_payload.get("label")
                                    or ""
                                ),
                                list(subset),
                            )
                        )
                        self._apply_distribution(self._distribution_builder(subset))
                        event.accept()
                        return
                event.accept()
                return
            if hit_payload is not None:
                data = dict(hit_payload)
                data["drilldown_requested"] = drilldown_click
                self.bin_left_clicked.emit(data)
            else:
                self.background_left_clicked.emit()
            event.accept()
            return

        super().mouseReleaseEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._pending_combine_click = self._event_is_combine_click(event)
        super().mousePressEvent(event)

    def breadcrumbs(self) -> list[str]:
        return [label for label, _points in self._history[1:] if str(label).strip()]

    def navigate_breadcrumb(self, level: int) -> None:
        target = max(0, min(int(level), len(self._history) - 1))
        self._history = self._history[: target + 1]
        _label, points = self._history[-1]
        self._source_points = list(points)
        self._apply_distribution(self._distribution_builder(self._source_points))


class CollectionRowsPreview(QWidget):
    row_clicked = pyqtSignal(dict)
    background_clicked = pyqtSignal()

    def __init__(self, rows: list[dict[str, str]], parent=None) -> None:
        super().__init__(parent)
        self._rows = [dict(row or {}) for row in (rows or [])]
        self._offset = 0
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(4)
        self._row_widgets: list[QWidget] = []
        self._row_payloads: list[tuple[QWidget, dict[str, Any]]] = []
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_rows()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        self._refresh_rows()

    def wheelEvent(self, event) -> None:  # type: ignore[override]
        if not self._rows:
            return
        dy = event.angleDelta().y()
        if dy > 0:
            self._offset = max(0, self._offset - 1)
        elif dy < 0:
            max_offset = max(0, len(self._rows) - self._visible_row_count())
            self._offset = min(max_offset, self._offset + 1)
        self._refresh_rows()
        event.accept()

    def _visible_row_count(self) -> int:
        return max(1, self.height() // 34)

    def _clear_layout(self) -> None:
        while self._layout.count():
            item = self._layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._row_widgets = []
        self._row_payloads = []

    def _refresh_rows(self) -> None:
        self._clear_layout()
        if not self._rows:
            empty = QLabel("No collections", self)
            empty.setStyleSheet("color: #94a3b8; font-size: 11px;")
            self._layout.addWidget(empty)
            return
        visible = self._visible_row_count()
        max_offset = max(0, len(self._rows) - visible)
        self._offset = min(self._offset, max_offset)
        window = self._rows[self._offset : self._offset + visible]
        for row in window:
            line = QFrame(self)
            line.setStyleSheet(
                """
                QFrame {
                    background: rgba(30, 41, 59, 0.82);
                    border: 1px solid rgba(148, 163, 184, 0.12);
                    border-radius: 10px;
                }
                QFrame:hover {
                    border: 1px solid rgba(125, 211, 252, 0.60);
                }
                """
            )
            line.setCursor(Qt.CursorShape.PointingHandCursor)
            lay = QHBoxLayout(line)
            lay.setContentsMargins(10, 7, 10, 7)
            lay.setSpacing(10)
            title = QLabel(str(row.get("title") or "Untitled"), line)
            title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
            lay.addWidget(title, 1)
            meta = QLabel(
                f"{row.get('products', '0')} products  |  {row.get('type', 'Manual')}",
                line,
            )
            meta.setStyleSheet("color: #94a3b8; font-size: 10px; font-weight: 600;")
            meta.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            lay.addWidget(meta)
            self._layout.addWidget(line)
            self._row_widgets.append(line)
            payload = dict(row.get("payload") or {})
            if payload:
                self._row_payloads.append((line, payload))
        self._layout.addStretch(1)

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if event.button() != Qt.MouseButton.LeftButton:
            super().mouseReleaseEvent(event)
            return
        pos = event.position().toPoint()
        for widget, payload in self._row_payloads:
            if widget.geometry().contains(pos):
                self.row_clicked.emit(dict(payload))
                event.accept()
                return
        self.background_clicked.emit()
        event.accept()


class TitleSearchPreview(QWidget):
    search_submitted = pyqtSignal(object)

    def __init__(
        self,
        *,
        product_title_value: str = "",
        variant_title_value: str = "",
        summary_text: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        header_row = QFrame(self)
        header_row.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        header_layout = QHBoxLayout(header_row)
        header_layout.setContentsMargins(8, 5, 8, 5)
        header_layout.setSpacing(6)
        layout.addWidget(header_row)

        label = QLabel("Title", header_row)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        header_layout.addWidget(label, 0)

        summary_value = str(summary_text or "").strip()
        self.summary_chip = QLabel(self._summary_chip_text(summary_value), header_row)
        self.summary_chip.setVisible(bool(summary_value))
        self.summary_chip.setToolTip(summary_value)
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        header_layout.addWidget(self.summary_chip, 0)
        header_layout.addStretch(1)

        self.product_title_edit = self._build_search_row(
            layout,
            label_text="Product title",
            placeholder="contains...",
            initial_value=product_title_value,
            mode="product_title_search",
            source_metric="Product Title Filter",
        )
        self.variant_title_edit = self._build_search_row(
            layout,
            label_text="Variant title",
            placeholder="contains...",
            initial_value=variant_title_value,
            mode="variant_title_search",
            source_metric="Variant Title Filter",
        )
        layout.addStretch(1)

    @staticmethod
    def _summary_chip_text(summary_text: str) -> str:
        lowered = str(summary_text or "").strip().casefold()
        if not lowered:
            return ""
        if lowered.startswith("active:"):
            return "Actief"
        return "Filter"

    def _build_search_row(
        self,
        parent_layout: QVBoxLayout,
        *,
        label_text: str,
        placeholder: str,
        initial_value: str,
        mode: str,
        source_metric: str,
    ) -> QLineEdit:
        row = QFrame(self)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(10, 8, 10, 8)
        row_layout.setSpacing(8)

        label = QLabel(label_text, row)
        label.setFixedWidth(88)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(label, 0)

        edit = QLineEdit(str(initial_value or "").strip(), row)
        edit.setPlaceholderText(placeholder)
        edit.setClearButtonEnabled(True)
        edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 7px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        edit.returnPressed.connect(
            lambda mode_name=mode, metric_name=source_metric, field=edit: (
                self._emit_search(
                    mode_name,
                    metric_name,
                    field.text(),
                )
            )
        )
        row_layout.addWidget(edit, 1)

        apply_button = QPushButton("Apply", row)
        apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_button.setFixedHeight(30)
        apply_button.clicked.connect(
            lambda _checked=False, mode_name=mode, metric_name=source_metric, field=edit: (
                self._emit_search(
                    mode_name,
                    metric_name,
                    field.text(),
                )
            )
        )
        apply_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 10px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        row_layout.addWidget(apply_button, 0)

        clear_button = QPushButton("Clear", row)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(30)
        clear_button.clicked.connect(
            lambda _checked=False, mode_name=mode, metric_name=source_metric, field=edit: (
                self._clear_search(
                    mode_name,
                    metric_name,
                    field,
                )
            )
        )
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 10px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        row_layout.addWidget(clear_button, 0)

        parent_layout.addWidget(row)
        return edit

    def _emit_search(self, mode: str, source_metric: str, value: str) -> None:
        self.search_submitted.emit(
            {
                "mode": str(mode or "").strip(),
                "value": str(value or "").strip(),
                "source_metric": str(source_metric or "").strip(),
            }
        )

    def _clear_search(self, mode: str, source_metric: str, field: QLineEdit) -> None:
        field.clear()
        self._emit_search(mode, source_metric, "")


class TaxonomyRuleSearchPreview(QWidget):
    action_triggered = pyqtSignal(object)

    def __init__(
        self,
        *,
        query_text: str = "",
        summary_text: str = "",
        result_rows: list[dict[str, Any]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        search_row = QFrame(self)
        search_row.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        search_layout = QHBoxLayout(search_row)
        search_layout.setContentsMargins(8, 5, 8, 5)
        search_layout.setSpacing(6)
        layout.addWidget(search_row)

        label = QLabel("Category", search_row)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        search_layout.addWidget(label, 0)

        summary_value = str(summary_text or "").strip()
        self.summary_chip = QLabel(self._summary_chip_text(summary_value, query_text), search_row)
        self.summary_chip.setVisible(bool(summary_value))
        self.summary_chip.setToolTip(summary_value)
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        search_layout.addWidget(self.summary_chip, 0)

        self.query_edit = QLineEdit(str(query_text or "").strip(), search_row)
        self.query_edit.setPlaceholderText("Search taxonomy path or name...")
        self.query_edit.setClearButtonEnabled(True)
        self.query_edit.setToolTip(
            summary_value or "Search the local Shopify taxonomy index."
        )
        self.query_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 6px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        self.query_edit.returnPressed.connect(
            lambda: self._emit_search(self.query_edit.text())
        )
        self.query_edit.setFixedHeight(24)
        search_layout.addWidget(self.query_edit, 1)

        search_button = QPushButton("Search", search_row)
        search_button.setCursor(Qt.CursorShape.PointingHandCursor)
        search_button.setFixedHeight(24)
        search_button.clicked.connect(
            lambda _checked=False: self._emit_search(self.query_edit.text())
        )
        search_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        search_layout.addWidget(search_button, 0)

        clear_button = QPushButton("Clear", search_row)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(24)
        clear_button.clicked.connect(lambda _checked=False: self._clear_search())
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        search_layout.addWidget(clear_button, 0)

        self.results_scroll = QScrollArea(self)
        self.results_scroll.setWidgetResizable(True)
        self.results_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.results_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.results_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.results_scroll.setStyleSheet(
            """
            QScrollArea {
                background: transparent;
                border: none;
            }
            QScrollArea > QWidget > QWidget {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 4px;
                margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(148, 163, 184, 0.38);
                border-radius: 2px;
                min-height: 18px;
            }
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical,
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical {
                background: transparent;
                height: 0px;
            }
            """
        )
        layout.addWidget(self.results_scroll, 1)

        self.results_host = QWidget(self.results_scroll)
        self.results_layout = QVBoxLayout(self.results_host)
        self.results_layout.setContentsMargins(0, 0, 0, 0)
        self.results_layout.setSpacing(6)
        self.results_scroll.setWidget(self.results_host)

        rows = [dict(item or {}) for item in (result_rows or [])]
        if not rows:
            empty = QLabel("No taxonomy matches yet.", self.results_host)
            empty.setWordWrap(True)
            empty.setStyleSheet("color: #64748b; font-size: 11px;")
            self.results_layout.addWidget(empty)
        else:
            for item in rows:
                self.results_layout.addWidget(self._build_result_row(item))
        self.results_layout.addStretch(1)

    @staticmethod
    def _summary_chip_text(summary_text: str, query_text: str) -> str:
        text = str(summary_text or "").strip()
        query = str(query_text or "").strip()
        if query:
            return "Query actief"
        lowered = text.casefold()
        if "current dashboard result set" in lowered:
            return "Scoped"
        if "with_descendants" in text or "product_category_id" in text:
            return "Filter mode"
        return "Info"

    def _build_result_row(self, item: dict[str, Any]) -> QWidget:
        row = QFrame(self.results_host)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(9, 6, 9, 6)
        row_layout.setSpacing(3)

        full_path = str(
            item.get("path") or item.get("name") or "Unnamed category"
        ).strip()
        title = QLabel(_truncate_text(full_path, 64), row)
        title.setWordWrap(False)
        title.setToolTip(full_path)
        title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(title)

        full_gid = str(item.get("category_gid") or "").strip()
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        row_layout.addLayout(meta_row)

        meta = QLabel(f"ID: {_truncate_text(full_gid, 34)}", row)
        meta.setWordWrap(False)
        meta.setToolTip(full_gid)
        meta.setStyleSheet("color: #94a3b8; font-size: 10px;")
        meta_row.addWidget(meta, 1)

        exact_payload = dict(item.get("exact_payload") or {})
        desc_payload = dict(item.get("desc_payload") or {})
        exact_button = QPushButton(
            f"Exact {_fmt_count(int(item.get('exact_count') or 0))}",
            row,
        )
        exact_button.setEnabled(bool(exact_payload))
        exact_button.clicked.connect(
            lambda _checked=False, payload=exact_payload: self.action_triggered.emit(
                dict(payload)
            )
        )
        desc_button = QPushButton(
            f"Desc {_fmt_count(int(item.get('desc_count') or 0))}",
            row,
        )
        desc_button.setEnabled(bool(desc_payload))
        desc_button.clicked.connect(
            lambda _checked=False, payload=desc_payload: self.action_triggered.emit(
                dict(payload)
            )
        )
        for button in (exact_button, desc_button):
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(24)
            button.setStyleSheet(
                """
                QPushButton {
                    background: rgba(37, 99, 235, 0.16);
                    border: 1px solid rgba(96, 165, 250, 0.46);
                    border-radius: 9px;
                    color: #dbeafe;
                    font-size: 10px;
                    font-weight: 700;
                    padding: 0 8px;
                }
                QPushButton:hover {
                    border: 1px solid rgba(191, 219, 254, 0.72);
                }
                QPushButton:disabled {
                    background: rgba(15, 23, 42, 0.82);
                    border: 1px solid rgba(71, 85, 105, 0.42);
                    color: #64748b;
                }
                """
            )
            meta_row.addWidget(button, 0)
        return row

    def _emit_search(self, text: str) -> None:
        self.action_triggered.emit(
            {
                "mode": "taxonomy_rule_search",
                "value": str(text or "").strip(),
                "source_metric": "Category Filter",
            }
        )

    def _clear_search(self) -> None:
        self.query_edit.clear()
        self._emit_search("")


class MetafieldRuleSearchPreview(QWidget):
    action_triggered = pyqtSignal(object)

    _RELATIONS = [
        "IS_SET",
        "IS_NOT_SET",
        "EQUALS",
        "NOT_EQUALS",
        "CONTAINS",
        "NOT_CONTAINS",
        "STARTS_WITH",
        "ENDS_WITH",
        "GREATER_THAN",
        "LESS_THAN",
    ]

    def __init__(
        self,
        *,
        query_text: str = "",
        relation: str = "IS_SET",
        condition_text: str = "",
        summary_text: str = "",
        result_rows: list[dict[str, Any]] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        controls = QFrame(self)
        controls.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setSpacing(5)
        layout.addWidget(controls)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        controls_layout.addLayout(top_row)

        label = QLabel("Metafield", controls)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        top_row.addWidget(label, 0)

        self.summary_chip = QLabel(self._summary_chip_text(summary_text), controls)
        self.summary_chip.setVisible(bool(str(summary_text or "").strip()))
        self.summary_chip.setToolTip(str(summary_text or "").strip())
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        top_row.addWidget(self.summary_chip, 0)

        self.query_edit = QLineEdit(str(query_text or "").strip(), controls)
        self.query_edit.setPlaceholderText("namespace.key or search term...")
        self.query_edit.setClearButtonEnabled(True)
        self.query_edit.setToolTip(
            str(summary_text or "").strip()
            or "Search metafield definitions in the current dashboard result set."
        )
        self.query_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 6px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        self.query_edit.returnPressed.connect(self._emit_search)
        self.query_edit.setFixedHeight(24)
        top_row.addWidget(self.query_edit, 1)

        search_button = QPushButton("Search", controls)
        search_button.setCursor(Qt.CursorShape.PointingHandCursor)
        search_button.setFixedHeight(24)
        search_button.clicked.connect(self._emit_search)
        search_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        top_row.addWidget(search_button, 0)

        clear_button = QPushButton("Clear", controls)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(24)
        clear_button.clicked.connect(self._clear_search)
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        top_row.addWidget(clear_button, 0)

        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(6)
        controls_layout.addLayout(bottom_row)

        self.relation_combo = QComboBox(controls)
        self.relation_combo.addItems(self._RELATIONS)
        relation_value = str(relation or "IS_SET").strip().upper()
        if relation_value in self._RELATIONS:
            self.relation_combo.setCurrentText(relation_value)
        self.relation_combo.setFixedHeight(24)
        self.relation_combo.setStyleSheet(
            """
            QComboBox {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QComboBox::drop-down {
                border: none;
                width: 18px;
            }
            QComboBox QAbstractItemView {
                background: #0f172a;
                border: 1px solid #334155;
                color: #e2e8f0;
                selection-background-color: #1d4ed8;
                selection-color: #eff6ff;
            }
            """
        )
        self.relation_combo.currentTextChanged.connect(
            lambda *_: self._sync_condition_state()
        )
        bottom_row.addWidget(self.relation_combo, 0)

        self.condition_edit = QLineEdit(str(condition_text or "").strip(), controls)
        self.condition_edit.setPlaceholderText("value for the selected relation...")
        self.condition_edit.setClearButtonEnabled(True)
        self.condition_edit.setFixedHeight(24)
        self.condition_edit.returnPressed.connect(self._emit_search)
        self.condition_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 6px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        bottom_row.addWidget(self.condition_edit, 1)
        self._sync_condition_state()

        self.results_scroll = QScrollArea(self)
        self.results_scroll.setWidgetResizable(True)
        self.results_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.results_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.results_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.results_scroll.setStyleSheet(
            """
            QScrollArea {
                background: transparent;
                border: none;
            }
            QScrollArea > QWidget > QWidget {
                background: transparent;
            }
            QScrollBar:vertical {
                background: transparent;
                width: 4px;
                margin: 2px 0;
            }
            QScrollBar::handle:vertical {
                background: rgba(148, 163, 184, 0.38);
                border-radius: 2px;
                min-height: 18px;
            }
            QScrollBar::add-line:vertical,
            QScrollBar::sub-line:vertical,
            QScrollBar::add-page:vertical,
            QScrollBar::sub-page:vertical {
                background: transparent;
                height: 0px;
            }
            """
        )
        layout.addWidget(self.results_scroll, 1)

        self.results_host = QWidget(self.results_scroll)
        self.results_layout = QVBoxLayout(self.results_host)
        self.results_layout.setContentsMargins(0, 0, 0, 0)
        self.results_layout.setSpacing(6)
        self.results_scroll.setWidget(self.results_host)

        rows = [dict(item or {}) for item in (result_rows or [])]
        if not rows:
            empty = QLabel("No metafield definitions found yet.", self.results_host)
            empty.setWordWrap(True)
            empty.setStyleSheet("color: #64748b; font-size: 11px;")
            self.results_layout.addWidget(empty)
        else:
            for item in rows:
                self.results_layout.addWidget(self._build_result_row(item))
        self.results_layout.addStretch(1)

    @staticmethod
    def _summary_chip_text(summary_text: str) -> str:
        lowered = str(summary_text or "").strip().casefold()
        if not lowered:
            return ""
        if lowered.startswith("active:"):
            return "Actief"
        if "current dashboard result set" in lowered:
            return "Scoped"
        return "Info"

    def _requires_condition(self) -> bool:
        relation = str(self.relation_combo.currentText() or "").strip().upper()
        return relation not in {"IS_SET", "IS_NOT_SET"}

    def _sync_condition_state(self) -> None:
        requires_condition = self._requires_condition()
        self.condition_edit.setEnabled(requires_condition)
        if requires_condition:
            self.condition_edit.setPlaceholderText("value for the selected relation...")
        else:
            self.condition_edit.setPlaceholderText("no value needed for this relation")

    def _build_result_row(self, item: dict[str, Any]) -> QWidget:
        row = QFrame(self.results_host)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(9, 6, 9, 6)
        row_layout.setSpacing(3)

        definition_name = str(item.get("definition") or "Unnamed metafield").strip()
        title = QLabel(definition_name, row)
        title.setWordWrap(False)
        title.setToolTip(
            str(item.get("tooltip") or definition_name).strip() or definition_name
        )
        title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(title)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        row_layout.addLayout(meta_row)

        meta = QLabel(
            f"{_fmt_count(int(item.get('product_count') or 0))} products · "
            f"{_fmt_count(int(item.get('variant_count') or 0))} variants",
            row,
        )
        meta.setStyleSheet("color: #94a3b8; font-size: 10px;")
        meta_row.addWidget(meta, 1)

        product_payload = dict(item.get("product_payload") or {})
        variant_payload = dict(item.get("variant_payload") or {})
        for label_text, payload in (
            ("Product", product_payload),
            ("Variant", variant_payload),
        ):
            button = QPushButton(
                f"{label_text} {_fmt_count(len(payload.get('product_ids') or []))}",
                row,
            )
            button.setEnabled(bool(payload))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(24)
            button.clicked.connect(
                lambda _checked=False, data=payload: self.action_triggered.emit(
                    dict(data)
                )
            )
            button.setStyleSheet(
                """
                QPushButton {
                    background: rgba(37, 99, 235, 0.16);
                    border: 1px solid rgba(96, 165, 250, 0.46);
                    border-radius: 9px;
                    color: #dbeafe;
                    font-size: 10px;
                    font-weight: 700;
                    padding: 0 8px;
                }
                QPushButton:hover {
                    border: 1px solid rgba(191, 219, 254, 0.72);
                }
                QPushButton:disabled {
                    background: rgba(15, 23, 42, 0.82);
                    border: 1px solid rgba(71, 85, 105, 0.42);
                    color: #64748b;
                }
                """
            )
            meta_row.addWidget(button, 0)
        return row

    def _emit_search(self) -> None:
        self.action_triggered.emit(
            {
                "mode": "metafield_rule_search",
                "query_text": str(self.query_edit.text() or "").strip(),
                "relation": str(self.relation_combo.currentText() or "IS_SET").strip(),
                "condition_text": str(self.condition_edit.text() or "").strip(),
                "source_metric": "Metafield Filter",
            }
        )

    def _clear_search(self) -> None:
        self.query_edit.clear()
        self.relation_combo.setCurrentText("IS_SET")
        self.condition_edit.clear()
        self._emit_search()


class InventoryRulePreview(QWidget):
    action_triggered = pyqtSignal(object)

    _RELATIONS = ["EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN"]

    def __init__(
        self,
        *,
        relation: str = "GREATER_THAN",
        condition_text: str = "",
        summary_text: str = "",
        product_count: int = 0,
        variant_count: int = 0,
        product_payload: dict[str, Any] | None = None,
        variant_payload: dict[str, Any] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        controls = QFrame(self)
        controls.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setSpacing(5)
        layout.addWidget(controls)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        controls_layout.addLayout(top_row)

        label = QLabel("Inventory", controls)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        top_row.addWidget(label, 0)

        self.summary_chip = QLabel(self._summary_chip_text(summary_text), controls)
        self.summary_chip.setVisible(bool(str(summary_text or "").strip()))
        self.summary_chip.setToolTip(str(summary_text or "").strip())
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        top_row.addWidget(self.summary_chip, 0)
        top_row.addStretch(1)

        self.relation_combo = QComboBox(controls)
        self.relation_combo.addItems(self._RELATIONS)
        relation_value = str(relation or "GREATER_THAN").strip().upper()
        if relation_value in self._RELATIONS:
            self.relation_combo.setCurrentText(relation_value)
        self.relation_combo.setFixedHeight(24)
        self.relation_combo.setStyleSheet(
            """
            QComboBox {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QComboBox::drop-down {
                border: none;
                width: 18px;
            }
            QComboBox QAbstractItemView {
                background: #0f172a;
                border: 1px solid #334155;
                color: #e2e8f0;
                selection-background-color: #1d4ed8;
                selection-color: #eff6ff;
            }
            """
        )
        top_row.addWidget(self.relation_combo, 0)

        self.condition_edit = QLineEdit(str(condition_text or "").strip(), controls)
        self.condition_edit.setPlaceholderText("numeric value...")
        self.condition_edit.setClearButtonEnabled(True)
        self.condition_edit.setFixedHeight(24)
        self.condition_edit.returnPressed.connect(self._emit_search)
        self.condition_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 6px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        top_row.addWidget(self.condition_edit, 0)

        search_button = QPushButton("Apply", controls)
        search_button.setCursor(Qt.CursorShape.PointingHandCursor)
        search_button.setFixedHeight(24)
        search_button.clicked.connect(self._emit_search)
        search_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        top_row.addWidget(search_button, 0)

        clear_button = QPushButton("Clear", controls)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(24)
        clear_button.clicked.connect(self._clear_search)
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        top_row.addWidget(clear_button, 0)

        row = QFrame(self)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(9, 6, 9, 6)
        row_layout.setSpacing(3)
        layout.addWidget(row)

        title = QLabel("Choose how inventory should be interpreted", row)
        title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(title)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        meta_row.setSpacing(6)
        row_layout.addLayout(meta_row)

        meta = QLabel(
            "Product total = products.total_inventory · Variant any = any variant inventory_quantity matches",
            row,
        )
        meta.setWordWrap(True)
        meta.setStyleSheet("color: #94a3b8; font-size: 10px;")
        meta_row.addWidget(meta, 1)

        for label_text, count, payload in (
            ("Product total", int(product_count or 0), dict(product_payload or {})),
            ("Variant any", int(variant_count or 0), dict(variant_payload or {})),
        ):
            button = QPushButton(f"{label_text} {_fmt_count(count)}", row)
            button.setEnabled(bool(payload))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(24)
            button.clicked.connect(
                lambda _checked=False, data=payload: self.action_triggered.emit(
                    dict(data)
                )
            )
            button.setStyleSheet(
                """
                QPushButton {
                    background: rgba(37, 99, 235, 0.16);
                    border: 1px solid rgba(96, 165, 250, 0.46);
                    border-radius: 9px;
                    color: #dbeafe;
                    font-size: 10px;
                    font-weight: 700;
                    padding: 0 8px;
                }
                QPushButton:hover {
                    border: 1px solid rgba(191, 219, 254, 0.72);
                }
                QPushButton:disabled {
                    background: rgba(15, 23, 42, 0.82);
                    border: 1px solid rgba(71, 85, 105, 0.42);
                    color: #64748b;
                }
                """
            )
            meta_row.addWidget(button, 0)

        layout.addStretch(1)

    @staticmethod
    def _summary_chip_text(summary_text: str) -> str:
        lowered = str(summary_text or "").strip().casefold()
        if not lowered:
            return ""
        if lowered.startswith("active:"):
            return "Actief"
        return "Filter"

    def _emit_search(self) -> None:
        self.action_triggered.emit(
            {
                "mode": "inventory_rule_search",
                "relation": str(self.relation_combo.currentText() or "GREATER_THAN").strip(),
                "condition_text": str(self.condition_edit.text() or "").strip(),
                "source_metric": "Inventory Filter",
            }
        )

    def _clear_search(self) -> None:
        self.relation_combo.setCurrentText("GREATER_THAN")
        self.condition_edit.clear()
        self._emit_search()


class PriceReducedRulePreview(QWidget):
    action_triggered = pyqtSignal(object)

    def __init__(
        self,
        *,
        summary_text: str = "",
        reduced_count: int = 0,
        not_reduced_count: int = 0,
        reduced_payload: dict[str, Any] | None = None,
        not_reduced_payload: dict[str, Any] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        controls = QFrame(self)
        controls.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setSpacing(5)
        layout.addWidget(controls)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        controls_layout.addLayout(top_row)

        label = QLabel("Reduced", controls)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        top_row.addWidget(label, 0)

        self.summary_chip = QLabel(self._summary_chip_text(summary_text), controls)
        self.summary_chip.setVisible(bool(str(summary_text or "").strip()))
        self.summary_chip.setToolTip(str(summary_text or "").strip())
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        top_row.addWidget(self.summary_chip, 0)
        top_row.addStretch(1)

        clear_button = QPushButton("Clear", controls)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(24)
        clear_button.clicked.connect(self._clear_search)
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        top_row.addWidget(clear_button, 0)

        row = QFrame(self)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(9, 6, 9, 6)
        row_layout.setSpacing(4)
        layout.addWidget(row)

        title = QLabel("Apply Shopify IS_PRICE_REDUCED semantics", row)
        title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(title)

        meta = QLabel(
            "Reduced = any variant has compare_at_price. Not reduced = any variant does not have compare_at_price.",
            row,
        )
        meta.setWordWrap(True)
        meta.setStyleSheet("color: #94a3b8; font-size: 10px;")
        row_layout.addWidget(meta)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(6)
        row_layout.addLayout(action_row)
        action_row.addStretch(1)

        for label_text, count, payload in (
            ("Reduced", int(reduced_count or 0), dict(reduced_payload or {})),
            (
                "Not reduced",
                int(not_reduced_count or 0),
                dict(not_reduced_payload or {}),
            ),
        ):
            button = QPushButton(f"{label_text} {_fmt_count(count)}", row)
            button.setEnabled(bool(payload))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(24)
            button.clicked.connect(
                lambda _checked=False, data=payload: self.action_triggered.emit(
                    dict(data)
                )
            )
            button.setStyleSheet(
                """
                QPushButton {
                    background: rgba(37, 99, 235, 0.16);
                    border: 1px solid rgba(96, 165, 250, 0.46);
                    border-radius: 9px;
                    color: #dbeafe;
                    font-size: 10px;
                    font-weight: 700;
                    padding: 0 8px;
                }
                QPushButton:hover {
                    border: 1px solid rgba(191, 219, 254, 0.72);
                }
                QPushButton:disabled {
                    background: rgba(15, 23, 42, 0.82);
                    border: 1px solid rgba(71, 85, 105, 0.42);
                    color: #64748b;
                }
                """
            )
            action_row.addWidget(button, 0)

        layout.addStretch(1)

    @staticmethod
    def _summary_chip_text(summary_text: str) -> str:
        lowered = str(summary_text or "").strip().casefold()
        if not lowered:
            return ""
        if lowered.startswith("active:"):
            return "Actief"
        return "Filter"

    def _clear_search(self) -> None:
        self.action_triggered.emit(
            {
                "mode": "price_reduced_rule_search",
                "source_metric": "Price Reduced Filter",
            }
        )


class VariantWeightRulePreview(QWidget):
    action_triggered = pyqtSignal(object)

    _RELATIONS = ["EQUALS", "NOT_EQUALS", "GREATER_THAN", "LESS_THAN"]

    def __init__(
        self,
        *,
        relation: str = "GREATER_THAN",
        condition_text: str = "",
        summary_text: str = "",
        match_count: int = 0,
        payload: dict[str, Any] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        controls = QFrame(self)
        controls.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 6, 8, 6)
        controls_layout.setSpacing(5)
        layout.addWidget(controls)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        controls_layout.addLayout(top_row)

        label = QLabel("Weight", controls)
        label.setFixedWidth(58)
        label.setStyleSheet("color: #cbd5e1; font-size: 11px; font-weight: 700;")
        top_row.addWidget(label, 0)

        self.summary_chip = QLabel("Actief" if str(summary_text or "").strip().casefold().startswith("active:") else "Filter", controls)
        self.summary_chip.setVisible(bool(str(summary_text or "").strip()))
        self.summary_chip.setToolTip(str(summary_text or "").strip())
        self.summary_chip.setStyleSheet(
            """
            QLabel {
                background: rgba(59, 130, 246, 0.12);
                border: 1px solid rgba(96, 165, 250, 0.34);
                border-radius: 8px;
                color: #bfdbfe;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 6px;
            }
            """
        )
        top_row.addWidget(self.summary_chip, 0)
        top_row.addStretch(1)

        self.relation_combo = QComboBox(controls)
        self.relation_combo.addItems(self._RELATIONS)
        relation_value = str(relation or "GREATER_THAN").strip().upper()
        if relation_value in self._RELATIONS:
            self.relation_combo.setCurrentText(relation_value)
        self.relation_combo.setFixedHeight(24)
        self.relation_combo.setStyleSheet(
            """
            QComboBox {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QComboBox::drop-down {
                border: none;
                width: 18px;
            }
            QComboBox QAbstractItemView {
                background: #0f172a;
                border: 1px solid #334155;
                color: #e2e8f0;
                selection-background-color: #1d4ed8;
                selection-color: #eff6ff;
            }
            """
        )
        top_row.addWidget(self.relation_combo, 0)

        self.condition_edit = QLineEdit(str(condition_text or "").strip(), controls)
        self.condition_edit.setPlaceholderText("numeric value...")
        self.condition_edit.setClearButtonEnabled(True)
        self.condition_edit.setFixedHeight(24)
        self.condition_edit.returnPressed.connect(self._emit_search)
        self.condition_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(30, 41, 59, 0.94);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 12px;
                padding: 6px 10px;
            }
            QLineEdit:focus {
                border: 1px solid rgba(96, 165, 250, 0.95);
            }
            """
        )
        top_row.addWidget(self.condition_edit, 0)

        apply_button = QPushButton("Apply", controls)
        apply_button.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_button.setFixedHeight(24)
        apply_button.clicked.connect(self._emit_search)
        apply_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        top_row.addWidget(apply_button, 0)

        clear_button = QPushButton("Clear", controls)
        clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        clear_button.setFixedHeight(24)
        clear_button.clicked.connect(self._clear_search)
        clear_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.18);
                border-radius: 10px;
                color: #e2e8f0;
                font-size: 11px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.42);
            }
            """
        )
        top_row.addWidget(clear_button, 0)

        row = QFrame(self)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 12px;
            }
            """
        )
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(9, 6, 9, 6)
        row_layout.setSpacing(3)
        layout.addWidget(row)

        title = QLabel("VARIANT_WEIGHT semantics: product matches if any variant weight matches", row)
        title.setWordWrap(True)
        title.setStyleSheet("color: #f8fafc; font-size: 11px; font-weight: 700;")
        row_layout.addWidget(title)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(6)
        row_layout.addLayout(action_row)
        action_row.addStretch(1)

        button = QPushButton(f"Variant any {_fmt_count(int(match_count or 0))}", row)
        button.setEnabled(bool(payload))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setFixedHeight(24)
        button.clicked.connect(
            lambda _checked=False, data=dict(payload or {}): self.action_triggered.emit(
                dict(data)
            )
        )
        button.setStyleSheet(
            """
            QPushButton {
                background: rgba(37, 99, 235, 0.16);
                border: 1px solid rgba(96, 165, 250, 0.46);
                border-radius: 9px;
                color: #dbeafe;
                font-size: 10px;
                font-weight: 700;
                padding: 0 8px;
            }
            QPushButton:hover {
                border: 1px solid rgba(191, 219, 254, 0.72);
            }
            QPushButton:disabled {
                background: rgba(15, 23, 42, 0.82);
                border: 1px solid rgba(71, 85, 105, 0.42);
                color: #64748b;
            }
            """
        )
        action_row.addWidget(button, 0)

        layout.addStretch(1)

    def _emit_search(self) -> None:
        self.action_triggered.emit(
            {
                "mode": "variant_weight_rule_search",
                "relation": str(self.relation_combo.currentText() or "GREATER_THAN").strip(),
                "condition_text": str(self.condition_edit.text() or "").strip(),
                "source_metric": "Variant Weight Filter",
            }
        )

    def _clear_search(self) -> None:
        self.relation_combo.setCurrentText("GREATER_THAN")
        self.condition_edit.clear()
        self._emit_search()


class RoundSyncButton(QWidget):
    clicked = pyqtSignal()

    def __init__(
        self,
        *,
        icon: QIcon,
        title: str,
        subtitle: str,
        color: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._color = str(color or "#334155")
        self.button = QToolButton(self)
        self.button.setIcon(icon)
        self.button.setIconSize(QSize(54, 54))
        self.button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.button.setFixedSize(92, 92)
        self.button.clicked.connect(self.clicked.emit)

        self.title_label = QLabel(title, self)
        self.title_label.setWordWrap(True)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setStyleSheet(
            "color: #f8fafc; font-size: 13px; font-weight: 700;"
        )

        self.subtitle_label = QLabel(subtitle, self)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle_label.setStyleSheet("color: #94a3b8; font-size: 11px;")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.title_label)
        layout.addWidget(self.subtitle_label)
        self.setStyleSheet("background: transparent;")

        self._apply_style()

    def _apply_style(self) -> None:
        self.button.setStyleSheet(
            f"""
            QToolButton {{
                border: none;
                border-radius: 46px;
                background: {self._color};
                color: white;
            }}
            QToolButton:hover {{
                background: {self._color};
                border: 2px solid rgba(255, 255, 255, 0.22);
            }}
            QToolButton:pressed {{
                background: {self._color};
                padding-top: 2px;
            }}
            QToolButton:disabled {{
                background: #374151;
                color: #6b7280;
            }}
            """
        )

    def set_enabled(self, enabled: bool) -> None:
        self.button.setEnabled(enabled)
        self.title_label.setEnabled(enabled)
        self.subtitle_label.setEnabled(enabled)


class PrimaryTile(DashboardPanel):
    def __init__(
        self,
        *,
        title: str,
        subtitle: str,
        button_text: str,
        button_callback: Callable[[], None] | None,
        activate_callback: Callable[[dict[str, Any]], None] | None = None,
        accent: str,
        thumb_loader: ThumbLoader | None = None,
        allow_detach: bool = True,
        allow_metric_detach: bool = True,
        metric_display_labeler: Callable[[dict[str, Any]], str] | None = None,
        metric_group_labeler: Callable[[dict[str, Any]], str] | None = None,
        metric_badge_labeler: Callable[[dict[str, Any]], str] | None = None,
        metric_badge_tooltip_labeler: Callable[[dict[str, Any]], str] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent, accent=accent, allow_detach=allow_detach)
        self._button_callback = button_callback
        self._activate_callback = activate_callback
        self._thumb_loader = thumb_loader
        self._allow_metric_detach = bool(allow_metric_detach)
        self._metric_display_labeler = metric_display_labeler
        self._metric_group_labeler = metric_group_labeler
        self._metric_badge_labeler = metric_badge_labeler
        self._metric_badge_tooltip_labeler = metric_badge_tooltip_labeler
        self._metric_index = 0
        self._all_metrics: list[dict[str, Any]] = [
            {
                "mode": "Collage",
                "value": "0",
                "label": "items mirrored locally",
                "preview_title": "Overview",
                "preview_items": ["No data yet"],
                "payload": {},
            },
        ]
        self._metrics: list[dict[str, Any]] = [
            {
                "mode": "Collage",
                "value": "0",
                "label": "items mirrored locally",
                "preview_title": "Overview",
                "preview_items": ["No data yet"],
                "payload": {},
            },
        ]
        self._wheel_targets: list[QWidget] = []
        self._activate_targets: list[QWidget] = []
        self._preview_widgets: dict[str, QWidget] = {}
        self._current_preview_key: str | None = None
        self._header_count_override: tuple[int, int] | None = None
        self._current_breadcrumb_preview: DonutPreview | FrequencyPreview | None = None
        self._pending_activate_combine = False
        self._filter_mode_enabled = False
        self._focus_toggle_callback: Callable[[bool], None] | None = None
        self._focus_open_callback: Callable[[], None] | None = None
        self._focus_link_callback: Callable[[str], None] | None = None
        self._focus_back_callback: Callable[[], bool] | None = None
        self._detached_metric_windows: dict[str, DashboardTileWindow] = {}
        self._detached_metric_geometries: dict[str, object] = {}
        self._detached_metric_tiles: dict[str, PrimaryTile] = {}
        self._focus_controls_state: dict[str, Any] = {
            "enabled": False,
            "filter_mode_enabled": False,
            "summary": "",
            "chips_html": "",
            "has_filters": False,
            "help_text": "",
        }
        if self._thumb_loader is not None:
            self._thumb_loader.updated.connect(self._on_thumb_loader_updated)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(10)
        self.setMinimumWidth(0)
        self.setMinimumHeight(370)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(12)
        layout.addLayout(title_row)

        self.title_label = QLabel(title, self)
        self.title_label.setStyleSheet(
            "color: #f8fafc; font-size: 20px; font-weight: 800;"
        )
        title_row.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self.count_label = QLabel("0", self)
        self.count_label.setStyleSheet(
            "color: #ffffff; font-size: 20px; font-weight: 800;"
        )
        title_row.addWidget(self.count_label, 0, Qt.AlignmentFlag.AlignVCenter)
        title_row.addStretch(1)

        self.subtitle_label = QLabel(subtitle, self)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        self.subtitle_label.hide()

        self.focus_controls_host = QWidget(self)
        focus_controls_layout = QHBoxLayout(self.focus_controls_host)
        focus_controls_layout.setContentsMargins(0, 0, 0, 0)
        focus_controls_layout.setSpacing(6)
        layout.addWidget(self.focus_controls_host)

        self.focus_filter_mode_button = QPushButton("Filter", self.focus_controls_host)
        self.focus_filter_mode_button.setCheckable(True)
        self.focus_filter_mode_button.setFixedHeight(22)
        self.focus_filter_mode_button.clicked.connect(
            lambda checked: (
                self._focus_toggle_callback(bool(checked))
                if callable(self._focus_toggle_callback)
                else None
            )
        )
        self.focus_filter_mode_button.setStyleSheet(
            """
            QPushButton {
                background: #1e293b;
                border: 1px solid #475569;
                border-radius: 8px;
                color: #e2e8f0;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 7px;
            }
            QPushButton:checked {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                color: #dbeafe;
            }
            QPushButton:hover {
                border: 1px solid #93c5fd;
            }
            QPushButton:disabled {
                background: #0f172a;
                border: 1px solid #334155;
                color: #64748b;
            }
            """
        )
        focus_controls_layout.addWidget(self.focus_filter_mode_button, 0)

        self.focus_open_button = QPushButton("Open", self.focus_controls_host)
        self.focus_open_button.setFixedHeight(22)
        self.focus_open_button.clicked.connect(
            lambda: (
                self._focus_open_callback()
                if callable(self._focus_open_callback)
                else None
            )
        )
        self.focus_open_button.setStyleSheet(
            """
            QPushButton {
                background: #0f766e;
                border: 1px solid #2dd4bf;
                border-radius: 8px;
                color: #ecfeff;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 7px;
            }
            QPushButton:hover {
                border: 1px solid #99f6e4;
            }
            QPushButton:disabled {
                background: #0f172a;
                border: 1px solid #334155;
                color: #64748b;
            }
            """
        )
        focus_controls_layout.addWidget(self.focus_open_button, 0)

        self.focus_state_browser = ShrinkableTextBrowser(self.focus_controls_host)
        self.focus_state_browser.setOpenLinks(False)
        self.focus_state_browser.setOpenExternalLinks(False)
        self.focus_state_browser.anchorClicked.connect(
            lambda url: (
                self._focus_link_callback(url.toString())
                if callable(self._focus_link_callback)
                else None
            )
        )
        self.focus_state_browser.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.focus_state_browser.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.focus_state_browser.setMaximumHeight(22)
        self.focus_state_browser.setMinimumHeight(22)
        self.focus_state_browser.setMinimumWidth(0)
        self.focus_state_browser.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        self.focus_state_browser.setStyleSheet(
            """
            QTextBrowser {
                background: #0f172a;
                border: 1px solid #334155;
                border-radius: 8px;
                color: #dbeafe;
                font-size: 10px;
                font-weight: 600;
                padding: 0 6px;
            }
            """
        )
        self.focus_state_browser.document().setDocumentMargin(0)
        focus_controls_layout.addWidget(self.focus_state_browser, 1)

        self.focus_back_button = QPushButton("Terug", self.focus_controls_host)
        self.focus_back_button.setFixedHeight(22)
        self.focus_back_button.setMinimumWidth(56)
        self.focus_back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.focus_back_button.setToolTip("Terug\nGa een drilldown-niveau terug.")
        self.focus_back_button.clicked.connect(self._navigate_metric_back)
        self.focus_back_button.setStyleSheet(
            """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.16);
                border-radius: 8px;
                color: #f8fafc;
                font-size: 10px;
                font-weight: 700;
                padding: 2px 8px;
            }
            QPushButton:hover {
                background: rgba(148, 163, 184, 0.22);
            }
            QPushButton:disabled {
                background: #0f172a;
                border: 1px solid #334155;
                color: #64748b;
            }
            """
        )
        self.focus_back_button.hide()
        focus_controls_layout.addWidget(self.focus_back_button, 0)
        self.focus_controls_host.hide()

        self.metric_host = QWidget(self)
        self.metric_host.setMinimumWidth(0)
        self.metric_host_layout = QVBoxLayout(self.metric_host)
        self.metric_host_layout.setContentsMargins(0, 0, 0, 0)
        self.metric_host_layout.setSpacing(0)
        layout.addWidget(self.metric_host, 1)

        self.metric_card = QFrame(self.metric_host)
        self.metric_card.setObjectName("PrimaryTileMetricCard")
        self.metric_card.setStyleSheet(
            """
            QFrame#PrimaryTileMetricCard {
                background: rgba(15, 23, 42, 0.78);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 20px;
            }
            """
        )
        metric_layout = QVBoxLayout(self.metric_card)
        metric_layout.setContentsMargins(16, 16, 16, 16)
        metric_layout.setSpacing(8)
        self.metric_card.setMinimumWidth(0)
        self.metric_card.setMinimumHeight(190)
        self.metric_host_layout.addWidget(self.metric_card, 1)

        metric_header = QHBoxLayout()
        metric_header.setContentsMargins(0, 0, 0, 0)
        metric_header.setSpacing(10)
        metric_layout.addLayout(metric_header)

        self.metric_title_label = QLabel("Total", self.metric_card)
        self.metric_title_label.setStyleSheet(
            "color: #7dd3fc; font-size: 12px; font-weight: 700;"
        )
        metric_header.addWidget(self.metric_title_label)

        self.metric_badge_label = QLabel("", self.metric_card)
        self.metric_badge_label.setVisible(False)
        self.metric_badge_label.setStyleSheet(
            """
            QLabel {
                background: rgba(22, 163, 74, 0.16);
                border: 1px solid rgba(74, 222, 128, 0.42);
                border-radius: 8px;
                color: #bbf7d0;
                font-size: 10px;
                font-weight: 700;
                padding: 1px 6px;
            }
            """
        )
        metric_header.addWidget(self.metric_badge_label, 0)

        self.metric_selector_combo = QComboBox(self.metric_card)
        self.metric_selector_combo.setMinimumWidth(170)
        self.metric_selector_combo.setFixedHeight(22)
        self.metric_selector_combo.currentIndexChanged.connect(
            self._on_metric_selector_changed
        )
        self.metric_selector_combo.setStyleSheet(
            """
            QComboBox {
                background: rgba(15, 23, 42, 0.92);
                border: 1px solid rgba(71, 85, 105, 0.92);
                border-radius: 8px;
                color: #e2e8f0;
                font-size: 10px;
                font-weight: 700;
                padding: 0 8px;
            }
            QComboBox:hover {
                border: 1px solid rgba(147, 197, 253, 0.84);
            }
            QComboBox::drop-down {
                border: none;
                width: 18px;
            }
            QComboBox::down-arrow {
                image: none;
                width: 0;
                height: 0;
            }
            QComboBox QAbstractItemView {
                background: #0f172a;
                border: 1px solid #334155;
                color: #e2e8f0;
                selection-background-color: #1d4ed8;
                selection-color: #eff6ff;
            }
            """
        )
        metric_header.addWidget(self.metric_selector_combo)

        self.metric_back_button = QPushButton("Terug", self.metric_card)
        self.metric_back_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.metric_back_button.setFixedHeight(20)
        self.metric_back_button.setMinimumWidth(52)
        self.metric_back_button.setToolTip("Terug\nGa een drilldown-niveau terug.")
        self.metric_back_button.clicked.connect(self._navigate_metric_back)
        self.metric_back_button.hide()
        metric_header.addWidget(self.metric_back_button)
        metric_header.addStretch(1)

        self.metric_detach_button = QPushButton("⧉", self.metric_card)
        self.metric_detach_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.metric_detach_button.setFixedHeight(20)
        self.metric_detach_button.setFixedWidth(24)
        self.metric_detach_button.setToolTip(
            "Undock View\nOpen this view in a separate window."
        )
        self.metric_detach_button.clicked.connect(self._toggle_metric_detached)
        self.metric_detach_button.setVisible(self._allow_metric_detach)
        metric_header.addWidget(self.metric_detach_button)

        self.prev_metric_button = QPushButton("◀", self.metric_card)
        self.prev_metric_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prev_metric_button.setFixedSize(24, 20)
        self.prev_metric_button.clicked.connect(lambda: self._cycle_metric(-1))
        metric_header.addWidget(self.prev_metric_button)

        self.metric_index_label = QLabel("1/1", self.metric_card)
        self.metric_index_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.metric_index_label.setStyleSheet(
            "color: #94a3b8; font-size: 10px; font-weight: 700;"
        )
        metric_header.addWidget(self.metric_index_label)

        self.next_metric_button = QPushButton("▶", self.metric_card)
        self.next_metric_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.next_metric_button.setFixedSize(24, 20)
        self.next_metric_button.clicked.connect(lambda: self._cycle_metric(1))
        metric_header.addWidget(self.next_metric_button)

        self.metric_placeholder = QFrame(self.metric_host)
        self.metric_placeholder.setStyleSheet(
            """
            QFrame {
                background: rgba(15, 23, 42, 0.42);
                border: 1px dashed rgba(148, 163, 184, 0.24);
                border-radius: 20px;
            }
            """
        )
        metric_placeholder_layout = QVBoxLayout(self.metric_placeholder)
        metric_placeholder_layout.setContentsMargins(20, 20, 20, 20)
        metric_placeholder_layout.setSpacing(10)
        metric_placeholder_layout.addStretch(1)

        self.metric_placeholder_title = QLabel(
            "View losgemaakt", self.metric_placeholder
        )
        self.metric_placeholder_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.metric_placeholder_title.setStyleSheet(
            "color: #f8fafc; font-size: 15px; font-weight: 800;"
        )
        metric_placeholder_layout.addWidget(self.metric_placeholder_title)

        metric_placeholder_text = QLabel(
            "Deze product-view staat nu in een los venster. Gebruik daar Dock view of klik hier op Terugzetten.",
            self.metric_placeholder,
        )
        metric_placeholder_text.setWordWrap(True)
        metric_placeholder_text.setAlignment(Qt.AlignmentFlag.AlignCenter)
        metric_placeholder_text.setStyleSheet("color: #94a3b8; font-size: 12px;")
        metric_placeholder_layout.addWidget(metric_placeholder_text)

        self.metric_placeholder_button = QPushButton(
            "Terugzetten", self.metric_placeholder
        )
        self.metric_placeholder_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.metric_placeholder_button.setFixedHeight(30)
        self.metric_placeholder_button.clicked.connect(self._dock_metric_card)
        self.metric_placeholder_button.setStyleSheet(
            """
            QPushButton {
                background: #1d4ed8;
                border: 1px solid #60a5fa;
                border-radius: 10px;
                color: #eff6ff;
                font-size: 11px;
                font-weight: 700;
                padding: 0 12px;
            }
            QPushButton:hover {
                border: 1px solid #bfdbfe;
            }
            """
        )
        metric_placeholder_layout.addWidget(
            self.metric_placeholder_button, 0, Qt.AlignmentFlag.AlignHCenter
        )
        metric_placeholder_layout.addStretch(1)
        self.metric_placeholder.hide()
        self.metric_host_layout.addWidget(self.metric_placeholder, 1)

        self.metric_breadcrumb_label = ShrinkableTextBrowser(self.metric_card)
        self.metric_breadcrumb_label.setOpenLinks(False)
        self.metric_breadcrumb_label.setOpenExternalLinks(False)
        self.metric_breadcrumb_label.anchorClicked.connect(
            lambda url: self._on_metric_breadcrumb_activated(url.toString())
        )
        self.metric_breadcrumb_label.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.metric_breadcrumb_label.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.metric_breadcrumb_label.setMaximumHeight(42)
        self.metric_breadcrumb_label.setMinimumWidth(0)
        self.metric_breadcrumb_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        self.metric_breadcrumb_label.setStyleSheet(
            """
            QTextBrowser {
                background: transparent;
                border: none;
                color: #cbd5e1;
                font-size: 11px;
                font-weight: 600;
                padding: 0;
            }
            QTextBrowser QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 0;
            }
            QTextBrowser QScrollBar::handle:vertical {
                background: rgba(148, 163, 184, 0.32);
                border-radius: 3px;
                min-height: 18px;
            }
            QTextBrowser QScrollBar::add-line:vertical,
            QTextBrowser QScrollBar::sub-line:vertical,
            QTextBrowser QScrollBar::add-page:vertical,
            QTextBrowser QScrollBar::sub-page:vertical {
                background: transparent;
                height: 0px;
            }
            """
        )
        self.metric_breadcrumb_label.document().setDocumentMargin(0)
        self.metric_breadcrumb_label.hide()
        metric_layout.addWidget(self.metric_breadcrumb_label)

        self.preview_body = QWidget(self.metric_card)
        self.preview_body.setMinimumHeight(156)
        self.preview_layout = QGridLayout(self.preview_body)
        self.preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_layout.setHorizontalSpacing(10)
        self.preview_layout.setVerticalSpacing(10)
        metric_layout.addWidget(self.preview_body, 1)

        nav_button_style = """
            QPushButton {
                background: rgba(148, 163, 184, 0.14);
                border: 1px solid rgba(148, 163, 184, 0.16);
                border-radius: 10px;
                color: #f8fafc;
                font-size: 10px;
                font-weight: 700;
                padding: 0 2px;
            }
            QPushButton:hover {
                background: rgba(148, 163, 184, 0.22);
            }
            """
        self.prev_metric_button.setStyleSheet(nav_button_style)
        self.next_metric_button.setStyleSheet(nav_button_style)
        self.metric_back_button.setStyleSheet(nav_button_style)
        self.metric_detach_button.setStyleSheet(nav_button_style)

        for widget in (
            self,
            self.metric_card,
            self.title_label,
            self.subtitle_label,
            self.metric_title_label,
            self.count_label,
            self.metric_index_label,
        ):
            self._register_wheel_target(widget)
            self._register_activate_target(widget)

        self._apply_metric_view()

    def _register_wheel_target(self, widget: QWidget | None) -> None:
        if widget is None:
            return
        widget.installEventFilter(self)
        self._wheel_targets.append(widget)

    def _register_activate_target(self, widget: QWidget | None) -> None:
        if widget is None:
            return
        if widget not in self._activate_targets:
            self._activate_targets.append(widget)

    def _clear_preview_layout(self) -> None:
        while self.preview_layout.count():
            item = self.preview_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()

    def _on_open_clicked(self) -> None:
        if callable(self._button_callback):
            self._button_callback()

    def _on_activate_clicked(self, *, combine: bool = False) -> None:
        metric = self._metrics[self._metric_index]
        payload = metric.get("payload")
        if callable(self._activate_callback) and isinstance(payload, dict):
            self._activate_callback(
                self._decorate_activation_payload(payload, combine=combine)
            )
            return
        self._on_open_clicked()

    def _combine_modifier_active(
        self, modifiers: Qt.KeyboardModifier | Qt.KeyboardModifiers
    ) -> bool:
        try:
            modifiers = modifiers | QApplication.keyboardModifiers()
        except Exception:
            pass
        return bool(
            modifiers
            & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier)
        )

    def _decorate_activation_payload(
        self,
        payload: object,
        *,
        combine: bool | None = None,
    ) -> dict[str, Any]:
        data = dict(payload or {})
        metric = self._metrics[self._metric_index] if self._metrics else {}
        metric_payload = dict(metric.get("payload") or {})
        if not str(data.get("mode") or "").strip():
            data["mode"] = str(metric_payload.get("mode") or "").strip()
        data.setdefault("source_metric", str(metric.get("mode") or "Products"))
        if combine is None:
            data["combine"] = bool(data.get("combine"))
        else:
            data["combine"] = bool(combine)
        breadcrumbs: list[str] = []
        if self._current_breadcrumb_preview is not None and callable(
            getattr(self._current_breadcrumb_preview, "breadcrumbs", None)
        ):
            breadcrumbs = [
                str(v).strip()
                for v in self._current_breadcrumb_preview.breadcrumbs()
                if str(v).strip()
            ]
        data["drilldown_depth"] = len(breadcrumbs)
        return data

    def set_count(self, value: int | None, label: str) -> None:
        self.set_metrics(
            [
                {
                    "mode": "Collage",
                    "value": _fmt_count(value),
                    "header_value": _fmt_count(value),
                    "header_total": _fmt_count(value),
                    "label": label,
                    "preview_items": [label],
                    "payload": {},
                }
            ]
        )

    def set_metrics(self, metrics: list[dict[str, Any]]) -> None:
        normalized: list[dict[str, Any]] = []
        for metric in metrics:
            normalized.append(
                {
                    "mode": str(metric.get("mode") or "Metric"),
                    "value": str(metric.get("value") or "0"),
                    "header_value": str(metric.get("header_value") or ""),
                    "header_total": str(metric.get("header_total") or ""),
                    "label": str(metric.get("label") or ""),
                    "preview_items": [
                        str(v)
                        for v in (metric.get("preview_items") or [])
                        if str(v or "").strip()
                    ],
                    "collage_urls": [
                        str(v)
                        for v in (metric.get("collage_urls") or [])
                        if str(v or "").strip()
                    ],
                    "collage_items": [
                        dict(v or {}) for v in (metric.get("collage_items") or [])
                    ],
                    "selected_product_ids": [
                        int(v)
                        for v in (metric.get("selected_product_ids") or [])
                        if str(v).strip()
                    ],
                    "preview_kind": str(metric.get("preview_kind") or "list"),
                    "randomize_collage": bool(metric.get("randomize_collage")),
                    "distribution_items": [
                        (str(name), int(count))
                        for name, count in (metric.get("distribution_items") or [])
                        if str(name or "").strip()
                    ],
                    "distribution_payloads": [
                        dict(v or {})
                        for v in (metric.get("distribution_payloads") or [])
                    ],
                    "frequency_boundaries": [
                        str(v or "").strip()
                        for v in (metric.get("frequency_boundaries") or [])
                        if str(v or "").strip()
                    ],
                    "frequency_bins": [
                        dict(v or {}) for v in (metric.get("frequency_bins") or [])
                    ],
                    "frequency_source": [
                        dict(v or {}) for v in (metric.get("frequency_source") or [])
                    ],
                    "collection_rows": [
                        dict(row or {}) for row in (metric.get("collection_rows") or [])
                    ],
                    "filter_active": bool(metric.get("filter_active")),
                    "payload": dict(metric.get("payload") or {}),
                }
            )
        self._all_metrics = normalized or [
            {
                "mode": "Collage",
                "value": "0",
                "label": "items mirrored locally",
                "preview_items": ["No data yet"],
                "payload": {},
            }
        ]
        self._rebuild_visible_metrics()
        self._apply_metric_view()
        self._sync_detached_metric_tiles()

    def set_collage_selected_product_ids(
        self,
        product_ids: list[int] | None,
        *,
        sync_detached: bool = True,
    ) -> None:
        normalized_ids = [int(v) for v in (product_ids or []) if str(v).strip()]
        for metric_group in (self._all_metrics, self._metrics):
            for metric in metric_group:
                preview_kind = str(metric.get("preview_kind") or "").strip().lower()
                if preview_kind == "collage":
                    metric["selected_product_ids"] = list(normalized_ids)
        for preview in self._preview_widgets.values():
            if isinstance(preview, CompactCollagePreview):
                preview.set_selected_product_ids(normalized_ids)
        if sync_detached:
            for detached_tile in self._detached_metric_tiles.values():
                detached_tile.set_collage_selected_product_ids(
                    normalized_ids, sync_detached=False
                )

    def set_filter_mode_enabled(self, enabled: bool) -> None:
        self._filter_mode_enabled = bool(enabled)
        self.focus_filter_mode_button.setChecked(self._filter_mode_enabled)
        self._focus_controls_state["filter_mode_enabled"] = self._filter_mode_enabled
        self._sync_detached_metric_tiles()

    def configure_focus_controls(
        self,
        *,
        toggle_callback: Callable[[bool], None] | None,
        open_callback: Callable[[], None] | None,
        link_callback: Callable[[str], None] | None,
        back_callback: Callable[[], bool] | None = None,
    ) -> None:
        self._focus_toggle_callback = toggle_callback
        self._focus_open_callback = open_callback
        self._focus_link_callback = link_callback
        self._focus_back_callback = back_callback
        self.focus_controls_host.show()
        self._update_back_navigation_controls()
        for detached_tile in self._detached_metric_tiles.values():
            detached_tile.configure_focus_controls(
                toggle_callback=toggle_callback,
                open_callback=open_callback,
                link_callback=link_callback,
                back_callback=back_callback,
            )

    def set_focus_controls_state(
        self,
        *,
        enabled: bool,
        filter_mode_enabled: bool,
        summary: str,
        chips_html: str,
        has_filters: bool,
        help_text: str = "",
    ) -> None:
        self.focus_controls_host.setVisible(True)
        self.focus_filter_mode_button.setEnabled(False)
        self.focus_filter_mode_button.setChecked(True)
        self.focus_open_button.setEnabled(False)
        parts: list[str] = []
        if summary:
            parts.append(summary)
        if chips_html:
            parts.append(chips_html)
        html = "".join(
            f'<div style="white-space: normal;">{part}</div>' for part in parts
        )
        browser_height = 22
        self.focus_state_browser.setMinimumHeight(browser_height)
        self.focus_state_browser.setMaximumHeight(browser_height)
        self.focus_state_browser.setHtml(html)
        self.focus_state_browser.setVisible(bool(html))
        tooltip_parts = [str(help_text or "").strip()]
        if summary:
            tooltip_parts.append(str(summary))
        self.focus_state_browser.setToolTip(
            "\n".join(part for part in tooltip_parts if part).strip()
        )
        self._focus_controls_state = {
            "enabled": bool(enabled),
            "filter_mode_enabled": bool(filter_mode_enabled),
            "summary": str(summary or ""),
            "chips_html": str(chips_html or ""),
            "has_filters": bool(has_filters),
            "help_text": str(help_text or ""),
        }
        self._update_back_navigation_controls()
        has_inline_content = bool(html)
        show_host = has_inline_content or bool(has_filters)
        self.focus_controls_host.setVisible(show_host)
        self._sync_detached_metric_tiles()

    def _rebuild_visible_metrics(self) -> None:
        visible = [deepcopy(metric) for metric in self._all_metrics]
        detached_modes = set(self._detached_metric_tiles.keys())
        if detached_modes:
            visible = [
                metric
                for metric in visible
                if str(metric.get("mode") or "").strip() not in detached_modes
            ]
        self._metrics = visible or [deepcopy(self._all_metrics[0])]
        self._metric_index = min(self._metric_index, len(self._metrics) - 1)
        if self._metric_index < 0:
            self._metric_index = 0

    def _cycle_metric(self, step: int) -> None:
        if len(self._metrics) <= 1:
            return
        self._metric_index = (self._metric_index + step) % len(self._metrics)
        self._apply_metric_view()

    def _on_metric_selector_changed(self, index: int) -> None:
        target_index = max(0, int(index))
        if target_index >= len(self._metrics) or target_index == self._metric_index:
            return
        self._metric_index = target_index
        self._apply_metric_view()

    def _sync_metric_selector(self) -> None:
        current_mode = (
            str(self._metric_selector_key(self._metrics[self._metric_index]) or "").strip()
            if self._metrics
            else ""
        )
        self.metric_selector_combo.blockSignals(True)
        self.metric_selector_combo.clear()
        for metric in self._metrics:
            selector_key = self._metric_selector_key(metric)
            label = self._metric_selector_label(metric)
            self.metric_selector_combo.addItem(label, selector_key)
        selector_index = next(
            (
                idx
                for idx, metric in enumerate(self._metrics)
                if self._metric_selector_key(metric) == current_mode
            ),
            max(0, self._metric_index),
        )
        if self.metric_selector_combo.count() > 0:
            self.metric_selector_combo.setCurrentIndex(selector_index)
        self.metric_selector_combo.setVisible(self.metric_selector_combo.count() > 1)
        self.metric_selector_combo.setEnabled(self.metric_selector_combo.count() > 1)
        self.metric_selector_combo.blockSignals(False)

    def _metric_display_label(self, metric: dict[str, Any]) -> str:
        if callable(self._metric_display_labeler):
            try:
                value = str(self._metric_display_labeler(dict(metric or {})) or "").strip()
                if value:
                    return value
            except Exception:
                pass
        return str(metric.get("mode") or "Metric").strip() or "Metric"

    def _metric_group_label(self, metric: dict[str, Any]) -> str:
        if callable(self._metric_group_labeler):
            try:
                return str(self._metric_group_labeler(dict(metric or {})) or "").strip()
            except Exception:
                return ""
        return ""

    def _metric_badge_label(self, metric: dict[str, Any]) -> str:
        if callable(self._metric_badge_labeler):
            try:
                return str(self._metric_badge_labeler(dict(metric or {})) or "").strip()
            except Exception:
                return ""
        return ""

    def _metric_badge_tooltip(self, metric: dict[str, Any]) -> str:
        if callable(self._metric_badge_tooltip_labeler):
            try:
                return str(
                    self._metric_badge_tooltip_labeler(dict(metric or {})) or ""
                ).strip()
            except Exception:
                return ""
        return ""

    def _metric_selector_label(self, metric: dict[str, Any]) -> str:
        display = self._metric_display_label(metric)
        group = self._metric_group_label(metric)
        badge = self._metric_badge_label(metric)
        parts = [part for part in (group, display, badge) if part]
        return " · ".join(parts)

    def _metric_selector_key(self, metric: dict[str, Any]) -> str:
        return str(metric.get("mode") or "Metric").strip() or "Metric"

    def _apply_metric_view(self) -> None:
        metric = self._metrics[self._metric_index]
        preview_kind = str(metric.get("preview_kind") or "").strip().lower()
        self._header_count_override = None
        self._current_breadcrumb_preview = None
        self.metric_title_label.setText(self._metric_display_label(metric))
        badge_text = self._metric_badge_label(metric)
        self.metric_badge_label.setText(badge_text)
        self.metric_badge_label.setToolTip(self._metric_badge_tooltip(metric))
        self.metric_badge_label.setVisible(bool(badge_text))
        self._sync_metric_selector()
        self._set_metric_breadcrumbs([])
        self.count_label.setText(self._format_header_count(metric))
        total = len(self._metrics)
        self.metric_index_label.setText(f"{self._metric_index + 1}/{total}")
        wheel_enabled = total > 1
        self.prev_metric_button.setEnabled(wheel_enabled)
        self.next_metric_button.setEnabled(wheel_enabled)
        nav_visible = preview_kind != "collection_rows"
        self.prev_metric_button.setVisible(nav_visible)
        self.next_metric_button.setVisible(nav_visible)
        self.metric_index_label.setVisible(nav_visible)
        self.metric_placeholder_title.setText(
            f"View losgemaakt: {self._metric_display_label(metric)}"
        )
        self._update_metric_window_titles()
        self._rebuild_preview(metric)

    def _rebuild_preview(self, metric: dict[str, Any]) -> None:
        preview_kind = str(metric.get("preview_kind") or "").strip().lower()
        collage_items = [dict(v or {}) for v in (metric.get("collage_items") or [])]
        collage_urls = [str(v.get("url") or "").strip() for v in collage_items]
        selected_product_ids = [
            int(v) for v in (metric.get("selected_product_ids") or []) if str(v).strip()
        ]
        distribution_items = [
            (str(name), int(count))
            for name, count in (metric.get("distribution_items") or [])
        ]
        distribution_payloads = [
            dict(v or {}) for v in (metric.get("distribution_payloads") or [])
        ]
        frequency_boundaries = [
            str(v) for v in (metric.get("frequency_boundaries") or [])
        ]
        frequency_bins = [dict(v or {}) for v in (metric.get("frequency_bins") or [])]
        frequency_source = [
            dict(v or {}) for v in (metric.get("frequency_source") or [])
        ]
        collection_rows = [
            dict(row or {}) for row in (metric.get("collection_rows") or [])
        ]
        filter_active = bool(metric.get("filter_active"))
        preview_key = ""
        if preview_kind not in {"frequency", "donut"}:
            preview_key = json.dumps(
                {
                    "kind": preview_kind or ("collage" if collage_urls else "list"),
                    "collage_items": collage_items,
                    "items": distribution_items,
                    "bounds": frequency_boundaries,
                    "rows": collection_rows,
                    "texts": [
                        str(v)
                        for v in (metric.get("preview_items") or [])
                        if str(v or "").strip()
                    ],
                    "randomize": bool(metric.get("randomize_collage")),
                    "payload": dict(metric.get("payload") or {}),
                },
                sort_keys=True,
                ensure_ascii=True,
            )
            if self._current_preview_key == preview_key:
                current_preview = self._preview_widgets.get(preview_key)
                if isinstance(current_preview, CompactCollagePreview):
                    current_preview.set_selected_product_ids(selected_product_ids)
                return

        preview = (
            None
            if preview_kind in {"frequency", "donut"}
            else self._preview_widgets.get(preview_key)
        )
        if preview is None:
            if preview_kind == "collage" or collage_items:
                preview = CompactCollagePreview(
                    collage_items,
                    self._thumb_loader,
                    randomize=bool(metric.get("randomize_collage")),
                    selected_product_ids=selected_product_ids,
                    parent=self.preview_body,
                )
                preview.item_left_clicked.connect(
                    self._on_distribution_slice_left_clicked
                )
            elif preview_kind == "tags":
                preview = TinyTagsPreview(
                    distribution_items,
                    payloads=distribution_payloads,
                    parent=self.preview_body,
                )
                preview.chip_left_clicked.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "donut":
                preview = DonutPreview(
                    distribution_items,
                    payloads=distribution_payloads,
                    parent=self.preview_body,
                )
                preview.slice_left_clicked.connect(
                    self._on_distribution_slice_left_clicked
                )
                preview.view_count_changed.connect(
                    self._on_distribution_view_count_changed
                )
                preview.breadcrumb_changed.connect(
                    self._on_distribution_breadcrumb_changed
                )
                self._current_breadcrumb_preview = preview
                self._set_metric_breadcrumbs(preview.breadcrumbs())
                self._register_wheel_target(preview)
            elif preview_kind == "frequency":
                frequency_mode = str((metric.get("payload") or {}).get("mode") or "")
                if frequency_mode in {"age_bucket", "updated_age_bucket"}:
                    frequency_builder = _build_age_frequency
                elif frequency_mode == "discount_bucket":
                    frequency_builder = _build_discount_frequency
                elif frequency_mode == "inventory_bucket":
                    frequency_builder = _build_inventory_frequency
                elif frequency_mode == "variant_count_bucket":
                    frequency_builder = _build_variant_count_frequency
                else:
                    frequency_builder = _build_price_frequency
                preview = FrequencyPreview(
                    distribution_items,
                    boundaries=frequency_boundaries,
                    bins=frequency_bins,
                    source_points=frequency_source,
                    distribution_builder=frequency_builder,
                    filter_active=filter_active,
                    parent=self.preview_body,
                )
                preview.bin_left_clicked.connect(self._on_frequency_bin_left_clicked)
                preview.background_left_clicked.connect(
                    self._on_frequency_background_left_clicked
                )
                preview.view_count_changed.connect(
                    self._on_frequency_view_count_changed
                )
                preview.breadcrumb_changed.connect(
                    self._on_distribution_breadcrumb_changed
                )
                self._current_breadcrumb_preview = preview
                self._set_metric_breadcrumbs(preview.breadcrumbs())
                self._register_wheel_target(preview)
            elif preview_kind == "collection_rows":
                preview = CollectionRowsPreview(collection_rows, self.preview_body)
                preview.row_clicked.connect(self._on_collection_row_clicked)
                preview.background_clicked.connect(self._on_open_clicked)
            elif preview_kind == "title_search":
                payload_data = dict(metric.get("payload") or {})
                preview = TitleSearchPreview(
                    product_title_value=str(
                        payload_data.get("product_title_value") or ""
                    ).strip(),
                    variant_title_value=str(
                        payload_data.get("variant_title_value") or ""
                    ).strip(),
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    parent=self.preview_body,
                )
                preview.search_submitted.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "taxonomy_rule_search":
                payload_data = dict(metric.get("payload") or {})
                preview = TaxonomyRuleSearchPreview(
                    query_text=str(payload_data.get("query_text") or "").strip(),
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    result_rows=[
                        dict(item or {})
                        for item in (payload_data.get("result_rows") or [])
                    ],
                    parent=self.preview_body,
                )
                preview.action_triggered.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "metafield_rule_search":
                payload_data = dict(metric.get("payload") or {})
                preview = MetafieldRuleSearchPreview(
                    query_text=str(payload_data.get("query_text") or "").strip(),
                    relation=str(payload_data.get("relation") or "IS_SET").strip(),
                    condition_text=str(
                        payload_data.get("condition_text") or ""
                    ).strip(),
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    result_rows=[
                        dict(item or {})
                        for item in (payload_data.get("result_rows") or [])
                    ],
                    parent=self.preview_body,
                )
                preview.action_triggered.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "inventory_rule_search":
                payload_data = dict(metric.get("payload") or {})
                preview = InventoryRulePreview(
                    relation=str(payload_data.get("relation") or "GREATER_THAN").strip(),
                    condition_text=str(payload_data.get("condition_text") or "").strip(),
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    product_count=int(payload_data.get("product_count") or 0),
                    variant_count=int(payload_data.get("variant_count") or 0),
                    product_payload=dict(payload_data.get("product_payload") or {}),
                    variant_payload=dict(payload_data.get("variant_payload") or {}),
                    parent=self.preview_body,
                )
                preview.action_triggered.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "price_reduced_rule_search":
                payload_data = dict(metric.get("payload") or {})
                preview = PriceReducedRulePreview(
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    reduced_count=int(payload_data.get("reduced_count") or 0),
                    not_reduced_count=int(payload_data.get("not_reduced_count") or 0),
                    reduced_payload=dict(payload_data.get("reduced_payload") or {}),
                    not_reduced_payload=dict(
                        payload_data.get("not_reduced_payload") or {}
                    ),
                    parent=self.preview_body,
                )
                preview.action_triggered.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            elif preview_kind == "variant_weight_rule_search":
                payload_data = dict(metric.get("payload") or {})
                preview = VariantWeightRulePreview(
                    relation=str(payload_data.get("relation") or "GREATER_THAN").strip(),
                    condition_text=str(payload_data.get("condition_text") or "").strip(),
                    summary_text=str(payload_data.get("summary_text") or "").strip(),
                    match_count=int(payload_data.get("match_count") or 0),
                    payload=dict(payload_data.get("payload") or {}),
                    parent=self.preview_body,
                )
                preview.action_triggered.connect(
                    self._on_distribution_slice_left_clicked
                )
                self._register_wheel_target(preview)
            else:
                fallback = QWidget(self.preview_body)
                fallback_layout = QGridLayout(fallback)
                fallback_layout.setContentsMargins(0, 0, 0, 0)
                fallback_layout.setHorizontalSpacing(10)
                fallback_layout.setVerticalSpacing(10)
                preview_items = [
                    str(v)
                    for v in (metric.get("preview_items") or [])
                    if str(v or "").strip()
                ]
                if not preview_items:
                    preview_items = ["No data yet"]
                for idx, text in enumerate(preview_items[:4]):
                    chip = QLabel(text, fallback)
                    chip.setWordWrap(True)
                    chip.setMinimumHeight(50)
                    chip.setAlignment(
                        Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
                    )
                    chip.setStyleSheet(
                        """
                        QLabel {
                            background: rgba(30, 41, 59, 0.82);
                            border: 1px solid rgba(148, 163, 184, 0.14);
                            border-radius: 12px;
                            color: #e2e8f0;
                            padding: 10px 12px;
                            font-size: 12px;
                            font-weight: 600;
                        }
                        """
                    )
                    fallback_layout.addWidget(chip, idx // 2, idx % 2)
                    self._register_wheel_target(chip)
                    self._register_activate_target(chip)
                preview = fallback
            if preview_kind not in {"frequency", "donut"}:
                self._preview_widgets[preview_key] = preview
        elif isinstance(preview, CompactCollagePreview):
            preview.set_selected_product_ids(selected_product_ids)

        self._clear_preview_layout()
        self.preview_layout.addWidget(preview, 0, 0, 1, 2)
        preview.show()
        self._current_preview_key = (
            preview_key if preview_kind not in {"frequency", "donut"} else None
        )

    def _format_header_count(self, metric: dict[str, Any]) -> str:
        if self._header_count_override is not None:
            current, total = self._header_count_override
        else:
            current = _parse_count(
                metric.get("header_value") or metric.get("value") or 0
            )
            total = _parse_count(metric.get("header_total") or 0)
        if total > 0:
            return f"({_fmt_count(current)}/{_fmt_count(total)})"
        return _fmt_count(current)

    def _on_frequency_bin_left_clicked(self, payload: object) -> None:
        if not callable(self._activate_callback):
            return
        bin_payload = dict(payload or {})
        product_ids = [
            int(v) for v in (bin_payload.get("product_ids") or []) if str(v).strip()
        ]
        if not product_ids:
            return
        activation_payload = self._decorate_activation_payload(
            {
                "mode": str(bin_payload.get("mode") or "price_bucket"),
                "product_ids": product_ids,
                "value": str(bin_payload.get("range_label") or ""),
                "combine": bool(bin_payload.get("combine")),
            }
        )
        activation_payload["drilldown_depth"] = max(
            1, int(activation_payload.get("drilldown_depth") or 0) + 1
        )
        self._activate_callback(activation_payload)

    def _on_frequency_background_left_clicked(self) -> None:
        if callable(self._activate_callback):
            self._activate_callback(
                self._decorate_activation_payload({"mode": "all_products"})
            )

    def _on_distribution_slice_left_clicked(self, payload: object) -> None:
        if callable(self._activate_callback):
            self._activate_callback(self._decorate_activation_payload(payload))

    def _on_collection_row_clicked(self, payload: object) -> None:
        if callable(self._activate_callback):
            self._activate_callback(self._decorate_activation_payload(payload))
        else:
            self._on_open_clicked()

    def _on_distribution_view_count_changed(
        self, current_count: int, total_count: int
    ) -> None:
        self._header_count_override = (
            max(0, int(current_count)),
            max(0, int(total_count)),
        )
        metric = self._metrics[self._metric_index]
        if str(metric.get("preview_kind") or "").strip().lower() == "donut":
            self.count_label.setText(self._format_header_count(metric))

    def _on_distribution_breadcrumb_changed(self, crumbs: object) -> None:
        values = [str(v).strip() for v in (crumbs or []) if str(v).strip()]
        self._set_metric_breadcrumbs(values)

    def _set_metric_breadcrumbs(self, crumbs: list[str]) -> None:
        if not crumbs:
            self.metric_breadcrumb_label.clear()
            self.metric_breadcrumb_label.hide()
            self._update_back_navigation_controls()
            return
        root_link = '<a href="0" style="color:#94a3b8;text-decoration:none;">All</a>'
        links = [
            f'<a href="{idx}" style="color:#cbd5e1;text-decoration:none;">{crumb}</a>'
            for idx, crumb in enumerate(crumbs, start=1)
        ]
        self.metric_breadcrumb_label.setHtml(" / " + " / ".join([root_link] + links))
        self.metric_breadcrumb_label.show()
        self._update_back_navigation_controls()

    def _has_preview_breadcrumbs(self) -> bool:
        if self._current_breadcrumb_preview is None:
            return False
        if not callable(getattr(self._current_breadcrumb_preview, "breadcrumbs", None)):
            return False
        return bool(
            [
                str(v).strip()
                for v in self._current_breadcrumb_preview.breadcrumbs()
                if str(v).strip()
            ]
        )

    def _has_focus_back_target(self) -> bool:
        return bool(self._focus_controls_state.get("has_filters")) and callable(
            self._focus_back_callback
        )

    def _update_back_navigation_controls(self) -> None:
        self.metric_back_button.hide()
        self.focus_back_button.hide()

    def _navigate_metric_back(self) -> bool:
        if self._current_breadcrumb_preview is None:
            if self._has_focus_back_target():
                return bool(self._focus_back_callback())
            return False
        breadcrumbs = [
            str(v).strip()
            for v in self._current_breadcrumb_preview.breadcrumbs()
            if str(v).strip()
        ]
        if not breadcrumbs:
            if self._has_focus_back_target():
                return bool(self._focus_back_callback())
            return False
        self._current_breadcrumb_preview.navigate_breadcrumb(len(breadcrumbs) - 1)
        return True

    def _on_metric_breadcrumb_activated(self, link: str) -> None:
        if self._current_breadcrumb_preview is None:
            return
        try:
            level = int(str(link or "").strip())
        except Exception:
            return
        self._current_breadcrumb_preview.navigate_breadcrumb(level)

    def _on_frequency_view_count_changed(
        self, current_count: int, total_count: int
    ) -> None:
        self._header_count_override = (
            max(0, int(current_count)),
            max(0, int(total_count)),
        )
        metric = self._metrics[self._metric_index]
        if str(metric.get("preview_kind") or "").strip().lower() == "frequency":
            self.count_label.setText(self._format_header_count(metric))

    def _on_thumb_loader_updated(self) -> None:
        metric = self._metrics[self._metric_index]
        if metric.get("collage_urls") and not bool(metric.get("randomize_collage")):
            self._current_preview_key = None
            self._rebuild_preview(metric)

    def _toggle_metric_detached(self) -> None:
        self._undock_metric_card()

    def _undock_metric_card(self) -> None:
        if not self._allow_metric_detach or len(self._metrics) <= 1:
            return
        metric = self._metrics[self._metric_index] if self._metrics else {}
        mode = str(metric.get("mode") or "").strip()
        if not mode:
            return
        existing_window = self._detached_metric_windows.get(mode)
        if existing_window is not None:
            existing_window.show()
            existing_window.raise_()
            existing_window.activateWindow()
            return

        window = DashboardTileWindow(
            title=self._current_metric_window_title(mode),
            close_callback=lambda mode_name=mode: self._dock_metric_card(mode_name),
            parent=self,
        )
        detached_tile = PrimaryTile(
            title=str(self.title_label.text() or "Products"),
            subtitle=str(self.subtitle_label.text() or ""),
            button_text="",
            button_callback=self._button_callback,
            activate_callback=self._activate_callback,
            accent=str(self.property("accent") or "#334155"),
            thumb_loader=self._thumb_loader,
            allow_detach=False,
            allow_metric_detach=False,
            metric_display_labeler=self._metric_display_labeler,
            metric_group_labeler=self._metric_group_labeler,
            metric_badge_labeler=self._metric_badge_labeler,
            metric_badge_tooltip_labeler=self._metric_badge_tooltip_labeler,
            parent=window,
        )
        detached_tile.configure_focus_controls(
            toggle_callback=self._focus_toggle_callback,
            open_callback=self._focus_open_callback,
            link_callback=self._focus_link_callback,
            back_callback=self._focus_back_callback,
        )
        window.set_tile(detached_tile)
        self._detached_metric_windows[mode] = window
        self._detached_metric_tiles[mode] = detached_tile
        self._rebuild_visible_metrics()
        self._apply_metric_view()
        self._sync_detached_metric_tiles()
        geometry = self._detached_metric_geometries.get(mode)
        if geometry is not None:
            window.setGeometry(geometry)
        else:
            window.resize(720, 520)
        window.show()
        window.raise_()
        window.activateWindow()

    def _dock_metric_card(self, mode: str) -> None:
        target_mode = str(mode or "").strip()
        if not target_mode:
            return
        window = self._detached_metric_windows.pop(target_mode, None)
        tile = self._detached_metric_tiles.pop(target_mode, None)
        if window is not None:
            self._detached_metric_geometries[target_mode] = window.geometry()
            window.hide()
        if tile is not None:
            tile.setParent(None)
        self._rebuild_visible_metrics()
        self._apply_metric_view()
        self._sync_detached_metric_tiles()

    def _current_metric_window_title(self, mode: str) -> str:
        tile_title = str(self.title_label.text() or "Products").strip() or "Products"
        metric = self._metric_for_mode(mode)
        metric_title = self._metric_display_label(metric or {"mode": mode})
        return f"{tile_title} · {metric_title}"

    def _update_metric_window_titles(self) -> None:
        for mode, window in self._detached_metric_windows.items():
            window.setWindowTitle(self._current_metric_window_title(mode))

    def _sync_detached_metric_tiles(self) -> None:
        for mode, detached_tile in self._detached_metric_tiles.items():
            metric = self._metric_for_mode(mode)
            if metric is None:
                continue
            detached_tile.set_filter_mode_enabled(self._filter_mode_enabled)
            detached_tile.set_metrics([deepcopy(metric)])
            detached_tile.set_focus_controls_state(**self._focus_controls_state)
        self._update_metric_window_titles()

    def _metric_for_mode(self, mode: str) -> dict[str, Any] | None:
        target = str(mode or "").strip()
        if not target:
            return None
        for metric in self._all_metrics:
            if str(metric.get("mode") or "").strip() == target:
                return metric
        return None

    def eventFilter(self, obj, event):  # type: ignore[override]
        if obj in self._wheel_targets and event.type() == QEvent.Type.KeyPress:
            key = getattr(event, "key", lambda: None)()
            if key == Qt.Key.Key_Escape:
                if self._navigate_metric_back():
                    event.accept()
                    return True
        if (
            obj in self._activate_targets
            and event.type() == QEvent.Type.MouseButtonPress
        ):
            modifiers = getattr(
                event, "modifiers", lambda: Qt.KeyboardModifier.NoModifier
            )()
            self._pending_activate_combine = self._combine_modifier_active(modifiers)
        if (
            obj in self._activate_targets
            and event.type() == QEvent.Type.MouseButtonRelease
        ):
            button = getattr(event, "button", lambda: None)()
            modifiers = getattr(
                event, "modifiers", lambda: Qt.KeyboardModifier.NoModifier
            )()
            combine_click = bool(
                self._pending_activate_combine
            ) or self._combine_modifier_active(modifiers)
            self._pending_activate_combine = False
            if button == Qt.MouseButton.LeftButton or (
                combine_click and button == Qt.MouseButton.RightButton
            ):
                if self._filter_mode_enabled:
                    self._on_activate_clicked(combine=True)
                    event.accept()
                    return True
                self._on_activate_clicked(combine=combine_click)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def set_enabled(self, enabled: bool) -> None:
        self.prev_metric_button.setEnabled(enabled and len(self._metrics) > 1)
        self.next_metric_button.setEnabled(enabled and len(self._metrics) > 1)
        self.focus_filter_mode_button.setEnabled(enabled)
        self.focus_open_button.setEnabled(
            enabled and self.focus_open_button.isEnabled()
        )
        self.setEnabled(enabled)


class SyncControlTile(DashboardPanel):
    def __init__(
        self,
        callbacks: dict[str, Callable[[], None] | None],
        parent=None,
        *,
        allow_detach: bool = False,
    ) -> None:
        super().__init__(parent, accent="#1d4ed8", allow_detach=allow_detach)
        self._callbacks = callbacks
        self._buttons: list[RoundSyncButton] = []

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(12)

        title = QLabel("Primary control surface", self)
        title.setStyleSheet("color: #f8fafc; font-size: 18px; font-weight: 800;")
        layout.addWidget(title)

        subtitle = QLabel(
            "Three main Shopify actions: download, upload, and one-click full sync.",
            self,
        )
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet("color: #cbd5e1; font-size: 11px;")
        layout.addWidget(subtitle)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(8)
        layout.addLayout(grid, 1)

        button_defs = [
            (
                "open_shopify_download_dialog",
                "Download",
                "Products / Collections",
                "#0ea5a4",
                "db",
            ),
            (
                "open_shopify_upload_dialog",
                "Upload",
                "Pending / Priority",
                "#f59e0b",
                "upload",
            ),
            (
                "run_full_sync_control",
                "Full Sync",
                "Download + Upload Pending",
                "#fb7185",
                "refresh",
            ),
        ]

        for idx, (key, title_text, subtitle_text, color, icon_name) in enumerate(
            button_defs
        ):
            widget = RoundSyncButton(
                icon=self._shopify_icon(icon_name),
                title=title_text,
                subtitle=subtitle_text,
                color=color,
                parent=self,
            )
            callback = callbacks.get(key)
            if callable(callback):
                widget.clicked.connect(callback)
            grid.addWidget(widget, 0, idx)
            self._buttons.append(widget)

        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)

    def _icon(self, name: str) -> QIcon:
        path = Path(__file__).resolve().parents[1] / "assets" / "icons" / f"{name}.svg"
        return QIcon(str(path)) if path.exists() else QIcon()

    def _shopify_icon(self, base_name: str) -> QIcon:
        base_icon = self._icon(base_name)
        pixmap = QPixmap(128, 128)
        pixmap.fill(Qt.GlobalColor.transparent)

        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if not base_icon.isNull():
            base_icon.paint(painter, 10, 12, 56, 56)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#95BF47"))
        painter.drawRoundedRect(30, 30, 68, 68, 22, 22)

        painter.setPen(QPen(QColor("#5E8E3E"), 5))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(42, 18, 32, 28, 0, 180 * 16)

        painter.setPen(QColor("#FFFFFF"))
        font = QFont()
        font.setBold(True)
        font.setPointSize(28)
        painter.setFont(font)
        painter.drawText(30, 30, 68, 68, int(Qt.AlignmentFlag.AlignCenter), "S")
        painter.end()
        return QIcon(pixmap)

    def set_enabled(self, enabled: bool) -> None:
        for button in self._buttons:
            button.set_enabled(enabled)


class StatusTile(DashboardPanel):
    def __init__(self, parent=None, *, allow_detach: bool = False) -> None:
        super().__init__(parent, accent="#475569", allow_detach=allow_detach)
        self._rows: dict[str, QLabel] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(12)

        self.kicker_label = QLabel("Status", self)
        self.kicker_label.setStyleSheet(
            "color: #cbd5e1; font-size: 11px; font-weight: 700; letter-spacing: 0.12em;"
        )
        layout.addWidget(self.kicker_label)

        self.title_label = QLabel("System snapshot", self)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet(
            "color: #f8fafc; font-size: 20px; font-weight: 800;"
        )
        layout.addWidget(self.title_label)

        self.summary_label = QLabel(
            "Compact overview of sync readiness and queue totals.", self
        )
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("color: #94a3b8; font-size: 12px;")
        layout.addWidget(self.summary_label)

        self.rows_scroll = QScrollArea(self)
        self.rows_scroll.setWidgetResizable(True)
        self.rows_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.rows_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.rows_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.rows_scroll.setStyleSheet(
            """
            QScrollArea {
                background: transparent;
                border: none;
            }
            QScrollArea > QWidget > QWidget {
                background: transparent;
            }
            QScrollBar:vertical {
                width: 0px;
            }
            """
        )
        layout.addWidget(self.rows_scroll, 1)

        self.rows_host = QWidget(self.rows_scroll)
        self.rows_host.setStyleSheet("background: transparent;")
        self.rows_layout = QVBoxLayout(self.rows_host)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(10)
        self.rows_scroll.setWidget(self.rows_host)

        for key, title in (
            ("last_sync", "Last Sync"),
            ("engine_ready", "Engine Ready"),
            ("errors", "Errors"),
            ("pending", "Pending Queue"),
            ("priority", "Priority Queue"),
            ("cache_size", "Cache Size"),
        ):
            row = self._make_row(key, title)
            self.rows_layout.addWidget(row)
            self._rows[key] = row.findChild(QLabel, f"value_{key}")

    def _make_row(self, key: str, title: str) -> QWidget:
        row = QFrame(self)
        row.setStyleSheet(
            """
            QFrame {
                background: rgba(30, 41, 59, 0.82);
                border: 1px solid rgba(148, 163, 184, 0.12);
                border-radius: 10px;
            }
            """
        )
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(10)

        title_label = QLabel(title, row)
        title_label.setWordWrap(False)
        title_label.setStyleSheet("color: #cbd5e1; font-size: 12px;")
        layout.addWidget(title_label, 0)

        value_label = QLabel("—", row)
        value_label.setObjectName(f"value_{key}")
        value_label.setWordWrap(True)
        value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        value_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        value_label.setStyleSheet("color: #f8fafc; font-size: 13px; font-weight: 700;")
        layout.addWidget(value_label, 1)
        return row

    def set_metrics(
        self,
        *,
        last_sync: str,
        engine_ready: str,
        errors: str,
        pending: str,
        priority: str,
        cache_size: str,
    ) -> None:
        mapping = {
            "last_sync": last_sync,
            "engine_ready": engine_ready,
            "errors": errors,
            "pending": pending,
            "priority": priority,
            "cache_size": cache_size,
        }
        for key, value in mapping.items():
            label = self._rows.get(key)
            if label is not None:
                label.setText(str(value or "—"))


class DashboardPage(QWidget):
    @staticmethod
    def _product_metric_group_label(metric: dict[str, Any]) -> str:
        preview_kind = str(metric.get("preview_kind") or "").strip().lower()
        mode = str(metric.get("mode") or "").strip()
        if preview_kind == "collage" or mode == "Collage":
            return "Select"
        if preview_kind in {
            "title_search",
            "taxonomy_rule_search",
            "metafield_rule_search",
            "inventory_rule_search",
            "price_reduced_rule_search",
            "variant_weight_rule_search",
        }:
            return "Filter Builders"
        return "Visual Filters"

    @staticmethod
    def _product_metric_display_label(metric: dict[str, Any]) -> str:
        mode = str(metric.get("mode") or "").strip()
        mapping = {
            "Collage": "Collage",
            "Products with tags": "Tags",
            "Title Search": "Title Filter",
            "Category Rules": "Category Filter",
            "Metafield Rules": "Metafield Filter",
            "Total Inventory (product)": "Total Inventory",
            "Inventory Rules": "Inventory Filter",
            "Price Reduced": "Price Reduced Filter",
            "Variant Weight Rules": "Variant Weight Filter",
            "Publication State": "Publication State",
            "Changed / Sync State": "Sync State",
            "Vendors": "Vendors",
            "Product Types": "Product Types",
            "Category": "Category",
            "Variant Count": "Variant Count",
            "Image Coverage": "Image Coverage",
            "Category Coverage": "Category Coverage",
            "Age (since publication on Shopify)": "Published Age",
            "Age Since Update": "Updated Age",
            "SEO Coverage": "SEO Coverage",
            "Percentage Price Drop": "Price Drop",
            "Price": "Price",
        }
        return mapping.get(mode, mode or "Metric")

    @staticmethod
    def _product_metric_badge_label(metric: dict[str, Any]) -> str:
        mode = str(metric.get("mode") or "").strip()
        if mode in {
            "Products with tags",
            "Title Search",
            "Category Rules",
            "Metafield Rules",
            "Price Reduced",
            "Variant Weight Rules",
            "Vendors",
            "Product Types",
            "Category",
        }:
            return "Collection-ready"
        return ""

    @staticmethod
    def _product_metric_badge_tooltip(metric: dict[str, Any]) -> str:
        mode = str(metric.get("mode") or "").strip()
        mapping = {
            "Products with tags": "Selections from this filter map directly to Shopify TAG collection rules.",
            "Title Search": "This filter aligns with Shopify TITLE and VARIANT_TITLE collection rules.",
            "Category Rules": "This filter aligns with Shopify PRODUCT_CATEGORY_ID and PRODUCT_CATEGORY_ID_WITH_DESCENDANTS rules.",
            "Metafield Rules": "This filter aligns with Shopify product and variant metafield definition rules.",
            "Price Reduced": "This filter aligns with Shopify IS_PRICE_REDUCED rules.",
            "Variant Weight Rules": "This filter aligns with Shopify VARIANT_WEIGHT rules.",
            "Vendors": "Selections from this filter map directly to Shopify VENDOR rules.",
            "Product Types": "Selections from this filter map directly to Shopify TYPE rules.",
            "Category": "Selections from this filter can be used directly as Shopify PRODUCT_CATEGORY_ID rules.",
        }
        return mapping.get(mode, "")

    def __init__(
        self,
        *,
        db: ProductDatabase | None,
        db_path: Path | None,
        callbacks: dict[str, Callable[[], None] | None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("DashboardPageRoot")
        self.db = db
        self.db_path = db_path
        self._callbacks = callbacks or {}
        self._dashboard_focus_entries: list[dict[str, Any]] = []
        self._dashboard_selected_product_ids: list[int] = []
        self._dashboard_visible_product_count: int | None = None
        self._filter_mode_enabled = True
        self._product_dashboard_rows_cache: list[dict[str, Any]] | None = None
        self._dashboard_taxonomy_search_query = ""
        self._dashboard_taxonomy_ancestor_cache: dict[str, set[str]] = {}
        self._dashboard_metafield_search_query = ""
        self._dashboard_metafield_relation = "IS_SET"
        self._dashboard_metafield_condition = ""
        self._dashboard_inventory_relation = "GREATER_THAN"
        self._dashboard_inventory_condition = ""
        self._dashboard_variant_weight_relation = "GREATER_THAN"
        self._dashboard_variant_weight_condition = ""
        self.thumb_loader = ThumbLoader(self)
        self._set_thumb_namespace()

        self.setStyleSheet(
            """
            QWidget#DashboardPageRoot {
                background: #060a12;
            }
            QWidget#DashboardTileHost {
                background: transparent;
            }
            """
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(12)
        outer.addLayout(header)

        title_box = QVBoxLayout()
        title_box.setSpacing(2)
        self.title_label = QLabel("Dashboard", self)
        self.title_label.setStyleSheet(
            "color: #f8fafc; font-size: 34px; font-weight: 800;"
        )
        title_box.addWidget(self.title_label)
        self.subtitle_label = QLabel(
            "Products, Collections, Sync Control and compact system status.",
            self,
        )
        self.subtitle_label.setStyleSheet("color: #94a3b8; font-size: 13px;")
        title_box.addWidget(self.subtitle_label)
        header.addLayout(title_box, 1)

        content_host = QWidget(self)
        content_host.setObjectName("DashboardContentHost")
        content = QGridLayout(content_host)
        content.setContentsMargins(0, 0, 0, 0)
        content.setHorizontalSpacing(0)
        content.setVerticalSpacing(0)
        outer.addWidget(content_host, 1)

        self.products_tile = PrimaryTile(
            title="Products",
            subtitle="Manage your local product mirror and open the editor.",
            button_text="Open Products",
            button_callback=self._callbacks.get("open_products"),
            activate_callback=self._activate_products_tile,
            accent="#2563eb",
            thumb_loader=self.thumb_loader,
            metric_display_labeler=self._product_metric_display_label,
            metric_group_labeler=self._product_metric_group_label,
            metric_badge_labeler=self._product_metric_badge_label,
            metric_badge_tooltip_labeler=self._product_metric_badge_tooltip,
            parent=self,
        )
        self.products_tile.configure_focus_controls(
            toggle_callback=self._toggle_filter_mode,
            open_callback=self._open_filtered_products,
            link_callback=self._on_focus_filter_activated,
            back_callback=self._navigate_products_focus_back,
        )
        self.products_tile.focus_filter_mode_button.hide()
        self.products_tile.focus_open_button.hide()
        self.products_tile.focus_filter_mode_button.setToolTip(
            "Filter\nZet de Products-tile in filtermodus. Klik op een waarde om te selecteren. Gebruik Ctrl/Cmd+klik voor drilldown wanneer dat beschikbaar is. Gebruik Esc of ↶ om terug te gaan."
        )
        self.products_tile.focus_open_button.setToolTip(
            "Open\nOpen de Products-dialog met de huidige dashboardfilters toegepast."
        )
        self.products_tile.metric_card.setToolTip(
            "Interacties\nKlik filtert en gaat een niveau dieper in frequentiegrafieken. Ctrl/Cmd+klik doet drilldown waar dat beschikbaar is. Esc of de breadcrumb gaat een niveau terug."
        )
        self.products_host = DashboardTileHost(title="Products", parent=self)
        self.products_host.set_tile(self.products_tile)
        content.addWidget(self.products_host, 0, 0)

        self.collections_tile = PrimaryTile(
            title="Collections",
            subtitle="Inspect collection metadata, rules and local collection changes.",
            button_text="Open Collections",
            button_callback=self._callbacks.get("open_collections"),
            activate_callback=self._activate_collections_tile,
            accent="#0f766e",
            thumb_loader=self.thumb_loader,
            allow_detach=False,
            allow_metric_detach=False,
            parent=self,
        )
        self.collections_host = DashboardTileHost(title="Collections", parent=self)
        self.collections_host.set_tile(self.collections_tile)
        content.addWidget(self.collections_host, 2, 0)

        self.sync_tile = SyncControlTile(self._callbacks, self)
        self.status_tile = StatusTile(self)

        self.sync_host = DashboardTileHost(title="Sync Control", parent=self)
        self.sync_host.set_tile(self.sync_tile)
        content.addWidget(self.sync_host, 0, 2)

        self.status_host = DashboardTileHost(title="Status", parent=self)
        self.status_host.set_tile(self.status_tile)
        content.addWidget(self.status_host, 2, 2)

        content.setColumnStretch(0, 6)
        content.setColumnStretch(1, 0)
        content.setColumnStretch(2, 4)
        content.setRowStretch(0, 1)
        content.setRowStretch(1, 0)
        content.setRowStretch(2, 1)
        content.setColumnMinimumWidth(1, 14)
        content.setRowMinimumHeight(1, 14)

    def set_context(self, db: ProductDatabase | None, db_path: Path | None) -> None:
        self.db = db
        self.db_path = db_path
        self._dashboard_focus_entries = []
        self._dashboard_selected_product_ids = []
        self._dashboard_visible_product_count = None
        self._filter_mode_enabled = True
        self._product_dashboard_rows_cache = None
        self._dashboard_taxonomy_search_query = ""
        self._dashboard_taxonomy_ancestor_cache = {}
        self._dashboard_metafield_search_query = ""
        self._dashboard_metafield_relation = "IS_SET"
        self._dashboard_metafield_condition = ""
        self._dashboard_inventory_relation = "GREATER_THAN"
        self._dashboard_inventory_condition = ""
        self._dashboard_variant_weight_relation = "GREATER_THAN"
        self._dashboard_variant_weight_condition = ""
        self.products_tile.set_filter_mode_enabled(True)
        self._set_thumb_namespace()
        self._update_dashboard_focus_ui()
        self.refresh()

    def refresh(self) -> None:
        self._product_dashboard_rows_cache = None
        self._dashboard_taxonomy_ancestor_cache = {}
        has_db = self.db is not None
        self.products_tile.set_enabled(has_db)
        self.collections_tile.set_enabled(has_db)
        self.sync_tile.set_enabled(has_db)

        if not has_db:
            self.title_label.setText("Dashboard")
            self._dashboard_visible_product_count = None
            self._product_dashboard_rows_cache = None
            self._dashboard_taxonomy_search_query = ""
            self._dashboard_taxonomy_ancestor_cache = {}
            self._dashboard_metafield_search_query = ""
            self._dashboard_metafield_relation = "IS_SET"
            self._dashboard_metafield_condition = ""
            self._dashboard_inventory_relation = "GREATER_THAN"
            self._dashboard_inventory_condition = ""
            self._dashboard_variant_weight_relation = "GREATER_THAN"
            self._dashboard_variant_weight_condition = ""
            self.products_tile.set_metrics(self._build_empty_product_entries())
            self.collections_tile.set_metrics(self._build_empty_collection_entries())
            self.status_tile.set_metrics(
                last_sync="Never",
                engine_ready="No",
                errors="0",
                pending="Products 0  |  Collections 0",
                priority="Products 0  |  Collections 0",
                cache_size="0 B / " + _fmt_bytes(ThumbLoader.disk_cache_max_bytes()),
            )
            self._dashboard_focus_entries = []
            self._dashboard_selected_product_ids = []
            self._update_dashboard_focus_ui()
            return

        shop_domain = "No shop configured"
        engine_ready = False
        try:
            cfg = self.db.get_shopify_config() or {}
            shop_domain = str(cfg.get("shop_domain") or "").strip() or shop_domain
            engine_ready = bool(
                str(cfg.get("shop_domain") or "").strip()
                and str(cfg.get("access_token") or "").strip()
            )
        except Exception:
            pass

        db_name = self.db_path.name if self.db_path else "Database"
        self.title_label.setText(_preferred_shop_title(shop_domain))
        try:
            cache_bytes, _cache_files = ThumbLoader.cache_usage(
                self.thumb_loader.cache_root
            )
        except Exception:
            cache_bytes, _cache_files = (0, 0)

        products_count = self.db.count_products()
        collections_count = self.db.count_collections()
        pending_counts = self.db.get_pending_counts()
        priority_counts = self.db.get_priority_counts()
        sync_state_counts = self.db.get_sync_state_counts()
        last_sync = self._fetch_last_sync()
        product_error_count = int(sync_state_counts["products"]["error"])
        collection_error_count = int(sync_state_counts["collections"]["error"])
        error_count = product_error_count + collection_error_count

        self.products_tile.set_metrics(
            self._build_product_tile_entries(
                products_count=products_count,
                pending_count=int(pending_counts["products"]),
                priority_count=int(priority_counts["products"]),
                error_count=product_error_count,
            )
        )
        self.collections_tile.set_metrics(
            self._build_collection_tile_entries(
                collections_count=collections_count,
                pending_count=int(pending_counts["collections"]),
                priority_count=int(priority_counts["collections"]),
                error_count=collection_error_count,
            )
        )
        self.status_tile.set_metrics(
            last_sync=_fmt_sync_timestamp(last_sync),
            engine_ready="Yes" if engine_ready else "No",
            errors=_fmt_count(error_count),
            pending=(
                f"Products {_fmt_count(pending_counts['products'])}  |  "
                f"Collections {_fmt_count(pending_counts['collections'])}"
            ),
            priority=(
                f"Products {_fmt_count(priority_counts['products'])}  |  "
                f"Collections {_fmt_count(priority_counts['collections'])}"
            ),
            cache_size=f"{_fmt_bytes(cache_bytes)} / {_fmt_bytes(ThumbLoader.disk_cache_max_bytes())}",
        )
        self._update_dashboard_focus_ui()

    def _set_thumb_namespace(self) -> None:
        try:
            token = str(self.db_path or "dashboard")
            ns = hashlib.sha1(token.encode("utf-8"), usedforsecurity=False).hexdigest()
            self.thumb_loader.set_namespace(f"dashboard_{ns}")
        except Exception:
            pass

    def _activate_products_tile(self, payload: dict[str, Any]) -> None:
        mode = str((payload or {}).get("mode") or "").strip().lower()
        if mode == "product":
            self._select_dashboard_products(payload)
            self._apply_dashboard_product_selection()
            return
        if mode == "taxonomy_rule_search":
            self._dashboard_taxonomy_search_query = str(
                (payload or {}).get("value") or ""
            ).strip()
            self._refresh_products_focus_view()
            return
        if mode == "metafield_rule_search":
            self._dashboard_metafield_search_query = str(
                (payload or {}).get("query_text")
                or (payload or {}).get("value")
                or ""
            ).strip()
            self._dashboard_metafield_relation = (
                str((payload or {}).get("relation") or "IS_SET").strip().upper()
                or "IS_SET"
            )
            self._dashboard_metafield_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
            self._refresh_products_focus_view()
            return
        if mode == "inventory_rule_search":
            self._dashboard_inventory_relation = (
                str((payload or {}).get("relation") or "GREATER_THAN").strip().upper()
                or "GREATER_THAN"
            )
            self._dashboard_inventory_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
            if not self._dashboard_inventory_condition:
                self._dashboard_focus_entries = [
                    dict(existing)
                    for existing in self._dashboard_focus_entries
                    if str(existing.get("mode") or "").strip().lower()
                    not in {"product_total_inventory", "variant_inventory_rule"}
                ]
            self._refresh_products_focus_view()
            return
        if mode == "price_reduced_rule_search":
            self._dashboard_focus_entries = [
                dict(existing)
                for existing in self._dashboard_focus_entries
                if str(existing.get("mode") or "").strip().lower()
                != "price_reduced_rule"
            ]
            self._refresh_products_focus_view()
            return
        if mode == "variant_weight_rule_search":
            self._dashboard_variant_weight_relation = (
                str((payload or {}).get("relation") or "GREATER_THAN").strip().upper()
                or "GREATER_THAN"
            )
            self._dashboard_variant_weight_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
            if not self._dashboard_variant_weight_condition:
                self._dashboard_focus_entries = [
                    dict(existing)
                    for existing in self._dashboard_focus_entries
                    if str(existing.get("mode") or "").strip().lower()
                    != "variant_weight_rule"
                ]
            self._refresh_products_focus_view()
            return
        if (
            mode in {"product_title_search", "variant_title_search"}
            and not str((payload or {}).get("value") or "").strip()
        ):
            self._dashboard_focus_entries = [
                dict(existing)
                for existing in self._dashboard_focus_entries
                if str(existing.get("mode") or "").strip().lower() != mode
            ]
            self._refresh_products_focus_view()
            return
        if mode in {"product_metafield_definition", "variant_metafield_definition"}:
            self._dashboard_metafield_search_query = str(
                (payload or {}).get("definition_query")
                or (payload or {}).get("value")
                or ""
            ).strip()
            self._dashboard_metafield_relation = (
                str((payload or {}).get("relation") or "IS_SET").strip().upper()
                or "IS_SET"
            )
            self._dashboard_metafield_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
        if mode in {"product_total_inventory", "variant_inventory_rule"}:
            self._dashboard_inventory_relation = (
                str((payload or {}).get("relation") or "GREATER_THAN").strip().upper()
                or "GREATER_THAN"
            )
            self._dashboard_inventory_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
        if mode == "price_reduced_rule":
            self._dashboard_focus_entries = [
                dict(existing)
                for existing in self._dashboard_focus_entries
                if str(existing.get("mode") or "").strip().lower()
                != "price_reduced_rule"
            ]
        if mode == "variant_weight_rule":
            self._dashboard_variant_weight_relation = (
                str((payload or {}).get("relation") or "GREATER_THAN").strip().upper()
                or "GREATER_THAN"
            )
            self._dashboard_variant_weight_condition = str(
                (payload or {}).get("condition_text") or ""
            ).strip()
        normalized = self._normalize_dashboard_focus_entry(payload)
        if normalized is not None:
            self._upsert_dashboard_focus_entry(normalized)
            self._refresh_products_focus_view()

    def _activate_collections_tile(self, payload: dict[str, Any]) -> None:
        callback = self._callbacks.get("open_collections_focus") or self._callbacks.get(
            "open_collections"
        )
        if callable(callback):
            try:
                callback(payload)
            except TypeError:
                callback()

    def _normalize_dashboard_focus_entry(
        self, payload: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        data = dict(payload or {})
        mode = str(data.get("mode") or "").strip().lower()
        if not mode or mode in {"all_products", "collage", "product", "title_search"}:
            return None
        product_ids = [
            int(v) for v in (data.get("product_ids") or []) if str(v).strip()
        ]
        product_id_set = {int(v) for v in product_ids if int(v) > 0}
        clause = self._filter_clause_spec_for_payload(data)
        source_metric = str(
            data.get("source_metric") or _humanize_token(mode) or "Filter"
        ).strip()
        raw_value = (
            str(data.get("value") or "").strip()
            or str(data.get("range_label") or "").strip()
            or str(data.get("label") or "").strip()
        )
        if not product_id_set and clause is None:
            return None
        label = f"{source_metric}: {raw_value}" if raw_value else source_metric
        return {
            "mode": mode,
            "label": label,
            "product_ids": product_ids,
            "_product_id_set": product_id_set,
            "clause": clause,
            "entry_key": self._dashboard_focus_entry_key(mode, raw_value, product_ids),
            "drilldown_depth": max(0, int(data.get("drilldown_depth") or 0)),
            "namespace": str(data.get("namespace") or "").strip().lower(),
            "key": str(data.get("key") or "").strip(),
            "relation": str(data.get("relation") or "").strip().upper(),
            "condition_text": str(data.get("condition_text") or "").strip(),
        }

    def _filter_clause_spec_for_payload(
        self, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        mode = str(payload.get("mode") or "").strip().lower()
        value = str(payload.get("value") or "").strip()
        if not value:
            return None
        if mode == "tags":
            return {
                "column": "tags",
                "op": "csv_contains",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "vendor":
            return {
                "column": "vendor",
                "op": "=",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "product_type":
            return {
                "column": "product_type",
                "op": "=",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "category":
            return {
                "column": "category",
                "op": "=",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "status":
            return {
                "column": "status",
                "op": "=",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "product_category_id":
            category_gid = str(payload.get("category_gid") or "").strip() or value
            if not category_gid:
                return None
            return {
                "column": "category_gid",
                "op": "=",
                "value": category_gid,
                "case_sensitive": False,
            }
        if mode == "product_category_id_with_descendants":
            category_gid = str(payload.get("category_gid") or "").strip() or value
            if not category_gid:
                return None
            return {
                "column": "category_gid",
                "op": "taxonomy_descendant_of",
                "value": category_gid,
                "case_sensitive": False,
            }
        if mode == "product_title_search":
            return {
                "column": "title",
                "op": "contains",
                "value": value,
                "case_sensitive": False,
            }
        if mode == "variant_title_search":
            return {
                "column": "variant_title_search",
                "op": "contains",
                "value": value,
                "case_sensitive": False,
            }
        return None

    def _dashboard_focus_query_for_mode(self, mode: str) -> str:
        target_mode = str(mode or "").strip().lower()
        if not target_mode:
            return ""
        for entry in reversed(self._dashboard_focus_entries):
            entry_mode = str(entry.get("mode") or "").strip().lower()
            if entry_mode != target_mode:
                continue
            clause = entry.get("clause")
            if not isinstance(clause, dict):
                continue
            value = str(clause.get("value") or "").strip()
            if value:
                return value
        return ""

    def _dashboard_focus_external_clause(
        self, entry: dict[str, Any]
    ) -> dict[str, Any] | None:
        clause = entry.get("clause")
        if not isinstance(clause, dict):
            return None
        column = str(clause.get("column") or "").strip()
        op = str(clause.get("op") or "").strip().lower()
        supported_columns = {
            "tags",
            "vendor",
            "product_type",
            "category",
            "status",
            "title",
            "category_gid",
        }
        supported_ops = {"=", "contains", "csv_contains"}
        if column not in supported_columns or op not in supported_ops:
            return None
        return dict(clause)

    def _dashboard_focus_product_id_set(self, entry: dict[str, Any]) -> set[int]:
        cached = entry.get("_product_id_set")
        if isinstance(cached, set):
            return cached
        product_id_set = {
            int(v)
            for v in (entry.get("product_ids") or [])
            if str(v).strip() and int(v) > 0
        }
        entry["_product_id_set"] = product_id_set
        return product_id_set

    def _serialize_dashboard_focus_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in dict(entry or {}).items()
            if key != "_product_id_set"
        }

    def _dashboard_focus_entry_key(
        self, mode: str, value: str, product_ids: list[int]
    ) -> str:
        value_text = str(value or "").strip()
        if value_text:
            payload = f"{mode}|{value_text.casefold()}"
        else:
            payload = f"{mode}|{','.join(str(v) for v in sorted(product_ids))}"
        return hashlib.sha1(payload.encode("utf-8"), usedforsecurity=False).hexdigest()

    def _upsert_dashboard_focus_entry(self, entry: dict[str, Any]) -> None:
        mode = str(entry.get("mode") or "").strip().lower()
        entry_key = str(entry.get("entry_key") or "").strip()
        if not mode or not entry_key:
            return
        if mode in {
            "product_title_search",
            "variant_title_search",
            "product_metafield_definition",
            "variant_metafield_definition",
            "product_total_inventory",
            "variant_inventory_rule",
            "price_reduced_rule",
            "variant_weight_rule",
        }:
            self._dashboard_focus_entries = [
                dict(existing)
                for existing in self._dashboard_focus_entries
                if str(existing.get("mode") or "").strip().lower() != mode
            ]
        self._prune_overlapping_dashboard_focus_entries(entry)
        if any(
            str(existing.get("mode") or "").strip().lower() == mode
            and str(existing.get("entry_key") or "").strip() == entry_key
            for existing in self._dashboard_focus_entries
        ):
            return
        self._dashboard_focus_entries.append(dict(entry))

    def _prune_overlapping_dashboard_focus_entries(self, entry: dict[str, Any]) -> None:
        try:
            drilldown_depth = max(0, int(entry.get("drilldown_depth") or 0))
        except Exception:
            drilldown_depth = 0
        if drilldown_depth <= 0:
            return
        mode = str(entry.get("mode") or "").strip().lower()
        entry_key = str(entry.get("entry_key") or "").strip()
        product_ids = self._dashboard_focus_product_id_set(entry)
        if not mode or not product_ids:
            return
        pruned_entries: list[dict[str, Any]] = []
        for existing in self._dashboard_focus_entries:
            existing_mode = str(existing.get("mode") or "").strip().lower()
            existing_key = str(existing.get("entry_key") or "").strip()
            existing_ids = self._dashboard_focus_product_id_set(existing)
            if (
                existing_mode == mode
                and existing_key != entry_key
                and existing_ids
                and product_ids.issubset(existing_ids)
            ):
                continue
            pruned_entries.append(existing)
        self._dashboard_focus_entries = pruned_entries

    def _group_dashboard_focus_entries(
        self,
        entries: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in entries if entries is not None else self._dashboard_focus_entries:
            if not isinstance(entry, dict):
                continue
            mode = str(entry.get("mode") or "").strip().lower()
            if not mode:
                continue
            grouped.setdefault(mode, []).append(dict(entry))
        return grouped

    def _row_matches_dashboard_focus_entry(
        self,
        row: dict[str, Any],
        entry: dict[str, Any],
    ) -> bool:
        product_ids = self._dashboard_focus_product_id_set(entry)
        if product_ids:
            try:
                row_id = int(row.get("id") or 0)
            except Exception:
                row_id = 0
            return row_id in product_ids
        clause = entry.get("clause")
        if isinstance(clause, dict):
            return self._row_matches_dashboard_clause(row, clause)
        return False

    def _row_matches_dashboard_focus_group(
        self,
        row: dict[str, Any],
        entries: list[dict[str, Any]],
    ) -> bool:
        return any(
            self._row_matches_dashboard_focus_entry(row, entry)
            for entry in (entries or [])
        )

    def _dashboard_focus_requires_subset(self, entries: list[dict[str, Any]]) -> bool:
        grouped = self._group_dashboard_focus_entries(entries)
        for group_entries in grouped.values():
            if len(group_entries) > 1:
                return True
            for entry in group_entries:
                if self._dashboard_focus_external_clause(entry) is None:
                    return True
        return False

    def _combined_products_focus_payload(
        self, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        entries = [dict(item) for item in self._dashboard_focus_entries]
        normalized = self._normalize_dashboard_focus_entry(payload)
        if normalized is not None:
            entries.append(normalized)

        grouped = self._group_dashboard_focus_entries(entries)
        clauses: list[dict[str, Any]] = []
        for group_entries in grouped.values():
            if len(group_entries) != 1:
                continue
            clause = self._dashboard_focus_external_clause(group_entries[0])
            if clause is not None:
                clauses.append(clause)

        product_ids = [
            int(row.get("id") or 0)
            for row in self._filter_dashboard_product_rows(
                self._load_product_dashboard_rows(), entries=entries
            )
            if int(row.get("id") or 0) > 0
        ]
        requires_subset = self._dashboard_focus_requires_subset(entries)

        if clauses or product_ids or entries:
            payload = {
                "mode": "dashboard_combined",
                "filters": clauses,
                "product_ids": product_ids,
                "dashboard_focus": [
                    self._serialize_dashboard_focus_entry(item) for item in entries
                ],
                "dashboard_focus_requires_subset": requires_subset,
            }
            if self._dashboard_selected_product_ids:
                payload["selected_product_ids"] = list(
                    self._dashboard_selected_product_ids
                )
            return payload
        combined = dict(payload or {})
        if self._dashboard_selected_product_ids:
            combined["selected_product_ids"] = list(
                self._dashboard_selected_product_ids
            )
        return combined

    def _dashboard_focus_product_count(self) -> int | None:
        if not self._dashboard_focus_entries:
            return None
        if self._dashboard_visible_product_count is not None:
            return self._dashboard_visible_product_count
        return len(
            self._filter_dashboard_product_rows(self._load_product_dashboard_rows())
        )

    def _refresh_products_focus_view(self) -> None:
        if self.db is None:
            self._dashboard_visible_product_count = None
            self._dashboard_selected_product_ids = []
            self.products_tile.set_metrics(self._build_empty_product_entries())
            self._update_dashboard_focus_ui()
            return
        visible_id_set = {
            int(row.get("id") or 0)
            for row in self._filter_dashboard_product_rows(
                self._load_product_dashboard_rows()
            )
            if int(row.get("id") or 0) > 0
        }
        if self._dashboard_selected_product_ids:
            self._dashboard_selected_product_ids = [
                product_id
                for product_id in self._dashboard_selected_product_ids
                if product_id in visible_id_set
            ]
        products_count = len(self._load_product_dashboard_rows())
        self.products_tile.set_metrics(
            self._build_product_tile_entries(
                products_count=products_count,
                pending_count=0,
                priority_count=0,
                error_count=0,
            )
        )
        self._update_dashboard_focus_ui()

    def _apply_dashboard_product_selection(self) -> None:
        self.products_tile.set_collage_selected_product_ids(
            self._dashboard_selected_product_ids
        )
        self._update_dashboard_focus_ui()

    def _update_dashboard_focus_ui(self) -> None:
        has_db = self.db is not None
        has_filters = bool(self._dashboard_focus_entries)
        has_selection = bool(self._dashboard_selected_product_ids)
        summary = ""
        chips_html = ""
        if not has_db:
            summary = '<span style="color:#93c5fd;">No database</span>'
        elif has_filters:
            count = self._dashboard_focus_product_count()
            if count is not None:
                summary = (
                    f'<a href="open" style="color:#93c5fd;text-decoration:none;">'
                    f"{_fmt_count(count)} results</a>"
                )
            else:
                summary = f'<span style="color:#93c5fd;">{_fmt_count(len(self._dashboard_focus_entries))} filters</span>'
        help_text = ""
        if has_db and self._filter_mode_enabled:
            help_text = "Collage: click=select · Cmd/Ctrl=toggle or drill · Shift=range"

        chips: list[str] = []
        if has_filters:
            chips = [
                (
                    f'<a href="remove:{idx}" '
                    f'style="color:#dbeafe;text-decoration:none;">[{_truncate_text(str(item.get("label") or ""), 42)} ×]</a>'
                )
                for idx, item in enumerate(self._dashboard_focus_entries)
            ]
            chips.append(
                '<a href="clear" style="color:#93c5fd;text-decoration:none;">Wis alles</a>'
            )
        if has_selection:
            chips.append(
                f'<a href="clear_selection" style="color:#93c5fd;text-decoration:none;">'
                f"[Selection: {_fmt_count(len(self._dashboard_selected_product_ids))} ×]</a>"
            )
        chips_html = " ".join(chips)

        self.products_tile.set_focus_controls_state(
            enabled=has_db,
            filter_mode_enabled=self._filter_mode_enabled,
            summary=summary,
            chips_html=chips_html,
            has_filters=has_filters,
            help_text=help_text,
        )

    def _on_focus_filter_activated(self, link: str) -> None:
        target = str(link or "").strip().lower()
        if target == "open":
            self._open_filtered_products()
            return
        if target == "clear":
            self._dashboard_focus_entries = []
            self._refresh_products_focus_view()
            return
        if target == "clear_selection":
            self._dashboard_selected_product_ids = []
            self._apply_dashboard_product_selection()
            return
        if not target.startswith("remove:"):
            return
        try:
            idx = int(target.split(":", 1)[1])
        except Exception:
            return
        if 0 <= idx < len(self._dashboard_focus_entries):
            self._dashboard_focus_entries.pop(idx)
            self._refresh_products_focus_view()

    def _toggle_filter_mode(self, checked: bool) -> None:
        self._filter_mode_enabled = True
        self.products_tile.set_filter_mode_enabled(True)
        self._update_dashboard_focus_ui()

    def _open_filtered_products(self) -> None:
        if (
            not self._dashboard_focus_entries
            and not self._dashboard_selected_product_ids
        ):
            return
        callback = self._callbacks.get("open_products_focus") or self._callbacks.get(
            "open_products"
        )
        if not callable(callback):
            return
        payload = self._combined_products_focus_payload(None)
        try:
            callback(payload)
        except TypeError:
            callback()

    def _navigate_products_focus_back(self) -> bool:
        if not self._dashboard_focus_entries:
            return False
        self._dashboard_focus_entries.pop()
        self._refresh_products_focus_view()
        return True

    def _select_dashboard_products(self, payload: dict[str, Any] | None) -> None:
        product_ids = [
            int(v) for v in ((payload or {}).get("product_ids") or []) if str(v).strip()
        ]
        selection_mode = (
            str((payload or {}).get("selection_mode") or "replace").strip().lower()
        )
        if not product_ids:
            if selection_mode == "replace":
                self._dashboard_selected_product_ids = []
            return
        current_ids = [
            int(v) for v in self._dashboard_selected_product_ids if str(v).strip()
        ]
        if selection_mode == "toggle":
            selected = list(current_ids)
            for product_id in product_ids:
                if product_id in selected:
                    selected = [value for value in selected if value != product_id]
                else:
                    selected.append(product_id)
            self._dashboard_selected_product_ids = selected
            return
        if selection_mode == "range_add":
            merged = list(current_ids)
            for product_id in product_ids:
                if product_id not in merged:
                    merged.append(product_id)
            self._dashboard_selected_product_ids = merged
            return
        self._dashboard_selected_product_ids = list(product_ids)

    def _build_empty_product_entries(self) -> list[dict[str, Any]]:
        return [
            {
                "mode": "Collage",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "products mirrored locally",
                "preview_kind": "collage",
                "randomize_collage": True,
                "collage_items": [],
                "preview_items": ["Open a database to build a product collage."],
                "payload": {"mode": "collage"},
            },
            {
                "mode": "Products with tags",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "top tag filter",
                "preview_kind": "tags",
                "distribution_items": [],
                "payload": {"mode": "tags"},
            },
            {
                "mode": "Title Search",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "search current view by product and variant title",
                "preview_kind": "title_search",
                "payload": {
                    "mode": "title_search",
                    "product_title_value": "",
                    "variant_title_value": "",
                    "summary_text": "Search within the current dashboard result set.",
                },
            },
            {
                "mode": "Category Rules",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "search taxonomy nodes for exact or descendant category filtering",
                "preview_kind": "taxonomy_rule_search",
                "payload": {
                    "mode": "taxonomy_rule_search",
                    "query_text": "",
                    "summary_text": "Search the local Shopify taxonomy index for Shopify-compatible category filters.",
                    "result_rows": [],
                },
            },
            {
                "mode": "Metafield Rules",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "search product and variant metafield definitions for Shopify-compatible filtering",
                "preview_kind": "metafield_rule_search",
                "payload": {
                    "mode": "metafield_rule_search",
                    "query_text": "",
                    "relation": "IS_SET",
                    "condition_text": "",
                    "summary_text": "Search metafield definitions in the current dashboard result set.",
                    "result_rows": [],
                },
            },
            {
                "mode": "Total Inventory (product)",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "product-level total_inventory overview",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "inventory_bucket"},
            },
            {
                "mode": "Inventory Rules",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "filter on product total inventory or any variant inventory",
                "preview_kind": "inventory_rule_search",
                "payload": {
                    "mode": "inventory_rule_search",
                    "relation": "GREATER_THAN",
                    "condition_text": "",
                    "summary_text": "Choose product total_inventory or VARIANT_INVENTORY semantics.",
                    "product_count": 0,
                    "variant_count": 0,
                    "product_payload": {},
                    "variant_payload": {},
                },
            },
            {
                "mode": "Price Reduced",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "filter on Shopify IS_PRICE_REDUCED semantics",
                "preview_kind": "price_reduced_rule_search",
                "payload": {
                    "mode": "price_reduced_rule_search",
                    "summary_text": "Apply Shopify IS_PRICE_REDUCED semantics.",
                    "reduced_count": 0,
                    "not_reduced_count": 0,
                    "reduced_payload": {},
                    "not_reduced_payload": {},
                },
            },
            {
                "mode": "Variant Weight Rules",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "filter on VARIANT_WEIGHT using any-variant semantics",
                "preview_kind": "variant_weight_rule_search",
                "payload": {
                    "mode": "variant_weight_rule_search",
                    "relation": "GREATER_THAN",
                    "condition_text": "",
                    "summary_text": "Apply VARIANT_WEIGHT and match if any variant satisfies the rule.",
                    "match_count": 0,
                    "payload": {},
                },
            },
            {
                "mode": "Publication State",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "publication coverage overview",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "publication_state"},
            },
            {
                "mode": "Changed / Sync State",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "sync readiness overview",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "changed_sync_state"},
            },
            {
                "mode": "Vendors",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "top vendors for quick focus",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "vendor"},
            },
            {
                "mode": "Product Types",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "top product types for quick focus",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "product_type"},
            },
            {
                "mode": "Category",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "top categories for quick focus",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "category"},
            },
            {
                "mode": "Variant Count",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "variant count overview",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "variant_count_bucket"},
            },
            {
                "mode": "Image Coverage",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "image coverage overview",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "image_coverage"},
            },
            {
                "mode": "Category Coverage",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "category coverage overview",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "category_coverage"},
            },
            {
                "mode": "Age (since publication on Shopify)",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "publishing age overview",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "age_bucket"},
            },
            {
                "mode": "Age Since Update",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "update age overview",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "updated_age_bucket"},
            },
            {
                "mode": "SEO Coverage",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "SEO coverage overview",
                "preview_kind": "donut",
                "distribution_items": [],
                "payload": {"mode": "seo_coverage"},
            },
            {
                "mode": "Percentage Price Drop",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "compare-at markdown overview",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "discount_bucket"},
            },
            {
                "mode": "Price",
                "value": "0",
                "header_value": "0",
                "header_total": "0",
                "label": "price distribution snapshot",
                "preview_kind": "frequency",
                "distribution_items": [],
                "payload": {"mode": "price_bucket"},
            },
        ]

    def _build_empty_collection_entries(self) -> list[dict[str, Any]]:
        return [
            {
                "mode": "Collections",
                "value": "0",
                "label": "collections mirrored locally",
                "preview_kind": "collection_rows",
                "collection_rows": [],
                "payload": {"mode": "collections"},
            },
        ]

    def _build_product_tile_entries(
        self,
        *,
        products_count: int,
        pending_count: int,
        priority_count: int,
        error_count: int,
    ) -> list[dict[str, Any]]:
        all_rows = self._load_product_dashboard_rows()
        rows = self._filter_dashboard_product_rows(all_rows)
        visible_products_count = len(rows)
        self._dashboard_visible_product_count = (
            visible_products_count if self._dashboard_focus_entries else None
        )
        product_title_query = self._dashboard_focus_query_for_mode(
            "product_title_search"
        )
        variant_title_query = self._dashboard_focus_query_for_mode(
            "variant_title_search"
        )
        title_search_summary_parts: list[str] = []
        if product_title_query:
            title_search_summary_parts.append(
                f'Product title contains "{product_title_query}"'
            )
        if variant_title_query:
            title_search_summary_parts.append(
                f'Variant title contains "{variant_title_query}"'
            )
        title_search_summary = (
            "Active: " + " · ".join(title_search_summary_parts)
            if title_search_summary_parts
            else "Search within the current dashboard result set."
        )
        taxonomy_query = str(self._dashboard_taxonomy_search_query or "").strip()
        taxonomy_candidates = self._search_dashboard_taxonomy_candidates(
            taxonomy_query, rows, limit=8
        )
        taxonomy_summary = (
            f'Search the local Shopify taxonomy index. Current query: "{taxonomy_query}".'
            if taxonomy_query
            else "Search the local Shopify taxonomy index and apply Shopify-compatible PRODUCT_CATEGORY_ID or ...WITH_DESCENDANTS semantics."
        )
        metafield_query = str(self._dashboard_metafield_search_query or "").strip()
        metafield_relation = (
            str(self._dashboard_metafield_relation or "IS_SET").strip().upper()
            or "IS_SET"
        )
        metafield_condition = str(self._dashboard_metafield_condition or "").strip()
        metafield_candidates = self._search_dashboard_metafield_candidates(
            metafield_query,
            rows,
            relation=metafield_relation,
            condition_text=metafield_condition,
            limit=8,
        )
        metafield_summary = self._dashboard_metafield_summary(
            query_text=metafield_query,
            relation=metafield_relation,
            condition_text=metafield_condition,
        )
        inventory_relation = (
            str(self._dashboard_inventory_relation or "GREATER_THAN").strip().upper()
            or "GREATER_THAN"
        )
        inventory_condition = str(self._dashboard_inventory_condition or "").strip()
        inventory_rule_data = self._dashboard_inventory_rule_data(
            rows,
            relation=inventory_relation,
            condition_text=inventory_condition,
        )
        inventory_rule_summary = self._dashboard_inventory_summary(
            relation=inventory_relation,
            condition_text=inventory_condition,
        )
        price_reduced_data = self._dashboard_price_reduced_rule_data(rows)
        price_reduced_summary = self._dashboard_price_reduced_summary()
        variant_weight_relation = (
            str(self._dashboard_variant_weight_relation or "GREATER_THAN").strip().upper()
            or "GREATER_THAN"
        )
        variant_weight_condition = str(self._dashboard_variant_weight_condition or "").strip()
        variant_weight_data = self._dashboard_variant_weight_rule_data(
            rows,
            relation=variant_weight_relation,
            condition_text=variant_weight_condition,
        )
        variant_weight_summary = self._dashboard_variant_weight_summary(
            relation=variant_weight_relation,
            condition_text=variant_weight_condition,
        )
        tag_groups = self._top_token_groups(
            rows, "tags", limit=48, include_missing=True, missing_label="None"
        )
        tag_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in tag_groups
        ]
        all_group_limit = max(1, len(rows))
        inventory_points = self._inventory_points_from_rows(rows)
        inventory_data = self._build_inventory_distribution(inventory_points)
        publication_state_groups = self._group_rows_by_classifier(
            rows,
            self._publication_state_label,
            order=[
                "Published",
                "Active without publication",
                "Draft",
                "Archived",
                "None",
            ],
        )
        changed_sync_state_groups = self._group_rows_by_classifier(
            rows,
            self._changed_sync_state_label,
            order=["Sync Error", "Changed", "New", "Dirty", "Deleted", "Clean"],
        )
        vendor_groups = self._top_value_groups(rows, "vendor", limit=all_group_limit)
        product_type_groups = self._top_value_groups(
            rows, "product_type", limit=all_group_limit
        )
        category_groups = self._top_value_groups(
            rows, "category", limit=all_group_limit
        )
        variant_count_points = self._variant_count_points_from_rows(rows)
        variant_count_data = self._build_variant_count_distribution(
            variant_count_points
        )
        image_coverage_groups = self._group_rows_by_classifier(
            rows,
            self._image_coverage_label,
            order=["Has image", "None"],
        )
        category_coverage_groups = self._group_rows_by_classifier(
            rows,
            self._category_coverage_label,
            order=["Has category", "None"],
        )
        publication_state_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in publication_state_groups
        ]
        changed_sync_state_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in changed_sync_state_groups
        ]
        vendor_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in vendor_groups
        ]
        product_type_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in product_type_groups
        ]
        category_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in category_groups
        ]
        image_coverage_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in image_coverage_groups
        ]
        category_coverage_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in category_coverage_groups
        ]
        seo_coverage_groups = self._group_rows_by_classifier(
            rows,
            self._seo_coverage_label,
            order=[
                "SEO title + description",
                "SEO title only",
                "SEO description only",
                "Product description only",
                "None",
            ],
        )
        seo_coverage_items = [
            (str(group.get("label") or ""), int(group.get("count") or 0))
            for group in seo_coverage_groups
        ]
        tagged_products_count = visible_products_count
        publication_state_products_count = visible_products_count
        changed_sync_state_products_count = visible_products_count
        vendor_products_count = visible_products_count
        product_type_products_count = visible_products_count
        category_products_count = visible_products_count
        age_points = self._age_points_from_rows(rows)
        age_data = self._build_age_distribution(age_points)
        updated_age_points = self._updated_age_points_from_rows(rows)
        updated_age_data = self._build_age_distribution(updated_age_points)
        discount_points = self._discount_points_from_rows(rows)
        discount_data = self._build_discount_distribution(discount_points)
        price_points = self._price_points_from_rows(rows)
        price_data = self._build_price_distribution(price_points)
        collage_items = self._extract_product_collage_entries_from_rows(rows)

        return [
            {
                "mode": "Collage",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "products mirrored locally",
                "preview_kind": "collage",
                "randomize_collage": True,
                "collage_items": collage_items,
                "collage_urls": [str(item.get("url") or "") for item in collage_items],
                "selected_product_ids": list(self._dashboard_selected_product_ids),
                "preview_items": ["No cached product images available"]
                if not collage_items
                else [],
                "payload": {"mode": "collage"},
            },
            self._build_distribution_entry(
                mode="Products with tags",
                items=tag_items,
                empty_label="No tags available",
                value_label="top tag filter",
                header_count=tagged_products_count,
                total_count=products_count,
                distribution_payloads=tag_groups,
                payload_mode="tags",
            ),
            {
                "mode": "Title Search",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "search current view by product and variant title",
                "preview_kind": "title_search",
                "payload": {
                    "mode": "title_search",
                    "product_title_value": product_title_query,
                    "variant_title_value": variant_title_query,
                    "summary_text": title_search_summary,
                },
            },
            {
                "mode": "Category Rules",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "search taxonomy nodes for exact or descendant category filtering",
                "preview_kind": "taxonomy_rule_search",
                "payload": {
                    "mode": "taxonomy_rule_search",
                    "query_text": taxonomy_query,
                    "summary_text": taxonomy_summary,
                    "result_rows": taxonomy_candidates,
                },
            },
            {
                "mode": "Metafield Rules",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "search product and variant metafield definitions for Shopify-compatible filtering",
                "preview_kind": "metafield_rule_search",
                "payload": {
                    "mode": "metafield_rule_search",
                    "query_text": metafield_query,
                    "relation": metafield_relation,
                    "condition_text": metafield_condition,
                    "summary_text": metafield_summary,
                    "result_rows": metafield_candidates,
                },
            },
            {
                "mode": "Inventory Rules",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "filter on product total inventory or any variant inventory",
                "preview_kind": "inventory_rule_search",
                "payload": {
                    "mode": "inventory_rule_search",
                    "relation": inventory_relation,
                    "condition_text": inventory_condition,
                    "summary_text": inventory_rule_summary,
                    "product_count": int(inventory_rule_data.get("product_count") or 0),
                    "variant_count": int(inventory_rule_data.get("variant_count") or 0),
                    "product_payload": dict(inventory_rule_data.get("product_payload") or {}),
                    "variant_payload": dict(inventory_rule_data.get("variant_payload") or {}),
                },
            },
            {
                "mode": "Price Reduced",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "filter on Shopify IS_PRICE_REDUCED semantics",
                "preview_kind": "price_reduced_rule_search",
                "payload": {
                    "mode": "price_reduced_rule_search",
                    "summary_text": price_reduced_summary,
                    "reduced_count": int(price_reduced_data.get("reduced_count") or 0),
                    "not_reduced_count": int(
                        price_reduced_data.get("not_reduced_count") or 0
                    ),
                    "reduced_payload": dict(
                        price_reduced_data.get("reduced_payload") or {}
                    ),
                    "not_reduced_payload": dict(
                        price_reduced_data.get("not_reduced_payload") or {}
                    ),
                },
            },
            {
                "mode": "Variant Weight Rules",
                "value": _fmt_count(visible_products_count),
                "header_value": _fmt_count(visible_products_count),
                "header_total": _fmt_count(products_count),
                "label": "filter on VARIANT_WEIGHT using any-variant semantics",
                "preview_kind": "variant_weight_rule_search",
                "payload": {
                    "mode": "variant_weight_rule_search",
                    "relation": variant_weight_relation,
                    "condition_text": variant_weight_condition,
                    "summary_text": variant_weight_summary,
                    "match_count": int(variant_weight_data.get("match_count") or 0),
                    "payload": dict(variant_weight_data.get("payload") or {}),
                },
            },
            self._build_distribution_entry(
                mode="Total Inventory (product)",
                items=inventory_data["items"],
                empty_label="No inventory data available",
                value_label="product-level total inventory overview",
                header_count=visible_products_count,
                total_count=products_count,
                payload_mode="inventory_bucket",
                frequency_boundaries=inventory_data["boundaries"],
                frequency_bins=inventory_data["bins"],
                frequency_source=inventory_points,
            ),
            self._build_distribution_entry(
                mode="Publication State",
                items=publication_state_items,
                empty_label="No publication state available",
                value_label="publication state overview",
                header_count=publication_state_products_count,
                total_count=products_count,
                distribution_payloads=publication_state_groups,
                payload_mode="publication_state",
            ),
            self._build_distribution_entry(
                mode="Changed / Sync State",
                items=changed_sync_state_items,
                empty_label="No sync state available",
                value_label="sync readiness overview",
                header_count=changed_sync_state_products_count,
                total_count=products_count,
                distribution_payloads=changed_sync_state_groups,
                payload_mode="changed_sync_state",
            ),
            self._build_distribution_entry(
                mode="Vendors",
                items=vendor_items,
                empty_label="No vendors available",
                value_label="top vendor filter",
                header_count=vendor_products_count,
                total_count=products_count,
                distribution_payloads=vendor_groups,
                payload_mode="vendor",
            ),
            self._build_distribution_entry(
                mode="Product Types",
                items=product_type_items,
                empty_label="No product types available",
                value_label="top product type filter",
                header_count=product_type_products_count,
                total_count=products_count,
                distribution_payloads=product_type_groups,
                payload_mode="product_type",
            ),
            self._build_distribution_entry(
                mode="Category",
                items=category_items,
                empty_label="No categories available",
                value_label="top category filter",
                header_count=category_products_count,
                total_count=products_count,
                distribution_payloads=category_groups,
                payload_mode="category",
            ),
            self._build_distribution_entry(
                mode="Variant Count",
                items=variant_count_data["items"],
                empty_label="No variant count available",
                value_label="variant count overview",
                header_count=visible_products_count,
                total_count=products_count,
                payload_mode="variant_count_bucket",
                frequency_boundaries=variant_count_data["boundaries"],
                frequency_bins=variant_count_data["bins"],
                frequency_source=variant_count_points,
            ),
            self._build_distribution_entry(
                mode="Image Coverage",
                items=image_coverage_items,
                empty_label="No image coverage available",
                value_label="image coverage overview",
                header_count=visible_products_count,
                total_count=products_count,
                distribution_payloads=image_coverage_groups,
                payload_mode="image_coverage",
            ),
            self._build_distribution_entry(
                mode="Category Coverage",
                items=category_coverage_items,
                empty_label="No category coverage available",
                value_label="category coverage overview",
                header_count=visible_products_count,
                total_count=products_count,
                distribution_payloads=category_coverage_groups,
                payload_mode="category_coverage",
            ),
            self._build_distribution_entry(
                mode="Age (since publication on Shopify)",
                items=age_data["items"],
                empty_label="No publication age available",
                value_label="publishing age overview",
                header_count=visible_products_count,
                total_count=products_count,
                payload_mode="age_bucket",
                frequency_boundaries=age_data["boundaries"],
                frequency_bins=age_data["bins"],
                frequency_source=age_points,
            ),
            self._build_distribution_entry(
                mode="Age Since Update",
                items=updated_age_data["items"],
                empty_label="No update age available",
                value_label="update age overview",
                header_count=visible_products_count,
                total_count=products_count,
                payload_mode="updated_age_bucket",
                frequency_boundaries=updated_age_data["boundaries"],
                frequency_bins=updated_age_data["bins"],
                frequency_source=updated_age_points,
            ),
            self._build_distribution_entry(
                mode="SEO Coverage",
                items=seo_coverage_items,
                empty_label="No SEO coverage available",
                value_label="SEO coverage overview",
                header_count=visible_products_count,
                total_count=products_count,
                distribution_payloads=seo_coverage_groups,
                payload_mode="seo_coverage",
            ),
            self._build_distribution_entry(
                mode="Percentage Price Drop",
                items=discount_data["items"],
                empty_label="No compare-at markdown available",
                value_label="compare-at markdown overview",
                header_count=visible_products_count,
                total_count=products_count,
                payload_mode="discount_bucket",
                frequency_boundaries=discount_data["boundaries"],
                frequency_bins=discount_data["bins"],
                frequency_source=discount_points,
            ),
            self._build_distribution_entry(
                mode="Price",
                items=price_data["items"],
                empty_label="No price data available",
                value_label="price bucket focus",
                header_count=len(price_points),
                total_count=products_count,
                payload_mode="price_bucket",
                frequency_boundaries=price_data["boundaries"],
                frequency_bins=price_data["bins"],
                frequency_source=price_points,
            ),
        ]

    def _build_collection_tile_entries(
        self,
        *,
        collections_count: int,
        pending_count: int,
        priority_count: int,
        error_count: int,
    ) -> list[dict[str, Any]]:
        try:
            collection_rows = (
                self.db.list_collections_with_membership_stats()
                if self.db is not None
                else []
            )
        except Exception:
            collection_rows = []
        try:
            smart_rule_counts = (
                self.db.compute_smart_collection_rule_match_counts(collection_rows)
                if self.db is not None
                else {}
            )
        except Exception:
            smart_rule_counts = {}
        row_items = [
            {
                "title": str(rec.get("title") or "").strip() or "Untitled",
                "products": _fmt_count(
                    self._collection_tile_product_count(
                        rec,
                        smart_rule_counts.get(
                            str(rec.get("shopify_gid") or "").strip()
                        ),
                    )
                ),
                "type": "Smart"
                if str(
                    rec.get("type") or rec.get("collection_type") or ""
                ).upper()
                == "SMART"
                else "Manual",
                "payload": {
                    "mode": "collections",
                    "collection_gid": str(rec.get("shopify_gid") or "").strip(),
                },
            }
            for rec in collection_rows
        ]
        return [
            {
                "mode": "Overview",
                "value": _fmt_count(collections_count),
                "header_value": _fmt_count(collections_count),
                "label": "collections mirrored locally",
                "preview_kind": "collection_rows",
                "collection_rows": row_items,
                "payload": {"mode": "collections"},
            },
        ]

    @staticmethod
    def _collection_tile_product_count(
        rec: dict[str, Any],
        smart_rule_count: int | None = None,
    ) -> int:
        record = dict(rec or {})
        collection_type = str(
            record.get("type") or record.get("collection_type") or ""
        ).strip().upper()
        if collection_type == "SMART" and smart_rule_count is not None:
            return max(0, int(smart_rule_count))

        direct = record.get("products_count")
        cached = record.get("cached_products_count")
        direct_int: int | None
        cached_int: int | None
        try:
            direct_int = int(direct) if direct is not None else None
        except Exception:
            direct_int = None
        try:
            cached_int = int(cached) if cached is not None else None
        except Exception:
            cached_int = None

        if direct_int is not None and cached_int is not None:
            return max(0, max(direct_int, cached_int))
        if direct_int is not None:
            return max(0, direct_int)
        if cached_int is not None:
            return max(0, cached_int)
        return 0

    def _build_distribution_entry(
        self,
        *,
        mode: str,
        items: list[tuple[str, int]],
        empty_label: str,
        value_label: str,
        header_count: int,
        total_count: int,
        distribution_payloads: list[dict[str, Any]] | None = None,
        payload_mode: str,
        frequency_boundaries: list[str] | None = None,
        frequency_bins: list[dict[str, Any]] | None = None,
        frequency_source: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        chart_payloads = [dict(v or {}) for v in (distribution_payloads or [])]
        filter_active = any(
            str(entry.get("mode") or "").strip().lower()
            == str(payload_mode or "").strip().lower()
            for entry in self._dashboard_focus_entries
            if isinstance(entry, dict)
        )
        if not items:
            return {
                "mode": mode,
                "value": "0",
                "header_value": _fmt_count(header_count),
                "header_total": _fmt_count(total_count),
                "label": value_label,
                "preview_kind": "tags"
                if payload_mode == "tags"
                else "frequency"
                if payload_mode
                in {
                    "price_bucket",
                    "age_bucket",
                    "updated_age_bucket",
                    "discount_bucket",
                    "inventory_bucket",
                    "variant_count_bucket",
                }
                else "donut",
                "preview_items": [empty_label],
                "distribution_items": [],
                "distribution_payloads": [],
                "frequency_boundaries": list(frequency_boundaries or []),
                "frequency_bins": [dict(v or {}) for v in (frequency_bins or [])],
                "frequency_source": [dict(v or {}) for v in (frequency_source or [])],
                "filter_active": filter_active,
                "payload": {
                    "mode": "all_products"
                    if payload_mode == "price_bucket"
                    else payload_mode
                },
            }
        chart_items = list(items)
        if (
            payload_mode
            not in {
                "tags",
                "price_bucket",
                "age_bucket",
                "updated_age_bucket",
                "discount_bucket",
                "inventory_bucket",
                "variant_count_bucket",
            }
            and len(chart_items) > 10
        ):
            if chart_payloads:
                visible_payloads = list(chart_payloads[:10])
                hidden_payloads = [dict(payload) for payload in chart_payloads[10:]]
                none_idx = next(
                    (
                        idx
                        for idx, payload in enumerate(chart_payloads)
                        if str(payload.get("label") or payload.get("value") or "")
                        .strip()
                        .casefold()
                        == "none"
                    ),
                    -1,
                )
                if none_idx >= 10 and visible_payloads:
                    visible_payloads = list(chart_payloads[:9]) + [
                        dict(chart_payloads[none_idx])
                    ]
                    hidden_payloads = [
                        dict(payload)
                        for idx, payload in enumerate(chart_payloads[10:], start=10)
                        if idx != none_idx
                    ]
                chart_items = [
                    (
                        str(payload.get("label") or payload.get("value") or ""),
                        max(0, int(payload.get("count") or 0)),
                    )
                    for payload in visible_payloads
                ]
                overige_items = hidden_payloads
                overige = sum(
                    max(0, int(payload.get("count") or 0)) for payload in overige_items
                )
                overige_ids: list[int] = []
                for payload in overige_items:
                    overige_ids.extend(
                        int(v)
                        for v in (payload.get("product_ids") or [])
                        if str(v).strip()
                    )
                chart_payloads = list(visible_payloads)
                if overige > 0:
                    chart_items = chart_items + [("Overige", overige)]
                    chart_payloads = chart_payloads + [
                        {
                            "label": "Overige",
                            "value": "Overige",
                            "count": overige,
                            "product_ids": overige_ids,
                            "mode": payload_mode,
                            "drilldown_items": overige_items,
                        }
                    ]
            else:
                top_ten = chart_items[:10]
                overige = sum(count for _name, count in chart_items[10:])
                chart_items = top_ten + [("Overige", overige)]
        top_name, top_count = items[0]
        return {
            "mode": mode,
            "value": _fmt_count(top_count),
            "header_value": _fmt_count(header_count),
            "header_total": _fmt_count(total_count),
            "label": f"{value_label} • {top_name}",
            "preview_kind": "tags"
            if payload_mode == "tags"
            else "frequency"
            if payload_mode
            in {
                "price_bucket",
                "age_bucket",
                "updated_age_bucket",
                "discount_bucket",
                "inventory_bucket",
                "variant_count_bucket",
            }
            else "donut",
            "distribution_items": chart_items,
            "distribution_payloads": (
                chart_payloads
                if chart_payloads
                else [
                    {
                        "label": name,
                        "value": name,
                        "count": count,
                        "mode": payload_mode,
                    }
                    for name, count in chart_items
                ]
            ),
            "frequency_boundaries": list(frequency_boundaries or []),
            "frequency_bins": [dict(v or {}) for v in (frequency_bins or [])],
            "frequency_source": [dict(v or {}) for v in (frequency_source or [])],
            "filter_active": filter_active,
            "payload": {
                "mode": "all_products"
                if payload_mode == "price_bucket"
                else payload_mode,
                "value": top_name,
            },
        }

    def _filter_dashboard_product_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        entries: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        active_entries = [
            dict(item)
            for item in (
                entries if entries is not None else self._dashboard_focus_entries
            )
            if isinstance(item, dict)
        ]
        if not rows or not active_entries:
            return list(rows)
        grouped = self._group_dashboard_focus_entries(active_entries)
        return [
            row
            for row in rows
            if all(
                self._row_matches_dashboard_focus_group(row, group_entries)
                for group_entries in grouped.values()
            )
        ]

    def _row_matches_dashboard_clause(
        self, row: dict[str, Any], clause: dict[str, Any]
    ) -> bool:
        column = str(clause.get("column") or "").strip()
        op = str(clause.get("op") or "").strip().lower()
        expected = clause.get("value")
        case_sensitive = bool(clause.get("case_sensitive"))
        if not column or not op:
            return True
        raw_value = row.get(column)
        text_value = str(raw_value or "").strip()
        expected_text = str(expected or "").strip()
        if not case_sensitive:
            text_value_cmp = text_value.casefold()
            expected_cmp = expected_text.casefold()
        else:
            text_value_cmp = text_value
            expected_cmp = expected_text

        if op == "=":
            return text_value_cmp == expected_cmp
        if op == "contains":
            return expected_cmp in text_value_cmp
        if op == "taxonomy_descendant_of":
            category_gid = str(row.get(column) or "").strip()
            if not category_gid or not expected_text:
                return False
            ancestors = self._dashboard_taxonomy_ancestors_including_self(category_gid)
            return expected_text in ancestors
        if op == "csv_contains":
            values = [
                part.strip().casefold() if not case_sensitive else part.strip()
                for part in text_value.split(",")
                if part.strip()
            ]
            return expected_cmp in values
        return True

    def _dashboard_taxonomy_ancestors_including_self(
        self, category_gid: str
    ) -> set[str]:
        gid = str(category_gid or "").strip()
        if not gid:
            return set()
        cached = self._dashboard_taxonomy_ancestor_cache.get(gid)
        if cached is not None:
            return set(cached)
        if self.db is None:
            result = {gid}
            self._dashboard_taxonomy_ancestor_cache[gid] = set(result)
            return result
        try:
            rows = self.db.conn.execute(
                """
                WITH RECURSIVE lineage(id, parent_id) AS (
                  SELECT id, parent_id
                  FROM shopify_taxonomy_nodes
                  WHERE id = ?
                  UNION ALL
                  SELECT parent.id, parent.parent_id
                  FROM shopify_taxonomy_nodes parent
                  JOIN lineage child ON child.parent_id = parent.id
                )
                SELECT id FROM lineage
                """,
                (gid,),
            ).fetchall()
            result = {
                str(row[0] or "").strip()
                for row in rows
                if row and str(row[0] or "").strip()
            }
        except Exception:
            result = {gid}
        if not result:
            result = {gid}
        self._dashboard_taxonomy_ancestor_cache[gid] = set(result)
        return set(result)

    def _load_product_dashboard_rows(self) -> list[dict[str, Any]]:
        if self._product_dashboard_rows_cache is not None:
            return [dict(row) for row in self._product_dashboard_rows_cache]
        if self.db is None:
            return []
        try:
            rows = self.db.conn.execute(
                """
                SELECT
                    p.id,
                    p.title,
                    p.vendor,
                    p.product_type,
                    p.status,
                    p.tags,
                    p.category,
                    p.category_gid,
                    p.published_at_shopify,
                    p.updated_at_shopify,
                    p.total_inventory,
                    p.featured_media_json,
                    p.media_json,
                    p.seo_title,
                    p.seo_description,
                    p.description,
                    p.changed,
                    p.deleted,
                    p.sync_state,
                    p.price_range_v2_json,
                    COALESCE(
                        (
                            SELECT GROUP_CONCAT(COALESCE(v.title, ''), ' || ')
                            FROM product_variants v
                            WHERE v.product_id = p.id
                              AND COALESCE(v.title, '') <> ''
                        ),
                        ''
                    ) AS variant_title_search
                FROM products p
                ORDER BY p.id DESC
                """
            ).fetchall()
        except Exception:
            try:
                rows = self.db.conn.execute(
                    """
                    SELECT
                        id,
                        title,
                        vendor,
                        product_type,
                        status,
                        tags,
                        category,
                        category_gid,
                        published_at_shopify,
                        updated_at_shopify,
                        total_inventory,
                        featured_media_json,
                        media_json,
                        seo_title,
                        seo_description,
                        description,
                        changed,
                        deleted,
                        sync_state,
                        price_range_v2_json,
                        '' AS variant_title_search
                    FROM products
                    ORDER BY id DESC
                    """
                ).fetchall()
            except Exception:
                return []
        self._product_dashboard_rows_cache = [dict(row) for row in rows]
        return [dict(row) for row in self._product_dashboard_rows_cache]

    def _dashboard_product_ids_for_taxonomy_gid(
        self,
        rows: list[dict[str, Any]],
        category_gid: str,
        *,
        include_descendants: bool,
    ) -> list[int]:
        target_gid = str(category_gid or "").strip()
        if not target_gid:
            return []
        product_ids: list[int] = []
        for row in rows:
            row_gid = str(row.get("category_gid") or "").strip()
            if not row_gid:
                continue
            matched = row_gid == target_gid
            if include_descendants and not matched:
                matched = (
                    target_gid
                    in self._dashboard_taxonomy_ancestors_including_self(row_gid)
                )
            if not matched:
                continue
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                product_ids.append(product_id)
        return product_ids

    def _search_dashboard_taxonomy_candidates(
        self,
        query_text: str,
        rows: list[dict[str, Any]],
        *,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        query_s = str(query_text or "").strip()
        if not query_s:
            return []
        tokens = [token.strip() for token in query_s.split() if token.strip()]
        if not tokens:
            tokens = [query_s]
        where_parts: list[str] = []
        params: list[Any] = []
        for token in tokens[:8]:
            like = f"%{token}%"
            where_parts.append(
                "(LOWER(n.name) LIKE LOWER(?) OR LOWER(n.path) LIKE LOWER(?))"
            )
            params.extend([like, like])
        sql = f"""
            SELECT n.id, n.name, n.path, COALESCE(n.level, 0) AS level
              FROM shopify_taxonomy_nodes n
             WHERE COALESCE(n.active, 1)=1
               AND ({" AND ".join(where_parts)})
             ORDER BY
               CASE WHEN LOWER(n.path) = LOWER(?) THEN 0 ELSE 1 END,
               CASE WHEN LOWER(n.name) = LOWER(?) THEN 0 ELSE 1 END,
               COALESCE(n.level, 0) ASC,
               LENGTH(COALESCE(n.path, n.name, '')) ASC,
               LOWER(COALESCE(n.path, n.name, '')) ASC
             LIMIT ?
        """
        params.extend([query_s, query_s, max(int(limit) * 4, 16)])
        try:
            fetched_rows = self.db.conn.execute(sql, tuple(params)).fetchall()
        except Exception:
            return []
        result_items: list[dict[str, Any]] = []
        for rec in fetched_rows:
            category_gid = str(rec[0] or "").strip()
            if not category_gid:
                continue
            path = str(rec[2] or rec[1] or "").strip()
            exact_product_ids = self._dashboard_product_ids_for_taxonomy_gid(
                rows,
                category_gid,
                include_descendants=False,
            )
            descendant_product_ids = self._dashboard_product_ids_for_taxonomy_gid(
                rows,
                category_gid,
                include_descendants=True,
            )
            result_items.append(
                {
                    "category_gid": category_gid,
                    "name": str(rec[1] or "").strip(),
                    "path": path,
                    "level": int(rec[3] or 0),
                    "exact_count": len(exact_product_ids),
                    "desc_count": len(descendant_product_ids),
                    "exact_payload": {
                        "mode": "product_category_id",
                        "category_gid": category_gid,
                        "label": path,
                        "value": path,
                        "product_ids": exact_product_ids,
                        "source_metric": "Category Filter · Exact",
                    }
                    if exact_product_ids
                    else {},
                    "desc_payload": {
                        "mode": "product_category_id_with_descendants",
                        "category_gid": category_gid,
                        "label": path,
                        "value": path,
                        "product_ids": descendant_product_ids,
                        "source_metric": "Category Filter · Desc",
                    }
                    if descendant_product_ids
                    else {},
                }
            )
        ranked = sorted(
            result_items,
            key=lambda item: (
                -max(
                    int(item.get("desc_count") or 0), int(item.get("exact_count") or 0)
                ),
                -int(item.get("exact_count") or 0),
                int(item.get("level") or 0),
                len(str(item.get("path") or "")),
                str(item.get("path") or "").casefold(),
            ),
        )
        return ranked[: max(1, int(limit))]

    @staticmethod
    def _dashboard_row_product_ids(rows: list[dict[str, Any]]) -> list[int]:
        product_ids: set[int] = set()
        for row in rows or []:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                product_ids.add(product_id)
        return sorted(product_ids)

    @staticmethod
    def _dashboard_chunked_ids(
        values: list[int], *, chunk_size: int = 400
    ) -> list[list[int]]:
        if not values:
            return []
        size = max(1, int(chunk_size))
        return [values[idx : idx + size] for idx in range(0, len(values), size)]

    def _dashboard_metafield_values_by_product(
        self,
        rows: list[dict[str, Any]],
        *,
        owner_type: str,
        namespace: str,
        key: str,
    ) -> dict[int, list[Any]]:
        if self.db is None:
            return {}
        product_ids = self._dashboard_row_product_ids(rows)
        if not product_ids:
            return {}
        ns = str(namespace or "").strip().lower()
        key_name = str(key or "").strip()
        if not ns or not key_name:
            return {}
        values_by_product: dict[int, list[Any]] = {}
        owner = str(owner_type or "").strip().upper()
        if owner == "PRODUCT":
            sql_template = (
                "SELECT product_id, value "
                "FROM product_metafields "
                "WHERE LOWER(namespace)=? AND key=? AND product_id IN ({placeholders})"
            )
            row_builder = lambda rec: (int(rec[0] or 0), rec[1])
        else:
            sql_template = (
                "SELECT pv.product_id, vm.value "
                "FROM variant_metafields vm "
                "JOIN product_variants pv ON pv.id = vm.variant_id "
                "WHERE LOWER(vm.namespace)=? AND vm.key=? AND pv.product_id IN ({placeholders})"
            )
            row_builder = lambda rec: (int(rec[0] or 0), rec[1])
        for chunk in self._dashboard_chunked_ids(product_ids):
            placeholders = ",".join("?" for _ in chunk)
            sql = sql_template.format(placeholders=placeholders)
            params: list[Any] = [ns, key_name, *chunk]
            try:
                fetched_rows = self.db.conn.execute(sql, tuple(params)).fetchall()
            except Exception:
                continue
            for rec in fetched_rows:
                try:
                    product_id, raw_value = row_builder(rec)
                except Exception:
                    continue
                if product_id <= 0:
                    continue
                values_by_product.setdefault(product_id, []).append(raw_value)
        return values_by_product

    def _dashboard_product_ids_for_metafield_rule(
        self,
        rows: list[dict[str, Any]],
        *,
        owner_type: str,
        namespace: str,
        key: str,
        relation: str,
        condition_text: str,
    ) -> list[int]:
        relation_name = str(relation or "").strip().upper()
        condition_value = str(condition_text or "").strip()
        if not relation_name:
            return []
        if relation_name not in {"IS_SET", "IS_NOT_SET"} and not condition_value:
            return []
        values_by_product = self._dashboard_metafield_values_by_product(
            rows,
            owner_type=owner_type,
            namespace=namespace,
            key=key,
        )
        matched_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            values = values_by_product.get(product_id) or []
            if relation_name == "IS_SET":
                matched = any(str(value or "").strip() != "" for value in values)
            elif relation_name == "IS_NOT_SET":
                matched = not any(str(value or "").strip() != "" for value in values)
            else:
                matched = any(
                    ProductDatabase._smart_rule_numeric_matches(
                        value, relation_name, condition_value
                    )
                    for value in values
                )
            if matched:
                matched_ids.append(product_id)
        return matched_ids

    def _search_dashboard_metafield_candidates(
        self,
        query_text: str,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        product_ids = self._dashboard_row_product_ids(rows)
        if not product_ids:
            return []
        query_s = str(query_text or "").strip()
        tokens = [token.casefold() for token in query_s.split() if token.strip()]
        product_counts: dict[tuple[str, str], int] = {}
        variant_counts: dict[tuple[str, str], int] = {}

        def matches_query(namespace: str, key: str) -> bool:
            if not tokens:
                return True
            haystack = f"{namespace}.{key}".casefold()
            return all(token in haystack for token in tokens)

        for chunk in self._dashboard_chunked_ids(product_ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                product_rows = self.db.conn.execute(
                    f"""
                    SELECT LOWER(namespace) AS namespace, key, COUNT(DISTINCT product_id)
                    FROM product_metafields
                    WHERE product_id IN ({placeholders})
                    GROUP BY LOWER(namespace), key
                    """,
                    tuple(chunk),
                ).fetchall()
            except Exception:
                product_rows = []
            for rec in product_rows:
                namespace = str(rec[0] or "").strip().lower()
                key = str(rec[1] or "").strip()
                if not namespace or not key or not matches_query(namespace, key):
                    continue
                handle = (namespace, key)
                product_counts[handle] = product_counts.get(handle, 0) + int(rec[2] or 0)

            try:
                variant_rows = self.db.conn.execute(
                    f"""
                    SELECT LOWER(vm.namespace) AS namespace, vm.key, COUNT(DISTINCT pv.product_id)
                    FROM variant_metafields vm
                    JOIN product_variants pv ON pv.id = vm.variant_id
                    WHERE pv.product_id IN ({placeholders})
                    GROUP BY LOWER(vm.namespace), vm.key
                    """,
                    tuple(chunk),
                ).fetchall()
            except Exception:
                variant_rows = []
            for rec in variant_rows:
                namespace = str(rec[0] or "").strip().lower()
                key = str(rec[1] or "").strip()
                if not namespace or not key or not matches_query(namespace, key):
                    continue
                handle = (namespace, key)
                variant_counts[handle] = variant_counts.get(handle, 0) + int(rec[2] or 0)

        relation_name = str(relation or "IS_SET").strip().upper() or "IS_SET"
        condition_value = str(condition_text or "").strip()
        ranked_handles = sorted(
            set(product_counts) | set(variant_counts),
            key=lambda item: (
                -max(product_counts.get(item, 0), variant_counts.get(item, 0)),
                -product_counts.get(item, 0),
                -variant_counts.get(item, 0),
                f"{item[0]}.{item[1]}".casefold(),
            ),
        )
        result_items: list[dict[str, Any]] = []
        for namespace, key_name in ranked_handles[: max(1, int(limit))]:
            definition = f"{namespace}.{key_name}"
            product_payload: dict[str, Any] = {}
            variant_payload: dict[str, Any] = {}
            product_rule_ids = self._dashboard_product_ids_for_metafield_rule(
                rows,
                owner_type="PRODUCT",
                namespace=namespace,
                key=key_name,
                relation=relation_name,
                condition_text=condition_value,
            )
            variant_rule_ids = self._dashboard_product_ids_for_metafield_rule(
                rows,
                owner_type="VARIANT",
                namespace=namespace,
                key=key_name,
                relation=relation_name,
                condition_text=condition_value,
            )
            if product_rule_ids:
                display_value = (
                    f"{definition} {relation_name} {condition_value}".strip()
                    if relation_name not in {"IS_SET", "IS_NOT_SET"}
                    else f"{definition} {relation_name}"
                )
                product_payload = {
                    "mode": "product_metafield_definition",
                    "namespace": namespace,
                    "key": key_name,
                    "relation": relation_name,
                    "condition_text": condition_value,
                    "label": display_value,
                    "value": display_value,
                    "product_ids": product_rule_ids,
                    "source_metric": "Product Metafield Filter",
                    "definition_query": definition,
                }
            if variant_rule_ids:
                display_value = (
                    f"{definition} {relation_name} {condition_value}".strip()
                    if relation_name not in {"IS_SET", "IS_NOT_SET"}
                    else f"{definition} {relation_name}"
                )
                variant_payload = {
                    "mode": "variant_metafield_definition",
                    "namespace": namespace,
                    "key": key_name,
                    "relation": relation_name,
                    "condition_text": condition_value,
                    "label": display_value,
                    "value": display_value,
                    "product_ids": variant_rule_ids,
                    "source_metric": "Variant Metafield Filter",
                    "definition_query": definition,
                }
            result_items.append(
                {
                    "definition": definition,
                    "tooltip": definition,
                    "product_count": product_counts.get((namespace, key_name), 0),
                    "variant_count": variant_counts.get((namespace, key_name), 0),
                    "product_payload": product_payload,
                    "variant_payload": variant_payload,
                }
            )
        return result_items

    def _dashboard_variant_inventory_values_by_product(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[int, list[int]]:
        if self.db is None:
            return {}
        product_ids = self._dashboard_row_product_ids(rows)
        if not product_ids:
            return {}
        values_by_product: dict[int, list[int]] = {}
        for chunk in self._dashboard_chunked_ids(product_ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                fetched_rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, inventory_quantity
                    FROM product_variants
                    WHERE product_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
            except Exception:
                continue
            for rec in fetched_rows:
                try:
                    product_id = int(rec[0] or 0)
                except Exception:
                    product_id = 0
                if product_id <= 0 or rec[1] is None:
                    continue
                values_by_product.setdefault(product_id, []).append(rec[1])
        return values_by_product

    def _dashboard_variant_price_reduced_flags_by_product(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[int, list[bool]]:
        if self.db is None:
            return {}
        product_ids = self._dashboard_row_product_ids(rows)
        if not product_ids:
            return {}
        flags_by_product: dict[int, list[bool]] = {}
        for chunk in self._dashboard_chunked_ids(product_ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                fetched_rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, compare_at_price
                    FROM product_variants
                    WHERE product_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
            except Exception:
                continue
            for rec in fetched_rows:
                try:
                    product_id = int(rec[0] or 0)
                except Exception:
                    product_id = 0
                if product_id <= 0:
                    continue
                raw_value = rec[1]
                flags_by_product.setdefault(product_id, []).append(
                    raw_value not in (None, "")
                )
        return flags_by_product

    def _dashboard_product_ids_for_price_reduced_rule(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
    ) -> list[int]:
        relation_name = str(relation or "").strip().upper()
        if relation_name not in {"IS_SET", "IS_NOT_SET"}:
            return []
        flags_by_product = self._dashboard_variant_price_reduced_flags_by_product(rows)
        matched_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            flags = flags_by_product.get(product_id) or []
            if not flags:
                continue
            matched = (
                any(bool(flag) for flag in flags)
                if relation_name == "IS_SET"
                else any(not bool(flag) for flag in flags)
            )
            if matched:
                matched_ids.append(product_id)
        return matched_ids

    def _dashboard_price_reduced_rule_data(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        reduced_ids = self._dashboard_product_ids_for_price_reduced_rule(
            rows,
            relation="IS_SET",
        )
        not_reduced_ids = self._dashboard_product_ids_for_price_reduced_rule(
            rows,
            relation="IS_NOT_SET",
        )
        return {
            "reduced_count": len(reduced_ids),
            "not_reduced_count": len(not_reduced_ids),
            "reduced_payload": {
                "mode": "price_reduced_rule",
                "relation": "IS_SET",
                "label": "Reduced",
                "value": "Reduced",
                "product_ids": reduced_ids,
                "source_metric": "Price Reduced Filter",
            }
            if reduced_ids
            else {},
            "not_reduced_payload": {
                "mode": "price_reduced_rule",
                "relation": "IS_NOT_SET",
                "label": "Not reduced",
                "value": "Not reduced",
                "product_ids": not_reduced_ids,
                "source_metric": "Price Reduced Filter",
            }
            if not_reduced_ids
            else {},
        }

    def _dashboard_product_ids_for_total_inventory_rule(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
    ) -> list[int]:
        relation_name = str(relation or "").strip().upper()
        condition_value = str(condition_text or "").strip()
        if not relation_name or not condition_value:
            return []
        matched_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            raw_value = row.get("total_inventory")
            if raw_value is None:
                continue
            if ProductDatabase._smart_rule_numeric_matches(
                raw_value, relation_name, condition_value
            ):
                matched_ids.append(product_id)
        return matched_ids

    def _dashboard_product_ids_for_variant_inventory_rule(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
    ) -> list[int]:
        relation_name = str(relation or "").strip().upper()
        condition_value = str(condition_text or "").strip()
        if not relation_name or not condition_value:
            return []
        values_by_product = self._dashboard_variant_inventory_values_by_product(rows)
        matched_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            values = values_by_product.get(product_id) or []
            if any(
                ProductDatabase._smart_rule_numeric_matches(
                    value, relation_name, condition_value
                )
                for value in values
            ):
                matched_ids.append(product_id)
        return matched_ids

    def _dashboard_inventory_rule_data(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
    ) -> dict[str, Any]:
        relation_name = str(relation or "GREATER_THAN").strip().upper() or "GREATER_THAN"
        condition_value = str(condition_text or "").strip()
        if not condition_value:
            return {
                "product_count": 0,
                "variant_count": 0,
                "product_payload": {},
                "variant_payload": {},
            }
        product_ids = self._dashboard_product_ids_for_total_inventory_rule(
            rows,
            relation=relation_name,
            condition_text=condition_value,
        )
        variant_ids = self._dashboard_product_ids_for_variant_inventory_rule(
            rows,
            relation=relation_name,
            condition_text=condition_value,
        )
        label = f"{relation_name} {condition_value}".strip()
        return {
            "product_count": len(product_ids),
            "variant_count": len(variant_ids),
            "product_payload": {
                "mode": "product_total_inventory",
                "relation": relation_name,
                "condition_text": condition_value,
                "label": f"Product total {label}",
                "value": f"Product total {label}",
                "product_ids": product_ids,
                "source_metric": "Product Total Inventory",
            }
            if product_ids
            else {},
            "variant_payload": {
                "mode": "variant_inventory_rule",
                "relation": relation_name,
                "condition_text": condition_value,
                "label": f"Variant any {label}",
                "value": f"Variant any {label}",
                "product_ids": variant_ids,
                "source_metric": "Variant Inventory Filter",
            }
            if variant_ids
            else {},
        }

    def _dashboard_variant_weight_values_by_product(
        self,
        rows: list[dict[str, Any]],
    ) -> dict[int, list[Any]]:
        if self.db is None:
            return {}
        product_ids = self._dashboard_row_product_ids(rows)
        if not product_ids:
            return {}
        values_by_product: dict[int, list[Any]] = {}
        for chunk in self._dashboard_chunked_ids(product_ids):
            placeholders = ",".join("?" for _ in chunk)
            try:
                fetched_rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, weight
                    FROM product_variants
                    WHERE product_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
            except Exception:
                continue
            for rec in fetched_rows:
                try:
                    product_id = int(rec[0] or 0)
                except Exception:
                    product_id = 0
                if product_id <= 0 or rec[1] in (None, ""):
                    continue
                values_by_product.setdefault(product_id, []).append(rec[1])
        return values_by_product

    def _dashboard_product_ids_for_variant_weight_rule(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
    ) -> list[int]:
        relation_name = str(relation or "").strip().upper()
        condition_value = str(condition_text or "").strip()
        if not relation_name or not condition_value:
            return []
        values_by_product = self._dashboard_variant_weight_values_by_product(rows)
        matched_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id <= 0:
                continue
            values = values_by_product.get(product_id) or []
            if any(
                ProductDatabase._smart_rule_numeric_matches(
                    value, relation_name, condition_value
                )
                for value in values
            ):
                matched_ids.append(product_id)
        return matched_ids

    def _dashboard_variant_weight_rule_data(
        self,
        rows: list[dict[str, Any]],
        *,
        relation: str,
        condition_text: str,
    ) -> dict[str, Any]:
        relation_name = str(relation or "GREATER_THAN").strip().upper() or "GREATER_THAN"
        condition_value = str(condition_text or "").strip()
        if not condition_value:
            return {"match_count": 0, "payload": {}}
        matched_ids = self._dashboard_product_ids_for_variant_weight_rule(
            rows,
            relation=relation_name,
            condition_text=condition_value,
        )
        label = f"Variant any {relation_name} {condition_value}".strip()
        return {
            "match_count": len(matched_ids),
            "payload": {
                "mode": "variant_weight_rule",
                "relation": relation_name,
                "condition_text": condition_value,
                "label": label,
                "value": label,
                "product_ids": matched_ids,
                "source_metric": "Variant Weight Filter",
            }
            if matched_ids
            else {},
        }

    def _dashboard_focus_metafield_entry(self, mode: str) -> dict[str, Any] | None:
        target_mode = str(mode or "").strip().lower()
        if not target_mode:
            return None
        for entry in reversed(self._dashboard_focus_entries):
            if str(entry.get("mode") or "").strip().lower() == target_mode:
                return dict(entry)
        return None

    def _dashboard_metafield_summary(
        self,
        *,
        query_text: str,
        relation: str,
        condition_text: str,
    ) -> str:
        active_parts: list[str] = []
        for mode, prefix in (
            ("product_metafield_definition", "Product"),
            ("variant_metafield_definition", "Variant"),
        ):
            entry = self._dashboard_focus_metafield_entry(mode)
            if not entry:
                continue
            namespace = str(entry.get("namespace") or "").strip()
            key_name = str(entry.get("key") or "").strip()
            relation_name = str(entry.get("relation") or "").strip().upper()
            condition_value = str(entry.get("condition_text") or "").strip()
            if not (namespace and key_name and relation_name):
                continue
            fragment = f"{prefix} {namespace}.{key_name} {relation_name}"
            if condition_value and relation_name not in {"IS_SET", "IS_NOT_SET"}:
                fragment = f"{fragment} {condition_value}"
            active_parts.append(fragment)
        if active_parts:
            return "Active: " + " · ".join(active_parts)
        query_s = str(query_text or "").strip()
        relation_name = str(relation or "IS_SET").strip().upper() or "IS_SET"
        condition_value = str(condition_text or "").strip()
        if query_s:
            if relation_name in {"IS_SET", "IS_NOT_SET"}:
                return (
                    f'Search metafield definitions in the current dashboard result set. '
                    f'Current query: "{query_s}" ({relation_name}).'
                )
            return (
                f'Search metafield definitions in the current dashboard result set. '
                f'Current query: "{query_s}" ({relation_name} {condition_value}).'
            )
        if relation_name in {"IS_SET", "IS_NOT_SET"}:
            return (
                "Search metafield definitions in the current dashboard result set. "
                f"Apply {relation_name} on product or variant metafields."
            )
        return (
            "Search metafield definitions in the current dashboard result set. "
            f"Apply {relation_name} {condition_value or '...'} on product or variant metafields."
        )

    def _dashboard_inventory_summary(
        self,
        *,
        relation: str,
        condition_text: str,
    ) -> str:
        active_parts: list[str] = []
        for mode, prefix in (
            ("product_total_inventory", "Product total"),
            ("variant_inventory_rule", "Variant any"),
        ):
            entry = self._dashboard_focus_metafield_entry(mode)
            if not entry:
                continue
            relation_name = str(entry.get("relation") or "").strip().upper()
            condition_value = str(entry.get("condition_text") or "").strip()
            if relation_name and condition_value:
                active_parts.append(f"{prefix} {relation_name} {condition_value}")
        if active_parts:
            return "Active: " + " · ".join(active_parts)
        relation_name = str(relation or "GREATER_THAN").strip().upper() or "GREATER_THAN"
        condition_value = str(condition_text or "").strip()
        if condition_value:
            return (
                "Compare product-level total_inventory with any variant inventory_quantity. "
                f"Current rule: {relation_name} {condition_value}."
            )
        return "Compare product-level total_inventory with any variant inventory_quantity."

    def _dashboard_variant_weight_summary(
        self,
        *,
        relation: str,
        condition_text: str,
    ) -> str:
        entry = self._dashboard_focus_metafield_entry("variant_weight_rule")
        if entry:
            relation_name = str(entry.get("relation") or "").strip().upper()
            condition_value = str(entry.get("condition_text") or "").strip()
            if relation_name and condition_value:
                return f"Active: Variant any {relation_name} {condition_value}"
        relation_name = str(relation or "GREATER_THAN").strip().upper() or "GREATER_THAN"
        condition_value = str(condition_text or "").strip()
        if condition_value:
            return (
                "Apply VARIANT_WEIGHT using any-variant semantics. "
                f"Current rule: {relation_name} {condition_value}."
            )
        return "Apply VARIANT_WEIGHT using any-variant semantics."

    def _dashboard_price_reduced_summary(self) -> str:
        entry = self._dashboard_focus_metafield_entry("price_reduced_rule")
        if entry:
            relation_name = str(entry.get("relation") or "").strip().upper()
            if relation_name == "IS_SET":
                return "Active: Reduced"
            if relation_name == "IS_NOT_SET":
                return "Active: Not reduced"
        return (
            "Apply Shopify IS_PRICE_REDUCED semantics. "
            "Reduced = any variant has compare_at_price."
        )

    def _top_token_groups(
        self,
        rows: list[dict[str, Any]],
        key: str,
        *,
        limit: int = 4,
        include_missing: bool = False,
        missing_label: str = "None",
    ) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        grouped_ids: dict[str, list[int]] = {}
        for row in rows:
            raw = str(row.get(key) or "")
            saw_value = False
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            for part in raw.split(","):
                value = part.strip()
                if not value:
                    continue
                saw_value = True
                norm = value.casefold()
                counts[norm] = counts.get(norm, 0) + 1
                display.setdefault(norm, value)
                if product_id > 0:
                    grouped_ids.setdefault(norm, []).append(product_id)
            if include_missing and not saw_value:
                norm = f"__missing__:{key}"
                counts[norm] = counts.get(norm, 0) + 1
                display.setdefault(norm, missing_label)
                if product_id > 0:
                    grouped_ids.setdefault(norm, []).append(product_id)
        ranked = sorted(
            counts.items(),
            key=lambda item: (-item[1], display.get(item[0], item[0]).casefold()),
        )
        return [
            {
                "label": display.get(norm, norm),
                "value": display.get(norm, norm),
                "count": count,
                "mode": key,
                "product_ids": list(grouped_ids.get(norm, [])),
            }
            for norm, count in ranked[:limit]
        ]

    def _top_value_counts(
        self, rows: list[dict[str, Any]], key: str, *, limit: int = 4
    ) -> list[tuple[str, int]]:
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        for row in rows:
            value = str(row.get(key) or "").strip()
            if not value:
                continue
            norm = value.casefold()
            counts[norm] = counts.get(norm, 0) + 1
            display.setdefault(norm, value)
        ranked = sorted(
            counts.items(),
            key=lambda item: (-item[1], display.get(item[0], item[0]).casefold()),
        )
        return [(display.get(norm, norm), count) for norm, count in ranked[:limit]]

    def _top_value_groups(
        self,
        rows: list[dict[str, Any]],
        key: str,
        *,
        limit: int = 4,
        missing_label: str = "None",
    ) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        grouped_ids: dict[str, list[int]] = {}
        for row in rows:
            value = str(row.get(key) or "").strip()
            if not value:
                value = missing_label
                norm = f"__missing__:{key}"
            else:
                norm = value.casefold()
            counts[norm] = counts.get(norm, 0) + 1
            display.setdefault(norm, value)
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                grouped_ids.setdefault(norm, []).append(product_id)
        ranked = sorted(
            counts.items(),
            key=lambda item: (-item[1], display.get(item[0], item[0]).casefold()),
        )
        return [
            {
                "label": display.get(norm, norm),
                "value": display.get(norm, norm),
                "count": count,
                "product_ids": list(grouped_ids.get(norm, [])),
            }
            for norm, count in ranked[:limit]
        ]

    def _group_rows_by_classifier(
        self,
        rows: list[dict[str, Any]],
        classifier: Callable[[dict[str, Any]], str],
        *,
        order: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        display: dict[str, str] = {}
        grouped_ids: dict[str, list[int]] = {}
        order_index = {
            str(label).strip().casefold(): idx
            for idx, label in enumerate(order or [])
            if str(label).strip()
        }
        for row in rows:
            label = str(classifier(row) or "").strip() or "None"
            norm = label.casefold()
            counts[norm] = counts.get(norm, 0) + 1
            display.setdefault(norm, label)
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                grouped_ids.setdefault(norm, []).append(product_id)
        ranked = sorted(
            counts.items(),
            key=lambda item: (
                (
                    order_index.get(item[0], len(order_index)),
                    -item[1],
                    display.get(item[0], item[0]).casefold(),
                )
                if order_index
                else (-item[1], display.get(item[0], item[0]).casefold())
            ),
        )
        return [
            {
                "label": display.get(norm, norm),
                "value": display.get(norm, norm),
                "count": count,
                "product_ids": list(grouped_ids.get(norm, [])),
            }
            for norm, count in ranked
        ]

    def _publication_state_label(self, row: dict[str, Any]) -> str:
        status = str(row.get("status") or "").strip().casefold()
        has_publication = bool(str(row.get("published_at_shopify") or "").strip())
        if status == "archived":
            return "Archived"
        if status == "draft":
            return "Draft"
        if has_publication:
            return "Published"
        if status == "active":
            return "Active without publication"
        return _humanize_token(status) if status else "None"

    def _changed_sync_state_label(self, row: dict[str, Any]) -> str:
        try:
            deleted = bool(int(row.get("deleted") or 0))
        except Exception:
            deleted = False
        try:
            changed = bool(int(row.get("changed") or 0))
        except Exception:
            changed = False
        sync_state = str(row.get("sync_state") or "").strip().casefold()
        if deleted:
            return "Deleted"
        if sync_state == "error":
            return "Sync Error"
        if changed:
            return "Changed"
        if sync_state in {"new", "dirty", "deleted"}:
            return _humanize_token(sync_state)
        return "Clean"

    def _json_field_has_content(self, raw_value: Any) -> bool:
        text = str(raw_value or "").strip()
        if not text:
            return False
        try:
            data = json.loads(text)
        except Exception:
            return True
        if data is None:
            return False
        if isinstance(data, (list, dict, tuple, set)):
            return len(data) > 0
        return bool(str(data).strip())

    def _image_coverage_label(self, row: dict[str, Any]) -> str:
        has_media = self._json_field_has_content(
            row.get("featured_media_json")
        ) or self._json_field_has_content(row.get("media_json"))
        return "Has image" if has_media else "None"

    def _category_coverage_label(self, row: dict[str, Any]) -> str:
        return "Has category" if str(row.get("category") or "").strip() else "None"

    def _seo_coverage_label(self, row: dict[str, Any]) -> str:
        has_title = bool(str(row.get("seo_title") or "").strip())
        has_description = bool(str(row.get("seo_description") or "").strip())
        has_body = bool(str(row.get("description") or "").strip())
        if has_title and has_description:
            return "SEO title + description"
        if has_title:
            return "SEO title only"
        if has_description:
            return "SEO description only"
        if has_body:
            return "Product description only"
        return "None"

    def _extract_price_amount(self, raw_value: Any) -> float | None:
        try:
            data = json.loads(str(raw_value or ""))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        amount = None
        for key in ("minVariantPrice", "maxVariantPrice"):
            node = data.get(key)
            if isinstance(node, dict):
                try:
                    amount = float(node.get("amount"))
                    break
                except Exception:
                    continue
        return amount

    def _price_points_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for row in rows:
            amount = self._extract_price_amount(row.get("price_range_v2_json"))
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                continue
            points.append(
                {"id": product_id, "price": None if amount is None else float(amount)}
            )
        return points

    def _inventory_points_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        points: list[dict[str, Any]] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                continue
            raw_value = row.get("total_inventory")
            if raw_value is None:
                points.append({"id": product_id, "inventory": None})
                continue
            try:
                inventory_value = max(0, int(raw_value))
            except Exception:
                points.append({"id": product_id, "inventory": None})
                continue
            points.append({"id": product_id, "inventory": inventory_value})
        return points

    def _variant_count_points_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        product_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                product_ids.append(product_id)
        if not product_ids:
            return []
        grouped: dict[int, int] = {}
        try:
            variant_rows = self.db.conn.execute(
                """
                SELECT product_id, COUNT(*) AS variant_count
                FROM product_variants
                GROUP BY product_id
                """
            ).fetchall()
        except Exception:
            variant_rows = []
        for rec in variant_rows:
            try:
                product_id = int(rec["product_id"] if isinstance(rec, dict) else rec[0])
                variant_count = max(
                    0, int(rec["variant_count"] if isinstance(rec, dict) else rec[1])
                )
            except Exception:
                continue
            grouped[product_id] = variant_count
        return [
            {"id": product_id, "variant_count": grouped.get(product_id, 0)}
            for product_id in product_ids
        ]

    def _age_points_from_date_field(
        self, rows: list[dict[str, Any]], field_name: str
    ) -> list[dict[str, Any]]:
        today = datetime.now().date()
        points: list[dict[str, Any]] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                continue
            raw_value = str(row.get(field_name) or "").strip()
            age_days: int | None = None
            if raw_value:
                iso = (
                    raw_value[:-1] + "+00:00" if raw_value.endswith("Z") else raw_value
                )
                try:
                    published_dt = datetime.fromisoformat(iso)
                    if published_dt.tzinfo is None:
                        published_dt = published_dt.replace(tzinfo=timezone.utc)
                    age_days = max(0, (today - published_dt.astimezone().date()).days)
                except Exception:
                    age_days = None
            points.append({"id": product_id, "age_days": age_days})
        return points

    def _age_points_from_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return self._age_points_from_date_field(rows, "published_at_shopify")

    def _updated_age_points_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        return self._age_points_from_date_field(rows, "updated_at_shopify")

    def _build_price_distribution(self, points: list[dict[str, Any]]) -> dict[str, Any]:
        return _build_price_frequency(points)

    def _build_inventory_distribution(
        self, points: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return _build_inventory_frequency(points)

    def _build_variant_count_distribution(
        self, points: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return _build_variant_count_frequency(points)

    def _build_age_distribution(self, points: list[dict[str, Any]]) -> dict[str, Any]:
        return _build_age_frequency(points)

    def _discount_points_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        if self.db is None:
            return []
        product_ids: list[int] = []
        for row in rows:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                product_id = 0
            if product_id > 0:
                product_ids.append(product_id)
        if not product_ids:
            return []

        grouped: dict[int, float | None] = {
            product_id: None for product_id in product_ids
        }
        batch_size = 900
        for start_idx in range(0, len(product_ids), batch_size):
            batch = product_ids[start_idx : start_idx + batch_size]
            placeholders = ",".join("?" for _ in batch)
            try:
                variant_rows = self.db.conn.execute(
                    f"""
                    SELECT product_id, price, compare_at_price
                    FROM product_variants
                    WHERE product_id IN ({placeholders})
                    """,
                    tuple(batch),
                ).fetchall()
            except Exception:
                variant_rows = []
            for rec in variant_rows:
                try:
                    product_id = int(
                        rec["product_id"] if isinstance(rec, dict) else rec[0]
                    )
                except Exception:
                    continue
                try:
                    price_raw = rec["price"] if isinstance(rec, dict) else rec[1]
                    price_value = float(str(price_raw or "").strip())
                except Exception:
                    continue
                compare_raw = (
                    rec["compare_at_price"] if isinstance(rec, dict) else rec[2]
                )
                try:
                    compare_value = float(str(compare_raw or "").strip())
                except Exception:
                    compare_value = price_value
                if compare_value <= 0:
                    discount_pct = 0.0
                else:
                    discount_pct = max(
                        0.0, ((compare_value - price_value) / compare_value) * 100.0
                    )
                current = grouped.get(product_id)
                if current is None or discount_pct > current:
                    grouped[product_id] = discount_pct

        return [
            {"id": product_id, "discount_pct": grouped.get(product_id)}
            for product_id in product_ids
        ]

    def _build_discount_distribution(
        self, points: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return _build_discount_frequency(points)

    def _extract_product_collage_entries_from_rows(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        product_ids: list[int] = []
        seen_ids: set[int] = set()
        row_map: dict[int, dict[str, Any]] = {}
        for row in rows or []:
            try:
                product_id = int(row.get("id") or 0)
            except Exception:
                continue
            if product_id <= 0 or product_id in seen_ids:
                continue
            seen_ids.add(product_id)
            product_ids.append(product_id)
            row_map[product_id] = dict(row)
        if not product_ids:
            return []

        urls_by_product: dict[int, str] = {}
        if self.db is not None:
            try:
                batch_size = 900
                for start_idx in range(0, len(product_ids), batch_size):
                    batch = product_ids[start_idx : start_idx + batch_size]
                    placeholders = ",".join("?" for _ in batch)
                    media_rows = self.db.conn.execute(
                        f"""
                        SELECT product_id, url
                        FROM product_media
                        WHERE product_id IN ({placeholders})
                          AND COALESCE(url, '') <> ''
                          AND (
                              media_type IS NULL
                              OR media_type = ''
                              OR LOWER(media_type) IN ('mediaimage', 'image')
                          )
                        ORDER BY product_id, COALESCE(position, 999999), id
                        """,
                        tuple(batch),
                    ).fetchall()
                    for media_row in media_rows:
                        try:
                            product_id = int(media_row[0] or 0)
                        except Exception:
                            continue
                        url = str(media_row[1] or "").strip()
                        if product_id > 0 and url and product_id not in urls_by_product:
                            urls_by_product[product_id] = url
            except Exception:
                urls_by_product = {}

        entries: list[dict[str, Any]] = []
        for product_id in product_ids:
            row = row_map.get(product_id) or {}
            url = urls_by_product.get(
                product_id
            ) or self._extract_product_image_url_from_row(row)
            title = str(row.get("title") or f"Product {product_id}").strip()
            entries.append(
                {
                    "product_id": product_id,
                    "title": title,
                    "url": url,
                }
            )
        return entries

    def _extract_product_image_url_from_row(self, row: dict[str, Any]) -> str:
        for raw_value in (row.get("featured_media_json"), row.get("media_json")):
            try:
                data = (
                    raw_value
                    if isinstance(raw_value, (dict, list))
                    else json.loads(str(raw_value or ""))
                )
            except Exception:
                continue
            url = self._extract_first_image_url_from_media_payload(data)
            if url:
                return url
        return ""

    def _extract_first_image_url_from_media_payload(self, payload: Any) -> str:
        queue: list[Any] = [payload]
        while queue:
            current = queue.pop(0)
            if isinstance(current, dict):
                for key in ("url", "src", "originalSrc"):
                    value = str(current.get(key) or "").strip()
                    if value:
                        return value
                for nested_key in ("image", "preview"):
                    nested_value = current.get(nested_key)
                    if nested_value is not None:
                        queue.append(nested_value)
                for nested_value in current.values():
                    if isinstance(nested_value, (dict, list)):
                        queue.append(nested_value)
            elif isinstance(current, list):
                queue.extend(current)
        return ""

    def _product_thumb_cache_dir(self) -> Path | None:
        if self.db_path is None:
            return None
        try:
            token = str(self.db_path)
            namespace = hashlib.sha1(
                token.encode("utf-8"), usedforsecurity=False
            ).hexdigest()
            cache_root = getattr(self.thumb_loader, "cache_root", None)
            if cache_root is None:
                return None
            candidate = Path(cache_root) / namespace
            if candidate.exists():
                return candidate
        except Exception:
            return None
        return None

    def _extract_collection_image_url(self, rec: dict[str, Any]) -> str:
        raw_json = rec.get("raw_json")
        if raw_json:
            data = raw_json if isinstance(raw_json, dict) else None
            if data is None:
                try:
                    data = json.loads(str(raw_json))
                except Exception:
                    data = None
            if isinstance(data, dict):
                image_obj = (
                    data.get("image") if isinstance(data.get("image"), dict) else {}
                )
                for key in ("url", "src", "originalSrc"):
                    value = str(image_obj.get(key) or "").strip()
                    if value:
                        return value

        collection_gid = str(rec.get("shopify_gid") or "").strip()
        return self._fallback_collection_product_image_url(collection_gid)

    def _fallback_collection_product_image_url(self, collection_gid: str) -> str:
        if self.db is None:
            return ""
        gid = str(collection_gid or "").strip()
        if not gid:
            return ""
        try:
            rows = self.db.conn.execute(
                """
                SELECT pm.url, p.featured_media_json
                FROM collection_products_cache cpc
                LEFT JOIN products p
                  ON p.shopify_gid = cpc.product_gid
                LEFT JOIN product_media pm
                  ON pm.product_id = p.id
                 AND COALESCE(pm.url, '') <> ''
                 AND (pm.media_type IS NULL OR pm.media_type='' OR LOWER(pm.media_type) IN ('mediaimage','image'))
                WHERE cpc.collection_gid = ?
                ORDER BY cpc.rowid ASC, COALESCE(pm.position, 999999), pm.id
                LIMIT 24
                """,
                (gid,),
            ).fetchall()
        except Exception:
            return ""

        featured_candidates: list[Any] = []
        for row in rows:
            media_url = str(row[0] or "").strip()
            if media_url:
                return media_url
            featured_candidates.append(row[1])

        for featured_raw in featured_candidates:
            if not featured_raw:
                continue
            try:
                data = (
                    featured_raw
                    if isinstance(featured_raw, dict)
                    else json.loads(str(featured_raw))
                )
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            preview = (
                data.get("preview") if isinstance(data.get("preview"), dict) else {}
            )
            image_obj = data.get("image") if isinstance(data.get("image"), dict) else {}
            preview_image = (
                preview.get("image") if isinstance(preview.get("image"), dict) else {}
            )
            for obj in (data, image_obj, preview_image):
                for key in ("url", "src", "originalSrc"):
                    value = (
                        str(obj.get(key) or "").strip() if isinstance(obj, dict) else ""
                    )
                    if value:
                        return value
        return ""

    def _fetch_last_sync(self) -> str | None:
        if self.db is None:
            return None
        try:
            row = self.db.conn.execute(
                """
                SELECT finished_at
                FROM bulk_jobs
                WHERE COALESCE(finished_at, '') <> ''
                ORDER BY finished_at DESC, id DESC
                LIMIT 1
                """
            ).fetchone()
        except Exception:
            row = None
        return str(row[0] or "").strip() if row else None


class DashboardWidget(QWidget):
    def __init__(
        self,
        *,
        db: ProductDatabase | None,
        db_path: Path | None,
        callbacks: dict[str, Callable[[], None] | None] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.page = DashboardPage(
            db=db, db_path=db_path, callbacks=callbacks, parent=self
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.page)

    def set_context(self, db: ProductDatabase | None, db_path: Path | None) -> None:
        self.page.set_context(db, db_path)

    def refresh(self) -> None:
        self.page.refresh()
