"""Unit tests for speed test calculations, ISP/node parsing, interface detection, and tray helpers."""

from __future__ import annotations

import http.client
import socket
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

from netstats.theme import DARK_THEME, LIGHT_THEME, get_system_theme, get_ui_fonts, is_system_dark_mode
from installer.setup_app import compute_payload_size_bytes, format_size_mb, register_uninstall_entry
from netstats.uninstaller import perform_uninstall

from netstats.monitor import (
    WindowsAdapterMeta,
    _parse_macos_hardware_ports,
    calculate_mbps,
    calculate_rates,
    classify_interface,
    discover_interfaces,
    format_bytes_per_sec,
    format_bytes_total,
    format_mbps,
    format_mbps_value,
    select_best_interface,
)
from netstats.speedtest import (
    NetworkMeta,
    SpeedTestRunner,
    SpeedTestState,
    compute_ping_and_jitter,
    compute_sustained_mbps,
    haversine_km,
    parse_cloudflare_meta,
    parse_ipinfo_meta,
)
from netstats.tray import (
    TrayManager,
    create_app_icon_image,
    create_tk_png_bytes,
    format_tray_tooltip,
    is_tray_supported,
)


def _addr(family: int, address: str) -> SimpleNamespace:
    return SimpleNamespace(family=family, address=address)


def _stat(isup: bool, speed: int = 100) -> SimpleNamespace:
    return SimpleNamespace(isup=isup, speed=speed)


class TestSpeedMathAndFormatting:
    def test_calculate_mbps_and_bps(self) -> None:
        mbps, bps = calculate_rates(1_000_000, 2_250_000, 1.0)
        assert mbps == pytest.approx(10.0)
        assert bps == pytest.approx(1_250_000.0)
        assert calculate_mbps(0, 2_500_000, 2.0) == pytest.approx(10.0)

    def test_calculate_mbps_handles_wrap_and_zero_elapsed(self) -> None:
        assert calculate_mbps(5_000, 1_000, 1.0) == 0.0
        assert calculate_mbps(1_000, 5_000, 0.0) == 0.0
        assert calculate_mbps(1_000, 5_000, -0.5) == 0.0

    def test_format_helpers(self) -> None:
        assert format_mbps_value(-3.0) == "0.00"
        assert format_mbps_value(0.0) == "0.00"
        assert format_mbps_value(12.345) == "12.35"
        assert format_mbps_value(145.67) == "145.7"
        assert format_mbps(8.5) == "8.50 Mbps"
        assert format_bytes_per_sec(1536) == "1.5 KB/s"
        assert format_bytes_total(10 * 1024) == "10 KB"


class TestSpeedTestEngineHelpers:
    def test_haversine_distance(self) -> None:
        # Kozhikode (11.248, 75.780) to Chennai (12.990, 80.169) ~ 515 km
        dist = haversine_km(11.24802, 75.7804, 12.990005, 80.169296)
        assert 480.0 < dist < 550.0

    def test_parse_cloudflare_meta(self) -> None:
        raw = {
            "clientIp": "157.51.211.64",
            "asn": 55836,
            "asOrganization": "Reliance Jio Infocomm Limited",
            "city": "Kozhikode",
            "region": "Kerala",
            "country": "IN",
            "latitude": "11.24802",
            "longitude": "75.7804",
            "colo": {
                "iata": "MAA",
                "city": "Chennai",
                "cca2": "IN",
                "lat": 12.990005,
                "lon": 80.169296,
            },
        }
        meta = parse_cloudflare_meta(raw)
        assert meta.isp == "Reliance Jio Infocomm Limited"
        assert meta.asn == "AS55836"
        assert meta.client_location == "Kozhikode, Kerala, IN"
        assert meta.server_location == "Chennai, IN"
        assert meta.server_code == "MAA"
        assert meta.distance_km is not None and 480.0 < meta.distance_km < 550.0

    def test_parse_ipinfo_meta(self) -> None:
        raw = {
            "ip": "157.51.211.64",
            "city": "Nilambur",
            "region": "Kerala",
            "country": "IN",
            "org": "AS55836 Reliance Jio Infocomm Limited",
        }
        meta = parse_ipinfo_meta(raw)
        assert meta.asn == "AS55836"
        assert meta.isp == "Reliance Jio Infocomm Limited"
        assert meta.client_location == "Nilambur, Kerala, IN"

    def test_compute_ping_and_jitter(self) -> None:
        ping, jitter = compute_ping_and_jitter([70.0, 60.0, 80.0, 65.0])
        assert ping == pytest.approx(67.5)
        # |60-70|=10, |80-60|=20, |65-80|=15 -> avg=15.0
        assert jitter == pytest.approx(15.0)
        assert compute_ping_and_jitter([]) == (None, None)

    def test_compute_sustained_mbps_trims_low_outliers(self) -> None:
        # Lowest 30% (10, 20) dropped; average of (100, 120, 140, 160, 180, 200) = 150
        samples = [10.0, 20.0, 100.0, 120.0, 140.0, 160.0, 180.0, 200.0]
        assert compute_sustained_mbps(samples) == pytest.approx(150.0)

    def test_measure_ping_recovers_from_transient_disconnect_and_timeout(self) -> None:
        runner = SpeedTestRunner()

        class FlakyConn:
            def __init__(self, fail_on_calls: set[int]) -> None:
                self.calls = 0
                self.fail_on = fail_on_calls

            def request(self, *_args, **_kwargs) -> None:
                self.calls += 1
                if self.calls in self.fail_on:
                    raise http.client.RemoteDisconnected("transient drop")

            def getresponse(self):
                return SimpleNamespace(read=lambda: b"")

            def close(self) -> None:
                pass

        warm = FlakyConn({2})
        replacement = FlakyConn(set())
        with patch("netstats.speedtest._FastHTTPSConnection", return_value=replacement):
            ping_ms, jitter_ms, prefer_v4 = runner._measure_ping(
                ssl.create_default_context(), warm_conn=warm, prefer_ipv4=False  # type: ignore[arg-type]
            )
        assert ping_ms is not None and ping_ms >= 0.0
        assert jitter_ms is not None and jitter_ms >= 0.0
        assert prefer_v4 is True


