#!/usr/bin/env python3
from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path


def run(cmd: list[str]) -> None:
    print(">>", " ".join(cmd))
    subprocess.run(cmd, check=True)


def copy_to_stage(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def main() -> None:
    p = argparse.ArgumentParser(
        description="Build a DMG from a .app bundle using hdiutil (macOS)."
    )
    p.add_argument(
        "--app",
        default="dist/MyShopMadeEasy.app",
        help="Path to .app bundle (default: dist/MyShopMadeEasy.app)",
    )
    p.add_argument(
        "--name",
        default="MyShopMadeEasy",
        help="Volume name shown when mounting the DMG",
    )
    p.add_argument(
        "--version", default="", help="Optional version string for DMG filename"
    )
    p.add_argument(
        "--out",
        default="",
        help="Output DMG path. If empty: <name>-<version>.dmg or <name>.dmg",
    )
    p.add_argument(
        "--stage-dir",
        default="release_stage",
        help="Staging directory (will be recreated)",
    )
    p.add_argument(
        "--format",
        default="UDZO",
        choices=["UDZO", "UDBZ", "ULFO"],
        help="DMG format (UDZO=compressed)",
    )
    p.add_argument(
        "--internet-enable",
        action="store_true",
        help="Enable 'internet-enable' flag on the DMG",
    )
    p.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Extra file or directory to include in the DMG root. Can be passed multiple times.",
    )
    args = p.parse_args()

    app_path = Path(args.app).expanduser().resolve()
    if not app_path.exists():
        raise SystemExit(f"App not found: {app_path}")

    name = args.name.strip() or "MyShopMadeEasy"
    version = args.version.strip()
    out = Path(args.out).expanduser() if args.out else None

    if out is None:
        dmg_name = f"{name}-{version}.dmg" if version else f"{name}.dmg"
        out = Path(dmg_name)
    out = out.resolve()

    stage_dir = Path(args.stage_dir).expanduser().resolve()

    # Recreate staging dir
    if stage_dir.exists():
        shutil.rmtree(stage_dir)
    stage_dir.mkdir(parents=True, exist_ok=True)

    # Copy app into staging
    dst_app = stage_dir / app_path.name
    print(f"[stage] copy {app_path} -> {dst_app}")
    shutil.copytree(app_path, dst_app, symlinks=True)

    for extra_raw in args.extra:
        extra_path = Path(extra_raw).expanduser().resolve()
        if not extra_path.exists():
            raise SystemExit(f"Extra path not found: {extra_path}")
        dst_extra = stage_dir / extra_path.name
        if dst_extra.exists() or dst_extra.is_symlink():
            if dst_extra.is_dir() and not dst_extra.is_symlink():
                shutil.rmtree(dst_extra)
            else:
                dst_extra.unlink()
        print(f"[stage] extra {extra_path} -> {dst_extra}")
        copy_to_stage(extra_path, dst_extra)

    # Create /Applications symlink in staging (Finder-style)
    apps_link = stage_dir / "Applications"
    if apps_link.exists() or apps_link.is_symlink():
        apps_link.unlink()
    print(f"[stage] symlink {apps_link} -> /Applications")
    apps_link.symlink_to("/Applications")

    # Remove existing DMG
    if out.exists():
        out.unlink()

    # Build DMG
    run(
        [
            "hdiutil",
            "create",
            "-volname",
            name,
            "-srcfolder",
            str(stage_dir),
            "-ov",
            "-format",
            args.format,
            str(out),
        ]
    )

    if args.internet_enable:
        run(["hdiutil", "internet-enable", "-yes", str(out)])

    print(f"[ok] DMG created: {out}")


if __name__ == "__main__":
    main()
