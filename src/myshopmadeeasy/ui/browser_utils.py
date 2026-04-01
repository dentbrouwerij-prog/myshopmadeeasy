from __future__ import annotations

import platform
import subprocess
from typing import Optional

from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QDesktopServices


def open_url_with_profile(url: str, *, browser: str = "", profile: str = "") -> bool:
    """
    Open URL in a specific browser/profile.
    Falls back to QDesktopServices if browser is empty/unsupported.
    """
    url = (url or "").strip()
    if not url:
        return False

    os_name = platform.system().lower()
    browser = (browser or "").strip().lower()
    profile = (profile or "").strip()

    try:
        if os_name == "darwin":
            return _open_mac(url, browser=browser, profile=profile)
        if os_name == "windows":
            return _open_windows(url, browser=browser, profile=profile)
        # linux/other fallback
        return QDesktopServices.openUrl(QUrl(url))
    except Exception:
        return QDesktopServices.openUrl(QUrl(url))


def _open_mac(url: str, *, browser: str, profile: str) -> bool:
    # Safari has no practical profile switching
    if not browser or browser in {"safari"}:
        return QDesktopServices.openUrl(QUrl(url))

    # Map browser -> macOS app name
    app_map = {
        "chrome": "Google Chrome",
        "google chrome": "Google Chrome",
        "edge": "Microsoft Edge",
        "microsoft edge": "Microsoft Edge",
        "firefox": "Firefox",
        "mozilla firefox": "Firefox",
    }
    app = app_map.get(browser, "")

    if not app:
        return QDesktopServices.openUrl(QUrl(url))

    if "chrome" in app.lower() or "edge" in app.lower():
        # Chrome/Edge support --profile-directory
        # profile examples: "Default", "Profile 1", "Profile 2"
        args = ["open", "-na", app, "--args"]
        if profile:
            args.append(f"--profile-directory={profile}")
        args.append(url)
        subprocess.Popen(args)  # non-blocking
        return True

    if app.lower() == "firefox":
        # Firefox profiles: -P "profileName"
        args = ["open", "-na", app, "--args"]
        if profile:
            args += ["-P", profile]
        args.append(url)
        subprocess.Popen(args)
        return True

    return QDesktopServices.openUrl(QUrl(url))


def _open_windows(url: str, *, browser: str, profile: str) -> bool:
    # Note: assumes browser is on PATH. Otherwise you'd store full exe path in settings.
    if not browser:
        return QDesktopServices.openUrl(QUrl(url))

    b = browser
    if b in {"chrome", "google chrome"}:
        cmd = ["cmd", "/c", "start", "", "chrome"]
        if profile:
            cmd.append(f'--profile-directory={profile}')
        cmd.append(url)
        subprocess.Popen(cmd, shell=False)
        return True

    if b in {"edge", "microsoft edge"}:
        cmd = ["cmd", "/c", "start", "", "msedge"]
        if profile:
            cmd.append(f'--profile-directory={profile}')
        cmd.append(url)
        subprocess.Popen(cmd, shell=False)
        return True

    if b in {"firefox"}:
        cmd = ["cmd", "/c", "start", "", "firefox"]
        if profile:
            cmd += ["-P", profile]
        cmd.append(url)
        subprocess.Popen(cmd, shell=False)
        return True

    return QDesktopServices.openUrl(QUrl(url))