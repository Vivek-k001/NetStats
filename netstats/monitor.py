"""Core network interface detection and real-time 1-second Mbps polling."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Mapping, Optional

import psutil

if sys.platform == "win32":
    import winreg
else:  # pragma: no cover - non-Windows fallback
    winreg = None  # type: ignore[assignment]


REFRESH_INTERVAL_SECONDS = 1.0
_INITIAL_PRIME_DELAY = 0.25

_WIFI_TOKENS = (
    "wi-fi",
    "wifi",
    "wlan",
    "wireless",
    "802.11",
    "airport",
    "wlp",
    "wlx",
)

_VPN_TOKENS = (
    "wireguard",
    "tailscale",
    "zerotier",
    "openvpn",
    "wintun",
    "nordlynx",
    "protonvpn",
    "mullvad",
    "vpn",
    "tun",
    "tap",
    "agilevpn",
    "sstp",
    "l2tp",
    "pptp",
)

_VIRTUAL_TOKENS = (
    "vethernet",
    "vswitch",
    "virtualbox",
    "vbox",
    "vmware",
    "hyper-v",
    "virtual",
    "wsl",
    "docker",
    "virbr",
    "npcap",
    "teredo",
    "6to4",
    "isatap",
    "ip-https",
    "kernel debugger",
    "local area connection*",
)

_ETHERNET_TOKENS = (
    "ethernet",
    "eth",
    "enp",
    "eno",
    "ens",
    "enx",
    "rndis",
    "usb",
    "gigabit",
    "lan",
    "local area connection",
    "bluetooth network",
)

_VIRTUAL_MAC_PREFIXES = (
    "0a:00:27",  # VirtualBox
    "00:15:5d",  # Hyper-V
    "00:05:69",  # VMware
    "00:0c:29",  # VMware
    "00:50:56",  # VMware
    "00:1c:42",  # Parallels
)


@dataclass(frozen=True)
class WindowsAdapterMeta:
    """Windows registry metadata for a network adapter."""

    media_subtype: Optional[int]
    pnp_instance_id: str


@dataclass(frozen=True)
class InterfaceInfo:
    """Detected network interface descriptor."""

    name: str
    kind: str  # "Wi-Fi", "Ethernet", "VPN", "Virtual", "Other"
    is_up: bool
    is_virtual: bool
    speed_mbps: int
    has_ip: bool
    is_default_route: bool


@dataclass(frozen=True)
class SpeedSnapshot:
    """Thread-safe immutable snapshot of real-time network speeds and active interface."""

    download_mbps: float
    upload_mbps: float
    download_bps: float
    upload_bps: float
    interface_name: str
    interface_kind: str  # "Wi-Fi", "Ethernet", "VPN", "Virtual", "Other", "Offline"
    is_connected: bool
    auto_mode: bool
    interfaces: tuple[InterfaceInfo, ...]
    session_recv_bytes: int
    session_sent_bytes: int
    timestamp: float


def calculate_rates(
    prev_bytes: int, curr_bytes: int, elapsed_seconds: float
) -> tuple[float, float]:
    """Return (mbps, bytes_per_second) from byte deltas over elapsed monotonic seconds."""
    if elapsed_seconds <= 0.0 or curr_bytes < prev_bytes:
        return 0.0, 0.0
    delta_bytes = curr_bytes - prev_bytes
    bytes_per_sec = delta_bytes / elapsed_seconds
    mbps = (delta_bytes * 8.0) / (elapsed_seconds * 1_000_000.0)
    return mbps, bytes_per_sec


def calculate_mbps(prev_bytes: int, curr_bytes: int, elapsed_seconds: float) -> float:
    """Calculate throughput in Megabits per second (decimal 1e6 bits/s) from byte deltas."""
    mbps, _ = calculate_rates(prev_bytes, curr_bytes, elapsed_seconds)
    return mbps


def format_mbps_value(mbps: float) -> str:
    """Format numeric Mbps cleanly with steady decimal precision."""
    clamped = max(0.0, mbps)
    if clamped < 100.0:
        return f"{clamped:.2f}"
    return f"{clamped:.1f}"


def format_mbps(mbps: float) -> str:
    """Format speed value with Mbps unit."""
    return f"{format_mbps_value(mbps)} Mbps"


def format_bytes_per_sec(bps: float) -> str:
    """Format byte rate cleanly in B/s, KB/s, MB/s, or GB/s."""
    val = max(0.0, bps)
    if val < 1024.0:
        return f"{int(round(val))} B/s"
    kb = val / 1024.0
    if kb < 1024.0:
        return f"{kb:.1f} KB/s"
    mb = kb / 1024.0
    if mb < 1024.0:
        return f"{mb:.2f} MB/s"
    gb = mb / 1024.0
    return f"{gb:.2f} GB/s"


def format_bytes_total(total_bytes: int) -> str:
    """Format cumulative session bytes cleanly."""
    val = max(0, int(total_bytes))
    if val < 1024:
        return f"{val} B"
    kb = val / 1024.0
    if kb < 1024.0:
        return f"{kb:.0f} KB"
    mb = kb / 1024.0
    if mb < 1024.0:
        return f"{mb:.1f} MB"
    gb = mb / 1024.0
    return f"{gb:.2f} GB"


def _normalize_mac(address: str) -> str:
    return address.strip().replace("-", ":").lower()


def _is_loopback_name(name: str) -> bool:
    lowered = name.strip().lower()
    return lowered == "lo" or "loopback" in lowered


def _is_usable_ip(family: int, raw_addr: str) -> bool:
    """Return True if address is a non-loopback, non-link-local IPv4 or global IPv6."""
    addr = raw_addr.split("%", 1)[0].strip()
    if not addr:
        return False
    try:
        ip_obj = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_unspecified:
        return False
    if family == socket.AF_INET:
        return True
    if family == socket.AF_INET6:
        return ip_obj.is_global or not ip_obj.is_link_local
    return False


def _query_windows_adapter_metadata() -> dict[str, WindowsAdapterMeta]:
    """Read Windows adapter MediaSubType and PnPInstanceId from registry without subprocesses."""
    if winreg is None:
        return {}
    result: dict[str, WindowsAdapterMeta] = {}
    base_path = r"SYSTEM\CurrentControlSet\Control\Network\{4D36E972-E325-11CE-BFC1-08002BE10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_path) as base_key:
            index = 0
            while True:
                try:
                    subkey_name = winreg.EnumKey(base_key, index)
                    index += 1
                except OSError:
                    break
                conn_path = f"{subkey_name}\\Connection"
                try:
                    with winreg.OpenKey(base_key, conn_path) as conn_key:
                        name, _ = winreg.QueryValueEx(conn_key, "Name")
                        media_subtype: Optional[int] = None
                        pnp_id = ""
                        try:
                            val, _ = winreg.QueryValueEx(conn_key, "MediaSubType")
                            if isinstance(val, int):
                                media_subtype = val
                        except OSError:
                            pass
                        try:
                            val, _ = winreg.QueryValueEx(conn_key, "PnPInstanceId")
                            if isinstance(val, str):
                                pnp_id = val
                        except OSError:
                            pass
                        if isinstance(name, str) and name:
                            result[name] = WindowsAdapterMeta(
                                media_subtype=media_subtype,
                                pnp_instance_id=pnp_id,
                            )
                except OSError:
                    continue
    except OSError:
        return {}
    return result


def _query_linux_adapter_metadata(iface_names: set[str]) -> dict[str, WindowsAdapterMeta]:
    """Detect Linux wireless vs wired adapters via sysfs (/sys/class/net/<name>)."""
    result: dict[str, WindowsAdapterMeta] = {}
    for name in iface_names:
        net_dir = Path("/sys/class/net") / name
        if (net_dir / "wireless").exists() or (net_dir / "phy80211").exists():
            result[name] = WindowsAdapterMeta(media_subtype=2, pnp_instance_id="")
        elif (net_dir / "device").exists():
            result[name] = WindowsAdapterMeta(media_subtype=1, pnp_instance_id="")
    return result


def _parse_macos_hardware_ports(output: str) -> dict[str, WindowsAdapterMeta]:
    """Parse `networksetup -listallhardwareports` into device -> WindowsAdapterMeta."""
    result: dict[str, WindowsAdapterMeta] = {}
    current_port = ""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line.startswith("Hardware Port:"):
            current_port = line.split(":", 1)[1].strip().lower()
        elif line.startswith("Device:"):
            device = line.split(":", 1)[1].strip()
            if not device or not current_port:
                continue
            if "wi-fi" in current_port or "airport" in current_port:
                result[device] = WindowsAdapterMeta(media_subtype=2, pnp_instance_id="")
            elif any(tok in current_port for tok in ("ethernet", "thunderbolt", "usb", "lan")):
                result[device] = WindowsAdapterMeta(media_subtype=1, pnp_instance_id="")
            current_port = ""
    return result


def _query_macos_adapter_metadata() -> dict[str, WindowsAdapterMeta]:
    if not shutil.which("networksetup"):
        return {}
    try:
        res = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            return _parse_macos_hardware_ports(res.stdout)
    except Exception:
        pass
    return {}


def _query_platform_adapter_metadata(iface_names: set[str]) -> dict[str, WindowsAdapterMeta]:
    if sys.platform == "win32":
        return _query_windows_adapter_metadata()
    if sys.platform.startswith("linux"):
        return _query_linux_adapter_metadata(iface_names)
    if sys.platform == "darwin":
        return _query_macos_adapter_metadata()
    return {}


def get_default_route_ips() -> set[str]:
    """Return outbound local IPs chosen by OS routing table without sending traffic."""
    ips: set[str] = set()
    targets = (
        (socket.AF_INET, ("8.8.8.8", 80)),
        (socket.AF_INET6, ("2001:4860:4860::8888", 80)),
    )
    for family, target in targets:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(family, socket.SOCK_DGRAM)
            sock.settimeout(0.05)
            sock.connect(target)
            local_ip = sock.getsockname()[0].split("%", 1)[0]
            if local_ip and local_ip not in ("0.0.0.0", "::"):
                ips.add(local_ip)
        except OSError:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return ips


def classify_interface(
    name: str,
    mac_addresses: tuple[str, ...] = (),
    win_meta: Optional[WindowsAdapterMeta] = None,
) -> tuple[str, bool]:
    """Classify an interface as (kind, is_virtual).

    Kinds: "Wi-Fi", "Ethernet", "VPN", "Virtual", "Other".
    """
    lowered = name.strip().lower()

    # Check explicit Windows Wi-Fi registry flag first unless virtual Wi-Fi Direct.
    if win_meta is not None:
        pnp_upper = win_meta.pnp_instance_id.upper()
        if "VWIFIMP" in pnp_upper or "MS_NDISWAN" in pnp_upper:
            return "Virtual", True
        if win_meta.media_subtype == 2:
            return "Wi-Fi", False

    # Check VPN tokens before Ethernet/Virtual so tunnel names are tagged accurately.
    if any(token in lowered for token in _VPN_TOKENS):
        return "VPN", True

    # Check virtual tokens before Ethernet because "vEthernet" contains "ethernet".
    if any(token in lowered for token in _VIRTUAL_TOKENS):
        return "Virtual", True

    # Check MAC OUI for well-known hypervisors.
    for mac in mac_addresses:
        norm = _normalize_mac(mac)
        if any(norm.startswith(prefix) for prefix in _VIRTUAL_MAC_PREFIXES):
            return "Virtual", True

    # Check Windows PnPInstanceId for root-enumerated virtual adapters.
    if win_meta is not None and win_meta.pnp_instance_id:
        pnp_upper = win_meta.pnp_instance_id.upper()
        if pnp_upper.startswith("ROOT\\"):
            return "Virtual", True

    if any(token in lowered for token in _WIFI_TOKENS):
        return "Wi-Fi", False

    if any(token in lowered for token in _ETHERNET_TOKENS):
        return "Ethernet", False

    if win_meta is not None and win_meta.media_subtype == 1:
        return "Ethernet", False

    return "Other", False


def discover_interfaces(
    stats_map: Mapping[str, object],
    addrs_map: Mapping[str, list[object]],
    default_route_ips: Optional[set[str]] = None,
    win_meta_map: Optional[Mapping[str, WindowsAdapterMeta]] = None,
) -> list[InterfaceInfo]:
    """Build sorted list of connected, non-loopback network interfaces."""
    route_ips = default_route_ips if default_route_ips is not None else set()
    meta_map = win_meta_map if win_meta_map is not None else {}
    discovered: list[InterfaceInfo] = []

    af_link = getattr(psutil, "AF_LINK", None)
    for name, st in stats_map.items():
        if _is_loopback_name(name):
            continue
        is_up = bool(getattr(st, "isup", False))
        if not is_up:
            continue

        addrs = addrs_map.get(name, [])
        macs: list[str] = []
        has_ip = False
        is_default = False
        for addr in addrs:
            family = getattr(addr, "family", None)
            raw = str(getattr(addr, "address", "") or "")
            if af_link is not None and family == af_link:
                macs.append(raw)
                continue
            if family in (socket.AF_INET, socket.AF_INET6):
                clean_ip = raw.split("%", 1)[0]
                if clean_ip in route_ips:
                    is_default = True
                if _is_usable_ip(family, clean_ip):
                    has_ip = True

        # Skip pure loopback-only interfaces even if named unusually.
        if addrs and all(
            str(getattr(a, "address", "")).split("%", 1)[0] in ("127.0.0.1", "::1")
            for a in addrs
            if getattr(a, "family", None) in (socket.AF_INET, socket.AF_INET6)
        ) and any(
            getattr(a, "family", None) in (socket.AF_INET, socket.AF_INET6)
            for a in addrs
        ):
            continue

        kind, is_virtual = classify_interface(
            name=name,
            mac_addresses=tuple(macs),
            win_meta=meta_map.get(name),
        )
        speed_mbps = int(getattr(st, "speed", 0) or 0)
        discovered.append(
            InterfaceInfo(
                name=name,
                kind=kind,
                is_up=True,
                is_virtual=is_virtual,
                speed_mbps=speed_mbps,
                has_ip=has_ip,
                is_default_route=is_default,
            )
        )

    def _sort_key(info: InterfaceInfo) -> tuple[int, int, int, int, str]:
        kind_rank = {"Wi-Fi": 0, "Ethernet": 0, "Other": 1, "VPN": 2, "Virtual": 3}.get(
            info.kind, 4
        )
        return (
            0 if (info.is_default_route and not info.is_virtual) else 1,
            0 if info.is_default_route else 1,
            0 if not info.is_virtual else 1,
            0 if info.has_ip else 1,
            f"{kind_rank}:{info.name.lower()}",
        )

    discovered.sort(key=_sort_key)
    return discovered


def select_best_interface(interfaces: list[InterfaceInfo]) -> Optional[InterfaceInfo]:
    """Select the highest-priority active interface from a sorted list."""
    if not interfaces:
        return None
    return interfaces[0]


class NetworkMonitor:
    """Thread-safe background worker polling psutil byte counters every 1 second."""

    def __init__(
        self,
        on_snapshot: Optional[Callable[[SpeedSnapshot], None]] = None,
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
    ) -> None:
        if refresh_interval <= 0:
            raise ValueError("refresh_interval must be positive")

        self._lock = threading.Lock()
        self._refresh_interval = float(refresh_interval)
        self._selected_interface: Optional[str] = None  # None means Auto
        self._on_snapshot = on_snapshot

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._win_meta_cache: dict[str, WindowsAdapterMeta] = {}
        self._known_iface_keys: frozenset[str] = frozenset()
        self._prev_counters: dict[str, tuple[int, int]] = {}
        self._session_totals: dict[str, tuple[int, int]] = {}
        self._prev_time: Optional[float] = None
        self._latest_snapshot = self._build_initial_snapshot()

    def _refresh_win_meta_if_needed(self, iface_names: set[str]) -> dict[str, WindowsAdapterMeta]:
        key_set = frozenset(iface_names)
        if key_set != self._known_iface_keys:
            self._win_meta_cache = _query_platform_adapter_metadata(iface_names)
            self._known_iface_keys = key_set
        return self._win_meta_cache

    def _build_initial_snapshot(self) -> SpeedSnapshot:
        """Capture baseline counters and immediately identify active interface."""
        now = time.monotonic()
        try:
            counters = psutil.net_io_counters(pernic=True) or {}
            stats = psutil.net_if_stats() or {}
            addrs = psutil.net_if_addrs() or {}
        except Exception:
            counters, stats, addrs = {}, {}, {}

        route_ips = get_default_route_ips()
        win_meta = self._refresh_win_meta_if_needed(set(stats.keys()))
        interfaces = discover_interfaces(
            stats_map=stats,
            addrs_map=addrs,
            default_route_ips=route_ips,
            win_meta_map=win_meta,
        )
        for name, io in counters.items():
            self._prev_counters[name] = (int(io.bytes_recv), int(io.bytes_sent))
            self._session_totals[name] = (0, 0)
        self._prev_time = now

        best = select_best_interface(interfaces)
        iface_name = best.name if best else ""
        iface_kind = best.kind if best else "Offline"
        return SpeedSnapshot(
            download_mbps=0.0,
            upload_mbps=0.0,
            download_bps=0.0,
            upload_bps=0.0,
            interface_name=iface_name,
            interface_kind=iface_kind,
            is_connected=best is not None,
            auto_mode=True,
            interfaces=tuple(interfaces),
            session_recv_bytes=0,
            session_sent_bytes=0,
            timestamp=now,
        )

    @property
    def latest_snapshot(self) -> SpeedSnapshot:
        with self._lock:
            return self._latest_snapshot

    @property
    def selected_interface(self) -> Optional[str]:
        with self._lock:
            return self._selected_interface

    def set_selected_interface(self, interface_name: Optional[str]) -> None:
        """Select a specific interface name, or None for Auto mode."""
        with self._lock:
            normalized = interface_name if interface_name else None
            if self._selected_interface == normalized:
                return
            self._selected_interface = normalized
        self._wake_event.set()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="NetStatsMonitorThread",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 1.5) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    def sample_once(self) -> SpeedSnapshot:
        """Take one measurement sample and update latest_snapshot."""
        now = time.monotonic()
        try:
            counters = psutil.net_io_counters(pernic=True) or {}
            stats = psutil.net_if_stats() or {}
            addrs = psutil.net_if_addrs() or {}
        except Exception:
            counters, stats, addrs = {}, {}, {}

        route_ips = get_default_route_ips()
        win_meta = self._refresh_win_meta_if_needed(set(stats.keys()))
        interfaces = discover_interfaces(
            stats_map=stats,
            addrs_map=addrs,
            default_route_ips=route_ips,
            win_meta_map=win_meta,
        )
        iface_by_name = {info.name: info for info in interfaces}

        with self._lock:
            selected = self._selected_interface
            prev_time = self._prev_time
            prev_counters = self._prev_counters

            elapsed = (now - prev_time) if prev_time is not None else 0.0
            max_valid_gap = max(self._refresh_interval * 10.0, 15.0)
            valid_window = 0.0 < elapsed <= max_valid_gap

            # Accumulate session totals cleanly for every interface.
            for name, io in counters.items():
                curr_r = int(io.bytes_recv)
                curr_s = int(io.bytes_sent)
                prev_pair = prev_counters.get(name)
                if valid_window and prev_pair is not None:
                    d_r = max(0, curr_r - prev_pair[0])
                    d_s = max(0, curr_s - prev_pair[1])
                    tot_r, tot_s = self._session_totals.get(name, (0, 0))
                    self._session_totals[name] = (tot_r + d_r, tot_s + d_s)
                elif name not in self._session_totals:
                    self._session_totals[name] = (0, 0)

            auto_mode = selected is None
            if auto_mode:
                active_info = select_best_interface(interfaces)
                target_name = active_info.name if active_info else ""
            else:
                target_name = selected or ""
                active_info = iface_by_name.get(target_name)

            curr_io = counters.get(target_name) if target_name else None
            prev_io = prev_counters.get(target_name) if target_name else None

            if curr_io is not None and prev_io is not None and valid_window:
                curr_recv = int(curr_io.bytes_recv)
                curr_sent = int(curr_io.bytes_sent)
                dl_mbps, dl_bps = calculate_rates(prev_io[0], curr_recv, elapsed)
                ul_mbps, ul_bps = calculate_rates(prev_io[1], curr_sent, elapsed)
            else:
                dl_mbps, dl_bps = 0.0, 0.0
                ul_mbps, ul_bps = 0.0, 0.0

            self._prev_counters = {
                name: (int(io.bytes_recv), int(io.bytes_sent))
                for name, io in counters.items()
            }
            self._prev_time = now

            sess_recv, sess_sent = self._session_totals.get(target_name, (0, 0))

            if active_info is not None:
                resolved_kind = active_info.kind
                is_connected = True
            elif target_name:
                kind_guess, _ = classify_interface(target_name, win_meta=win_meta.get(target_name))
                resolved_kind = f"{kind_guess} (Offline)"
                is_connected = False
                dl_mbps, dl_bps = 0.0, 0.0
                ul_mbps, ul_bps = 0.0, 0.0
            else:
                resolved_kind = "Offline"
                is_connected = False
                dl_mbps, dl_bps = 0.0, 0.0
                ul_mbps, ul_bps = 0.0, 0.0

            snapshot = SpeedSnapshot(
                download_mbps=dl_mbps,
                upload_mbps=ul_mbps,
                download_bps=dl_bps,
                upload_bps=ul_bps,
                interface_name=target_name,
                interface_kind=resolved_kind,
                is_connected=is_connected,
                auto_mode=auto_mode,
                interfaces=tuple(interfaces),
                session_recv_bytes=sess_recv,
                session_sent_bytes=sess_sent,
                timestamp=now,
            )
            self._latest_snapshot = snapshot
            cb = self._on_snapshot

        if cb is not None:
            cb(snapshot)
        return snapshot

    def _run_loop(self) -> None:
        # Fast initial sample so live speed appears almost immediately on launch.
        first_wait = min(_INITIAL_PRIME_DELAY, self._refresh_interval)
        woken = self._wake_event.wait(timeout=first_wait)
        if self._stop_event.is_set():
            return
        if woken:
            self._wake_event.clear()
        self.sample_once()

        while not self._stop_event.is_set():
            woken = self._wake_event.wait(timeout=self._refresh_interval)
            if self._stop_event.is_set():
                break
            if woken:
                self._wake_event.clear()
                with self._lock:
                    prev_time = self._prev_time
                if prev_time is not None and (time.monotonic() - prev_time) < 0.15:
                    if self._stop_event.wait(timeout=0.15):
                        break
            self.sample_once()
