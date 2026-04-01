from __future__ import annotations

from dataclasses import dataclass
import importlib
from pathlib import Path
import subprocess

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - fallback for Python < 3.11
    tomllib = None


@dataclass(frozen=True)
class BuildInfo:
    version: str
    timestamp_utc: str
    git_sha: str


def _pyproject_path() -> Path:
    return Path(__file__).resolve().parents[2] / "pyproject.toml"


def _read_version_from_pyproject(default: str = "0.0.0") -> str:
    if tomllib is None:
        return default
    try:
        data = tomllib.loads(_pyproject_path().read_text(encoding="utf-8"))
        return str(data.get("project", {}).get("version") or default).strip() or default
    except Exception:
        return default


def _read_build_info_module() -> BuildInfo | None:
    try:
        _build_info = importlib.import_module("myshopmadeeasy._build_info")
    except Exception:
        return None

    version = str(getattr(_build_info, "BUILD_VERSION", "") or "").strip()
    timestamp_utc = str(getattr(_build_info, "BUILD_TIMESTAMP_UTC", "") or "").strip()
    git_sha = str(getattr(_build_info, "BUILD_GIT_SHA", "") or "").strip()
    if not version:
        return None
    return BuildInfo(
        version=version,
        timestamp_utc=timestamp_utc or "unknown",
        git_sha=git_sha or "unknown",
    )


def _git_sha_short() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        sha = out.strip()
        return sha or "unknown"
    except Exception:
        return "unknown"


def get_version() -> str:
    built = _read_build_info_module()
    if built and built.version:
        return built.version
    return _read_version_from_pyproject()


def get_build_info() -> BuildInfo:
    built = _read_build_info_module()
    if built:
        return built
    return BuildInfo(
        version=_read_version_from_pyproject(),
        timestamp_utc="unknown",
        git_sha=_git_sha_short(),
    )