class TestInterfaceClassificationAndDiscovery:
    def test_classify_wifi_by_windows_metadata_and_name(self) -> None:
        kind, is_virtual = classify_interface(
            "Wireless Link",
            win_meta=WindowsAdapterMeta(media_subtype=2, pnp_instance_id="PCI\\VEN_8086"),
        )
        assert (kind, is_virtual) == ("Wi-Fi", False)
        assert classify_interface("WiFi") == ("Wi-Fi", False)

    def test_classify_ethernet_and_virtual_adapters(self) -> None:
        assert classify_interface("Ethernet 2") == ("Ethernet", False)
        assert classify_interface("vEthernet (Default Switch)") == ("Virtual", True)
        assert classify_interface(
            "Ethernet 4",
            mac_addresses=("0A-00-27-00-00-09",),
            win_meta=WindowsAdapterMeta(media_subtype=None, pnp_instance_id="ROOT\\NET\\0000"),
        ) == ("Virtual", True)

    def test_discover_excludes_loopback_and_down_and_prioritizes_default_route(self) -> None:
        af_link = getattr(psutil, "AF_LINK", -1)
        stats = {
            "Loopback Pseudo-Interface 1": _stat(True, 1073),
            "WiFi": _stat(False, 0),
            "Ethernet 4": _stat(True, 1000),
            "Ethernet 2": _stat(True, 0),
        }
        addrs = {
            "Loopback Pseudo-Interface 1": [_addr(socket.AF_INET, "127.0.0.1")],
            "WiFi": [_addr(socket.AF_INET, "169.254.175.176")],
            "Ethernet 4": [
                _addr(af_link, "0A-00-27-00-00-09"),
                _addr(socket.AF_INET, "192.168.56.1"),
            ],
            "Ethernet 2": [
                _addr(af_link, "0E-2F-77-64-6B-05"),
                _addr(socket.AF_INET, "10.173.18.136"),
            ],
        }
        meta = {
            "Ethernet 2": WindowsAdapterMeta(None, "USB\\VID_22B8"),
            "Ethernet 4": WindowsAdapterMeta(None, "ROOT\\NET\\0000"),
        }

        discovered = discover_interfaces(
            stats_map=stats,
            addrs_map=addrs,
            default_route_ips={"10.173.18.136"},
            win_meta_map=meta,
        )

        names = [iface.name for iface in discovered]
        assert "Loopback Pseudo-Interface 1" not in names
        assert "WiFi" not in names
        assert names[0] == "Ethernet 2"
        best = select_best_interface(discovered)
        assert best is not None
        assert best.name == "Ethernet 2"


