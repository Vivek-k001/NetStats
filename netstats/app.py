"""Clean Tkinter desktop UI following Windows system theme with 60 FPS anti-aliased ring."""

from __future__ import annotations

from dataclasses import dataclass
import math
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from typing import Optional

from PIL import Image, ImageDraw, ImageTk
import psutil

from . import __app_name__
from .monitor import (
    InterfaceInfo,
    classify_interface,
    discover_interfaces,
    format_mbps_value,
    get_default_route_ips,
    select_best_interface,
)
from .speedtest import (
    NetworkMeta,
    SpeedTestRunner,
    SpeedTestState,
    fetch_network_metadata,
)
from .theme import (
    DARK_THEME,
    LIGHT_THEME,
    ThemePalette,
    configure_windows_titlebar,
    enable_windows_dpi_awareness,
    get_system_theme,
    is_system_dark_mode,
)
from .icon import create_tk_png_bytes
from .tray import TrayManager


_IDLE_POLL_MS = 160
_ANIM_FRAME_MS = 16
_IFACE_SCAN_SECONDS = 2.0


def _hex_to_rgba(hex_color: str) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def _truncate(text: str, max_len: int = 42) -> str:
    return text if len(text) <= max_len else f"{text[:max_len - 1]}…"


class _SmoothRingRenderer:
    """Supersampled Pillow circle/arc renderer with rounded caps and zero jagged edges."""

    def __init__(self, palette: ThemePalette, size: int = 204) -> None:
        self.size = size
        self._pad = 12
        self._stroke = 7
        self._palette = palette
        self._static_cache: dict[tuple[bool, bool, str], ImageTk.PhotoImage] = {}

        self._anim_scale = 2
        w_a = size * self._anim_scale
        pad_a = self._pad * self._anim_scale
        stroke_a = self._stroke * self._anim_scale
        self._anim_box = (pad_a, pad_a, w_a - pad_a, w_a - pad_a)
        self._anim_stroke = stroke_a
        self._anim_mid_r = ((w_a - 2 * pad_a) - stroke_a) / 2.0
        self._anim_cx = w_a / 2.0
        self._anim_cy = w_a / 2.0

        self._anim_base = self._build_anim_base(palette)
        self._live_photo = ImageTk.PhotoImage(
            self._anim_base.resize((size, size), Image.Resampling.LANCZOS)
        )

    def _build_anim_base(self, palette: ThemePalette) -> Image.Image:
        w_a = self.size * self._anim_scale
        base = Image.new("RGBA", (w_a, w_a), palette.bg_rgba)
        ImageDraw.Draw(base).ellipse(
            self._anim_box,
            fill=palette.circle_idle_rgba,
            outline=palette.track_rgba,
            width=self._anim_stroke,
        )
        return base

    def set_palette(self, palette: ThemePalette) -> None:
        if palette == self._palette:
            return
        self._palette = palette
        self._static_cache.clear()
        self._anim_base = self._build_anim_base(palette)

    def _render_static(self, hovered: bool, ring_hex: str) -> ImageTk.PhotoImage:
        key = (self._palette.is_dark, hovered, ring_hex)
        cached = self._static_cache.get(key)
        if cached is not None:
            return cached

        scale = 4
        w = self.size * scale
        pad = self._pad * scale
        stroke = self._stroke * scale
        fill_rgba = (
            self._palette.circle_hover_rgba if hovered else self._palette.circle_idle_rgba
        )
        img = Image.new("RGBA", (w, w), self._palette.bg_rgba)
        draw = ImageDraw.Draw(img)
        draw.ellipse(
            (pad, pad, w - pad, w - pad),
            fill=fill_rgba,
            outline=_hex_to_rgba(ring_hex),
            width=stroke,
        )
        photo = ImageTk.PhotoImage(img.resize((self.size, self.size), Image.Resampling.LANCZOS))
        self._static_cache[key] = photo
        return photo

    def get_static_photo(self, hovered: bool, ring_hex: str) -> ImageTk.PhotoImage:
        return self._render_static(hovered, ring_hex)

    def render_arc_frame(self, start_deg: float, span_deg: float, ring_hex: str) -> ImageTk.PhotoImage:
        """Render one anti-aliased progress/spinner arc frame with rounded end-caps."""
        im = self._anim_base.copy()
        draw = ImageDraw.Draw(im)
        rgba = _hex_to_rgba(ring_hex)

        clamped_span = max(0.0, min(360.0, span_deg))
        if clamped_span >= 359.5:
            draw.ellipse(self._anim_box, outline=rgba, width=self._anim_stroke)
        elif clamped_span > 0.5:
            end_deg = start_deg + clamped_span
            draw.arc(
                self._anim_box,
                start=start_deg,
                end=end_deg,
                fill=rgba,
                width=self._anim_stroke,
            )
            cap_r = self._anim_stroke / 2.0 - 0.5
            for deg in (start_deg, end_deg):
                rad = math.radians(deg)
                px = self._anim_cx + self._anim_mid_r * math.cos(rad)
                py = self._anim_cy + self._anim_mid_r * math.sin(rad)
                draw.ellipse(
                    (px - cap_r, py - cap_r, px + cap_r, py + cap_r),
                    fill=rgba,
                )

        resized = im.resize((self.size, self.size), Image.Resampling.LANCZOS)
        self._live_photo.paste(resized)
        return self._live_photo


