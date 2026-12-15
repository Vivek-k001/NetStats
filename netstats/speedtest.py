"""Active multi-stream internet speed test, ping/jitter, ISP, and nearest node lookup."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import http.client
import json
import math
import ssl
import threading
import time
from typing import Callable, Optional
import urllib.request


_CF_HOST = "speed.cloudflare.com"
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "https://speed.cloudflare.com/",
    "Origin": "https://speed.cloudflare.com",
}


@dataclass(frozen=True)
class NetworkMeta:
    """Detected ISP, client IP geolocation, and nearest connected speed-test server node."""

    isp: str
    asn: str
    client_ip: str
    client_location: str
    server_location: str
    server_code: str
    distance_km: Optional[float]


@dataclass(frozen=True)
class SpeedTestState:
    """Immutable snapshot of the active speed test state."""

    phase: str  # "idle", "connecting", "ping", "download", "upload", "done", "cancelled", "error"
    progress: float  # 0.0 to 1.0 within test
    ping_ms: Optional[float]
    jitter_ms: Optional[float]
    live_mbps: float
    download_mbps: Optional[float]
    upload_mbps: Optional[float]
    meta: Optional[NetworkMeta]
    error_message: str = ""

    @property
    def is_running(self) -> bool:
        return self.phase in ("connecting", "ping", "download", "upload")


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance in kilometers between two coordinates."""
    r_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r_km * math.asin(min(1.0, math.sqrt(a)))


def _safe_float(val: object) -> Optional[float]:
    try:
        if val is None or val == "":
            return None
        return float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _join_location(*parts: str) -> str:
    cleaned = [p.strip() for p in parts if p and p.strip()]
    return ", ".join(cleaned)


def parse_cloudflare_meta(data: dict[str, object]) -> NetworkMeta:
    """Parse https://speed.cloudflare.com/meta payload into NetworkMeta."""
    isp = str(data.get("asOrganization") or "Unknown ISP").strip()
    asn_raw = data.get("asn")
    asn = f"AS{asn_raw}" if asn_raw else ""
    client_ip = str(data.get("clientIp") or "").strip()

    c_city = str(data.get("city") or "")
    c_region = str(data.get("region") or "")
    c_country = str(data.get("country") or "")
    client_loc = _join_location(c_city, c_region, c_country) or "Unknown"

    c_lat = _safe_float(data.get("latitude"))
    c_lon = _safe_float(data.get("longitude"))

    colo = data.get("colo")
    if isinstance(colo, dict):
        s_city = str(colo.get("city") or "")
        s_country = str(colo.get("cca2") or "")
        s_code = str(colo.get("iata") or "").upper()
        s_lat = _safe_float(colo.get("lat"))
        s_lon = _safe_float(colo.get("lon"))
        server_loc = _join_location(s_city, s_country) or s_code or "Nearest Edge Node"
    else:
        s_code = ""
        s_lat = None
        s_lon = None
        server_loc = "Cloudflare Edge"

    dist: Optional[float] = None
    if None not in (c_lat, c_lon, s_lat, s_lon):
        dist = haversine_km(c_lat, c_lon, s_lat, s_lon)  # type: ignore[arg-type]

    return NetworkMeta(
        isp=isp,
        asn=asn,
        client_ip=client_ip,
        client_location=client_loc,
        server_location=server_loc,
        server_code=s_code,
        distance_km=dist,
    )


def parse_ipinfo_meta(data: dict[str, object]) -> NetworkMeta:
    """Parse fallback https://ipinfo.io/json payload into NetworkMeta."""
    org_raw = str(data.get("org") or "").strip()
    asn = ""
    isp = org_raw or "Unknown ISP"
    if org_raw.upper().startswith("AS"):
        parts = org_raw.split(" ", 1)
        asn = parts[0]
        if len(parts) > 1 and parts[1].strip():
            isp = parts[1].strip()

    client_loc = _join_location(
        str(data.get("city") or ""),
        str(data.get("region") or ""),
        str(data.get("country") or ""),
    ) or "Unknown"

    return NetworkMeta(
        isp=isp,
        asn=asn,
        client_ip=str(data.get("ip") or ""),
        client_location=client_loc,
        server_location="Auto Edge Server",
        server_code="",
        distance_km=None,
    )


