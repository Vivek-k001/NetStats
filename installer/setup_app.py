"""Clean, system-themed Windows Setup Wizard for NetStats."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

from netstats import __app_name__, __version__
from netstats.install_paths import (
    APP_DISPLAY_NAME,
    APP_PUBLISHER,
    UNINSTALL_REG_PATH,
    get_default_install_dir,
    get_desktop_shortcut_path,
    get_start_menu_dir,
)
from netstats.theme import (
    configure_windows_titlebar,
    enable_windows_dpi_awareness,
    get_system_theme,
)
from netstats.icon import create_app_icon_image, create_tk_png_bytes

_CREATE_NO_WINDOW = 0x08000000


def resolve_payload_paths() -> tuple[Path, Optional[Path]]:
    """Locate bundled NetStats.exe and netstats.ico (frozen or source tree)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(getattr(sys, "_MEIPASS")) / "payload"
        exe_path = base / "NetStats.exe"
        ico_path = base / "netstats.ico"
        return exe_path, ico_path if ico_path.exists() else None

    root = Path(__file__).resolve().parent.parent
    exe_path = root / "dist" / "NetStats.exe"
    ico_path = root / "build" / "netstats.ico"
    return exe_path, ico_path if ico_path.exists() else None


def compute_payload_size_bytes(exe_path: Path, ico_path: Optional[Path]) -> int:
    total = exe_path.stat().st_size if exe_path.exists() else 0
    if ico_path is not None and ico_path.exists():
        total += ico_path.stat().st_size
    return total


