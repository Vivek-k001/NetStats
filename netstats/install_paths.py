"""Shared Windows installation paths and Uninstall registry key constants."""

from __future__ import annotations

import os
from pathlib import Path

APP_DISPLAY_NAME = "NetStats"
APP_PUBLISHER = "NetStats"
UNINSTALL_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\NetStats"


def get_default_install_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local_app_data) / "Programs" / "NetStats"


def get_desktop_shortcut_path() -> Path:
    user_profile = os.environ.get("USERPROFILE") or str(Path.home())
    desktop = Path(user_profile) / "Desktop"
    return desktop / "NetStats.lnk"


def get_start_menu_dir() -> Path:
    app_data = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    return Path(app_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "NetStats"