def fetch_network_metadata(timeout: float = 5.0) -> NetworkMeta:
    """Fetch live ISP, client location, and nearest connected edge node location."""
    try:
        req = urllib.request.Request(f"https://{_CF_HOST}/meta", headers=_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if isinstance(payload, dict) and (payload.get("asOrganization") or payload.get("colo")):
            return parse_cloudflare_meta(payload)
    except Exception:
        pass

    # Fallback to ipinfo.io if Cloudflare meta is unreachable.
    req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "NetStats/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    if isinstance(payload, dict):
        return parse_ipinfo_meta(payload)
    raise RuntimeError("Could not parse network metadata")


def compute_ping_and_jitter(samples_ms: list[float]) -> tuple[Optional[float], Optional[float]]:
    """Return (median_ping_ms, mean_jitter_ms) from latency probe samples."""
    if not samples_ms:
        return None, None
    ordered = sorted(samples_ms)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        median = ordered[mid]
    else:
        median = (ordered[mid - 1] + ordered[mid]) / 2.0

    if len(samples_ms) < 2:
        return median, 0.0
    diffs = [abs(samples_ms[i] - samples_ms[i - 1]) for i in range(1, len(samples_ms))]
    jitter = sum(diffs) / len(diffs)
    return median, jitter


def compute_sustained_mbps(interval_samples: list[float]) -> float:
    """Compute representative sustained speed from post-warmup 0.25s samples.

    Discards the slowest 30% of intervals (TCP slow-start / transient stalls) and
    averages the remaining sustained intervals, matching standard speed-test behavior.
    """
    valid = [s for s in interval_samples if s > 0.0]
    if not valid:
        return 0.0
    if len(valid) <= 3:
        return sum(valid) / len(valid)
    ordered = sorted(valid)
    drop_low = int(len(ordered) * 0.30)
    trimmed = ordered[drop_low:] if drop_low < len(ordered) else ordered
    return sum(trimmed) / len(trimmed)


class SpeedTestRunner:
    """Thread-safe active speed test controller (Ping -> Download -> Upload)."""

    DOWNLOAD_SECONDS = 6.0
    UPLOAD_SECONDS = 5.0
    DOWNLOAD_STREAMS = 6
    UPLOAD_STREAMS = 3

    def __init__(
        self,
        on_update: Optional[Callable[[SpeedTestState], None]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._on_update = on_update
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._state = SpeedTestState(
            phase="idle",
            progress=0.0,
            ping_ms=None,
            jitter_ms=None,
            live_mbps=0.0,
            download_mbps=None,
            upload_mbps=None,
            meta=None,
        )

    @property
    def state(self) -> SpeedTestState:
        with self._lock:
            return self._state

    def set_initial_meta(self, meta: NetworkMeta) -> None:
        """Populate ISP/server location on launch without starting a speed test."""
        with self._lock:
            if self._state.meta is None:
                self._state = replace(self._state, meta=meta)
                cb = self._on_update
                snap = self._state
            else:
                cb = None
                snap = self._state
        if cb is not None:
            cb(snap)

    def start(self) -> bool:
        """Begin a new active speed test if not already running."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._cancel_event.clear()
            existing_meta = self._state.meta
            self._state = SpeedTestState(
                phase="connecting",
                progress=0.02,
                ping_ms=None,
                jitter_ms=None,
                live_mbps=0.0,
                download_mbps=None,
                upload_mbps=None,
                meta=existing_meta,
                error_message="",
            )
            self._thread = threading.Thread(
                target=self._run_test,
                name="NetStatsSpeedTestThread",
                daemon=True,
            )
            self._thread.start()
            cb = self._on_update
            snap = self._state
        if cb is not None:
            cb(snap)
        return True

    def cancel(self, wait_timeout: float = 1.5) -> None:
        """Cancel an in-progress test cleanly."""
        self._cancel_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=wait_timeout)

    def _emit(self, **changes: object) -> SpeedTestState:
        with self._lock:
            self._state = replace(self._state, **changes)  # type: ignore[arg-type]
            snap = self._state
            cb = self._on_update
        if cb is not None:
            cb(snap)
        return snap

    def _run_test(self) -> None:
        ssl_ctx = ssl.create_default_context()
        try:
            # 1. Refresh ISP & nearest node metadata
            meta = fetch_network_metadata(timeout=5.0)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(meta=meta, phase="ping", progress=0.08)

            # 2. Ping & jitter
            ping_ms, jitter_ms = self._measure_ping(ssl_ctx)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(ping_ms=ping_ms, jitter_ms=jitter_ms, phase="download", progress=0.0)

            # 3. Multi-stream download
            dl_mbps = self._measure_download(ssl_ctx)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(download_mbps=dl_mbps, live_mbps=0.0, phase="upload", progress=0.0)

            # 4. Multi-stream chunked upload
            ul_mbps = self._measure_upload(ssl_ctx)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(
                upload_mbps=ul_mbps,
                live_mbps=0.0,
                phase="done",
                progress=1.0,
            )
        except Exception as exc:
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
            else:
                self._emit(
                    phase="error",
                    progress=0.0,
                    live_mbps=0.0,
                    error_message=str(exc) or "Network test failed",
                )

    def _measure_ping(self, ssl_ctx: ssl.SSLContext) -> tuple[Optional[float], Optional[float]]:
        conn = http.client.HTTPSConnection(_CF_HOST, timeout=5.0, context=ssl_ctx)
        samples: list[float] = []
        try:
            for idx in range(6):
                if self._cancel_event.is_set():
                    break
                t0 = time.perf_counter()
                conn.request("GET", "/__down?bytes=0", headers=_HEADERS)
                resp = conn.getresponse()
                resp.read()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                if idx > 0:  # Ignore initial TCP+TLS handshake latency
                    samples.append(elapsed_ms)
        finally:
            conn.close()
        return compute_ping_and_jitter(samples)

    def _measure_download(self, ssl_ctx: ssl.SSLContext) -> float:
        duration = self.DOWNLOAD_SECONDS
        start_t = time.monotonic()
        end_t = start_t + duration
        counter_lock = threading.Lock()
        total_bytes = 0
        errors: list[Exception] = []

        def worker() -> None:
            nonlocal total_bytes
            conn = http.client.HTTPSConnection(_CF_HOST, timeout=6.0, context=ssl_ctx)
            try:
                while not self._cancel_event.is_set() and time.monotonic() < end_t:
                    conn.request("GET", "/__down?bytes=25000000", headers=_HEADERS)
                    resp = conn.getresponse()
                    while not self._cancel_event.is_set() and time.monotonic() < end_t:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        with counter_lock:
                            total_bytes += len(chunk)
            except Exception as exc:
                with counter_lock:
                    errors.append(exc)
            finally:
                conn.close()

        threads = [
            threading.Thread(target=worker, daemon=True)
            for _ in range(self.DOWNLOAD_STREAMS)
        ]
        for t in threads:
            t.start()

        samples: deque[tuple[float, int]] = deque([(start_t, 0)])
        interval_samples: list[float] = []
        last_sample_t = start_t
        while not self._cancel_event.is_set():
            now = time.monotonic()
            if now >= end_t:
                break
            self._cancel_event.wait(timeout=0.08)
            now = time.monotonic()
            with counter_lock:
                curr_bytes = total_bytes
            samples.append((now, curr_bytes))
            while len(samples) > 2 and (now - samples[1][0]) >= 0.55:
                samples.popleft()
            ref_t, ref_bytes = samples[0]
            dt = now - ref_t
            if dt > 0.05:
                inst_mbps = ((curr_bytes - ref_bytes) * 8.0) / (dt * 1_000_000.0)
                if (now - start_t) >= 0.8 and (now - last_sample_t) >= 0.20:
                    interval_samples.append(inst_mbps)
                    last_sample_t = now
                frac = min(1.0, (now - start_t) / duration)
                self._emit(
                    live_mbps=inst_mbps,
                    download_mbps=inst_mbps,
                    progress=frac,
                )

        for t in threads:
            t.join(timeout=1.5)

        if self._cancel_event.is_set():
            return 0.0
        if not interval_samples and total_bytes == 0 and errors:
            raise RuntimeError(f"Download failed: {errors[0]}")
        if interval_samples:
            return compute_sustained_mbps(interval_samples)
        elapsed = max(0.1, time.monotonic() - start_t)
        return (total_bytes * 8.0) / (elapsed * 1_000_000.0)

    def _measure_upload(self, ssl_ctx: ssl.SSLContext) -> float:
        duration = self.UPLOAD_SECONDS
        start_t = time.monotonic()
        end_t = start_t + duration
        counter_lock = threading.Lock()
        total_bytes = 0
        errors: list[Exception] = []
        block = b"0" * 16384  # 16 KB chunks for smooth live upload progress & fast cancel

        def worker() -> None:
            nonlocal total_bytes
            conn = http.client.HTTPSConnection(_CF_HOST, timeout=8.0, context=ssl_ctx)
            blocks_per_req = 16  # 256 KB initial payload; scales up on fast links
            try:
                while not self._cancel_event.is_set() and time.monotonic() < end_t:
                    req_t0 = time.monotonic()
                    req_bytes = len(block) * blocks_per_req
                    conn.putrequest("POST", "/__up")
                    for k, v in _HEADERS.items():
                        conn.putheader(k, v)
                    conn.putheader("Content-Type", "application/octet-stream")
                    conn.putheader("Content-Length", str(req_bytes))
                    conn.endheaders()
                    aborted = False
                    for _ in range(blocks_per_req):
                        if self._cancel_event.is_set() or time.monotonic() >= end_t:
                            aborted = True
                            break
                        conn.send(block)
                        with counter_lock:
                            total_bytes += len(block)
                    if aborted:
                        break
                    resp = conn.getresponse()
                    resp.read()
                    # Scale payload up to 1 MB on fast uplinks so HTTP overhead stays tiny.
                    if (time.monotonic() - req_t0) < 0.35 and blocks_per_req < 64:
                        blocks_per_req = min(64, blocks_per_req * 2)
            except Exception as exc:
                with counter_lock:
                    errors.append(exc)
            finally:
                conn.close()

        threads = [
            threading.Thread(target=worker, daemon=True)
            for _ in range(self.UPLOAD_STREAMS)
        ]
        for t in threads:
            t.start()

        samples: deque[tuple[float, int]] = deque([(start_t, 0)])
        interval_samples: list[float] = []
        last_sample_t = start_t
        while not self._cancel_event.is_set():
            now = time.monotonic()
            if now >= end_t:
                break
            self._cancel_event.wait(timeout=0.08)
            now = time.monotonic()
            with counter_lock:
                curr_bytes = total_bytes
            samples.append((now, curr_bytes))
            while len(samples) > 2 and (now - samples[1][0]) >= 0.55:
                samples.popleft()
            ref_t, ref_bytes = samples[0]
            dt = now - ref_t
            if dt > 0.05:
                inst_mbps = ((curr_bytes - ref_bytes) * 8.0) / (dt * 1_000_000.0)
                if (now - start_t) >= 0.7 and (now - last_sample_t) >= 0.20:
                    interval_samples.append(inst_mbps)
                    last_sample_t = now
                frac = min(1.0, (now - start_t) / duration)
                self._emit(
                    live_mbps=inst_mbps,
                    upload_mbps=inst_mbps,
                    progress=frac,
                )

        for t in threads:
            t.join(timeout=1.5)

        if self._cancel_event.is_set():
            return 0.0
        if not interval_samples and total_bytes == 0 and errors:
            raise RuntimeError(f"Upload failed: {errors[0]}")
        if interval_samples:
            return compute_sustained_mbps(interval_samples)
        elapsed = max(0.1, time.monotonic() - start_t)
        return (total_bytes * 8.0) / (elapsed * 1_000_000.0)
