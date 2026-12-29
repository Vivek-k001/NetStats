"""Lightweight System Tray integration powered by pystray and Pillow."""

from __future__ import annotations

import ctypes
import sys
import threading
from typing import TYPE_CHECKING, Any, Callable, Optional

try:
    import pystray
except Exception:  # pragma: no cover - headless Linux/CI fallback
    pystray = None  # type: ignore[assignment]

if TYPE_CHECKING:
    import pystray as _pystray_types

from .icon import create_app_icon_image, create_tk_png_bytes
from .monitor import format_mbps_value
from .speedtest import SpeedTestState


if sys.platform == "win32":
    from ctypes import wintypes

    _GUI_INMENUMODE = 0x0004

    class _GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("hwndActive", wintypes.HWND),
            ("hwndFocus", wintypes.HWND),
            ("hwndCapture", wintypes.HWND),
            ("hwndMenuOwner", wintypes.HWND),
            ("hwndMoveSize", wintypes.HWND),
            ("hwndCaret", wintypes.HWND),
            ("rcCaret", wintypes.RECT),
        ]

    _user32 = ctypes.windll.user32
else:  # pragma: no cover - non-Windows fallback
    _user32 = None


# Icon helpers live in netstats.icon and are re-exported above.


def format_tray_tooltip(
    state: SpeedTestState,
    iface_name: str = "",
    iface_kind: str = "Offline",
) -> str:
    """Format concise tray hover tooltip staying safely under Win32 128-char limit."""
    isp = state.meta.isp if state.meta else ""
    if iface_name:
        header = f"NetStats • {iface_kind} ({iface_name})"
    else:
        header = f"NetStats • {iface_kind}"

    if state.is_running:
        body = f"Testing ({state.phase})… {format_mbps_value(state.live_mbps)} Mbps"
    elif state.download_mbps is not None or state.upload_mbps is not None:
        dl = format_mbps_value(state.download_mbps or 0.0)
        ul = format_mbps_value(state.upload_mbps or 0.0)
        ping_str = f" • {round(state.ping_ms)} ms" if state.ping_ms is not None else ""
        body = f"↓ {dl} Mbps | ↑ {ul} Mbps{ping_str}"
    elif isp:
        body = f"Ready • {isp}"
    else:
        body = "Ready — Click Open to run speed test"

    tip = f"{header}\n{body}"
    if len(tip) > 120:
        tip = f"NetStats • {iface_kind}\n{body}"
    return tip[:120]


def is_tray_supported() -> bool:
    """Return True if pystray imported cleanly on the active desktop environment."""
    return pystray is not None


def _is_tray_menu_open(icon: Any) -> bool:
    """Return True on Windows when the tray icon's popup menu is currently tracked."""
    if _user32 is None:
        return False
    hwnd = getattr(icon, "_hwnd", None)
    if not hwnd:
        return False
    try:
        tid = _user32.GetWindowThreadProcessId(hwnd, None)
        if not tid:
            return False
        info = _GUITHREADINFO()
        info.cbSize = ctypes.sizeof(_GUITHREADINFO)
        if _user32.GetGUIThreadInfo(tid, ctypes.byref(info)):
            return bool(info.flags & _GUI_INMENUMODE)
    except Exception:
        return False
    return False


