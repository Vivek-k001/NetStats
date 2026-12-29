"""Active multi-stream internet speed test, ping/jitter, ISP, and nearest node lookup."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import http.client
import json
import math
import socket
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
    progress: float  # 0.0 to 1.0 within current phase or overall
    ping_ms: Optional[float]
    jitter_ms: Optional[float]
    live_mbps: float
    download_mbps: Optional[float]
    upload_mbps: Optional[float]
    peak_download_mbps: Optional[float]
    peak_upload_mbps: Optional[float]
    download_history: tuple[float, ...]
    upload_history: tuple[float, ...]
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


_SSL_CTX_LOCK = threading.Lock()
_SHARED_SSL_CTX: Optional[ssl.SSLContext] = None
_LAST_V4_LOCK = threading.Lock()
_LAST_PREFER_IPV4: bool = False
_DNS_CACHE_TTL = 15.0
_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: dict[tuple[str, int], tuple[float, list[tuple[int, int, int, str, tuple]]]] = {}


def _get_shared_ssl_context() -> ssl.SSLContext:
    """Create and reuse a single default SSLContext off the critical test-start path."""
    global _SHARED_SSL_CTX
    with _SSL_CTX_LOCK:
        if _SHARED_SSL_CTX is None:
            _SHARED_SSL_CTX = ssl.create_default_context()
        return _SHARED_SSL_CTX


def _get_last_prefer_ipv4() -> bool:
    with _LAST_V4_LOCK:
        return _LAST_PREFER_IPV4


def _set_last_prefer_ipv4(prefer_ipv4: bool) -> None:
    global _LAST_PREFER_IPV4
    with _LAST_V4_LOCK:
        _LAST_PREFER_IPV4 = prefer_ipv4


def _resolve_host_infos(host: str, port: int) -> list[tuple[int, int, int, str, tuple]]:
    """Short-TTL DNS lookup cache so parallel workers don't serialize on getaddrinfo."""
    now = time.monotonic()
    key = (host, port)
    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(key)
        if cached is not None and cached[0] > now:
            return list(cached[1])
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if infos:
        with _DNS_CACHE_LOCK:
            _DNS_CACHE[key] = (now + _DNS_CACHE_TTL, list(infos))
    return infos


def _invalidate_dns_cache(host: str, port: int) -> None:
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.pop((host, port), None)