class TestTrayHelpers:
    def test_tray_tooltip_idle_and_done_stay_within_win32_limit(self) -> None:
        meta = NetworkMeta(
            isp="Reliance Jio Infocomm Limited",
            asn="AS55836",
            client_ip="157.51.211.64",
            client_location="Kozhikode, Kerala, IN",
            server_location="Chennai, IN",
            server_code="MAA",
            distance_km=517.0,
        )
        idle = SpeedTestState("idle", 0.0, None, None, 0.0, None, None, None, None, (), (), meta)
        tip_idle = format_tray_tooltip(idle, "A" * 120, "Wi-Fi")
        assert len(tip_idle) <= 120
        assert "Reliance Jio" in tip_idle

        done = SpeedTestState("done", 1.0, 68.4, 5.2, 0.0, 321.4, 12.8, 350.0, 15.0, (321.4,), (12.8,), meta)
        tip_done = format_tray_tooltip(done, "Ethernet 2", "Ethernet")
        assert len(tip_done) <= 120
        assert "321.4" in tip_done
        assert "12.80" in tip_done

    def test_icon_generation(self) -> None:
        img = create_app_icon_image(64)
        assert img.size == (64, 64)
        png_bytes = create_tk_png_bytes(32)
        assert png_bytes.startswith(b"\x89PNG")


class TestSystemThemeDetection:
    def test_system_theme_follows_apps_use_light_theme(self) -> None:
        key_ctx = MagicMock()
        key_ctx.__enter__.return_value = key_ctx
        fake_winreg = SimpleNamespace(
            HKEY_CURRENT_USER=object(),
            OpenKey=MagicMock(return_value=key_ctx),
            QueryValueEx=MagicMock(return_value=(0, 4)),
        )
        with (
            patch("netstats.theme.sys.platform", "win32"),
            patch("netstats.theme.winreg", fake_winreg),
        ):
            assert is_system_dark_mode() is True
            assert get_system_theme() == DARK_THEME

        fake_winreg.QueryValueEx.return_value = (1, 4)
        with (
            patch("netstats.theme.sys.platform", "win32"),
            patch("netstats.theme.winreg", fake_winreg),
        ):
            assert is_system_dark_mode() is False
            assert get_system_theme() == LIGHT_THEME


class TestInstallerAndUninstaller:
    def test_payload_size_and_format(self, tmp_path) -> None:
        fake_exe = tmp_path / "NetStats.exe"
        fake_ico = tmp_path / "netstats.ico"
        fake_exe.write_bytes(b"x" * (2 * 1024 * 1024))
        fake_ico.write_bytes(b"y" * 1024)
        total = compute_payload_size_bytes(fake_exe, fake_ico)
        assert total == 2 * 1024 * 1024 + 1024
        assert format_size_mb(total) == "2.0 MB"

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows-only installer registry and shortcuts")
    def test_register_uninstall_and_perform_uninstall(self, tmp_path) -> None:
        install_dir = tmp_path / "NetStats"
        install_dir.mkdir()
        exe_path = install_dir / "NetStats.exe"
        ico_path = install_dir / "NetStats.ico"
        exe_path.write_bytes(b"exe")
        ico_path.write_bytes(b"ico")

        fake_key = MagicMock()
        fake_key.__enter__.return_value = fake_key
        with (
            patch("installer.setup_app.winreg.CreateKey", return_value=fake_key) as mock_create,
            patch("installer.setup_app.winreg.SetValueEx") as mock_set,
        ):
            register_uninstall_entry(install_dir, exe_path, ico_path, 18_000_000)
            mock_create.assert_called_once()
            written = {call.args[1]: call.args[4] for call in mock_set.call_args_list}
            assert written["DisplayName"] == "NetStats"
            assert "--uninstall" in written["UninstallString"]

        desktop_lnk = tmp_path / "Desktop" / "NetStats.lnk"
        desktop_lnk.parent.mkdir()
        desktop_lnk.write_bytes(b"lnk")
        sm_dir = tmp_path / "StartMenu" / "NetStats"
        sm_dir.mkdir(parents=True)
        (sm_dir / "NetStats.lnk").write_bytes(b"lnk")

        with (
            patch("netstats.uninstaller.get_desktop_shortcut_path", return_value=desktop_lnk),
            patch("netstats.uninstaller.get_start_menu_dir", return_value=sm_dir),
            patch("netstats.uninstaller.winreg.DeleteKey") as mock_del,
        ):
            perform_uninstall(install_dir, schedule_self_delete=False)
            mock_del.assert_called_once()
            assert not desktop_lnk.exists()
            assert not sm_dir.exists()
            assert not ico_path.exists()
            assert not exe_path.exists()