class NetStatsApp:
    """System-themed speed test app with 60 FPS smooth anti-aliased ring."""

    AUTO_LABEL = "Auto (Active)"

    def __init__(self) -> None:
        enable_windows_dpi_awareness()

        self._palette = get_system_theme()
        self.root = tk.Tk()
        self.root.title(__app_name__)
        self.root.configure(bg=self._palette.bg)
        self.root.resizable(False, False)

        self._icon_photo: Optional[tk.PhotoImage] = None
        self._apply_window_icon()

        self._is_closing = False
        self._hidden_in_tray = False
        self._tray_enabled = False
        self._poll_after_id: Optional[str] = None
        self._cmd_queue: queue.SimpleQueue[str] = queue.SimpleQueue()

        self._selected_interface: Optional[str] = None
        self._active_iface_name: str = ""
        self._active_iface_kind: str = "Offline"
        self._iface_label_to_name: dict[str, Optional[str]] = {self.AUTO_LABEL: None}
        self._last_iface_signature: tuple[tuple[str, str], ...] = ()
        self._last_env_scan = 0.0
        self._last_rendered_state: Optional[SpeedTestState] = None
        self._circle_hovered = False

        self._anim_phase: str = "idle"
        self._anim_phase_start = time.monotonic()
        self._anim_progress = 0.0
        self._anim_mbps = 0.0
        self._anim_spin_deg = -90.0
        self._last_frame_ts = time.monotonic()
        self._settling_done = False

        self.tray_var = tk.BooleanVar(value=False)
        self.iface_var = tk.StringVar(value=self.AUTO_LABEL)
        self.badge_text_var = tk.StringVar(value="Detecting...")
        self.active_iface_var = tk.StringVar(value="Scanning...")

        self.dl_var = tk.StringVar(value="--")
        self.ul_var = tk.StringVar(value="--")
        self.ping_var = tk.StringVar(value="--")
        self.status_var = tk.StringVar(value="Press GO to test your internet speed")

        self.isp_var = tk.StringVar(value="Detecting ISP…")
        self.area_var = tk.StringVar(value="Detecting location…")
        self.node_var = tk.StringVar(value="Locating nearest server…")
        self.tray_hint_var = tk.StringVar(value="Closing window exits app")

        self._style = ttk.Style(self.root)
        try:
            self._style.theme_use("clam")
        except tk.TclError:
            pass

        self._ring_renderer = _SmoothRingRenderer(self._palette, size=204)
        self._build_ui()
        self._apply_theme(self._palette)

        self.speed_runner = SpeedTestRunner()
        self.tray = TrayManager(
            on_open_window=lambda: self._cmd_queue.put("open"),
            on_run_test=lambda: self._cmd_queue.put("start_test"),
            on_quit=lambda: self._cmd_queue.put("quit"),
        )

        self._refresh_interfaces()
        self._apply_state(self.speed_runner.state)
        self._center_window()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.root.bind("<Unmap>", self._on_window_unmap)

        threading.Thread(
            target=self._fetch_initial_meta_worker,
            name="NetStatsMetaInit",
            daemon=True,
        ).start()
        self._schedule_tick(_IDLE_POLL_MS)

    def _apply_window_icon(self) -> None:
        try:
            self._icon_photo = tk.PhotoImage(data=create_tk_png_bytes(32))
            self.root.iconphoto(True, self._icon_photo)
        except Exception:
            self._icon_photo = None

    def _build_ui(self) -> None:
        self._outer = tk.Frame(self.root, padx=22, pady=16)
        self._outer.pack(fill="both", expand=True)

        # 1. Header
        self._header = tk.Frame(self._outer)
        self._header.pack(fill="x", pady=(0, 8))

        self._title_box = tk.Frame(self._header)
        self._title_box.pack(side="left")

        self._title_label = tk.Label(
            self._title_box,
            text=__app_name__,
            font=("Segoe UI", 13, "bold"),
        )
        self._title_label.pack(side="left")

        self._iface_sub_label = tk.Label(
            self._title_box,
            textvariable=self.active_iface_var,
            font=("Segoe UI", 9),
            padx=8,
        )
        self._iface_sub_label.pack(side="left", pady=(2, 0))

        self._badge_frame = tk.Frame(self._header, highlightthickness=1, padx=9, pady=3)
        self._badge_frame.pack(side="right")

        self._badge_dot = tk.Label(self._badge_frame, text="●", font=("Segoe UI", 8))
        self._badge_dot.pack(side="left", padx=(0, 5))

        self._badge_label = tk.Label(
            self._badge_frame,
            textvariable=self.badge_text_var,
            font=("Segoe UI", 9, "bold"),
        )
        self._badge_label.pack(side="left")

        # 2. Big Round Anti-Aliased GO / Speed Ring
        self._hero = tk.Frame(self._outer)
        self._hero.pack(fill="x", pady=(4, 10))

        size = self._ring_renderer.size
        self.go_canvas = tk.Canvas(
            self._hero,
            width=size,
            height=size,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.go_canvas.pack()

        cx = size // 2
        self._ring_img_id = self.go_canvas.create_image(
            cx,
            cx,
            image=self._ring_renderer.get_static_photo(False, self._palette.primary_red),
        )
        self._go_main_text_id = self.go_canvas.create_text(
            cx, cx - 10, text="GO", font=("Segoe UI", 28, "bold")
        )
        self._go_sub_text_id = self.go_canvas.create_text(
            cx, cx + 24, text="PRESS TO TEST", font=("Segoe UI", 8, "bold")
        )

        self.go_canvas.bind("<Button-1>", self._on_go_clicked)
        self.go_canvas.bind("<Enter>", lambda _e: self._set_circle_hover(True))
        self.go_canvas.bind("<Leave>", lambda _e: self._set_circle_hover(False))

        # 3. Minimal Metrics Strip
        self._metrics = tk.Frame(self._outer, pady=4)
        self._metrics.pack(fill="x", pady=(0, 6))
        self._metrics.grid_columnconfigure(0, weight=1, uniform="m")
        self._metrics.grid_columnconfigure(1, weight=0)
        self._metrics.grid_columnconfigure(2, weight=1, uniform="m")
        self._metrics.grid_columnconfigure(3, weight=0)
        self._metrics.grid_columnconfigure(4, weight=1, uniform="m")

        self._metric_widgets: list[tuple[tk.Frame, tk.Label, str, tk.Frame, tk.Label, tk.Label]] = []
        self._metric_widgets.append(
            self._build_clean_metric(self._metrics, 0, "DOWNLOAD", "primary_red", self.dl_var, "Mbps")
        )
        self._div1 = tk.Frame(self._metrics, width=1)
        self._div1.grid(row=0, column=1, sticky="ns", pady=4)
        self._metric_widgets.append(
            self._build_clean_metric(self._metrics, 2, "UPLOAD", "ul_emerald", self.ul_var, "Mbps")
        )
        self._div2 = tk.Frame(self._metrics, width=1)
        self._div2.grid(row=0, column=3, sticky="ns", pady=4)
        self._metric_widgets.append(
            self._build_clean_metric(self._metrics, 4, "PING", "ping_indigo", self.ping_var, "ms")
        )

        self._status_label = tk.Label(self._outer, textvariable=self.status_var, font=("Segoe UI", 9))
        self._status_label.pack(fill="x", pady=(0, 12))

        # 4. Connection Card (ISP, Area, Nearest Node, Interface)
        self._info_card = tk.Frame(self._outer, highlightthickness=1, padx=12, pady=10)
        self._info_card.pack(fill="x", pady=(0, 10))
        self._info_card.grid_columnconfigure(1, weight=1)

        self._info_rows: list[tuple[tk.Label, tk.Label, str]] = []
        self._info_rows.append(self._build_info_row(self._info_card, 0, "ISP", self.isp_var, "text", bold=True))
        self._info_rows.append(self._build_info_row(self._info_card, 1, "Your Area", self.area_var, "muted"))
        self._info_rows.append(self._build_info_row(self._info_card, 2, "Nearest Node", self.node_var, "primary_red"))

        self._iface_key_label = tk.Label(
            self._info_card, text="Interface", font=("Segoe UI", 9), anchor="w"
        )
        self._iface_key_label.grid(row=3, column=0, sticky="w", padx=(0, 12), pady=(6, 0))

        self.iface_combo = ttk.Combobox(
            self._info_card,
            textvariable=self.iface_var,
            values=[self.AUTO_LABEL],
            state="readonly",
            style="App.TCombobox",
            font=("Segoe UI", 9),
            width=35,
        )
        self.iface_combo.grid(row=3, column=1, sticky="ew", pady=(6, 0))
        self.iface_combo.bind("<<ComboboxSelected>>", self._on_interface_selected)

        # 5. System Tray Toggle Footer
        self._footer = tk.Frame(self._outer)
        self._footer.pack(fill="x")

        self.tray_check = tk.Checkbutton(
            self._footer,
            text="Run & show speed in System Tray (Background)",
            variable=self.tray_var,
            command=self._on_tray_toggled,
            font=("Segoe UI", 10),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            anchor="w",
        )
        self.tray_check.pack(fill="x", anchor="w")

        self._tray_hint_label = tk.Label(
            self._footer,
            textvariable=self.tray_hint_var,
            font=("Segoe UI", 9),
            anchor="w",
            padx=22,
        )
        self._tray_hint_label.pack(fill="x", anchor="w")

    def _build_clean_metric(
        self,
        parent: tk.Frame,
        col: int,
        label: str,
        accent_attr: str,
        var: tk.StringVar,
        unit: str,
    ) -> tuple[tk.Frame, tk.Label, str, tk.Frame, tk.Label, tk.Label]:
        cell = tk.Frame(parent, padx=8)
        cell.grid(row=0, column=col, sticky="nsew")

        title_lbl = tk.Label(cell, text=label, font=("Segoe UI", 8, "bold"))
        title_lbl.pack()

        val_row = tk.Frame(cell)
        val_row.pack(pady=(2, 0))

        val_lbl = tk.Label(val_row, textvariable=var, font=("Segoe UI", 20, "bold"))
        val_lbl.pack(side="left")

        unit_lbl = tk.Label(val_row, text=f" {unit}", font=("Segoe UI", 9))
        unit_lbl.pack(side="left", anchor="s", pady=(0, 3))
        return cell, title_lbl, accent_attr, val_row, val_lbl, unit_lbl

    def _build_info_row(
        self,
        parent: tk.Frame,
        row: int,
        label: str,
        var: tk.StringVar,
        fg_attr: str,
        bold: bool = False,
    ) -> tuple[tk.Label, tk.Label, str]:
        k_lbl = tk.Label(parent, text=label, font=("Segoe UI", 9), anchor="w")
        k_lbl.grid(row=row, column=0, sticky="w", padx=(0, 12), pady=2)

        weight = ("Segoe UI", 9, "bold") if bold else ("Segoe UI", 9)
        v_lbl = tk.Label(parent, textvariable=var, font=weight, anchor="w")
        v_lbl.grid(row=row, column=1, sticky="w", pady=2)
        return k_lbl, v_lbl, fg_attr

    def _apply_theme(self, pal: ThemePalette) -> None:
        self._palette = pal
        self._ring_renderer.set_palette(pal)
        configure_windows_titlebar(self.root, pal.is_dark)

        self.root.configure(bg=pal.bg)
        for frame in (self._outer, self._header, self._title_box, self._hero, self._metrics, self._footer):
            frame.configure(bg=pal.bg)

        self._title_label.configure(fg=pal.text, bg=pal.bg)
        self._iface_sub_label.configure(fg=pal.muted, bg=pal.bg)
        self._badge_frame.configure(bg=pal.card_bg, highlightbackground=pal.card_border)
        self._badge_dot.configure(bg=pal.card_bg)
        self._badge_label.configure(fg=pal.text, bg=pal.card_bg)

        self.go_canvas.configure(bg=pal.bg)
        self.go_canvas.itemconfigure(self._go_main_text_id, fill=pal.text)
        self.go_canvas.itemconfigure(self._go_sub_text_id, fill=pal.muted)

        for cell, title_lbl, accent_attr, val_row, val_lbl, unit_lbl in self._metric_widgets:
            cell.configure(bg=pal.bg)
            title_lbl.configure(fg=getattr(pal, accent_attr), bg=pal.bg)
            val_row.configure(bg=pal.bg)
            val_lbl.configure(fg=pal.text, bg=pal.bg)
            unit_lbl.configure(fg=pal.muted, bg=pal.bg)

        self._div1.configure(bg=pal.card_border)
        self._div2.configure(bg=pal.card_border)
        self._status_label.configure(fg=pal.muted, bg=pal.bg)

        self._info_card.configure(bg=pal.card_bg, highlightbackground=pal.card_border)
        for k_lbl, v_lbl, fg_attr in self._info_rows:
            k_lbl.configure(fg=pal.muted, bg=pal.card_bg)
            v_lbl.configure(fg=getattr(pal, fg_attr), bg=pal.card_bg)
        self._iface_key_label.configure(fg=pal.muted, bg=pal.card_bg)

        self._style.configure(
            "App.TCombobox",
            fieldbackground=pal.ctrl_bg,
            background=pal.ctrl_bg,
            foreground=pal.text,
            arrowcolor=pal.muted,
            bordercolor=pal.card_border,
            lightcolor=pal.card_border,
            darkcolor=pal.card_border,
            padding=(8, 4),
        )
        self._style.map(
            "App.TCombobox",
            fieldbackground=[("readonly", pal.ctrl_bg)],
            background=[("readonly", pal.ctrl_bg), ("active", pal.ctrl_hover)],
            foreground=[("readonly", pal.text)],
            selectbackground=[("readonly", pal.ctrl_bg)],
            selectforeground=[("readonly", pal.text)],
        )
        self.root.option_add("*TCombobox*Listbox.background", pal.card_bg)
        self.root.option_add("*TCombobox*Listbox.foreground", pal.text)
        self.root.option_add("*TCombobox*Listbox.selectBackground", pal.primary_red_soft)
        self.root.option_add("*TCombobox*Listbox.selectForeground", pal.primary_red)
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 9))

        self.tray_check.configure(
            fg=pal.text,
            bg=pal.bg,
            activebackground=pal.bg,
            activeforeground=pal.text,
            selectcolor=pal.card_bg,
        )
        self._tray_hint_label.configure(fg=pal.muted, bg=pal.bg)

        self._update_badge_color()
        if hasattr(self, "speed_runner"):
            st = self.speed_runner.state
            if not st.is_running and not self._settling_done:
                self._draw_static_ring(st)

    def _center_window(self) -> None:
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), 460)
        h = self.root.winfo_reqheight()
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        x = max(0, (screen_w - w) // 2)
        y = max(0, (screen_h - h) // 4)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    def _set_circle_hover(self, hovered: bool) -> None:
        self._circle_hovered = hovered
        st = self.speed_runner.state
        if not st.is_running and not self._settling_done:
            self._draw_static_ring(st)

    def _fetch_initial_meta_worker(self) -> None:
        try:
            meta = fetch_network_metadata(timeout=5.0)
            self.speed_runner.set_initial_meta(meta)
        except Exception:
            self._cmd_queue.put("meta_offline")

    def _update_badge_color(self) -> None:
        pal = self._palette
        is_up = bool(self._active_iface_name) and "Offline" not in self._active_iface_kind
        if is_up:
            dot_color = {
                "Wi-Fi": pal.wifi_color,
                "Ethernet": pal.eth_color,
                "VPN": pal.warn_amber,
                "Virtual": pal.warn_amber,
            }.get(self._active_iface_kind, pal.muted)
        else:
            dot_color = pal.offline_red
        self._badge_dot.configure(fg=dot_color)

    def _refresh_interfaces(self) -> None:
        self._last_env_scan = time.monotonic()
        try:
            stats = psutil.net_if_stats() or {}
            addrs = psutil.net_if_addrs() or {}
        except Exception:
            stats, addrs = {}, {}

        route_ips = get_default_route_ips()
        interfaces: list[InterfaceInfo] = discover_interfaces(
            stats_map=stats,
            addrs_map=addrs,
            default_route_ips=route_ips,
        )
        by_name = {i.name: i for i in interfaces}

        if self._selected_interface is None:
            best = select_best_interface(interfaces)
            self._active_iface_name = best.name if best else ""
            self._active_iface_kind = best.kind if best else "Offline"
        else:
            self._active_iface_name = self._selected_interface
            found = by_name.get(self._selected_interface)
            if found is not None:
                self._active_iface_kind = found.kind
            else:
                guess, _ = classify_interface(self._selected_interface)
                self._active_iface_kind = f"{guess} (Offline)"

        sig = tuple((i.name, i.kind) for i in interfaces)
        if sig != self._last_iface_signature:
            self._last_iface_signature = sig
            mapping: dict[str, Optional[str]] = {self.AUTO_LABEL: None}
            labels = [self.AUTO_LABEL]
            for iface in interfaces:
                lbl = f"{iface.name} ({iface.kind})"
                mapping[lbl] = iface.name
                labels.append(lbl)
            self._iface_label_to_name = mapping
            self.iface_combo.configure(values=labels)

        if self._selected_interface is None:
            target_lbl = self.AUTO_LABEL
        else:
            target_lbl = next(
                (lbl for lbl, name in self._iface_label_to_name.items() if name == self._selected_interface),
                self.AUTO_LABEL,
            )
        if self.iface_var.get() != target_lbl:
            self.iface_var.set(target_lbl)

        is_up = bool(self._active_iface_name) and "Offline" not in self._active_iface_kind
        if is_up:
            self.badge_text_var.set(self._active_iface_kind)
            self.active_iface_var.set(_truncate(self._active_iface_name, 20))
        else:
            self.badge_text_var.set("Offline")
            self.active_iface_var.set("No active network")
        self._update_badge_color()

    def _render_meta(self, meta: Optional[NetworkMeta]) -> None:
        if meta is None:
            return
        isp_text = f"{meta.isp} ({meta.asn})" if meta.asn else meta.isp
        self.isp_var.set(_truncate(isp_text, 42))
        self.area_var.set(_truncate(meta.client_location, 42))
        if meta.server_code and meta.distance_km is not None:
            node_str = f"{meta.server_location} ({meta.server_code}) • ~{round(meta.distance_km)} km"
        elif meta.server_code:
            node_str = f"{meta.server_location} ({meta.server_code})"
        else:
            node_str = meta.server_location
        self.node_var.set(_truncate(node_str, 42))

    def _draw_static_ring(self, st: SpeedTestState) -> None:
        pal = self._palette
        if st.phase == "done":
            color = pal.ul_emerald
            main_txt, sub_txt = "GO", "TEST AGAIN"
        elif st.phase == "error":
            color = pal.offline_red
            main_txt, sub_txt = "RETRY", "TEST FAILED"
        else:
            color = pal.primary_red
            main_txt, sub_txt = "GO", "PRESS TO TEST"

        photo = self._ring_renderer.get_static_photo(self._circle_hovered, color)
        self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
        font_sz = 28 if len(main_txt) <= 3 else 20
        self.go_canvas.itemconfigure(
            self._go_main_text_id, text=main_txt, font=("Segoe UI", font_sz, "bold")
        )
        self.go_canvas.itemconfigure(self._go_sub_text_id, text=sub_txt)

    def _apply_state(self, st: SpeedTestState) -> None:
        if self._is_closing:
            return
        prev_phase = self._last_rendered_state.phase if self._last_rendered_state else None
        self._last_rendered_state = st
        self._render_meta(st.meta)

        if st.phase != prev_phase:
            self._anim_phase = st.phase
            self._anim_phase_start = time.monotonic()
            if st.phase in ("download", "upload"):
                self._anim_progress = 0.0
                self._anim_mbps = 0.0
            if st.phase == "done" and prev_phase == "upload":
                self._settling_done = True

        if not st.is_running:
            self.dl_var.set(format_mbps_value(st.download_mbps) if st.download_mbps is not None else "--")
            self.ul_var.set(format_mbps_value(st.upload_mbps) if st.upload_mbps is not None else "--")
        else:
            if st.download_mbps is not None and st.phase != "download":
                self.dl_var.set(format_mbps_value(st.download_mbps))
            if st.upload_mbps is not None and st.phase != "upload":
                self.ul_var.set(format_mbps_value(st.upload_mbps))
        self.ping_var.set(f"{round(st.ping_ms)}" if st.ping_ms is not None else "--")

        if st.phase == "idle":
            self._draw_static_ring(st)
            self.status_var.set("Press GO to test your internet speed")
        elif st.phase == "connecting":
            self.status_var.set("Finding nearest server & ISP…")
        elif st.phase == "ping":
            self.status_var.set("Measuring latency & jitter…")
        elif st.phase == "download":
            jitter_txt = f"  •  Jitter {st.jitter_ms:.1f} ms" if st.jitter_ms is not None else ""
            self.status_var.set(f"Testing download speed{jitter_txt}")
        elif st.phase == "upload":
            self.status_var.set("Testing upload speed…")
        elif st.phase == "done":
            if not self._settling_done:
                self._draw_static_ring(st)
            jitter_txt = f"Jitter {st.jitter_ms:.1f} ms  •  " if st.jitter_ms is not None else ""
            self.status_var.set(f"{jitter_txt}Test complete")
        elif st.phase == "cancelled":
            self._settling_done = False
            self._draw_static_ring(st)
            self.status_var.set("Test stopped — press GO to run again")
        elif st.phase == "error":
            self._settling_done = False
            self._draw_static_ring(st)
            self.status_var.set(_truncate(st.error_message or "Connection error", 46))

        if self._tray_enabled:
            self.tray.update(st, self._active_iface_name, self._active_iface_kind)

    def _step_fluid_animation(self, st: SpeedTestState, dt: float) -> None:
        """Advance smooth 60 FPS ring and interpolated speed digits."""
        if self._hidden_in_tray:
            return

        pal = self._palette
        now = time.monotonic()
        if st.phase in ("connecting", "ping"):
            self._anim_spin_deg = (self._anim_spin_deg + dt * 330.0) % 360.0
            color = pal.warn_amber if st.phase == "connecting" else pal.ping_indigo
            photo = self._ring_renderer.render_arc_frame(self._anim_spin_deg, 95.0, color)
            self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
            main_txt = "..." if st.phase == "connecting" else "PING"
            sub_txt = "CONNECTING" if st.phase == "connecting" else "LATENCY • STOP"
            self.go_canvas.itemconfigure(self._go_main_text_id, text=main_txt, font=("Segoe UI", 22, "bold"))
            self.go_canvas.itemconfigure(self._go_sub_text_id, text=sub_txt)
            return

        if st.phase in ("download", "upload"):
            dur = (
                SpeedTestRunner.DOWNLOAD_SECONDS
                if st.phase == "download"
                else SpeedTestRunner.UPLOAD_SECONDS
            )
            time_prog = min(0.995, max(0.0, (now - self._anim_phase_start) / dur))
            target_prog = max(time_prog, st.progress)
            alpha_p = 1.0 - math.exp(-dt * 14.0)
            self._anim_progress += (target_prog - self._anim_progress) * alpha_p

            alpha_m = 1.0 - math.exp(-dt * 10.0)
            self._anim_mbps += (st.live_mbps - self._anim_mbps) * alpha_m
            smooth_val = format_mbps_value(self._anim_mbps)

            if st.phase == "download":
                color = pal.primary_red
                sub_txt = "↓ DOWNLOAD • STOP"
                self.dl_var.set(smooth_val)
            else:
                color = pal.ul_emerald
                sub_txt = "↑ UPLOAD • STOP"
                self.ul_var.set(smooth_val)

            span = max(4.0, self._anim_progress * 360.0)
            photo = self._ring_renderer.render_arc_frame(-90.0, span, color)
            self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
            self.go_canvas.itemconfigure(self._go_main_text_id, text=smooth_val, font=("Segoe UI", 24, "bold"))
            self.go_canvas.itemconfigure(self._go_sub_text_id, text=sub_txt)
            return

        if self._settling_done and st.phase == "done":
            alpha_p = 1.0 - math.exp(-dt * 18.0)
            self._anim_progress += (1.0 - self._anim_progress) * alpha_p
            if self._anim_progress >= 0.992:
                self._settling_done = False
                self._draw_static_ring(st)
            else:
                photo = self._ring_renderer.render_arc_frame(-90.0, self._anim_progress * 360.0, pal.ul_emerald)
                self.go_canvas.itemconfigure(self._ring_img_id, image=photo)

    # --- UI Poll Loop & Events ---

    def _schedule_tick(self, delay_ms: int) -> None:
        if self._is_closing:
            return
        try:
            self._poll_after_id = self.root.after(delay_ms, self._poll_ui_tick)
        except tk.TclError:
            self._poll_after_id = None

    def _poll_ui_tick(self) -> None:
        self._poll_after_id = None
        if self._is_closing:
            return

        now = time.monotonic()
        dt = min(0.1, max(0.004, now - self._last_frame_ts))
        self._last_frame_ts = now

        while True:
            try:
                cmd = self._cmd_queue.get_nowait()
            except queue.Empty:
                break
            if cmd == "open":
                self.show_window()
            elif cmd == "start_test":
                self.speed_runner.start()
            elif cmd == "meta_offline":
                if self.speed_runner.state.meta is None:
                    self.isp_var.set("Unavailable (Check connection)")
                    self.area_var.set("--")
                    self.node_var.set("--")
            elif cmd == "quit":
                self.quit_app()
                return

        if (now - self._last_env_scan) >= _IFACE_SCAN_SECONDS:
            self._refresh_interfaces()
            new_palette = get_system_theme()
            if new_palette != self._palette:
                self._apply_theme(new_palette)

        st = self.speed_runner.state
        if st != self._last_rendered_state:
            self._apply_state(st)

        if st.is_running or self._settling_done:
            self._step_fluid_animation(st, dt)
            self._schedule_tick(_ANIM_FRAME_MS)
        else:
            self._schedule_tick(_IDLE_POLL_MS)

    def _on_go_clicked(self, _event: Optional[tk.Event] = None) -> None:
        if self.speed_runner.state.is_running:
            self._settling_done = False
            self.speed_runner.cancel(wait_timeout=0.05)
        else:
            self._settling_done = False
            self.speed_runner.start()

        st = self.speed_runner.state
        self._apply_state(st)
        if st.is_running and self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None
            self._last_frame_ts = time.monotonic()
            self._schedule_tick(_ANIM_FRAME_MS)

    def _on_interface_selected(self, _event: tk.Event) -> None:
        chosen = self.iface_var.get()
        self._selected_interface = self._iface_label_to_name.get(chosen)
        self._refresh_interfaces()
        self.root.focus_set()

    def _on_tray_toggled(self) -> None:
        enabled = bool(self.tray_var.get())
        self._tray_enabled = enabled
        if enabled:
            self.tray_hint_var.set("Closing or minimizing keeps running in tray")
            self.tray.start(
                self.speed_runner.state,
                self._active_iface_name,
                self._active_iface_kind,
            )
        else:
            self.tray_hint_var.set("Closing window exits app")
            self.tray.stop()

    def _on_close_window(self) -> None:
        if self._tray_enabled:
            self.hide_to_tray()
        else:
            self.quit_app()

    def _on_window_unmap(self, event: tk.Event) -> None:
        if (
            event.widget is self.root
            and not self._is_closing
            and not self._hidden_in_tray
            and self._tray_enabled
        ):
            try:
                if self.root.state() == "iconic":
                    self.root.after(10, self._hide_if_iconic)
            except tk.TclError:
                pass

    def _hide_if_iconic(self) -> None:
        if self._is_closing or self._hidden_in_tray or not self._tray_enabled:
            return
        try:
            if self.root.state() == "iconic":
                self.hide_to_tray()
        except tk.TclError:
            pass

    def hide_to_tray(self) -> None:
        if self._is_closing or not self._tray_enabled:
            return
        self._hidden_in_tray = True
        try:
            self.root.withdraw()
        except tk.TclError:
            pass

    def show_window(self) -> None:
        if self._is_closing:
            return
        self._hidden_in_tray = False
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            return
        new_palette = get_system_theme()
        if new_palette != self._palette:
            self._apply_theme(new_palette)
        self._refresh_interfaces()
        self._apply_state(self.speed_runner.state)

    def quit_app(self) -> None:
        if self._is_closing:
            return
        self._is_closing = True
        self._tray_enabled = False

        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except tk.TclError:
                pass
            self._poll_after_id = None

        self.speed_runner.cancel(wait_timeout=1.0)
        self.tray.stop()
        try:
            self.root.quit()
        except tk.TclError:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self) -> None:
        try:
            self.root.mainloop()
        finally:
            self.quit_app()


def main() -> None:
    app = NetStatsApp()
    app.run()
