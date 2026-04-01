from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

from PyQt6.QtCore import QSettings


SETTINGS_ORG = "myshopmadeeasy"
SETTINGS_APP = "myshopmadeeasy"
KEY_IMAGE_DISK_CACHE_DIR = "cache/images_disk_dir"
DEFAULT_IMAGE_CACHE_SUBDIR = "thumb_cache"


def get_directory_size_bytes(path: Path) -> int:
    base = Path(path).expanduser()
    if not base.exists() or not base.is_dir():
        return 0

    total = 0
    try:
        for root, _dirs, files in os.walk(base, topdown=True, onerror=lambda _e: None, followlinks=False):
            for name in files:
                p = Path(root) / name
                try:
                    if p.is_symlink() and not p.exists():
                        continue
                    total += int(p.stat().st_size or 0)
                except Exception:
                    continue
    except Exception:
        return int(total)
    return int(total)


def format_size_gb(num_bytes: int) -> str:
    try:
        value = float(int(num_bytes)) / float(1024 ** 3)
    except Exception:
        value = 0.0
    return f"{value:.1f} GB"


def image_cache_dir() -> Path:
    raw_dir = str(QSettings(SETTINGS_ORG, SETTINGS_APP).value(KEY_IMAGE_DISK_CACHE_DIR, "") or "").strip()
    if raw_dir:
        p = Path(raw_dir).expanduser()
        if not p.is_absolute():
            p = Path.home() / p
        return p
    return Path.home() / ".myshopmadeeasy" / DEFAULT_IMAGE_CACHE_SUBDIR


def normalize_cached_image_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(raw)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except Exception:
        return raw


def remove_cached_image_urls(
    urls: Iterable[str],
    *,
    cache_root: Path | None = None,
) -> int:
    normalized_urls = {
        normalize_cached_image_url(url)
        for url in (urls or [])
        if str(url or "").strip()
    }
    normalized_urls.discard("")
    if not normalized_urls:
        return 0

    root = Path(cache_root or image_cache_dir()).expanduser()
    if not root.exists() or not root.is_dir():
        return 0

    removed = 0
    try:
        for cache_path in root.rglob("*.bin"):
            try:
                if not cache_path.is_file():
                    continue
                meta_path = cache_path.with_suffix(cache_path.suffix + ".meta.json")
                raw = meta_path.read_text(encoding="utf-8")
                payload = json.loads(raw)
                if not isinstance(payload, dict):
                    continue
                source_url = normalize_cached_image_url(str(payload.get("source_url") or ""))
                if source_url not in normalized_urls:
                    continue
                cache_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
                removed += 1
            except Exception:
                continue
    except Exception:
        return int(removed)
    return int(removed)