class TrayManager:
    """Manages a pystray System Tray icon synced with speed-test state."""

    def __init__(
        self,
        on_open_window: Callable[[], None],
        on_run_test: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self._on_open_window = on_open_window
        self._on_run_test = on_run_test
        self._on_quit = on_quit

        self._lock = threading.Lock()
        self._icon: Optional[pystray.Icon] = None
        self._ready_event = threading.Event()
        self._state: Optional[SpeedTestState] = None
        self._iface_name: str = ""
        self._iface_kind: str = "Offline"
        self._last_menu_signature: Optional[tuple[object, ...]] = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._icon is not None

    def start(self, initial_state: SpeedTestState, iface_name: str, iface_kind: str) -> bool:
        """Start a fresh detached tray icon if supported on this desktop."""
        if pystray is None:
            return False

        with self._lock:
            if self._icon is not None:
                self._state = initial_state
                self._iface_name = iface_name
                self._iface_kind = iface_kind
                return True
            self._state = initial_state
            self._iface_name = iface_name
            self._iface_kind = iface_kind
            self._last_menu_signature = self._menu_signature(initial_state, iface_name, iface_kind)
            self._ready_event.clear()

            try:
                icon = pystray.Icon(
                    name="NetStats",
                    icon=create_app_icon_image(64),
                    title=format_tray_tooltip(initial_state, iface_name, iface_kind),
                    menu=self._build_menu(),
                )
            except Exception:
                return False
            self._icon = icon

        def _setup(tray_icon: Any) -> None:
            try:
                tray_icon.visible = True
            except Exception:
                pass
            finally:
                self._ready_event.set()

        try:
            icon.run_detached(setup=_setup)
            return True
        except Exception:
            with self._lock:
                if self._icon is icon:
                    self._icon = None
            return False

    def stop(self) -> None:
        """Stop and destroy the active tray icon cleanly."""
        with self._lock:
            icon = self._icon
            self._icon = None
            self._last_menu_signature = None

        if icon is None:
            return

        self._ready_event.wait(timeout=1.0)
        try:
            icon.visible = False
        except Exception:
            pass
        try:
            icon.stop()
        except Exception:
            pass

    def update(self, state: SpeedTestState, iface_name: str, iface_kind: str) -> None:
        """Update live tray tooltip and menu safely from any thread."""
        with self._lock:
            self._state = state
            self._iface_name = iface_name
            self._iface_kind = iface_kind
            icon = self._icon
            prev_sig = self._last_menu_signature
            new_sig = self._menu_signature(state, iface_name, iface_kind)

        if icon is None or not self._ready_event.is_set():
            return

        new_title = format_tray_tooltip(state, iface_name, iface_kind)
        try:
            if icon.title != new_title:
                icon.title = new_title
        except Exception:
            pass

        if new_sig != prev_sig and not _is_tray_menu_open(icon):
            try:
                icon.update_menu()
                with self._lock:
                    if self._icon is icon:
                        self._last_menu_signature = new_sig
            except Exception:
                pass

    @staticmethod
    def _menu_signature(
        state: SpeedTestState, iface_name: str, iface_kind: str
    ) -> tuple[object, ...]:
        return (
            state.phase,
            format_mbps_value(state.download_mbps or 0.0) if state.download_mbps is not None else "--",
            format_mbps_value(state.upload_mbps or 0.0) if state.upload_mbps is not None else "--",
            round(state.ping_ms) if state.ping_ms is not None else None,
            state.meta.isp if state.meta else "",
            iface_name,
            iface_kind,
        )

    def _status_label(self, _item: Any) -> str:
        with self._lock:
            st = self._state
        if st is None:
            return "Ready — click Start to test"
        if st.is_running:
            return f"Testing ({st.phase})… {format_mbps_value(st.live_mbps)} Mbps"
        if st.download_mbps is not None or st.upload_mbps is not None:
            dl = format_mbps_value(st.download_mbps or 0.0)
            ul = format_mbps_value(st.upload_mbps or 0.0)
            return f"Last: ↓ {dl} Mbps   ↑ {ul} Mbps"
        return "Ready — click Start to test"

    def _meta_label(self, _item: Any) -> str:
        with self._lock:
            st = self._state
            name = self._iface_name
            kind = self._iface_kind
        isp = st.meta.isp if st and st.meta else kind
        if name:
            return f"{isp} ({kind}: {name})"
        return f"{isp}"

    def _handle_open(self, _icon: Any, _item: Any) -> None:
        self._on_open_window()

    def _handle_run(self, _icon: Any, _item: Any) -> None:
        self._on_run_test()

    def _handle_quit(self, _icon: Any, _item: Any) -> None:
        self._on_quit()

    def _build_menu(self) -> pystray.Menu:
        return pystray.Menu(
            pystray.MenuItem(self._status_label, None, enabled=False),
            pystray.MenuItem(self._meta_label, None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Open NetStats", self._handle_open, default=True),
            pystray.MenuItem("Run Speed Test", self._handle_run),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._handle_quit),
        )
