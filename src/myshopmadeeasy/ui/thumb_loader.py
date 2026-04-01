from __future__ import annotations

import errno
import hashlib
import json
import os
import time
from pathlib import Path
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit, urlunsplit

import requests

from PyQt6.QtCore import Qt, QObject, pyqtSignal, QSettings, QByteArray, QBuffer, QIODevice
from PyQt6.QtGui import QColor, QPixmap, QIcon, QPainter, QImage
from PyQt6.QtWidgets import QApplication, QMessageBox


class ThumbLoader(QObject):
    updated = pyqtSignal()
    cache_pressure = pyqtSignal(object)
    SETTINGS_ORG = "myshopmadeeasy"
    SETTINGS_APP = "myshopmadeeasy"
    KEY_IMAGE_DISK_CACHE_ENABLED = "cache/images_disk_enabled"
    KEY_IMAGE_DISK_CACHE_DIR = "cache/images_disk_dir"
    KEY_IMAGE_DISK_CACHE_SUBDIR = "cache/images_disk_subdir"
    KEY_IMAGE_DISK_CACHE_MODE = "cache/images_disk_mode"
    KEY_IMAGE_DISK_CACHE_MAX_GB = "cache/images_disk_max_gb"
    KEY_IMAGE_DISK_CACHE_MAX_FILES = "cache/images_disk_max_files"
    KEY_IMAGE_DISK_CACHE_PRESSURE_WARNINGS_ENABLED = (
        "cache/images_disk_pressure_warnings_enabled"
    )
    CACHE_MODE_AUTO = "auto"
    CACHE_MODE_NONE = "none"
    CACHE_MODE_PRIMARY_THUMB = "primary_thumb"
    CACHE_MODE_PRIMARY = "primary"
    CACHE_MODE_ALL = "all"
    VALID_CACHE_MODES = {
        CACHE_MODE_AUTO,
        CACHE_MODE_NONE,
        CACHE_MODE_PRIMARY_THUMB,
        CACHE_MODE_PRIMARY,
        CACHE_MODE_ALL,
    }
    PRIMARY_THUMB_PX = 320
    CACHE_TRIGGER_RATIO = 0.90
    CACHE_SAFE_RATIO = 0.80
    CACHE_WARNING_MIN_INTERVAL_SEC = 600.0
    _CACHE_ROOT_RELOAD_REV = 0
    _LAST_CACHE_WARNING_TS: dict[str, float] = {}

    def __init__(self, parent=None) -> None:
        super().__init__(parent)

        # Memory cache
        self.max_cache_size = 500
        self.cache: OrderedDict[str, QPixmap] = OrderedDict()
        self._memory_data: OrderedDict[str, bytes] = OrderedDict()
        self.pending: set[str] = set()

        # Bounded pool
        self._executor = ThreadPoolExecutor(max_workers=8)
        self.max_inflight = 200

        # Disk cache
        self._save_count = 0
        self._approx_disk_bytes: int | None = None
        self._approx_disk_files: int | None = None
        self._namespace = "global"
        self._last_disk_full_warn_ts = 0.0
        self._cache_root_reload_rev_seen = -1
        self.cache_root = self.default_disk_cache_dir()
        self.cache_dir = self.cache_root / self._namespace
        self._sync_cache_root_from_settings(force=True)
        self.cache_pressure.connect(self._show_cache_pressure_warning)

    @classmethod
    def _settings(cls) -> QSettings:
        return QSettings(cls.SETTINGS_ORG, cls.SETTINGS_APP)

    @classmethod
    def _clamped_int(
        cls,
        value: object,
        *,
        default: int,
        low: int,
        high: int,
    ) -> int:
        try:
            iv = int(value)
        except Exception:
            iv = int(default)
        return max(int(low), min(int(high), iv))

    @classmethod
    def disk_cache_enabled(cls) -> bool:
        if cls.disk_cache_mode() == cls.CACHE_MODE_NONE:
            return False
        if cls.disk_cache_max_bytes() <= 0:
            return False
        raw = cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_ENABLED, True)
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
        return bool(raw)

    @classmethod
    def disk_cache_mode(cls) -> str:
        raw = str(
            cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_MODE, cls.CACHE_MODE_AUTO)
            or ""
        ).strip().lower()
        if raw == cls.CACHE_MODE_NONE:
            return cls.CACHE_MODE_NONE
        return cls.CACHE_MODE_AUTO

    @classmethod
    def cache_pressure_warnings_enabled(cls) -> bool:
        raw = cls._settings().value(
            cls.KEY_IMAGE_DISK_CACHE_PRESSURE_WARNINGS_ENABLED, True
        )
        if isinstance(raw, str):
            return raw.strip().lower() in {"1", "true", "yes", "y", "on"}
        return bool(raw)

    @classmethod
    def set_cache_pressure_warnings_enabled(cls, enabled: bool) -> None:
        cls._settings().setValue(
            cls.KEY_IMAGE_DISK_CACHE_PRESSURE_WARNINGS_ENABLED, bool(enabled)
        )

    @classmethod
    def disk_cache_subdir(cls) -> str:
        raw = str(
            cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_SUBDIR, "thumb_cache") or
            "thumb_cache"
        ).strip()
        if not raw:
            return "thumb_cache"
        safe = "".join(ch if (ch.isalnum() or ch in {"-", "_"}) else "_" for ch in raw)
        safe = safe.strip("._")
        return safe or "thumb_cache"

    @classmethod
    def default_disk_cache_dir(cls) -> Path:
        return Path.home() / ".myshopmadeeasy" / "thumb_cache"

    @classmethod
    def disk_cache_dir(cls) -> Path:
        raw_dir = str(cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_DIR, "") or "").strip()
        if raw_dir:
            p = Path(raw_dir).expanduser()
            if not p.is_absolute():
                p = Path.home() / p
            return p
        return Path.home() / ".myshopmadeeasy" / cls.disk_cache_subdir()

    @classmethod
    def reload_cache_root(cls) -> None:
        cls._CACHE_ROOT_RELOAD_REV = int(cls._CACHE_ROOT_RELOAD_REV) + 1

    def _sync_cache_root_from_settings(self, *, force: bool = False) -> None:
        current_root = self.disk_cache_dir()
        current_rev = int(type(self)._CACHE_ROOT_RELOAD_REV)
        if (
            not force
            and self._cache_root_reload_rev_seen == current_rev
            and current_root == self.cache_root
        ):
            return
        self._cache_root_reload_rev_seen = current_rev

        try:
            current_root.mkdir(parents=True, exist_ok=True)
            cache_dir = current_root / self._namespace
            cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            fallback = self.default_disk_cache_dir()
            fallback.mkdir(parents=True, exist_ok=True)
            cache_dir = fallback / self._namespace
            cache_dir.mkdir(parents=True, exist_ok=True)
            current_root = fallback

        if force or current_root != self.cache_root:
            self.cache_root = current_root
            self.cache_dir = cache_dir
            self._approx_disk_bytes = None
            self._approx_disk_files = None

    @classmethod
    def disk_cache_max_gb(cls) -> int:
        raw = cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_MAX_GB, 15)
        return cls._clamped_int(raw, default=15, low=0, high=2000)

    @classmethod
    def disk_cache_max_bytes(cls) -> int:
        return int(cls.disk_cache_max_gb()) * (1024 ** 3)

    @classmethod
    def disk_cache_trigger_bytes(cls) -> int:
        max_bytes = int(cls.disk_cache_max_bytes())
        if max_bytes <= 0:
            return 0
        return max(1, int(max_bytes * cls.CACHE_TRIGGER_RATIO))

    @classmethod
    def disk_cache_safe_bytes(cls) -> int:
        max_bytes = int(cls.disk_cache_max_bytes())
        if max_bytes <= 0:
            return 0
        return max(1, int(max_bytes * cls.CACHE_SAFE_RATIO))

    @classmethod
    def disk_cache_max_files(cls) -> int:
        raw = cls._settings().value(cls.KEY_IMAGE_DISK_CACHE_MAX_FILES, 200000)
        return cls._clamped_int(raw, default=200000, low=1000, high=5_000_000)

    @classmethod
    def disk_cache_trigger_files(cls) -> int:
        max_files = int(cls.disk_cache_max_files())
        if max_files <= 0:
            return 0
        return max(1, int(max_files * cls.CACHE_TRIGGER_RATIO))

    @classmethod
    def disk_cache_safe_files(cls) -> int:
        max_files = int(cls.disk_cache_max_files())
        if max_files <= 0:
            return 0
        return max(1, int(max_files * cls.CACHE_SAFE_RATIO))

    def _normalize_url_for_cache(self, url: str) -> str:
        """
        Normalize Shopify CDN URLs so the same image doesn't get cached twice just because
        the querystring differs.

        Strategy:
        - Keep scheme/host/path
        - Drop ALL query params for thumbnails (recommended)
        """
        try:
            parts = urlsplit(url)
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        except Exception:
            return url

    @classmethod
    def _meta_path_for_cache_path(cls, cache_path: Path) -> Path:
        return cache_path.with_suffix(cache_path.suffix + ".meta.json")

    def set_namespace(self, namespace: str) -> None:
        self._sync_cache_root_from_settings()
        ns = (namespace or "").strip() or "global"
        self._namespace = ns
        d = self.cache_root / ns
        d.mkdir(parents=True, exist_ok=True)
        self.cache_dir = d
        self._approx_disk_bytes = None
        self._approx_disk_files = None

    def clear_disk_cache(self) -> None:
        self._sync_cache_root_from_settings()
        try:
            for p in self.cache_dir.rglob("*.bin"):
                try:
                    self._delete_cache_file(p)
                except Exception:
                    pass
        except Exception:
            pass
        self.cache.clear()
        self._memory_data.clear()
        self.pending.clear()
        self._approx_disk_bytes = None
        self._approx_disk_files = None

    def placeholder_icon(self, size: int = 48) -> QIcon:
        key = f"_placeholder_icon_{size}"
        if not hasattr(self, key):
            pm = QPixmap(size, size)
            pm.fill(QColor(240, 240, 240))
            p = QPainter(pm)
            p.setPen(QColor(140, 140, 140))
            p.drawText(pm.rect(), int(Qt.AlignmentFlag.AlignCenter), "…")
            p.end()
            setattr(self, key, QIcon(pm))
        return getattr(self, key)

    def _key(self, cache_key: str) -> str:
        return hashlib.sha1(str(cache_key or "").encode("utf-8"), usedforsecurity=False).hexdigest()

    def _path_for_cache_key(self, cache_key: str) -> Path:
        self._sync_cache_root_from_settings()
        key = self._key(cache_key)
        return self.cache_dir / key[:2] / f"{key}.bin"

    @classmethod
    def _normalize_cache_role(cls, cache_role: str | None) -> str:
        role = str(cache_role or "").strip().lower()
        if role in {"primary_thumb", "primary", "all", "other"}:
            return role
        return "all"

    def _cache_policy(self, url: str, *, cache_role: str | None = None) -> dict[str, object]:
        norm_url = self._normalize_url_for_cache(url)
        mode = self.disk_cache_mode()
        role = self._normalize_cache_role(cache_role)
        disk_allowed = bool(mode != self.CACHE_MODE_NONE and self.disk_cache_enabled())
        store_variant = "original"
        cache_key_prefix = "orig"

        if role == "primary_thumb":
            store_variant = "thumb"
            cache_key_prefix = f"thumb:{self.PRIMARY_THUMB_PX}"
        cache_key = f"{cache_key_prefix}:{role}:{norm_url}"

        return {
            "cache_key": cache_key,
            "disk_allowed": bool(disk_allowed),
            "store_variant": store_variant,
            "role": role,
            "mode": mode,
            "url": norm_url,
        }

    @staticmethod
    def _safe_stat_size(path: Path) -> int:
        try:
            return int(path.stat().st_size or 0)
        except Exception:
            return 0

    @staticmethod
    def _safe_stat_mtime(path: Path) -> float:
        try:
            return float(path.stat().st_mtime or 0.0)
        except Exception:
            return 0.0

    @classmethod
    def _disk_usage_and_files_for_dir(cls, cache_root: Path) -> tuple[int, list[Path]]:
        total_bytes = 0
        files: list[Path] = []
        try:
            for p in Path(cache_root).rglob("*.bin"):
                try:
                    if not p.is_file():
                        continue
                    total_bytes += cls._safe_stat_size(p)
                    files.append(p)
                except Exception:
                    continue
        except Exception:
            return 0, []
        return total_bytes, files

    @classmethod
    def cache_usage(cls, cache_root: Path) -> tuple[int, int]:
        total_bytes, files = cls._disk_usage_and_files_for_dir(cache_root)
        return int(total_bytes), int(len(files))

    @classmethod
    def _read_cache_metadata(cls, cache_path: Path) -> dict[str, object]:
        meta_path = cls._meta_path_for_cache_path(cache_path)
        try:
            raw = meta_path.read_text(encoding="utf-8")
        except Exception:
            return {}
        try:
            payload = json.loads(raw)
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    @classmethod
    def _write_cache_metadata(
        cls,
        cache_path: Path,
        *,
        role: str,
        store_variant: str,
        source_url: str,
        namespace: str,
    ) -> None:
        meta_path = cls._meta_path_for_cache_path(cache_path)
        payload = {
            "role": str(role or "").strip().lower() or "all",
            "store_variant": "thumb" if str(store_variant or "").strip().lower() == "thumb" else "original",
            "source_url": str(source_url or "").strip(),
            "namespace": str(namespace or "").strip() or "global",
            "written_at": float(time.time()),
        }
        tmp = meta_path.with_suffix(meta_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=True, sort_keys=True), encoding="utf-8")
        os.replace(tmp, meta_path)

    @classmethod
    def _touch_cache_file(cls, cache_path: Path) -> None:
        now = time.time()
        try:
            os.utime(cache_path, (now, now))
        except Exception:
            pass
        meta_path = cls._meta_path_for_cache_path(cache_path)
        try:
            if meta_path.exists():
                os.utime(meta_path, (now, now))
        except Exception:
            pass

    @classmethod
    def _delete_cache_file(cls, cache_path: Path) -> int:
        size_before = cls._safe_stat_size(cache_path)
        try:
            cache_path.unlink(missing_ok=True)
        except Exception:
            return 0
        try:
            cls._meta_path_for_cache_path(cache_path).unlink(missing_ok=True)
        except Exception:
            pass
        return max(0, int(size_before))

    @classmethod
    def _scan_cache_entries(cls, cache_root: Path) -> tuple[int, list[dict[str, object]]]:
        total_bytes = 0
        entries: list[dict[str, object]] = []
        try:
            for path in Path(cache_root).rglob("*.bin"):
                try:
                    if not path.is_file():
                        continue
                    size = cls._safe_stat_size(path)
                    total_bytes += size
                    meta = cls._read_cache_metadata(path)
                    role = str(meta.get("role") or "").strip().lower() or "unknown"
                    store_variant = str(meta.get("store_variant") or "").strip().lower() or "original"
                    entries.append(
                        {
                            "path": path,
                            "size": int(size),
                            "mtime": cls._safe_stat_mtime(path),
                            "role": role,
                            "store_variant": store_variant,
                        }
                    )
                except Exception:
                    continue
        except Exception:
            return 0, []
        return int(total_bytes), entries

    @classmethod
    def manage_cache_pressure(
        cls,
        cache_root: Path,
        *,
        trigger_bytes: int,
        safe_bytes: int,
        trigger_files: int,
        safe_files: int,
    ) -> dict[str, object]:
        total_bytes, entries = cls._scan_cache_entries(cache_root)
        current_files = int(len(entries))
        over_trigger = bool(
            (trigger_bytes > 0 and total_bytes > int(trigger_bytes))
            or (trigger_files > 0 and current_files > int(trigger_files))
        )
        deleted = 0
        freed_bytes = 0
        warning_reason = ""

        if over_trigger:
            def eviction_priority(entry: dict[str, object]) -> tuple[int, float]:
                role = str(entry.get("role") or "").strip().lower()
                store_variant = str(entry.get("store_variant") or "").strip().lower()
                if role in {"all", "other", "unknown"}:
                    priority = 0
                elif role == "primary":
                    priority = 1
                elif role == "primary_thumb" and store_variant != "thumb":
                    priority = 2
                else:
                    priority = 3
                return priority, float(entry.get("mtime") or 0.0)

            candidates = sorted(entries, key=eviction_priority)
            for entry in candidates:
                if (
                    (safe_bytes <= 0 or total_bytes <= int(safe_bytes))
                    and (safe_files <= 0 or current_files <= int(safe_files))
                ):
                    break
                path = entry.get("path")
                if not isinstance(path, Path):
                    continue
                removed_size = cls._delete_cache_file(path)
                if removed_size <= 0:
                    continue
                deleted += 1
                freed_bytes += removed_size
                total_bytes = max(0, int(total_bytes) - int(removed_size))
                current_files = max(0, int(current_files) - 1)

            if (
                (safe_bytes > 0 and total_bytes > int(safe_bytes))
                or (safe_files > 0 and current_files > int(safe_files))
            ):
                warning_reason = "adaptive_cache"

        return {
            "deleted": int(deleted),
            "freed_bytes": int(freed_bytes),
            "final_bytes": int(total_bytes),
            "final_files": int(current_files),
            "warning_reason": warning_reason,
            "trigger_bytes": int(trigger_bytes),
            "safe_bytes": int(safe_bytes),
        }

    @staticmethod
    def cleanup_cache_dir(
        cache_root: Path,
        *,
        max_bytes: int,
        max_files: int,
    ) -> dict:
        deleted = 0
        freed_bytes = 0
        total_bytes, files = ThumbLoader._disk_usage_and_files_for_dir(cache_root)
        current_files = int(len(files))
        max_b = max(0, int(max_bytes))
        max_f = max(0, int(max_files))

        if total_bytes > max_b or current_files > max_f:
            files.sort(key=ThumbLoader._safe_stat_mtime)
            for p in files:
                if total_bytes <= max_b and current_files <= max_f:
                    break
                size_before = ThumbLoader._delete_cache_file(p)
                if size_before <= 0:
                    continue
                deleted += 1
                freed_bytes += max(0, int(size_before))
                total_bytes = max(0, int(total_bytes) - int(size_before))
                current_files = max(0, int(current_files) - 1)

        return {
            "deleted": int(deleted),
            "freed_bytes": int(freed_bytes),
            "final_bytes": int(total_bytes),
            "final_files": int(current_files),
        }

    def _refresh_approx_disk_usage(self) -> None:
        self._sync_cache_root_from_settings()
        total_bytes, files = self._disk_usage_and_files_for_dir(self.cache_root)
        self._approx_disk_bytes = int(total_bytes)
        self._approx_disk_files = int(len(files))

    def _maybe_cleanup_disk(self, *, force: bool = False) -> None:
        self._sync_cache_root_from_settings()
        if not self.disk_cache_enabled():
            return

        trigger_bytes = self.disk_cache_trigger_bytes()
        safe_bytes = self.disk_cache_safe_bytes()
        trigger_files = self.disk_cache_trigger_files()
        safe_files = self.disk_cache_safe_files()
        scan_periodic = bool(force or (self._save_count % 200 == 0))
        approx_bytes = self._approx_disk_bytes
        approx_files = self._approx_disk_files
        approx_oversized = bool(
            (trigger_bytes > 0 and approx_bytes is not None and approx_bytes > trigger_bytes)
            or (trigger_files > 0 and approx_files is not None and approx_files > trigger_files)
        )
        needs_scan = scan_periodic or approx_oversized or (
            approx_bytes is None or approx_files is None
        )
        if not needs_scan:
            return

        try:
            stats = self.manage_cache_pressure(
                self.cache_root,
                trigger_bytes=trigger_bytes,
                safe_bytes=safe_bytes,
                trigger_files=trigger_files,
                safe_files=safe_files,
            )
            self._approx_disk_bytes = int(stats.get("final_bytes") or 0)
            self._approx_disk_files = int(stats.get("final_files") or 0)
            warning_reason = str(stats.get("warning_reason") or "").strip()
            if warning_reason:
                self._emit_cache_pressure_warning(
                    reason=warning_reason,
                    final_bytes=int(stats.get("final_bytes") or 0),
                    trigger_bytes=trigger_bytes,
                    max_bytes=int(self.disk_cache_max_bytes()),
                )
        except Exception:
            pass

    @staticmethod
    def _is_disk_full_error(e: OSError) -> bool:
        err = int(getattr(e, "errno", 0) or 0)
        if err in {int(errno.ENOSPC), int(getattr(errno, "EDQUOT", 122))}:
            return True
        msg = str(e or "").lower()
        return ("no space left" in msg) or ("disk quota exceeded" in msg) or ("quota exceeded" in msg)

    def _log_disk_full_rate_limited(self) -> None:
        now = float(time.time())
        if now - float(self._last_disk_full_warn_ts or 0.0) < 60.0:
            return
        self._last_disk_full_warn_ts = now
        print(
            "[thumb-cache] disk full: disabling disk writes temporarily; "
            "consider reducing cache or freeing space"
        )

    def _load_pix_from_disk(self, cache_key: str) -> QPixmap | None:
        p = self._path_for_cache_key(cache_key)
        if not p.exists():
            return None

        try:
            data = p.read_bytes()
        except Exception:
            return None

        pix = QPixmap()
        if not pix.loadFromData(data):
            return None

        self._touch_cache_file(p)

        self.cache[cache_key] = pix
        self.cache.move_to_end(cache_key)
        while len(self.cache) > self.max_cache_size:
            self.cache.popitem(last=False)

        return pix

    def _store_memory_data(self, cache_key: str, data: bytes) -> None:
        if not cache_key or not data:
            return
        self._memory_data[cache_key] = bytes(data)
        self._memory_data.move_to_end(cache_key)
        while len(self._memory_data) > self.max_cache_size:
            self._memory_data.popitem(last=False)

    def _load_pix_from_memory_data(self, cache_key: str) -> QPixmap | None:
        data = self._memory_data.get(cache_key)
        if not data:
            return None
        pix = QPixmap()
        if not pix.loadFromData(data):
            return None
        self.cache[cache_key] = pix
        self.cache.move_to_end(cache_key)
        while len(self.cache) > self.max_cache_size:
            self.cache.popitem(last=False)
        return pix

    def _prepare_cache_bytes(self, data: bytes, *, store_variant: str) -> bytes:
        if store_variant != "thumb":
            return data

        img = QImage.fromData(data)
        if img.isNull():
            return data

        scaled = img.scaled(
            self.PRIMARY_THUMB_PX,
            self.PRIMARY_THUMB_PX,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        out = QByteArray()
        buf = QBuffer(out)
        if not buf.open(QIODevice.OpenModeFlag.WriteOnly):
            return data
        try:
            if scaled.save(buf, "JPEG", quality=82):
                return bytes(out)
        except Exception:
            return data
        finally:
            buf.close()
        return data

    def get(self, url: str, *, cache_role: str | None = None) -> QPixmap | None:
        if not url:
            return None
        policy = self._cache_policy(url, cache_role=cache_role)
        cache_key = str(policy.get("cache_key") or "")

        pix = self.cache.get(cache_key)
        if pix is not None:
            if bool(policy.get("disk_allowed")):
                self._touch_cache_file(self._path_for_cache_key(cache_key))
            self.cache.move_to_end(cache_key)
            return pix

        pix = self._load_pix_from_memory_data(cache_key)
        if pix is not None:
            if bool(policy.get("disk_allowed")):
                self._touch_cache_file(self._path_for_cache_key(cache_key))
            return pix

        if bool(policy.get("disk_allowed")):
            return self._load_pix_from_disk(cache_key)
        return None

    def request(self, url: str, *, cache_role: str | None = None) -> None:
        if not url:
            return

        policy = self._cache_policy(url, cache_role=cache_role)
        cache_key = str(policy.get("cache_key") or "")

        if cache_key in self.pending or cache_key in self.cache:
            return

        if self._memory_data.get(cache_key):
            self.updated.emit()
            return

        if bool(policy.get("disk_allowed")) and self._path_for_cache_key(cache_key).exists():
            self._load_pix_from_disk(cache_key)
            self.updated.emit()
            return

        if len(self.pending) >= self.max_inflight:
            return

        self.pending.add(cache_key)

        def worker() -> None:
            try:
                resp = requests.get(url, timeout=20, headers={"User-Agent": "myshopmadeeasy/1.0"})
                resp.raise_for_status()
                data = resp.content
                prepared = self._prepare_cache_bytes(data, store_variant=str(policy.get("store_variant") or "original"))
                self._store_memory_data(cache_key, prepared)

                if bool(policy.get("disk_allowed")):
                    p = self._path_for_cache_key(cache_key)
                    prev_exists = p.exists()
                    prev_size = self._safe_stat_size(p) if prev_exists else 0
                    try:
                        p.parent.mkdir(parents=True, exist_ok=True)
                    except Exception:
                        pass
                    tmp = p.with_suffix(p.suffix + ".tmp")
                    try:
                        tmp.write_bytes(prepared)
                        os.replace(tmp, p)
                    except OSError as e:
                        if self._is_disk_full_error(e):
                            self._log_disk_full_rate_limited()
                            self._maybe_cleanup_disk(force=True)
                        try:
                            tmp.unlink(missing_ok=True)
                        except Exception:
                            pass
                    except Exception:
                        try:
                            tmp.unlink(missing_ok=True)
                        except Exception:
                            pass
                    else:
                        try:
                            self._write_cache_metadata(
                                p,
                                role=str(policy.get("role") or "all"),
                                store_variant=str(policy.get("store_variant") or "original"),
                                source_url=str(policy.get("url") or url),
                                namespace=self._namespace,
                            )
                            if (
                                self._approx_disk_bytes is None
                                or self._approx_disk_files is None
                            ):
                                self._refresh_approx_disk_usage()
                            new_size = int(len(prepared))
                            if self._approx_disk_bytes is not None:
                                self._approx_disk_bytes = max(
                                    0,
                                    int(self._approx_disk_bytes) + (new_size - prev_size),
                                )
                            if self._approx_disk_files is not None and not prev_exists:
                                self._approx_disk_files = int(self._approx_disk_files) + 1
                        except Exception:
                            pass

                        self._save_count += 1
                        self._maybe_cleanup_disk()
            except Exception:
                pass
            finally:
                self.pending.discard(cache_key)
                self.updated.emit()

        self._executor.submit(worker)

    def _emit_cache_pressure_warning(
        self,
        *,
        reason: str,
        final_bytes: int,
        trigger_bytes: int,
        max_bytes: int,
    ) -> None:
        if not self.cache_pressure_warnings_enabled():
            return
        root_key = str(self.cache_root)
        cache_key = f"{root_key}|{str(reason or '').strip().lower()}"
        now = float(time.time())
        last = float(type(self)._LAST_CACHE_WARNING_TS.get(cache_key) or 0.0)
        if now - last < float(self.CACHE_WARNING_MIN_INTERVAL_SEC):
            return
        type(self)._LAST_CACHE_WARNING_TS[cache_key] = now
        self.cache_pressure.emit(
            {
                "reason": str(reason or "").strip().lower(),
                "final_bytes": int(final_bytes),
                "trigger_bytes": int(trigger_bytes),
                "max_bytes": int(max_bytes),
            }
        )

    @staticmethod
    def _format_size_bytes(num_bytes: int) -> str:
        amount = float(max(0, int(num_bytes or 0)))
        units = ["B", "KB", "MB", "GB", "TB"]
        idx = 0
        while amount >= 1024.0 and idx < len(units) - 1:
            amount /= 1024.0
            idx += 1
        if idx == 0:
            return f"{int(amount)} {units[idx]}"
        return f"{amount:.1f} {units[idx]}"

    def _resolve_settings_opener(self):
        candidates: list[object] = []
        current = self.parent()
        while current is not None:
            candidates.append(current)
            current = current.parent() if hasattr(current, "parent") else None

        app = QApplication.instance()
        if app is not None:
            try:
                active = app.activeWindow()
                if active is not None:
                    candidates.append(active)
            except Exception:
                pass
            try:
                candidates.extend(app.topLevelWidgets())
            except Exception:
                pass

        for candidate in candidates:
            opener = getattr(candidate, "open_settings_dialog", None)
            if callable(opener):
                return opener
        return None

    def _show_cache_pressure_warning(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return

        reason = str(payload.get("reason") or "").strip().lower()
        final_bytes = int(payload.get("final_bytes") or 0)
        trigger_bytes = int(payload.get("trigger_bytes") or 0)
        max_bytes = int(payload.get("max_bytes") or 0)
        current_text = self._format_size_bytes(final_bytes)
        trigger_text = self._format_size_bytes(trigger_bytes)
        max_text = self._format_size_bytes(max_bytes)

        if reason == "adaptive_cache":
            title = "Image cache nearly full"
            text = (
                f"The image cache is using {current_text}.\n\n"
                "The app already removed less important cached images first, "
                "but the cache is still above the preferred cleanup target.\n\n"
                f"Current warning threshold: {trigger_text}\n"
                f"Configured maximum: {max_text}"
            )
        else:
            return

        parent = None
        app = QApplication.instance()
        if app is not None:
            try:
                parent = app.activeWindow()
            except Exception:
                parent = None

        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(title)
        box.setText(text)
        box.setInformativeText(
            "Open Settings to increase the cache size, or ignore this message if current behavior is acceptable."
        )
        btn_later = box.addButton("Later", QMessageBox.ButtonRole.AcceptRole)
        btn_never = box.addButton(
            "Don't ask again", QMessageBox.ButtonRole.DestructiveRole
        )
        btn_settings = box.addButton("Open Settings", QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(btn_later)
        box.exec()
        if box.clickedButton() is btn_never:
            self.set_cache_pressure_warnings_enabled(False)
            return
        if box.clickedButton() is btn_settings:
            opener = self._resolve_settings_opener()
            if callable(opener):
                try:
                    opener()
                except Exception:
                    pass
