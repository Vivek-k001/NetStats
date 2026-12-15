"""Clean GUI uninstaller invoked via 'NetStats.exe --uninstall'."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tkinter as tk
from typing import Optional

import psutil

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from . import __app_name__, __version__
from .install_paths import (
    UNINSTALL_REG_PATH,
    get_default_install_dir,
    get_desktop_shortcut_path,
    get_start_menu_dir,
)
from .theme import (
    configure_windows_titlebar,
    enable_windows_dpi_awareness,
    get_system_theme,
)
from .icon import create_tk_png_bytes

_CREATE_NO_WINDOW = 0x08000000


def _stop_other_netstats_instances(install_dir: Path) -> None:
    """Terminate other running NetStats.exe processes from the install directory."""
    my_pid = os.getpid()
    target_exe = (install_dir / "NetStats.exe").resolve()
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            if proc.info["pid"] == my_pid:
                continue
            exe_val = proc.info.get("exe")
            if exe_val and Path(exe_val).resolve() == target_exe:
                proc.terminate()
        except Exception:
            pass


def _delete_uninstall_registry_key() -> None:
    if winreg is None:
        return
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REG_PATH)
    except OSError:
        pass


def perform_uninstall(install_dir: Path, schedule_self_delete: bool = True) -> None:
    """Remove shortcuts, registry registration, and installed application files."""
    _stop_other_netstats_instances(install_dir)

    desktop_lnk = get_desktop_shortcut_path()
    if desktop_lnk.exists():
        try:
            desktop_lnk.unlink()
        except OSError:
            pass

    start_dir = get_start_menu_dir()
    if start_dir.exists():
        shutil.rmtree(start_dir, ignore_errors=True)

    _delete_uninstall_registry_key()

    ico_path = install_dir / "NetStats.ico"
    if ico_path.exists():
        try:
            ico_path.unlink()
        except OSError:
            pass

    exe_path = install_dir / "NetStats.exe"
    if schedule_self_delete and getattr(sys, "frozen", False) and sys.platform == "win32":
        # Schedule delayed cleanup so Windows can delete NetStats.exe right after exit.
        cmd = (
            f'ping -n 3 127.0.0.1 >nul & del /f /q "{exe_path}" '
            f'& rmdir /q "{install_dir}"'
        )
        subprocess.Popen(
            ["cmd.exe", "/c", cmd],
            creationflags=_CREATE_NO_WINDOW,
            close_fds=True,
        )
    elif exe_path.exists() and not getattr(sys, "frozen", False):
        try:
            exe_path.unlink()
        except OSError:
            pass


class UninstallerApp:
    """System-themed confirmation & completion dialog for uninstalling NetStats."""

    def __init__(self, install_dir: Optional[Path] = None) -> None:
        enable_windows_dpi_awareness()
        self._pal = get_system_theme()
        self._install_dir = install_dir or (
            Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else get_default_install_dir()
        )

        self.root = tk.Tk()
        self.root.title(f"Uninstall {__app_name__}")
        self.root.configure(bg=self._pal.bg)
        self.root.resizable(False, False)

        self._icon_photo: Optional[tk.PhotoImage] = None
        try:
            self._icon_photo = tk.PhotoImage(data=create_tk_png_bytes(40))
            self.root.iconphoto(True, self._icon_photo)
        except Exception:
            pass

        self._build_ui()
        configure_windows_titlebar(self.root, self._pal.is_dark)
        self._center()

    def _build_ui(self) -> None:
        pal = self._pal
        self._outer = tk.Frame(self.root, bg=pal.bg, padx=22, pady=18)
        self._outer.pack(fill="both", expand=True)

        header = tk.Frame(self._outer, bg=pal.bg)
        header.pack(fill="x", pady=(0, 12))

        if self._icon_photo is not None:
            tk.Label(header, image=self._icon_photo, bg=pal.bg).pack(side="left", padx=(0, 12))

        title_col = tk.Frame(header, bg=pal.bg)
        title_col.pack(side="left", fill="x")
        self._heading_var = tk.StringVar(value=f"Uninstall {__app_name__}?")
        tk.Label(
            title_col,
            textvariable=self._heading_var,
            font=("Segoe UI", 13, "bold"),
            fg=pal.text,
            bg=pal.bg,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            title_col,
            text=f"Version {__version__}",
            font=("Segoe UI", 9),
            fg=pal.muted,
            bg=pal.bg,
            anchor="w",
        ).pack(fill="x")

        card = tk.Frame(
            self._outer,
            bg=pal.card_bg,
            highlightbackground=pal.card_border,
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        card.pack(fill="x", pady=(0, 14))

        self._desc_var = tk.StringVar(
            value=(
                f"This will remove NetStats from:\n{self._install_dir}\n\n"
                "Desktop & Start Menu shortcuts and Windows registry\n"
                "entries will be removed cleanly."
            )
        )
        tk.Label(
            card,
            textvariable=self._desc_var,
            font=("Segoe UI", 9),
            fg=pal.muted,
            bg=pal.card_bg,
            justify="left",
            anchor="w",
        ).pack(fill="x")

        btn_row = tk.Frame(self._outer, bg=pal.bg)
        btn_row.pack(fill="x")

        self._cancel_btn = tk.Button(
            btn_row,
            text="Cancel",
            command=self.root.destroy,
            font=("Segoe UI", 9, "bold"),
            fg=pal.text,
            bg=pal.card_bg,
            activebackground=pal.ctrl_hover,
            activeforeground=pal.text,
            relief="flat",
            bd=0,
            padx=16,
            pady=7,
            cursor="hand2",
        )
        self._cancel_btn.pack(side="right", padx=(8, 0))

        self._action_btn = tk.Button(
            btn_row,
            text="Uninstall",
            command=self._run_uninstall,
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            bg=pal.primary_red,
            activebackground=pal.primary_red,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=16,
            pady=7,
            cursor="hand2",
        )
        self._action_btn.pack(side="right")

    def _center(self) -> None:
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), 410)
        h = self.root.winfo_reqheight()
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(0, (self.root.winfo_screenheight() - h) // 3)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _run_uninstall(self) -> None:
        perform_uninstall(self._install_dir, schedule_self_delete=True)
        self._heading_var.set(f"{__app_name__} Uninstalled")
        self._desc_var.set(
            "NetStats and its shortcuts have been removed.\n"
            "Click Close to finish cleanup."
        )
        self._cancel_btn.pack_forget()
        self._action_btn.configure(
            text="Close",
            bg=self._pal.ul_emerald,
            activebackground=self._pal.ul_emerald,
            command=self.root.destroy,
        )

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    UninstallerApp().run()