class TestStartupOptimization:
    def test_happy_eyeballs_connect_wins_on_faster_family_when_primary_stalls(self) -> None:
        import socket as std_socket
        import time as std_time
        from netstats.speedtest import _FastHTTPSConnection, _invalidate_dns_cache

        _invalidate_dns_cache("example.test", 443)
        fake_infos = [
            (std_socket.AF_INET6, std_socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
            (std_socket.AF_INET, std_socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
        ]
        winner_sock = MagicMock()

        def fake_single(self, family, socktype, proto, sockaddr):
            if family == std_socket.AF_INET6:
                std_time.sleep(0.5)
                raise OSError("ipv6 stalled")
            return winner_sock

        conn = _FastHTTPSConnection("example.test", timeout=2.0, connect_timeout=1.5)
        with (
            patch("netstats.speedtest.socket.getaddrinfo", return_value=fake_infos),
            patch.object(_FastHTTPSConnection, "_connect_single", fake_single),
        ):
            t0 = std_time.perf_counter()
            conn.connect()
            elapsed = std_time.perf_counter() - t0

        assert conn.sock is winner_sock
        assert conn.connected_ipv4 is True
        assert elapsed < 0.35

    def test_runner_skips_blocking_meta_when_initial_meta_cached(self) -> None:
        from netstats.speedtest import SpeedTestRunner

        meta = NetworkMeta(
            isp="Test ISP",
            asn="AS123",
            client_ip="1.2.3.4",
            client_location="City, IN",
            server_location="Chennai, IN",
            server_code="MAA",
            distance_km=100.0,
        )
        runner = SpeedTestRunner()
        runner.set_initial_meta(meta)
        phases: list[str] = []
        runner._on_update = lambda st: phases.append(st.phase)

        with (
            patch.object(runner, "_fetch_meta_and_warm_conn") as mock_meta,
            patch.object(runner, "_measure_ping", return_value=(42.0, 4.0, True)),
            patch.object(runner, "_measure_download", return_value=(250.0, 290.0, (250.0,))),
            patch.object(runner, "_measure_upload", return_value=(25.0, 30.0, (25.0,))),
        ):
            runner.start()
            runner._thread.join(timeout=2.0)

        mock_meta.assert_not_called()
        assert phases[:3] == ["connecting", "ping", "download"]
        assert runner.state.phase == "done"
        assert runner.state.download_mbps == 250.0


class TestCrossPlatformSupport:
    def test_macos_and_linux_system_theme_detection(self) -> None:
        dark_res = SimpleNamespace(returncode=0, stdout="Dark\n", stderr="")
        light_res = SimpleNamespace(returncode=1, stdout="", stderr="The domain/default pair does not exist")
        with (
            patch("netstats.theme.sys.platform", "darwin"),
            patch("netstats.theme.subprocess.run", return_value=dark_res),
        ):
            assert is_system_dark_mode() is True
            assert get_system_theme() == DARK_THEME

        with (
            patch("netstats.theme.sys.platform", "darwin"),
            patch("netstats.theme.subprocess.run", return_value=light_res),
        ):
            assert is_system_dark_mode() is False
            assert get_system_theme() == LIGHT_THEME

        gnome_light = SimpleNamespace(returncode=0, stdout="'prefer-light'\n", stderr="")
        with (
            patch("netstats.theme.sys.platform", "linux"),
            patch.dict("os.environ", {"GTK_THEME": ""}, clear=False),
            patch("netstats.theme.shutil.which", return_value="/usr/bin/gsettings"),
            patch("netstats.theme.subprocess.run", return_value=gnome_light),
        ):
            assert is_system_dark_mode() is False

        assert len(get_ui_fonts()) == 2

    def test_macos_and_linux_interface_classification(self) -> None:
        sample = (
            "Hardware Port: Wi-Fi\n"
            "Device: en0\n"
            "Ethernet Address: aa:bb:cc:dd:ee:ff\n\n"
            "Hardware Port: USB 10/100/1000 LAN\n"
            "Device: en7\n"
            "Ethernet Address: 11:22:33:44:55:66\n"
        )
        mac_meta = _parse_macos_hardware_ports(sample)
        assert classify_interface("en0", win_meta=mac_meta.get("en0")) == ("Wi-Fi", False)
        assert classify_interface("en7", win_meta=mac_meta.get("en7")) == ("Ethernet", False)
        assert classify_interface("wlp2s0") == ("Wi-Fi", False)
        assert classify_interface("enx001122334455") == ("Ethernet", False)

    def test_tray_graceful_fallback_when_pystray_unavailable(self) -> None:
        idle = SpeedTestState("idle", 0.0, None, None, 0.0, None, None, None, None, (), (), None)
        with patch("netstats.tray.pystray", None):
            assert is_tray_supported() is False
            mgr = TrayManager(lambda: None, lambda: None, lambda: None)
            assert mgr.start(idle, "eth0", "Ethernet") is False
