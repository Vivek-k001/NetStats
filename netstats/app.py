"""Original organized desktop network instrument UI for NetStats."""

from __future__ import annotations

import math
import queue
import threading
import time
import tkinter as tk
from tkinter import ttk
from typing import Optional

from PIL import Image, ImageDraw, ImageTk
import psutil

from . import __app_name__
from .icon import create_tk_png_bytes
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
    ThemePalette,
    configure_windows_titlebar,
    enable_windows_dpi_awareness,
    get_system_theme,
    get_ui_fonts,
)
from .tray import TrayManager, is_tray_supported


_IDLE_POLL_MS = 200
_ANIM_FRAME_MS = 16
_IFACE_SCAN_SECONDS = 2.0


def _hex_to_rgba(hex_color: str) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), 255)


def _truncate(text: str, max_len: int = 34) -> str:
    return text if len(text) <= max_len else f"{text[:max_len - 1]}…"


class _SmoothRingRenderer:
    """Supersampled Pillow circle/arc renderer with rounded caps and zero jagged edges."""

    def __init__(self, palette: ThemePalette, size: int = 168) -> None:
        self.size = size
        self._pad = 10
        self._stroke = 6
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
        base = Image.new("RGBA", (w_a, w_a), palette.card_bg_rgba if hasattr(palette, "card_bg_rgba") else _hex_to_rgba(palette.card_bg))
        ImageDraw.Draw(base).ellipse(
            self._anim_box,
            fill=palette.bg_rgba,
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
            self._palette.circle_hover_rgba if hovered else self._palette.bg_rgba
        )
        img = Image.new("RGBA", (w, w), _hex_to_rgba(self._palette.card_bg))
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
    """Original organized desktop speed-test instrument with live throughput chart."""

    AUTO_LABEL = "Auto (Active)"

    def __init__(self) -> None:
        enable_windows_dpi_awareness()

        self._palette = get_system_theme()
        self.root = tk.Tk()
        self.root.title(__app_name__)
        self.root.configure(bg=self._palette.bg)
        self.root.resizable(False, False)
        self._sans_font, self._mono_font = get_ui_fonts(self.root)

        self._window_icon: Optional[tk.PhotoImage] = None
        self._header_logo: Optional[tk.PhotoImage] = None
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
        self._last_chart_sig: tuple[str, int, int] = ("idle", 0, 0)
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
        self.header_iface_var = tk.StringVar(value="Detecting interface…")
        self.status_var = tk.StringVar(value="Ready — click Start to measure speed")

        self.dl_var = tk.StringVar(value="--")
        self.ul_var = tk.StringVar(value="--")
        self.ping_var = tk.StringVar(value="--")
        self.dl_peak_var = tk.StringVar(value="Peak --")
        self.ul_peak_var = tk.StringVar(value="Peak --")
        self.jitter_var = tk.StringVar(value="Jitter --")

        self.isp_var = tk.StringVar(value="Detecting…")
        self.asn_var = tk.StringVar(value="")
        self.area_var = tk.StringVar(value="Detecting…")
        self.node_var = tk.StringVar(value="Locating…")
        self.tray_hint_var = tk.StringVar(value="Closing window exits app")
        self.copy_btn_var = tk.StringVar(value="Copy Result")

        self._style = ttk.Style(self.root)
        try:
            self._style.theme_use("clam")
        except tk.TclError:
            pass

        self._ring_renderer = _SmoothRingRenderer(self._palette, size=168)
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
            self._window_icon = tk.PhotoImage(data=create_tk_png_bytes(32))
            self._header_logo = tk.PhotoImage(data=create_tk_png_bytes(22))
            self.root.iconphoto(True, self._window_icon)
        except Exception:
            self._window_icon = None
            self._header_logo = None

    def _build_ui(self) -> None:
        self._outer = tk.Frame(self.root, padx=20, pady=16)
        self._outer.pack(fill="both", expand=True)

        # 1. Clean Top Header Bar (Logo + Name + Status + Interface Selector)
        self._header = tk.Frame(self._outer)
        self._header.pack(fill="x", pady=(0, 12))

        self._header_left = tk.Frame(self._header)
        self._header_left.pack(side="left")

        if self._header_logo is not None:
            self._logo_lbl = tk.Label(self._header_left, image=self._header_logo)
            self._logo_lbl.pack(side="left", padx=(0, 8))
        else:
            self._logo_lbl = None

        self._title_lbl = tk.Label(
            self._header_left, text=__app_name__, font=(self._sans_font, 13, "bold")
        )
        self._title_lbl.pack(side="left")

        self._badge_dot = tk.Label(self._header_left, text="●", font=(self._sans_font, 8))
        self._badge_dot.pack(side="left", padx=(10, 4))

        self._header_iface_lbl = tk.Label(
            self._header_left, textvariable=self.header_iface_var, font=(self._sans_font, 9)
        )
        self._header_iface_lbl.pack(side="left")

        self.iface_combo = ttk.Combobox(
            self._header,
            textvariable=self.iface_var,
            values=[self.AUTO_LABEL],
            state="readonly",
            style="App.TCombobox",
            font=(self._sans_font, 9),
            width=22,
        )
        self.iface_combo.pack(side="right")
        self.iface_combo.bind("<<ComboboxSelected>>", self._on_interface_selected)

        # 2. Primary Instrument Panel (Left: Run Dial + Steps | Right: Readouts + Live Chart)
        self._stage = tk.Frame(self._outer, highlightthickness=1, padx=16, pady=16)
        self._stage.pack(fill="x", pady=(0, 12))
        self._stage.grid_columnconfigure(0, weight=0)
        self._stage.grid_columnconfigure(1, weight=1)

        # Left column inside stage
        self._dial_col = tk.Frame(self._stage)
        self._dial_col.grid(row=0, column=0, sticky="ns", padx=(0, 18))

        size = self._ring_renderer.size
        self.go_canvas = tk.Canvas(
            self._dial_col,
            width=size,
            height=size,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.go_canvas.pack(pady=(2, 10))

        cx = size // 2
        self._ring_img_id = self.go_canvas.create_image(
            cx,
            cx,
            image=self._ring_renderer.get_static_photo(False, self._palette.primary_red),
        )
        self._go_main_text_id = self.go_canvas.create_text(
            cx, cx - 8, text="Start", font=(self._sans_font, 22, "bold")
        )
        self._go_sub_text_id = self.go_canvas.create_text(
            cx, cx + 22, text="Run speed test", font=(self._sans_font, 8)
        )

        self.go_canvas.bind("<Button-1>", self._on_go_clicked)
        self.go_canvas.bind("<Enter>", lambda _e: self._set_circle_hover(True))
        self.go_canvas.bind("<Leave>", lambda _e: self._set_circle_hover(False))

        # 3-Step Phase Indicator below dial
        self._steps_row = tk.Frame(self._dial_col)
        self._steps_row.pack(fill="x")
        self._step_labels: dict[str, tk.Label] = {}
        for idx, (key, title) in enumerate((("ping", "Ping"), ("download", "Down"), ("upload", "Up"))):
            if idx > 0:
                sep = tk.Label(self._steps_row, text="›", font=(self._sans_font, 9))
                sep.pack(side="left", padx=4)
                self._step_labels[f"_sep_{idx}"] = sep
            lbl = tk.Label(self._steps_row, text=title, font=(self._sans_font, 9))
            lbl.pack(side="left")
            self._step_labels[key] = lbl

        self._status_lbl = tk.Label(
            self._dial_col,
            textvariable=self.status_var,
            font=(self._sans_font, 8),
            anchor="w",
            wraplength=172,
            justify="left",
        )
        self._status_lbl.pack(fill="x", pady=(6, 0))

        # Right column inside stage: Structured Metrics + Live Waveform Chart
        self._data_col = tk.Frame(self._stage)
        self._data_col.grid(row=0, column=1, sticky="nsew")
        self._data_col.grid_columnconfigure(0, weight=1)

        self._metric_rows_ui: list[tuple[tk.Frame, tk.Frame, tk.Label, str, tk.Label, tk.Label, tk.Label, tk.Label, tk.Frame]] = []
        self._metric_divs: list[tk.Frame] = []

        self._metric_rows_ui.append(
            self._build_telemetry_row(self._data_col, 0, "Download", "primary_red", self.dl_var, "Mbps", self.dl_peak_var)
        )
        div_a = tk.Frame(self._data_col, height=1)
        div_a.grid(row=1, column=0, sticky="ew", pady=6)
        self._metric_divs.append(div_a)

        self._metric_rows_ui.append(
            self._build_telemetry_row(self._data_col, 2, "Upload", "ul_emerald", self.ul_var, "Mbps", self.ul_peak_var)
        )
        div_b = tk.Frame(self._data_col, height=1)
        div_b.grid(row=3, column=0, sticky="ew", pady=6)
        self._metric_divs.append(div_b)

        self._metric_rows_ui.append(
            self._build_telemetry_row(self._data_col, 4, "Latency", "ping_indigo", self.ping_var, "ms", self.jitter_var)
        )

        # Live Throughput Waveform Canvas
        self._chart_box = tk.Frame(self._data_col, highlightthickness=1, padx=8, pady=6)
        self._chart_box.grid(row=5, column=0, sticky="nsew", pady=(10, 0))

        self._chart_header = tk.Frame(self._chart_box)
        self._chart_header.pack(fill="x", pady=(0, 4))
        self._chart_header.grid_columnconfigure(0, weight=1)

        self._chart_title_lbl = tk.Label(
            self._chart_header, text="Live throughput", font=(self._sans_font, 8), anchor="w"
        )
        self._chart_title_lbl.grid(row=0, column=0, sticky="w")

        self._chart_scale_var = tk.StringVar(value="")
        self._chart_scale_lbl = tk.Label(
            self._chart_header, textvariable=self._chart_scale_var, font=(self._mono_font, 8), anchor="e"
        )
        self._chart_scale_lbl.grid(row=0, column=1, sticky="e")

        self.chart_canvas = tk.Canvas(
            self._chart_box, width=340, height=80, highlightthickness=0, bd=0
        )
        self.chart_canvas.pack(fill="x")
        self.chart_canvas.bind(
            "<Configure>", lambda _e: self._draw_chart(self.speed_runner.state, force=True)
        )

        # 3. Organized 3-Column Network Route Strip (ISP | Location | Test Node)
        self._route_bar = tk.Frame(self._outer, highlightthickness=1, padx=14, pady=10)
        self._route_bar.pack(fill="x", pady=(0, 10))
        self._route_bar.grid_columnconfigure(0, weight=5, uniform="route")
        self._route_bar.grid_columnconfigure(1, weight=0)
        self._route_bar.grid_columnconfigure(2, weight=4, uniform="route")
        self._route_bar.grid_columnconfigure(3, weight=0)
        self._route_bar.grid_columnconfigure(4, weight=4, uniform="route")

        self._route_cells: list[tuple[tk.Frame, tk.Label, tk.Label, str, Optional[tk.Label]]] = []
        self._route_cells.append(self._build_route_cell(self._route_bar, 0, "ISP", self.isp_var, "text", self.asn_var))
        self._r_div1 = tk.Frame(self._route_bar, width=1)
        self._r_div1.grid(row=0, column=1, sticky="ns", padx=10)
        self._route_cells.append(self._build_route_cell(self._route_bar, 2, "Location", self.area_var, "text", None))
        self._r_div2 = tk.Frame(self._route_bar, width=1)
        self._r_div2.grid(row=0, column=3, sticky="ns", padx=10)
        self._route_cells.append(self._build_route_cell(self._route_bar, 4, "Test node", self.node_var, "primary_red", None))

        # 4. Quiet Footer (System Tray Toggle + Copy Result)
        self._footer = tk.Frame(self._outer)
        self._footer.pack(fill="x")

        self._tray_col = tk.Frame(self._footer)
        self._tray_col.pack(side="left", fill="x", expand=True)

        self.tray_check = tk.Checkbutton(
            self._tray_col,
            text="Run & show speed in System Tray (Background)",
            variable=self.tray_var,
            command=self._on_tray_toggled,
            font=(self._sans_font, 9),
            highlightthickness=0,
            bd=0,
            cursor="hand2",
            anchor="w",
        )
        self.tray_check.pack(fill="x", anchor="w")

        self._tray_hint_lbl = tk.Label(
            self._tray_col,
            textvariable=self.tray_hint_var,
            font=(self._sans_font, 8),
            anchor="w",
            padx=20,
        )
        self._tray_hint_lbl.pack(fill="x", anchor="w")

        self._copy_btn = tk.Button(
            self._footer,
            textvariable=self.copy_btn_var,
            command=self._copy_results,
            font=(self._sans_font, 9),
            relief="flat",
            bd=0,
            padx=12,
            pady=5,
            cursor="hand2",
            state="disabled",
        )
        self._copy_btn.pack(side="right", anchor="center")

    def _build_telemetry_row(
        self,
        parent: tk.Frame,
        row: int,
        label: str,
        accent_attr: str,
        val_var: tk.StringVar,
        unit: str,
        sub_var: tk.StringVar,
    ) -> tuple[tk.Frame, tk.Frame, tk.Label, str, tk.Label, tk.Label, tk.Label, tk.Label, tk.Frame]:
        frame = tk.Frame(parent)
        frame.grid(row=row, column=0, sticky="ew")
        frame.grid_columnconfigure(1, weight=1)

        left = tk.Frame(frame)
        left.grid(row=0, column=0, sticky="w")

        dot = tk.Label(left, text="●", font=(self._sans_font, 8))
        dot.pack(side="left", padx=(0, 6))

        name_lbl = tk.Label(left, text=label, font=(self._sans_font, 10))
        name_lbl.pack(side="left")

        sub_lbl = tk.Label(frame, textvariable=sub_var, font=(self._sans_font, 8))
        sub_lbl.grid(row=1, column=0, sticky="w", padx=(14, 0))

        right = tk.Frame(frame)
        right.grid(row=0, column=1, rowspan=2, sticky="e")

        val_lbl = tk.Label(right, textvariable=val_var, font=(self._mono_font, 19, "bold"), anchor="e")
        val_lbl.pack(side="left")

        unit_lbl = tk.Label(right, text=f" {unit}", font=(self._sans_font, 9), anchor="s")
        unit_lbl.pack(side="left", anchor="s", pady=(0, 3))

        return frame, left, dot, accent_attr, name_lbl, sub_lbl, val_lbl, unit_lbl, right

    def _build_route_cell(
        self,
        parent: tk.Frame,
        col: int,
        title: str,
        val_var: tk.StringVar,
        fg_attr: str,
        sub_var: Optional[tk.StringVar],
    ) -> tuple[tk.Frame, tk.Label, tk.Label, str, Optional[tk.Label]]:
        cell = tk.Frame(parent)
        cell.grid(row=0, column=col, sticky="nsew")

        title_lbl = tk.Label(cell, text=title, font=(self._sans_font, 8), anchor="w")
        title_lbl.pack(fill="x")

        val_lbl = tk.Label(
            cell,
            textvariable=val_var,
            font=(self._sans_font, 9, "bold"),
            anchor="w",
            wraplength=185,
            justify="left",
        )
        val_lbl.pack(fill="x", pady=(2, 0))

        sub_lbl: Optional[tk.Label] = None
        if sub_var is not None:
            sub_lbl = tk.Label(cell, textvariable=sub_var, font=(self._mono_font, 8), anchor="w")
            sub_lbl.pack(fill="x")

        return cell, title_lbl, val_lbl, fg_attr, sub_lbl

    def _apply_theme(self, pal: ThemePalette) -> None:
        self._palette = pal
        self._ring_renderer.set_palette(pal)
        configure_windows_titlebar(self.root, pal.is_dark)

        self.root.configure(bg=pal.bg)
        for f in (self._outer, self._header, self._header_left, self._footer, self._tray_col):
            f.configure(bg=pal.bg)

        if self._logo_lbl is not None:
            self._logo_lbl.configure(bg=pal.bg)
        self._title_lbl.configure(fg=pal.text, bg=pal.bg)
        self._badge_dot.configure(bg=pal.bg)
        self._header_iface_lbl.configure(fg=pal.muted, bg=pal.bg)

        self._stage.configure(bg=pal.card_bg, highlightbackground=pal.card_border)
        for f in (self._dial_col, self._steps_row, self._data_col, self._chart_header):
            f.configure(bg=pal.card_bg)

        self.go_canvas.configure(bg=pal.card_bg)
        self.go_canvas.itemconfigure(self._go_main_text_id, fill=pal.text)
        self.go_canvas.itemconfigure(self._go_sub_text_id, fill=pal.muted)
        self._status_lbl.configure(fg=pal.muted, bg=pal.card_bg)

        for key, lbl in self._step_labels.items():
            lbl.configure(bg=pal.card_bg, fg=pal.dim if key.startswith("_sep_") else pal.muted)

        for item in self._metric_rows_ui:
            frame, left, dot, accent_attr, name_lbl, sub_lbl, val_lbl, unit_lbl, right = item  # type: ignore[misc]
            frame.configure(bg=pal.card_bg)
            left.configure(bg=pal.card_bg)
            right.configure(bg=pal.card_bg)
            dot.configure(fg=getattr(pal, accent_attr), bg=pal.card_bg)
            name_lbl.configure(fg=pal.text, bg=pal.card_bg)
            sub_lbl.configure(fg=pal.muted, bg=pal.card_bg)
            val_lbl.configure(fg=pal.text, bg=pal.card_bg)
            unit_lbl.configure(fg=pal.muted, bg=pal.card_bg)

        for div in self._metric_divs:
            div.configure(bg=pal.card_border)

        self._chart_box.configure(bg=pal.bg, highlightbackground=pal.card_border)
        self._chart_header.configure(bg=pal.bg)
        self._chart_title_lbl.configure(fg=pal.muted, bg=pal.bg)
        self._chart_scale_lbl.configure(fg=pal.dim, bg=pal.bg)
        self.chart_canvas.configure(bg=pal.bg)

        self._route_bar.configure(bg=pal.card_bg, highlightbackground=pal.card_border)
        self._r_div1.configure(bg=pal.card_border)
        self._r_div2.configure(bg=pal.card_border)
        for cell, title_lbl, val_lbl, fg_attr, sub_lbl in self._route_cells:
            cell.configure(bg=pal.card_bg)
            title_lbl.configure(fg=pal.muted, bg=pal.card_bg)
            val_lbl.configure(fg=getattr(pal, fg_attr), bg=pal.card_bg)
            if sub_lbl is not None:
                sub_lbl.configure(fg=pal.dim, bg=pal.card_bg)

        self._style.configure(
            "App.TCombobox",
            fieldbackground=pal.card_bg,
            background=pal.card_bg,
            foreground=pal.text,
            arrowcolor=pal.muted,
            bordercolor=pal.card_border,
            lightcolor=pal.card_border,
            darkcolor=pal.card_border,
            padding=(8, 4),
        )
        self._style.map(
            "App.TCombobox",
            fieldbackground=[("readonly", pal.card_bg)],
            background=[("readonly", pal.card_bg), ("active", pal.ctrl_hover)],
            foreground=[("readonly", pal.text)],
            selectbackground=[("readonly", pal.card_bg)],
            selectforeground=[("readonly", pal.text)],
        )
        self.root.option_add("*TCombobox*Listbox.background", pal.card_bg)
        self.root.option_add("*TCombobox*Listbox.foreground", pal.text)
        self.root.option_add("*TCombobox*Listbox.selectBackground", pal.primary_red_soft)
        self.root.option_add("*TCombobox*Listbox.selectForeground", pal.primary_red)
        self.root.option_add("*TCombobox*Listbox.font", (self._sans_font, 9))

        self.tray_check.configure(
            fg=pal.text,
            bg=pal.bg,
            activebackground=pal.bg,
            activeforeground=pal.text,
            selectcolor=pal.card_bg,
        )
        self._tray_hint_lbl.configure(fg=pal.muted, bg=pal.bg)
        self._copy_btn.configure(
            fg=pal.text,
            bg=pal.card_bg,
            activebackground=pal.ctrl_hover,
            activeforeground=pal.text,
            disabledforeground=pal.dim,
            highlightbackground=pal.card_bg,
        )

        self._update_badge_color()
        if hasattr(self, "speed_runner"):
            st = self.speed_runner.state
            self._update_step_labels(st.phase)
            self._draw_chart(st, force=True)
            if not st.is_running and not self._settling_done:
                self._draw_static_ring(st)

    def _center_window(self) -> None:
        self.root.minsize(640, 0)
        self.root.update_idletasks()
        w = max(self.root.winfo_reqwidth(), 640)
        h = self.root.winfo_reqheight()
        x = max(0, (self.root.winfo_screenwidth() - w) // 2)
        y = max(0, (self.root.winfo_screenheight() - h) // 3)
        self.root.geometry(f"+{x}+{y}")

    def _set_circle_hover(self, hovered: bool) -> None:
        self._circle_hovered = hovered
        st = self.speed_runner.state
        if not st.is_running and not self._settling_done:
            self._draw_static_ring(st)

    def _fetch_initial_meta_worker(self) -> None:
        try:
            meta = fetch_network_metadata(timeout=6.0)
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
            self.header_iface_var.set(f"{self._active_iface_kind} • {_truncate(self._active_iface_name, 18)}")
        else:
            self.header_iface_var.set("Offline")
        self._update_badge_color()

    def _render_meta(self, meta: Optional[NetworkMeta]) -> None:
        if meta is None:
            return
        self.isp_var.set(_truncate(meta.isp, 38))
        self.asn_var.set(meta.asn)
        self.area_var.set(_truncate(meta.client_location, 38))
        if meta.server_code and meta.distance_km is not None:
            node_str = f"{meta.server_location} ({meta.server_code}) • ~{round(meta.distance_km)} km"
        elif meta.server_code:
            node_str = f"{meta.server_location} ({meta.server_code})"
        else:
            node_str = meta.server_location
        self.node_var.set(_truncate(node_str, 38))

    def _update_step_labels(self, phase: str) -> None:
        pal = self._palette
        order = ("ping", "download", "upload")
        colors = {"ping": pal.ping_indigo, "download": pal.primary_red, "upload": pal.ul_emerald}
        names = {"ping": "Ping", "download": "Down", "upload": "Up"}

        active_idx = order.index(phase) if phase in order else (-1 if phase != "done" else 3)
        for idx, key in enumerate(order):
            lbl = self._step_labels[key]
            if phase == "done" or (active_idx > idx):
                lbl.configure(text=names[key], fg=pal.ul_emerald, font=(self._sans_font, 9, "bold"))
            elif active_idx == idx:
                lbl.configure(text=names[key], fg=colors[key], font=(self._sans_font, 9, "bold"))
            else:
                lbl.configure(text=names[key], fg=pal.muted, font=(self._sans_font, 9))

    def _draw_static_ring(self, st: SpeedTestState) -> None:
        pal = self._palette
        if st.phase == "done":
            color = pal.ul_emerald
            self._go_text_for_done()
            photo = self._ring_renderer.get_static_photo(self._circle_hovered, color)
            self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
            return
        elif st.phase == "error":
            color = pal.offline_red
            main_txt, sub_txt = "Retry", "Test failed"
        else:
            color = pal.primary_red
            main_txt, sub_txt = "Start", "Run speed test"

        photo = self._ring_renderer.get_static_photo(self._circle_hovered, color)
        self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
        self.go_canvas.itemconfigure(
            self._go_main_text_id, text=main_txt, font=(self._sans_font, 21, "bold")
        )
        self.go_canvas.itemconfigure(self._go_sub_text_id, text=sub_txt)

    def _draw_chart(self, st: SpeedTestState, force: bool = False) -> None:
        sig = (st.phase, len(st.download_history), len(st.upload_history))
        if not force and sig == self._last_chart_sig:
            return
        self._last_chart_sig = sig

        c = self.chart_canvas
        c.delete("all")
        w = max(280, int(c.winfo_width() or 300))
        h = max(72, int(c.winfo_height() or 78))
        pal = self._palette

        pad_y = 8
        plot_h = h - pad_y * 2

        # Quiet 3-line baseline grid
        for frac in (0.0, 0.5, 1.0):
            y = pad_y + plot_h * frac
            c.create_line(0, y, w, y, fill=pal.card_border, width=1)

        dl_hist = st.download_history
        ul_hist = st.upload_history
        if not dl_hist and not ul_hist:
            self._chart_scale_var.set("")
            c.create_text(
                w // 2,
                h // 2,
                text="Throughput curve appears during test",
                fill=pal.dim,
                font=(self._sans_font, 8),
            )
            return

        # Split X-axis cleanly: left 55% Download, right 45% Upload
        split_x = int(w * 0.55)
        c.create_line(split_x, pad_y, split_x, h - pad_y, fill=pal.card_border, dash=(3, 3))

        # Scale Download & Upload gracefully to visible height with sensible headroom
        dl_max = max(dl_hist) if dl_hist else 0.0
        ul_max = max(ul_hist) if ul_hist else 0.0
        dl_ceil = max(10.0, dl_max * 1.15)
        ul_ceil = max(5.0, ul_max * 1.15)

        if st.phase == "upload" and ul_hist:
            self._chart_scale_var.set(f"Up max {ul_ceil:.0f} Mbps")
        elif st.phase == "done" and ul_hist:
            self._chart_scale_var.set(f"Down {dl_ceil:.0f} / Up {ul_ceil:.0f} Mbps")
        else:
            self._chart_scale_var.set(f"Down max {dl_ceil:.0f} Mbps")

        def _plot_series(vals: tuple[float, ...], x0: float, x1: float, ceil: float, color: str) -> None:
            if not vals:
                return
            if len(vals) == 1:
                y = pad_y + plot_h * (1.0 - min(1.0, vals[0] / ceil))
                c.create_line(x0, y, x0 + 8, y, fill=color, width=2)
                return
            span = max(1.0, x1 - x0)
            step = span / max(1, len(vals) - 1)
            coords: list[float] = []
            for idx, val in enumerate(vals):
                px = x0 + idx * step
                py = pad_y + plot_h * (1.0 - min(1.0, max(0.0, val) / ceil))
                coords.extend((px, py))
            c.create_line(*coords, fill=color, width=2, smooth=True)
            # Highlight latest sample dot while running
            c.create_oval(coords[-2] - 3, coords[-1] - 3, coords[-2] + 3, coords[-1] + 3, fill=color, outline="")

        _plot_series(dl_hist, 4, split_x - 6, dl_ceil, pal.primary_red)
        _plot_series(ul_hist, split_x + 6, w - 4, ul_ceil, pal.ul_emerald)

    def _apply_state(self, st: SpeedTestState) -> None:
        if self._is_closing:
            return
        prev_phase = self._last_rendered_state.phase if self._last_rendered_state else None
        self._last_rendered_state = st
        self._render_meta(st.meta)
        self._update_step_labels(st.phase)
        self._draw_chart(st)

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

        self.dl_peak_var.set(
            f"Peak {format_mbps_value(st.peak_download_mbps)} Mbps"
            if st.peak_download_mbps is not None
            else "Peak --"
        )
        self.ul_peak_var.set(
            f"Peak {format_mbps_value(st.peak_upload_mbps)} Mbps"
            if st.peak_upload_mbps is not None
            else "Peak --"
        )
        self.ping_var.set(f"{round(st.ping_ms)}" if st.ping_ms is not None else "--")
        self.jitter_var.set(f"Jitter {st.jitter_ms:.1f} ms" if st.jitter_ms is not None else "Jitter --")

        if st.phase == "idle":
            self._draw_static_ring(st)
            self.status_var.set("Ready — click Start to measure speed")
            self._copy_btn.configure(state="disabled")
        elif st.phase == "connecting":
            self.status_var.set("Connecting to test server…")
            self._copy_btn.configure(state="disabled")
        elif st.phase == "ping":
            self.status_var.set("Measuring latency & jitter…")
        elif st.phase == "download":
            self.status_var.set("Measuring download speed…")
        elif st.phase == "upload":
            self.status_var.set("Measuring upload speed…")
        elif st.phase == "done":
            self._go_text_for_done()
            if not self._settling_done:
                self._draw_static_ring(st)
            self.status_var.set("Test complete")
            self._copy_btn.configure(state="normal")
        elif st.phase == "cancelled":
            self._settling_done = False
            self._draw_static_ring(st)
            self.status_var.set("Test stopped")
            self._copy_btn.configure(state="disabled")
        elif st.phase == "error":
            self._settling_done = False
            self._draw_static_ring(st)
            self.status_var.set(_truncate(st.error_message or "Connection error", 34))
            self._copy_btn.configure(state="disabled")

        if self._tray_enabled:
            self.tray.update(st, self._active_iface_name, self._active_iface_kind)

    def _go_text_for_done(self) -> None:
        self.go_canvas.itemconfigure(
            self._go_main_text_id, text="Again", font=(self._sans_font, 21, "bold")
        )
        self.go_canvas.itemconfigure(self._go_sub_text_id, text="Run new test")

    def _step_fluid_animation(self, st: SpeedTestState, dt: float) -> None:
        if self._hidden_in_tray:
            return

        pal = self._palette
        now = time.monotonic()
        if st.phase in ("connecting", "ping"):
            self._anim_spin_deg = (self._anim_spin_deg + dt * 330.0) % 360.0
            color = pal.warn_amber if st.phase == "connecting" else pal.ping_indigo
            photo = self._ring_renderer.render_arc_frame(self._anim_spin_deg, 95.0, color)
            self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
            main_txt = "Wait" if st.phase == "connecting" else "Ping"
            sub_txt = "Stop" if st.phase == "ping" else "Waking link"
            self.go_canvas.itemconfigure(self._go_main_text_id, text=main_txt, font=(self._sans_font, 19, "bold"))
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
                sub_txt = "Down • Stop"
                self.dl_var.set(smooth_val)
            else:
                color = pal.ul_emerald
                sub_txt = "Up • Stop"
                self.ul_var.set(smooth_val)

            span = max(4.0, self._anim_progress * 360.0)
            photo = self._ring_renderer.render_arc_frame(-90.0, span, color)
            self.go_canvas.itemconfigure(self._ring_img_id, image=photo)
            self.go_canvas.itemconfigure(self._go_main_text_id, text=smooth_val, font=(self._sans_font, 21, "bold"))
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

    def _copy_results(self) -> None:
        st = self.speed_runner.state
        if st.phase != "done":
            return
        dl = format_mbps_value(st.download_mbps or 0.0)
        ul = format_mbps_value(st.upload_mbps or 0.0)
        ping = f"{round(st.ping_ms)} ms" if st.ping_ms is not None else "--"
        isp = st.meta.isp if st.meta else "Unknown ISP"
        node = st.meta.server_location if st.meta else ""
        text = f"NetStats — Down: {dl} Mbps | Up: {ul} Mbps | Ping: {ping} | ISP: {isp}"
        if node:
            text += f" | Node: {node}"
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.copy_btn_var.set("Copied")
            self.root.after(1500, lambda: self.copy_btn_var.set("Copy Result") if not self._is_closing else None)
        except tk.TclError:
            pass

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
                    self.isp_var.set("Offline")
                    self.asn_var.set("")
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
        if enabled:
            started = is_tray_supported() and self.tray.start(
                self.speed_runner.state,
                self._active_iface_name,
                self._active_iface_kind,
            )
            if not started:
                self._tray_enabled = False
                self.tray_var.set(False)
                self.tray_hint_var.set("System tray unavailable on this desktop")
                return
            self._tray_enabled = True
            self.tray_hint_var.set("Closing or minimizing keeps running in tray")
        else:
            self._tray_enabled = False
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