class _FastHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection with parallel Happy Eyeballs racing (avoids 3-13s IPv6 stalls)."""

    def __init__(
        self,
        host: str,
        timeout: float = 6.0,
        context: Optional[ssl.SSLContext] = None,
        prefer_ipv4: bool = False,
        connect_timeout: float = 2.5,
    ) -> None:
        super().__init__(host, timeout=timeout, context=context or _get_shared_ssl_context())
        self._prefer_ipv4 = prefer_ipv4
        self._connect_timeout = connect_timeout
        self.connected_ipv4 = prefer_ipv4

    def _ordered_candidates(self) -> list[tuple[int, int, int, str, tuple]]:
        infos = _resolve_host_infos(self.host, self.port)
        v4 = [i for i in infos if i[0] == socket.AF_INET]
        v6 = [i for i in infos if i[0] == socket.AF_INET6]
        primary, secondary = (v4, v6) if self._prefer_ipv4 else (v6, v4)
        interleaved: list[tuple[int, int, int, str, tuple]] = []
        for idx in range(max(len(primary), len(secondary))):
            if idx < len(primary):
                interleaved.append(primary[idx])
            if idx < len(secondary):
                interleaved.append(secondary[idx])
        return (interleaved or infos)[:4]

    def _connect_single(
        self, family: int, socktype: int, proto: int, sockaddr: tuple
    ) -> ssl.SSLSocket:
        raw_sock: Optional[socket.socket] = None
        try:
            raw_sock = socket.socket(family, socktype, proto)
            raw_sock.settimeout(self._connect_timeout)
            raw_sock.connect(sockaddr)
            wrapped = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            wrapped.settimeout(self.timeout)
            return wrapped
        except Exception:
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except OSError:
                    pass
            raise

    def connect(self) -> None:
        candidates = self._ordered_candidates()
        if not candidates:
            raise OSError(f"Could not resolve {self.host}")
        if len(candidates) == 1:
            family, socktype, proto, _canonname, sockaddr = candidates[0]
            try:
                self.sock = self._connect_single(family, socktype, proto, sockaddr)
                self.connected_ipv4 = family == socket.AF_INET
                _set_last_prefer_ipv4(self.connected_ipv4)
                return
            except OSError:
                _invalidate_dns_cache(self.host, self.port)
                raise

        done_event = threading.Event()
        state_lock = threading.Lock()
        winner_sock: Optional[ssl.SSLSocket] = None
        winner_v4 = self._prefer_ipv4
        abandoned = False
        last_err: Optional[Exception] = None
        remaining = len(candidates)

        def worker(idx: int, family: int, socktype: int, proto: int, sockaddr: tuple) -> None:
            nonlocal winner_sock, winner_v4, last_err, remaining
            # Preferred family starts immediately; alternate family races after 50ms.
            delay = 0.0 if idx == 0 else (0.05 if idx == 1 else 0.10 * idx)
            if delay > 0.0 and done_event.wait(timeout=delay):
                with state_lock:
                    remaining -= 1
                    if remaining == 0:
                        done_event.set()
                return

            wrapped: Optional[ssl.SSLSocket] = None
            try:
                wrapped = self._connect_single(family, socktype, proto, sockaddr)
                won = False
                with state_lock:
                    if winner_sock is None and not abandoned:
                        winner_sock = wrapped
                        winner_v4 = family == socket.AF_INET
                        won = True
                        done_event.set()
                if not won:
                    try:
                        wrapped.close()
                    except OSError:
                        pass
            except OSError as exc:
                with state_lock:
                    last_err = exc
            finally:
                with state_lock:
                    remaining -= 1
                    if remaining == 0:
                        done_event.set()

        for idx, (family, socktype, proto, _canonname, sockaddr) in enumerate(candidates):
            threading.Thread(
                target=worker,
                args=(idx, family, socktype, proto, sockaddr),
                daemon=True,
            ).start()

        done_event.wait(timeout=self._connect_timeout + 0.35)
        with state_lock:
            if winner_sock is not None:
                self.sock = winner_sock
                self.connected_ipv4 = winner_v4
                _set_last_prefer_ipv4(winner_v4)
                return
            abandoned = True
            err = last_err

        _invalidate_dns_cache(self.host, self.port)
        if err is not None:
            raise err
        raise TimeoutError(f"Timed out connecting to {self.host}")


def fetch_network_metadata(timeout: float = 6.0) -> NetworkMeta:
    """Fetch live ISP, client location, and nearest connected edge node location."""
    ssl_ctx = _get_shared_ssl_context()
    prefer_v4 = _get_last_prefer_ipv4()
    for attempt_idx in range(2):
        conn = _FastHTTPSConnection(
            _CF_HOST, timeout=timeout, context=ssl_ctx, prefer_ipv4=prefer_v4, connect_timeout=2.4
        )
        try:
            conn.request("GET", "/meta", headers=_HEADERS)
            resp = conn.getresponse()
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                if isinstance(payload, dict) and (payload.get("asOrganization") or payload.get("colo")):
                    return parse_cloudflare_meta(payload)
        except OSError:
            if attempt_idx == 0:
                break
        except Exception:
            prefer_v4 = not prefer_v4
        else:
            prefer_v4 = not prefer_v4
        finally:
            conn.close()

    # Fallback to ipinfo.io if Cloudflare meta is unreachable.
    req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "NetStats/1.0"})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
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
    """Compute representative sustained speed from post-warmup sliding samples.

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
        self._meta_fetched_at: float = 0.0
        self._state = SpeedTestState(
            phase="idle",
            progress=0.0,
            ping_ms=None,
            jitter_ms=None,
            live_mbps=0.0,
            download_mbps=None,
            upload_mbps=None,
            peak_download_mbps=None,
            peak_upload_mbps=None,
            download_history=(),
            upload_history=(),
            meta=None,
        )

    @property
    def state(self) -> SpeedTestState:
        with self._lock:
            return self._state

    def set_initial_meta(self, meta: NetworkMeta) -> None:
        """Populate ISP/server location on launch without starting a speed test."""
        with self._lock:
            self._meta_fetched_at = time.monotonic()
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
                peak_download_mbps=None,
                peak_upload_mbps=None,
                download_history=(),
                upload_history=(),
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
            if "meta" in changes and changes["meta"] is not None:
                self._meta_fetched_at = time.monotonic()
            self._state = replace(self._state, **changes)  # type: ignore[arg-type]
            snap = self._state
            cb = self._on_update
        if cb is not None:
            cb(snap)
        return snap

    def _fetch_meta_and_warm_conn(
        self, ssl_ctx: ssl.SSLContext
    ) -> tuple[Optional[NetworkMeta], Optional[_FastHTTPSConnection], bool]:
        """Connect to Cloudflare edge, fetch meta, and keep the warm TLS connection for ping."""
        prefer_v4 = _get_last_prefer_ipv4()
        for attempt_idx in range(2):
            if self._cancel_event.is_set():
                return None, None, prefer_v4
            conn = _FastHTTPSConnection(
                _CF_HOST, timeout=3.5, context=ssl_ctx, prefer_ipv4=prefer_v4, connect_timeout=2.4
            )
            try:
                conn.request("GET", "/meta", headers=_HEADERS)
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status == 200:
                    payload = json.loads(raw.decode("utf-8"))
                    if isinstance(payload, dict) and (
                        payload.get("asOrganization") or payload.get("colo")
                    ):
                        used_v4 = getattr(conn, "connected_ipv4", prefer_v4)
                        return parse_cloudflare_meta(payload), conn, used_v4
            except OSError:
                conn.close()
                # Happy Eyeballs already raced all v4+v6 candidates on attempt 0; no second stall.
                if attempt_idx == 0:
                    break
            except Exception:
                conn.close()
                prefer_v4 = not prefer_v4
            else:
                conn.close()
                prefer_v4 = not prefer_v4

        # Fallback metadata only (if Cloudflare meta didn't return JSON)
        try:
            meta = fetch_network_metadata(timeout=3.5)
            return meta, None, _get_last_prefer_ipv4()
        except Exception:
            return None, None, _get_last_prefer_ipv4()

    def _refresh_meta_async(self, ssl_ctx: ssl.SSLContext) -> None:
        """Refresh ISP/location/node metadata quietly in background without delaying test start."""
        def worker() -> None:
            meta, warm, _v4 = self._fetch_meta_and_warm_conn(ssl_ctx)
            if warm is not None:
                try:
                    warm.close()
                except Exception:
                    pass
            if meta is not None and not self._cancel_event.is_set():
                self._emit(meta=meta)

        threading.Thread(target=worker, name="NetStatsMetaRefresh", daemon=True).start()

    def _run_test(self) -> None:
        ssl_ctx = _get_shared_ssl_context()
        warm_conn: Optional[_FastHTTPSConnection] = None
        prefer_v4 = _get_last_prefer_ipv4()
        try:
            # 1. Start immediately if initial metadata was already resolved at app startup;
            #    otherwise resolve metadata via parallel Happy Eyeballs and reuse warm socket.
            if self._state.meta is not None:
                self._emit(phase="ping", progress=0.06)
            else:
                meta, warm_conn, prefer_v4 = self._fetch_meta_and_warm_conn(ssl_ctx)
                if self._cancel_event.is_set():
                    self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                    return
                if meta is None and self._state.meta is None:
                    raise RuntimeError("No internet response — check connection and retry")
                if meta is not None:
                    self._emit(meta=meta, phase="ping", progress=0.08)
                else:
                    self._emit(phase="ping", progress=0.08)

            # 2. Ping & jitter (reusing warm socket + automatic reconnect/fallback)
            ping_ms, jitter_ms, prefer_v4 = self._measure_ping(
                ssl_ctx, warm_conn=warm_conn, prefer_ipv4=prefer_v4
            )
            warm_conn = None
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            if ping_ms is None:
                raise RuntimeError("Ping probes timed out — check network and retry")
            self._emit(ping_ms=ping_ms, jitter_ms=jitter_ms, phase="download", progress=0.0)

            # 3. Multi-stream download
            dl_mbps, dl_peak, dl_hist = self._measure_download(ssl_ctx, prefer_ipv4=prefer_v4)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(
                download_mbps=dl_mbps,
                peak_download_mbps=dl_peak,
                download_history=dl_hist,
                live_mbps=0.0,
                phase="upload",
                progress=0.0,
            )

            # 4. Multi-stream chunked upload
            ul_mbps, ul_peak, ul_hist = self._measure_upload(ssl_ctx, prefer_ipv4=prefer_v4)
            if self._cancel_event.is_set():
                self._emit(phase="cancelled", progress=0.0, live_mbps=0.0)
                return
            self._emit(
                upload_mbps=ul_mbps,
                peak_upload_mbps=ul_peak,
                upload_history=ul_hist,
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
        finally:
            if warm_conn is not None:
                try:
                    warm_conn.close()
                except Exception:
                    pass

    def _measure_ping(
        self,
        ssl_ctx: ssl.SSLContext,
        warm_conn: Optional[_FastHTTPSConnection] = None,
        prefer_ipv4: bool = False,
    ) -> tuple[Optional[float], Optional[float], bool]:
        """Measure latency & jitter with per-probe retry and IPv4/IPv6 fallback."""
        conn = warm_conn
        is_fresh_conn = conn is None
        steady_samples: list[float] = []
        fallback_samples: list[float] = []
        target_samples = 5
        max_attempts = 10
        consecutive_failures = 0

        try:
            for _ in range(max_attempts):
                if self._cancel_event.is_set() or len(steady_samples) >= target_samples:
                    break
                if conn is None:
                    conn = _FastHTTPSConnection(
                        _CF_HOST,
                        timeout=4.5,
                        context=ssl_ctx,
                        prefer_ipv4=prefer_ipv4,
                        connect_timeout=2.4,
                    )
                    is_fresh_conn = True

                try:
                    t0 = time.perf_counter()
                    conn.request("GET", "/__down?bytes=0", headers=_HEADERS)
                    resp = conn.getresponse()
                    resp.read()
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    consecutive_failures = 0
                    prefer_ipv4 = getattr(conn, "connected_ipv4", prefer_ipv4)
                    if is_fresh_conn:
                        # First call on a brand-new socket includes TCP+TLS handshake; keep only as backup.
                        fallback_samples.append(elapsed_ms)
                        is_fresh_conn = False
                    else:
                        steady_samples.append(elapsed_ms)
                except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError):
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                    consecutive_failures += 1
                    prefer_ipv4 = not prefer_ipv4
                    if (
                        consecutive_failures >= 4
                        and not steady_samples
                        and not fallback_samples
                    ):
                        break
                    self._cancel_event.wait(timeout=0.10)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        chosen = steady_samples if steady_samples else fallback_samples
        ping_ms, jitter_ms = compute_ping_and_jitter(chosen)
        return ping_ms, jitter_ms, prefer_ipv4

    def _measure_download(
        self, ssl_ctx: ssl.SSLContext, prefer_ipv4: bool = False
    ) -> tuple[float, float, tuple[float, ...]]:
        if (time.monotonic() - self._meta_fetched_at) > 45.0:
            self._refresh_meta_async(ssl_ctx)
        duration = self.DOWNLOAD_SECONDS
        start_t = time.monotonic()
        end_t = start_t + duration
        counter_lock = threading.Lock()
        total_bytes = 0
        errors: list[Exception] = []

        def worker(worker_idx: int) -> None:
            nonlocal total_bytes
            use_v4 = prefer_ipv4 if worker_idx % 2 == 0 else not prefer_ipv4
            retries = 0
            while not self._cancel_event.is_set() and time.monotonic() < end_t and retries < 3:
                conn = _FastHTTPSConnection(
                    _CF_HOST, timeout=6.0, context=ssl_ctx, prefer_ipv4=use_v4, connect_timeout=2.4
                )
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
                    retries += 1
                    use_v4 = not use_v4
                    with counter_lock:
                        errors.append(exc)
                finally:
                    conn.close()

        threads = [
            threading.Thread(target=worker, args=(i,), daemon=True)
            for i in range(self.DOWNLOAD_STREAMS)
        ]
        for t in threads:
            t.start()

        return self._collect_phase_samples(
            threads=threads,
            duration=duration,
            warmup_seconds=0.8,
            start_t=start_t,
            end_t=end_t,
            read_bytes=lambda: self._read_locked_count(counter_lock, lambda: total_bytes),
            has_errors=lambda: bool(errors),
            first_error=lambda: str(errors[0]),
            phase_label="Download",
            is_download=True,
        )

    @staticmethod
    def _read_locked_count(lock: threading.Lock, getter: Callable[[], int]) -> int:
        with lock:
            return getter()

    def _collect_phase_samples(
        self,
        threads: list[threading.Thread],
        duration: float,
        warmup_seconds: float,
        start_t: float,
        end_t: float,
        read_bytes: Callable[[], int],
        has_errors: Callable[[], bool],
        first_error: Callable[[], str],
        phase_label: str,
        is_download: bool,
    ) -> tuple[float, float, tuple[float, ...]]:
        """Shared sliding-window sampler for Download and Upload phases."""
        samples: deque[tuple[float, int]] = deque([(start_t, 0)])
        interval_samples: list[float] = []
        chart_history: list[float] = []
        last_sample_t = start_t
        peak_mbps = 0.0

        while not self._cancel_event.is_set():
            now = time.monotonic()
            if now >= end_t:
                break
            self._cancel_event.wait(timeout=0.08)
            now = time.monotonic()
            curr_bytes = read_bytes()
            samples.append((now, curr_bytes))
            while len(samples) > 2 and (now - samples[1][0]) >= 0.55:
                samples.popleft()
            ref_t, ref_bytes = samples[0]
            dt = now - ref_t
            if dt > 0.05:
                inst_mbps = ((curr_bytes - ref_bytes) * 8.0) / (dt * 1_000_000.0)
                if inst_mbps > peak_mbps:
                    peak_mbps = inst_mbps
                if (now - start_t) >= warmup_seconds and (now - last_sample_t) >= 0.20:
                    interval_samples.append(inst_mbps)
                    last_sample_t = now
                if not chart_history or (now - start_t) >= len(chart_history) * 0.16:
                    chart_history.append(inst_mbps)
                frac = min(1.0, (now - start_t) / duration)
                if is_download:
                    self._emit(
                        live_mbps=inst_mbps,
                        download_mbps=inst_mbps,
                        peak_download_mbps=peak_mbps,
                        download_history=tuple(chart_history),
                        progress=frac,
                    )
                else:
                    self._emit(
                        live_mbps=inst_mbps,
                        upload_mbps=inst_mbps,
                        peak_upload_mbps=peak_mbps,
                        upload_history=tuple(chart_history),
                        progress=frac,
                    )

        for t in threads:
            t.join(timeout=1.5)

        if self._cancel_event.is_set():
            return 0.0, 0.0, ()
        final_bytes = read_bytes()
        if not interval_samples and final_bytes == 0 and has_errors():
            raise RuntimeError(f"{phase_label} failed: {first_error()}")
        if interval_samples:
            sustained = compute_sustained_mbps(interval_samples)
        else:
            elapsed = max(0.1, time.monotonic() - start_t)
            sustained = (final_bytes * 8.0) / (elapsed * 1_000_000.0)
        return sustained, max(peak_mbps, sustained), tuple(chart_history)

    def _measure_upload(
        self, ssl_ctx: ssl.SSLContext, prefer_ipv4: bool = False
    ) -> tuple[float, float, tuple[float, ...]]:
        duration = self.UPLOAD_SECONDS
        start_t = time.monotonic()
        end_t = start_t + duration
        counter_lock = threading.Lock()
        total_bytes = 0
        errors: list[Exception] = []
        block = b"0" * 16384

        def worker(worker_idx: int) -> None:
            nonlocal total_bytes
            use_v4 = prefer_ipv4 if worker_idx % 2 == 0 else not prefer_ipv4
            retries = 0
            blocks_per_req = 16
            while not self._cancel_event.is_set() and time.monotonic() < end_t and retries < 3:
                conn = _FastHTTPSConnection(
                    _CF_HOST, timeout=8.0, context=ssl_ctx, prefer_ipv4=use_v4, connect_timeout=2.4
                )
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
                        if (time.monotonic() - req_t0) < 0.35 and blocks_per_req < 64:
                            blocks_per_req = min(64, blocks_per_req * 2)
                except Exception as exc:
                    retries += 1
                    use_v4 = not use_v4
                    with counter_lock:
                        errors.append(exc)
                finally:
                    conn.close()

        threads = [
            threading.Thread(target=worker, args=(i,), daemon=True)
            for i in range(self.UPLOAD_STREAMS)
        ]
        for t in threads:
            t.start()

        return self._collect_phase_samples(
            threads=threads,
            duration=duration,
            warmup_seconds=0.7,
            start_t=start_t,
            end_t=end_t,
            read_bytes=lambda: self._read_locked_count(counter_lock, lambda: total_bytes),
            has_errors=lambda: bool(errors),
            first_error=lambda: str(errors[0]),
            phase_label="Upload",
            is_download=False,
        )
