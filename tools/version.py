#!/usr/bin/env python3
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

try:
    from packaging.version import InvalidVersion, Version
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"Missing dependency 'packaging': {exc}")


PROJECT_ROOT = Path(__file__).resolve().parents[1]
PYPROJECT_PATH = PROJECT_ROOT / "pyproject.toml"


def _read_pyproject_text() -> str:
    try:
        return PYPROJECT_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise SystemExit(f"pyproject.toml not found at {PYPROJECT_PATH}")


def _find_project_version(text: str) -> str:
    in_project = False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            in_project = line == "[project]"
            continue
        if in_project and line.startswith("version"):
            m = re.match(r'version\s*=\s*["\']([^"\']+)["\']\s*$', line)
            if m:
                return m.group(1).strip()
    raise SystemExit("Could not find [project].version in pyproject.toml")


def _validate_pep440(version: str) -> str:
    try:
        return str(Version(version))
    except InvalidVersion:
        raise SystemExit(f"Invalid PEP 440 version: {version}")


def _write_project_version(new_version: str) -> None:
    text = _read_pyproject_text()
    lines = text.splitlines()
    in_project = False
    replaced = False

    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project and re.match(r'^\s*version\s*=\s*["\'][^"\']+["\']\s*$', raw):
            indent = re.match(r"^(\s*)", raw).group(1)
            lines[idx] = f'{indent}version = "{new_version}"'
            replaced = True
            break

    if not replaced:
        raise SystemExit("Could not update [project].version in pyproject.toml")

    PYPROJECT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _next_bumped_version(current: str, bump: str) -> str:
    v = Version(current)
    rel = list(v.release[:3])
    while len(rel) < 3:
        rel.append(0)
    major, minor, patch = rel[:3]

    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if bump == "dev":
        next_dev = (v.dev + 1) if v.dev is not None else 1
        return f"{major}.{minor}.{patch}.dev{next_dev}"
    if bump == "rc":
        if v.pre and v.pre[0] == "rc":
            return f"{major}.{minor}.{patch}rc{v.pre[1] + 1}"
        return f"{major}.{minor}.{patch}rc1"
    raise SystemExit(f"Unsupported bump kind: {bump}")


def cmd_show() -> int:
    text = _read_pyproject_text()
    version = _find_project_version(text)
    print(version)
    return 0


def cmd_set(target_version: str) -> int:
    normalized = _validate_pep440(target_version.strip())
    _write_project_version(normalized)
    print(normalized)
    return 0


def cmd_bump(kind: str) -> int:
    text = _read_pyproject_text()
    current = _find_project_version(text)
    _validate_pep440(current)
    target = _next_bumped_version(current, kind)
    _validate_pep440(target)
    _write_project_version(target)
    print(target)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Manage [project].version in pyproject.toml")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("show", help="Show current version")

    p_set = sub.add_parser("set", help="Set version (PEP 440)")
    p_set.add_argument("version")

    p_bump = sub.add_parser("bump", help="Bump version")
    p_bump.add_argument("kind", choices=["patch", "minor", "major", "dev", "rc"])
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "show":
        return cmd_show()
    if args.command == "set":
        return cmd_set(args.version)
    if args.command == "bump":
        return cmd_bump(args.kind)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

