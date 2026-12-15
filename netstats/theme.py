"""Shared Windows system theme detection and UI color palettes."""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
import sys

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


@dataclass(frozen=True)
class ThemePalette:
    """Color palette for system Dark or Light mode."""

    is_dark: bool
    bg: str
    card_bg: str
    card_border: str
    ctrl_bg: str
    ctrl_hover: str
    text: str
    muted: str
    dim: str
    primary_red: str
    primary_red_soft: str
    ul_emerald: str
    ping_indigo: str
    wifi_color: str
    eth_color: str
    warn_amber: str
    offline_red: str
    bg_rgba: tuple[int, int, int, int]
    circle_idle_rgba: tuple[int, int, int, int]
    circle_hover_rgba: tuple[int, int, int, int]
    track_rgba: tuple[int, int, int, int]


DARK_THEME = ThemePalette(
    is_dark=True,
    bg="#0d1117",
    card_bg="#161b22",
    card_border="#262e3d",
    ctrl_bg="#161b22",
    ctrl_hover="#212836",
    text="#f3f4f6",
    muted="#9ca3af",
    dim="#6b7280",
    primary_red="#f43f5e",
    primary_red_soft="#3b1724",
    ul_emerald="#34d399",
    ping_indigo="#818cf8",
    wifi_color="#22c55e",
    eth_color="#38bdf8",
    warn_amber="#f59e0b",
    offline_red="#ef4444",
    bg_rgba=(13, 17, 23, 255),
    circle_idle_rgba=(22, 27, 34, 255),
    circle_hover_rgba=(31, 38, 49, 255),
    track_rgba=(38, 46, 61, 255),
)

LIGHT_THEME = ThemePalette(
    is_dark=False,
    bg="#ffffff",
    card_bg="#f8fafc",
    card_border="#e2e8f0",
    ctrl_bg="#ffffff",
    ctrl_hover="#f1f5f9",
    text="#0f172a",
    muted="#64748b",
    dim="#94a3b8",
    primary_red="#e11d48",
    primary_red_soft="#ffe4e6",
    ul_emerald="#059669",
    ping_indigo="#4f46e5",
    wifi_color="#16a34a",
    eth_color="#0284c7",
    warn_amber="#d97706",
    offline_red="#dc2626",
    bg_rgba=(255, 255, 255, 255),
    circle_idle_rgba=(248, 250, 252, 255),
    circle_hover_rgba=(255, 241, 242, 255),
    track_rgba=(226, 232, 240, 255),
)


def is_system_dark_mode() -> bool:
    """Detect whether Windows Apps theme is set to Dark mode via registry."""
    if winreg is None:
        return True
    try:
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(val) == 0
    except OSError:
        return True


def get_system_theme() -> ThemePalette:
    """Return active system ThemePalette."""
    return DARK_THEME if is_system_dark_mode() else LIGHT_THEME


def enable_windows_dpi_awareness() -> None:
    """Enable crisp DPI scaling on Windows."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def configure_windows_titlebar(root: object, is_dark: bool) -> None:
    """Set Windows 10/11 immersive titlebar mode matching current palette."""
    if sys.platform != "win32":
        return
    try:
        root.update_idletasks()  # type: ignore[attr-defined]
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id())  # type: ignore[attr-defined]
        if not hwnd:
            hwnd = root.winfo_id()  # type: ignore[attr-defined]
        value = ctypes.c_int(1 if is_dark else 0)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(
            hwnd, 20, ctypes.byref(value), ctypes.sizeof(value)
        )
    except Exception:
        pass