def format_size_mb(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "0.0 MB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def create_windows_shortcut(
    shortcut_path: Path,
    target_path: Path,
    working_dir: Path,
    icon_path: Optional[Path] = None,
    arguments: str = "",
    description: str = "",
) -> None:
    """Create a Windows .lnk shortcut via WScript.Shell without console flash."""
    if sys.platform != "win32":
        return
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    icon_str = str(icon_path) if icon_path is not None else str(target_path)
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({_ps_quote(str(shortcut_path))}); "
        f"$s.TargetPath = {_ps_quote(str(target_path))}; "
        f"$s.WorkingDirectory = {_ps_quote(str(working_dir))}; "
        f"$s.IconLocation = {_ps_quote(icon_str)}; "
        f"$s.Arguments = {_ps_quote(arguments)}; "
        f"$s.Description = {_ps_quote(description)}; "
        "$s.Save()"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=True,
        creationflags=_CREATE_NO_WINDOW,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def register_uninstall_entry(
    install_dir: Path,
    exe_path: Path,
    ico_path: Optional[Path],
    installed_bytes: int,
) -> None:
    """Register NetStats under HKCU Windows Installed Apps."""
    if winreg is None:
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_REG_PATH) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_DISPLAY_NAME)
        winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, __version__)
        winreg.SetValueEx(key, "Publisher", 0, winreg.REG_SZ, APP_PUBLISHER)
        winreg.SetValueEx(key, "InstallLocation", 0, winreg.REG_SZ, str(install_dir))
        winreg.SetValueEx(
            key,
            "DisplayIcon",
            0,
            winreg.REG_SZ,
            str(ico_path if ico_path and ico_path.exists() else exe_path),
        )
        winreg.SetValueEx(key, "UninstallString", 0, winreg.REG_SZ, f'"{exe_path}" --uninstall')
        winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, max(1, int(installed_bytes // 1024)))
        winreg.SetValueEx(key, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(key, "NoRepair", 0, winreg.REG_DWORD, 1)


def _stop_installed_exe_if_running(target_exe: Path) -> None:
    if sys.platform != "win32":
        return
    ps_script = (
        f"$p = Get-Process -Name NetStats -ErrorAction SilentlyContinue | "
        f"Where-Object {{ $_.Path -eq {_ps_quote(str(target_exe))} }}; "
        "if ($p) { $p | Stop-Process -Force; Start-Sleep -Milliseconds 300 }"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        check=False,
        creationflags=_CREATE_NO_WINDOW,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class SetupWizardApp:
    """Clean 3-step Setup Wizard showing disk/resource requirements before installing."""

    def __init__(self) -> None:
        enable_windows_dpi_awareness()
        self._pal = get_system_theme()
        self._payload_exe, self._payload_ico = resolve_payload_paths()
        self._payload_bytes = compute_payload_size_bytes(self._payload_exe, self._payload_ico)

        self.root = tk.Tk()
        self.root.title(f"{__app_name__} Setup")
        self.root.configure(bg=self._pal.bg)
        self.root.resizable(False, False)

        self._icon_photo: Optional[tk.PhotoImage] = None
        try:
            self._icon_photo = tk.PhotoImage(data=create_tk_png_bytes(48))
            self.root.iconphoto(True, self._icon_photo)
        except Exception:
            pass

        self.install_dir_var = tk.StringVar(value=str(get_default_install_dir()))
        self.desktop_shortcut_var = tk.BooleanVar(value=True)
        self.start_menu_var = tk.BooleanVar(value=True)
        self.launch_after_var = tk.BooleanVar(value=True)
        self.progress_text_var = tk.StringVar(value="Preparing installation…")

        self._installed_exe: Optional[Path] = None
        self._is_installing = False

        self._configure_ttk_styles()
        self._build_ui()
        configure_windows_titlebar(self.root, self._pal.is_dark)
        self._center_window()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_ttk_styles(self) -> None:
        pal = self._pal
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "Setup.Horizontal.TProgressbar",
            troughcolor=pal.card_border,
            background=pal.primary_red,
            bordercolor=pal.card_border,
            lightcolor=pal.primary_red,
            darkcolor=pal.primary_red,
            thickness=8,
        )

    def _build_ui(self) -> None:
        pal = self._pal
        self._container = tk.Frame(self.root, bg=pal.bg, padx=24, pady=20)
        self._container.pack(fill="both", expand=True)

        # Top header shared across wizard steps
        header = tk.Frame(self._container, bg=pal.bg)
        header.pack(fill="x", pady=(0, 14))

        if self._icon_photo is not None:
            tk.Label(header, image=self._icon_photo, bg=pal.bg).pack(side="left", padx=(0, 14))

        h_text = tk.Frame(header, bg=pal.bg)
        h_text.pack(side="left", fill="x")
        self._title_var = tk.StringVar(value=f"Install {__app_name__}")
        self._sub_var = tk.StringVar(
            value=f"Version {__version__} • Clean Desktop Speed Test & Network Utility"
        )
        tk.Label(
            h_text,
            textvariable=self._title_var,
            font=("Segoe UI", 15, "bold"),
            fg=pal.text,
            bg=pal.bg,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            h_text,
            textvariable=self._sub_var,
            font=("Segoe UI", 9),
            fg=pal.muted,
            bg=pal.bg,
            anchor="w",
        ).pack(fill="x")

        # Dynamic body frame swapped across Review -> Installing -> Done
        self._body = tk.Frame(self._container, bg=pal.bg)
        self._body.pack(fill="both", expand=True)

        self._show_review_page()

    def _clear_body(self) -> None:
        for child in self._body.winfo_children():
            child.destroy()

    def _show_review_page(self) -> None:
        self._clear_body()
        pal = self._pal

        # Resource & Disk Cost Preview Card
        spec_card = tk.Frame(
            self._body,
            bg=pal.card_bg,
            highlightbackground=pal.card_border,
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        spec_card.pack(fill="x", pady=(0, 12))
        spec_card.grid_columnconfigure(1, weight=1)

        tk.Label(
            spec_card,
            text="SYSTEM & STORAGE REQUIREMENTS",
            font=("Segoe UI", 8, "bold"),
            fg=pal.primary_red,
            bg=pal.card_bg,
            anchor="w",
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))

        size_label = (
            format_size_mb(self._payload_bytes)
            if self._payload_bytes > 0
            else "~18.0 MB"
        )
        rows = [
            ("Disk space required", size_label, True),
            ("Memory (RAM) footprint", "~35–45 MB when open (0 MB closed)", False),
            ("CPU & network usage", "< 1% CPU idle • 0 B/s until you test", False),
            ("Permissions", "Current user only (no admin required)", False),
        ]
        for idx, (k, v, bold) in enumerate(rows, start=1):
            tk.Label(
                spec_card,
                text=k,
                font=("Segoe UI", 9),
                fg=pal.muted,
                bg=pal.card_bg,
                anchor="w",
            ).grid(row=idx, column=0, sticky="w", padx=(0, 14), pady=2)
            tk.Label(
                spec_card,
                text=v,
                font=("Segoe UI", 9, "bold") if bold else ("Segoe UI", 9),
                fg=pal.text if bold else pal.muted,
                bg=pal.card_bg,
                anchor="w",
            ).grid(row=idx, column=1, sticky="w", pady=2)

        # Install Path Row
        loc_frame = tk.Frame(self._body, bg=pal.bg)
        loc_frame.pack(fill="x", pady=(0, 10))

        tk.Label(
            loc_frame,
            text="Install location",
            font=("Segoe UI", 9, "bold"),
            fg=pal.text,
            bg=pal.bg,
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        path_row = tk.Frame(loc_frame, bg=pal.bg)
        path_row.pack(fill="x")

        entry = tk.Entry(
            path_row,
            textvariable=self.install_dir_var,
            font=("Segoe UI", 9),
            fg=pal.text,
            bg=pal.card_bg,
            insertbackground=pal.text,
            highlightbackground=pal.card_border,
            highlightcolor=pal.primary_red,
            highlightthickness=1,
            relief="flat",
        )
        entry.pack(side="left", fill="x", expand=True, ipady=5, padx=(0, 8))

        tk.Button(
            path_row,
            text="Browse…",
            command=self._browse_dir,
            font=("Segoe UI", 9),
            fg=pal.text,
            bg=pal.card_bg,
            activebackground=pal.ctrl_hover,
            activeforeground=pal.text,
            highlightbackground=pal.card_border,
            highlightthickness=1,
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
        ).pack(side="right")

        # Options
        opts = tk.Frame(self._body, bg=pal.bg)
        opts.pack(fill="x", pady=(0, 14))
        for text, var in (
            ("Create Desktop shortcut", self.desktop_shortcut_var),
            ("Add Start Menu shortcut & Windows Apps uninstaller", self.start_menu_var),
        ):
            tk.Checkbutton(
                opts,
                text=text,
                variable=var,
                font=("Segoe UI", 9),
                fg=pal.text,
                bg=pal.bg,
                activebackground=pal.bg,
                activeforeground=pal.text,
                selectcolor=pal.card_bg,
                highlightthickness=0,
                bd=0,
                cursor="hand2",
                anchor="w",
            ).pack(fill="x", anchor="w", pady=1)

        # Action Buttons
        btns = tk.Frame(self._body, bg=pal.bg)
        btns.pack(fill="x")

        tk.Button(
            btns,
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
            pady=8,
            cursor="hand2",
        ).pack(side="right", padx=(8, 0))

        tk.Button(
            btns,
            text="Continue & Install →",
            command=self._start_install,
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            bg=pal.primary_red,
            activebackground=pal.primary_red,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=18,
            pady=8,
            cursor="hand2",
        ).pack(side="right")

    def _show_progress_page(self) -> None:
        self._clear_body()
        pal = self._pal
        self._title_var.set(f"Installing {__app_name__}…")
        self._sub_var.set("Setting up application files and shortcuts")

        box = tk.Frame(
            self._body,
            bg=pal.card_bg,
            highlightbackground=pal.card_border,
            highlightthickness=1,
            padx=16,
            pady=24,
        )
        box.pack(fill="x", pady=(4, 6))

        tk.Label(
            box,
            textvariable=self.progress_text_var,
            font=("Segoe UI", 10),
            fg=pal.text,
            bg=pal.card_bg,
            anchor="w",
        ).pack(fill="x", pady=(0, 12))

        self._pbar = ttk.Progressbar(
            box,
            style="Setup.Horizontal.TProgressbar",
            mode="determinate",
            maximum=100,
            value=10,
        )
        self._pbar.pack(fill="x")

    def _show_done_page(self, installed_dir: Path) -> None:
        self._clear_body()
        pal = self._pal
        self._title_var.set(f"{__app_name__} Installed")
        self._sub_var.set("Ready to measure your network speed")

        done_card = tk.Frame(
            self._body,
            bg=pal.card_bg,
            highlightbackground=pal.card_border,
            highlightthickness=1,
            padx=16,
            pady=14,
        )
        done_card.pack(fill="x", pady=(0, 12))

        tk.Label(
            done_card,
            text="✓  Installation completed successfully",
            font=("Segoe UI", 10, "bold"),
            fg=pal.ul_emerald,
            bg=pal.card_bg,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))

        tk.Label(
            done_card,
            text=f"Installed to: {installed_dir}",
            font=("Segoe UI", 9),
            fg=pal.muted,
            bg=pal.card_bg,
            anchor="w",
            wraplength=420,
            justify="left",
        ).pack(fill="x")

        tk.Checkbutton(
            self._body,
            text=f"Launch {__app_name__} now",
            variable=self.launch_after_var,
            font=("Segoe UI", 9),
            fg=pal.text,
            bg=pal.bg,
            activebackground=pal.bg,
            activeforeground=pal.text,
            selectcolor=pal.card_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            anchor="w",
        ).pack(fill="x", anchor="w", pady=(0, 14))

        btns = tk.Frame(self._body, bg=pal.bg)
        btns.pack(fill="x")

        tk.Button(
            btns,
            text="Finish",
            command=self._finish,
            font=("Segoe UI", 9, "bold"),
            fg="#ffffff",
            bg=pal.ul_emerald,
            activebackground=pal.ul_emerald,
            activeforeground="#ffffff",
            relief="flat",
            bd=0,
            padx=22,
            pady=8,
            cursor="hand2",
        ).pack(side="right")

    def _center_window(self) -> None:
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), 490)
        h = self.root.winfo_reqheight()
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(0, (self.root.winfo_screenheight() - h) // 3)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.install_dir_var.get())
        if chosen:
            path = Path(chosen)
            if path.name.lower() != "netstats":
                path = path / "NetStats"
            self.install_dir_var.set(str(path))

    def _start_install(self) -> None:
        if not self._payload_exe.exists():
            messagebox.showerror(
                "Missing Installer Payload",
                f"Could not find NetStats.exe payload at:\n{self._payload_exe}",
            )
            return

        target_str = self.install_dir_var.get().strip()
        if not target_str:
            messagebox.showwarning("Invalid Folder", "Please select an installation folder.")
            return

        target_dir = Path(target_str)
        make_desktop = bool(self.desktop_shortcut_var.get())
        make_start_menu = bool(self.start_menu_var.get())

        self._is_installing = True
        self._show_progress_page()
        threading.Thread(
            target=self._install_worker,
            args=(target_dir, make_desktop, make_start_menu),
            daemon=True,
        ).start()

    def _update_progress(self, value: int, text: str) -> None:
        try:
            self.root.after(0, lambda: self._set_progress_ui(value, text))
        except tk.TclError:
            pass

    def _set_progress_ui(self, value: int, text: str) -> None:
        self.progress_text_var.set(text)
        if hasattr(self, "_pbar"):
            self._pbar["value"] = value

    def _install_worker(
        self, target_dir: Path, make_desktop: bool, make_start_menu: bool
    ) -> None:
        try:
            self._update_progress(15, "Preparing installation directory…")
            target_dir.mkdir(parents=True, exist_ok=True)
            dest_exe = target_dir / "NetStats.exe"
            dest_ico = target_dir / "NetStats.ico"

            self._update_progress(35, "Checking for running NetStats instances…")
            _stop_installed_exe_if_running(dest_exe)

            self._update_progress(55, f"Copying NetStats.exe ({format_size_mb(self._payload_bytes)})…")
            shutil.copy2(self._payload_exe, dest_exe)

            if self._payload_ico is not None and self._payload_ico.exists():
                shutil.copy2(self._payload_ico, dest_ico)
            else:
                create_app_icon_image(128).save(
                    dest_ico,
                    format="ICO",
                    sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128)],
                )

            installed_bytes = compute_payload_size_bytes(dest_exe, dest_ico)

            if make_desktop:
                self._update_progress(75, "Creating Desktop shortcut…")
                create_windows_shortcut(
                    shortcut_path=get_desktop_shortcut_path(),
                    target_path=dest_exe,
                    working_dir=target_dir,
                    icon_path=dest_ico,
                    description="NetStats — Speed Test & Network Utility",
                )

            if make_start_menu:
                self._update_progress(88, "Adding Start Menu & Windows Apps entry…")
                sm_dir = get_start_menu_dir()
                create_windows_shortcut(
                    shortcut_path=sm_dir / "NetStats.lnk",
                    target_path=dest_exe,
                    working_dir=target_dir,
                    icon_path=dest_ico,
                    description="NetStats — Speed Test & Network Utility",
                )
                create_windows_shortcut(
                    shortcut_path=sm_dir / "Uninstall NetStats.lnk",
                    target_path=dest_exe,
                    working_dir=target_dir,
                    icon_path=dest_ico,
                    arguments="--uninstall",
                    description="Uninstall NetStats",
                )
                register_uninstall_entry(target_dir, dest_exe, dest_ico, installed_bytes)

            self._installed_exe = dest_exe
            self._update_progress(100, "Done!")
            self.root.after(150, lambda: self._finish_install_ui(target_dir))
        except Exception as exc:
            self.root.after(0, lambda err=str(exc): self._handle_install_error(err))

    def _finish_install_ui(self, target_dir: Path) -> None:
        self._is_installing = False
        self._show_done_page(target_dir)

    def _handle_install_error(self, err: str) -> None:
        self._is_installing = False
        self._title_var.set(f"Install {__app_name__}")
        self._sub_var.set(f"Version {__version__}")
        self._show_review_page()
        messagebox.showerror("Installation Failed", err)

    def _finish(self) -> None:
        exe = self._installed_exe
        should_launch = bool(self.launch_after_var.get())
        self.root.destroy()
        if should_launch and exe is not None and exe.exists():
            subprocess.Popen([str(exe)], cwd=str(exe.parent), close_fds=True)

    def _on_close(self) -> None:
        if self._is_installing:
            return
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    SetupWizardApp().run()


if __name__ == "__main__":
    main()
