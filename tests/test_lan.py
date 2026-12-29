"""Tests for EasyTier P2P Virtual LAN core, invite codec, TOML rendering, lifecycle, and CLI."""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any, Self

import pytest

from vitrine.cli import _build_parser
from vitrine.cli import main as cli_main
from vitrine.core.config import load_config, update_config
from vitrine.core.lan import (
    _CLI_JSON_MAX_BYTES,
    COMMUNITY_RELAY_DIRECTORY_URL,
    COMMUNITY_RELAY_SEEDS,
    COMMUNITY_RELAY_URI,
    DEFAULT_LISTEN_PORT,
    INVITE_PREFIX,
    MAX_INVITE_BYTES,
    LanManager,
    LanRoomConfig,
    RelayRequiredError,
    RelayUnreachableError,
    _file_has_cap_net_admin,
    _is_public_ip,
    _parse_easytier_peer_latencies_by_id,
    _parse_optional_float,
    _parse_probe_log_events,
    _toml_str,
    decode_invite,
    discover_community_relays,
    encode_invite,
    format_setcap_hint,
    generate_room_config,
    host_endpoints_from_report,
    parse_easytier_node_json,
    parse_easytier_peers_json,
    probe_reachability,
    probe_relay_latency,
    probe_relay_reachable,
    probe_relays_with_easytier_handshake,
    render_easytier_toml,
    select_best_public_relays,
    select_fastest_public_relay,
    validate_peer_uri,
    validate_secret_entropy,
    verify_relays_reachable,
)
from vitrine.core.paths import resolve_paths
from vitrine.runners.manager import RuntimeManager

# ---------------------------------------------------------------------------
# Room Generation & Mode Invariants
# ---------------------------------------------------------------------------


def test_generate_room_config_entropy_cidr_and_modes() -> None:
    cfg1 = generate_room_config(mode="friend_host", room_name="Coop Night")
    cfg2 = generate_room_config(mode="friend_host")

    assert len(cfg1.network_name) >= 32
    assert len(cfg1.network_secret) >= 32
    assert cfg1.network_name != cfg2.network_name
    assert cfg1.network_secret != cfg2.network_secret

    net = ipaddress.IPv4Network(cfg1.cidr, strict=True)
    assert net.prefixlen == 24
    assert net.subnet_of(ipaddress.IPv4Network("100.120.0.0/16"))
    assert cfg1.host_ip == str(net.network_address + 1)
    assert cfg1.host_cidr == f"{cfg1.host_ip}/24"

    # friend_host MUST NEVER silently include community relay
    assert cfg1.peers == ()
    assert COMMUNITY_RELAY_URI not in cfg1.peers
    assert all("public.easytier.top" not in p for p in cfg1.peers)

    # friend_host preserves explicit host endpoints without adding community relay
    cfg_fh_ep = generate_room_config(
        mode="friend_host",
        host_endpoints=["tcp://[2001:db8::1]:11010", "udp://203.0.113.10:11010"],
    )
    assert cfg_fh_ep.peers == ("tcp://[2001:db8::1]:11010", "udp://203.0.113.10:11010")
    assert COMMUNITY_RELAY_URI not in cfg_fh_ep.peers

    # custom_relay requires at least one relay URI
    with pytest.raises(ValueError, match="custom_relay"):
        generate_room_config(mode="custom_relay")

    cfg_custom = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.net:11010", "tcp://relay.example.net:11010"],
    )
    assert cfg_custom.peers == ("tcp://relay.example.net:11010",)

    # community_relay no longer injects dead public.easytier.top by default
    with pytest.raises(RelayRequiredError, match="community_relay"):
        generate_room_config(mode="community_relay")

    # community_relay with explicit relays validates and preserves them without dead default
    cfg_comm = generate_room_config(
        mode="community_relay",
        relays=["udp://extra.example.net:11011"],
    )
    assert cfg_comm.peers == ("udp://extra.example.net:11011",)
    assert COMMUNITY_RELAY_URI not in cfg_comm.peers


# ---------------------------------------------------------------------------
# Invite Codec & Validation Negative Controls
# ---------------------------------------------------------------------------


def _craft_raw_invite(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return INVITE_PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def test_invite_roundtrip_all_modes() -> None:
    for cfg in (
        generate_room_config(
            mode="friend_host",
            host_endpoints=["tcp://[2001:db8::42]:11010", "udp://198.51.100.7:11010"],
            room_name="Starcraft LAN",
            listen_port=12345,
        ),
        generate_room_config(
            mode="custom_relay",
            relays=["wss://relay.example.org:443/et", "quic://relay.example.org:11012"],
            room_name="Private VPS",
        ),
        generate_room_config(
            mode="community_relay",
            relays=["tcp://community.example.net:11010"],
            room_name="Public Relay",
        ),
    ):
        token = encode_invite(cfg)
        assert token.startswith(INVITE_PREFIX)
        decoded = decode_invite(token)
        assert decoded == cfg


def test_invite_negative_controls() -> None:
    valid_cfg = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.com:11010"],
        room_name="ValidRoom",
    )
    base_payload: dict[str, Any] = {
        "v": 1,
        "n": valid_cfg.network_name,
        "s": valid_cfg.network_secret,
        "cidr": valid_cfg.cidr,
        "peers": list(valid_cfg.peers),
        "mode": valid_cfg.mode,
        "room": valid_cfg.room_name,
        "port": valid_cfg.listen_port,
    }

    # 1. Oversized invite (> 8 KiB) rejected before decode
    huge_token = INVITE_PREFIX + ("A" * (MAX_INVITE_BYTES + 16))
    with pytest.raises(ValueError, match="maximum size"):
        decode_invite(huge_token)

    # 2. Unknown JSON field rejected
    bad_key = dict(base_payload, extra_field="injected")
    with pytest.raises(ValueError, match="Unknown keys"):
        decode_invite(_craft_raw_invite(bad_key))

    # 3. Unsupported version
    with pytest.raises(ValueError, match="version"):
        decode_invite(_craft_raw_invite(dict(base_payload, v=2)))

    # 4. Weak secrets rejected
    for weak in (
        "aaaaaaaaaaaaaaaa",
        "1234567890123456",
        "abcdefghijklmnop",
        "short123",
        "ab12ab12ab12ab12",
        "has space inside 12345",
    ):
        with pytest.raises(ValueError):
            validate_secret_entropy(weak)
        with pytest.raises(ValueError):
            decode_invite(_craft_raw_invite(dict(base_payload, s=weak)))

    # 5. Unsafe / public / non-/24 CIDRs rejected
    for bad_cidr in (
        "0.0.0.0/0",
        "8.8.8.0/24",
        "127.0.0.0/24",
        "169.254.1.0/24",
        "100.120.42.0/16",
        "100.120.42.1/24",
    ):
        with pytest.raises(ValueError):
            decode_invite(_craft_raw_invite(dict(base_payload, cidr=bad_cidr)))

    # 6. Disallowed URI schemes and malformed URIs rejected
    for bad_uri in (
        "file:///etc/passwd",
        "http://example.com:80",
        "https://example.com:443",
        "javascript:alert(1)",
        "tcp://0.0.0.0:11010",
        "tcp://[::]:11010",
        "tcp://user@relay.example.com:11010",
        "tcp://relay.example.com:11010?k=v",
        "tcp://relay.example.com:11010#frag",
        "tcp://relay.example.com:70000",
        "tcp://relay.example.com:11010/badpath",
        "tcp://relay.example.com:11010\n[flags]",
    ):
        with pytest.raises(ValueError):
            validate_peer_uri(bad_uri)
        with pytest.raises(ValueError):
            decode_invite(_craft_raw_invite(dict(base_payload, peers=[bad_uri])))

    # 7. Control characters / TOML injection in room name rejected
    for bad_room in (
        "room\n[flags]\nno_tun = true",
        "room\r\nheader",
        "room\x00null",
        "x" * 60,
    ):
        with pytest.raises(ValueError):
            decode_invite(_craft_raw_invite(dict(base_payload, room=bad_room)))


# ---------------------------------------------------------------------------
# TOML Rendering & Schema Validation via tomllib
# ---------------------------------------------------------------------------


def test_render_easytier_toml_host_joiner_and_windows() -> None:
    cfg_fh = generate_room_config(
        mode="friend_host",
        host_endpoints=["tcp://203.0.113.5:11010", "udp://[2001:db8::5]:11010"],
        listen_port=11010,
    )

    # 1. Linux Host (friend_host): deterministic ipv4, dhcp=false, listeners, dev_name in [flags], no self-loop peer
    host_toml = render_easytier_toml(cfg_fh, is_host=True, for_windows=False, hostname="host-pc")
    parsed_host = tomllib.loads(host_toml)
    assert parsed_host["ipv4"] == cfg_fh.host_cidr
    assert parsed_host["dhcp"] is False
    assert parsed_host["listeners"] == ["tcp://0.0.0.0:11010", "udp://0.0.0.0:11010"]
    assert "tcp://[::]:11010" not in parsed_host["listeners"]
    assert "udp://[::]:11010" not in parsed_host["listeners"]
    assert "peer" not in parsed_host  # No self-loop in friend_host mode
    assert "rpc_portal" not in parsed_host
    assert "proxy_networks" not in parsed_host
    assert parsed_host["routes"] == ["255.255.255.255/32"]
    assert "dev_name" not in parsed_host  # Must be inside [flags], NOT top-level
    assert parsed_host["flags"]["dev_name"] == "vitrine0"
    assert parsed_host["network_identity"]["network_name"] == cfg_fh.network_name
    assert parsed_host["network_identity"]["network_secret"] == cfg_fh.network_secret

    flags = parsed_host["flags"]
    assert flags["enable_encryption"] is True
    assert flags["encryption_algorithm"] == "aes-gcm"
    assert flags["enable_ipv6"] is True
    assert flags["private_mode"] is True
    assert flags["multi_thread"] is True
    assert flags["latency_first"] is True
    assert flags["enable_exit_node"] is False
    assert flags["accept_dns"] is False
    assert flags["no_tun"] is False
    assert flags["disable_p2p"] is False
    assert flags["disable_udp_hole_punching"] is False
    assert flags["enable_udp_broadcast_relay"] is True
    assert flags["relay_network_whitelist"] == ""

    # 2. Linux Joiner: dhcp=true, no ipv4, dev_name="vitrine0", includes peers
    join_toml = render_easytier_toml(cfg_fh, is_host=False, for_windows=False, hostname="friend")
    parsed_join = tomllib.loads(join_toml)
    assert "ipv4" not in parsed_join
    assert parsed_join["dhcp"] is True
    assert parsed_join["listeners"] == []
    assert parsed_join["routes"] == ["255.255.255.255/32"]
    assert parsed_join["flags"]["dev_name"] == "vitrine0"
    assert [p["uri"] for p in parsed_join["peer"]] == list(cfg_fh.peers)
    assert "rpc_portal" not in parsed_join

    # 3. Windows export: dhcp=true, no ipv4, NO dev_name anywhere, omits hostname by default
    win_default_toml = render_easytier_toml(cfg_fh, is_host=False, for_windows=True)
    parsed_win_default = tomllib.loads(win_default_toml)
    assert "hostname" not in parsed_win_default
    assert "ipv4" not in parsed_win_default
    assert parsed_win_default["dhcp"] is True
    assert "routes" not in parsed_win_default
    assert "dev_name" not in parsed_win_default
    assert "dev_name" not in parsed_win_default["flags"]
    assert "rpc_portal" not in parsed_win_default
    assert [p["uri"] for p in parsed_win_default["peer"]] == list(cfg_fh.peers)

    # 3b. Windows export with explicit hostname DOES emit sanitized hostname
    win_toml = render_easytier_toml(cfg_fh, is_host=False, for_windows=True, hostname="win-box")
    parsed_win = tomllib.loads(win_toml)
    assert parsed_win["hostname"] == "win-box"
    assert "ipv4" not in parsed_win
    assert parsed_win["dhcp"] is True
    assert "routes" not in parsed_win
    assert "dev_name" not in parsed_win
    assert "dev_name" not in parsed_win["flags"]
    assert "rpc_portal" not in parsed_win
    assert [p["uri"] for p in parsed_win["peer"]] == list(cfg_fh.peers)

    # 4. Host in custom_relay mode DOES emit relay [[peer]]
    cfg_relay = generate_room_config(
        mode="custom_relay",
        relays=["tcp://vps.example.net:11010"],
    )
    relay_host_toml = render_easytier_toml(cfg_relay, is_host=True, for_windows=False)
    parsed_relay_host = tomllib.loads(relay_host_toml)
    assert [p["uri"] for p in parsed_relay_host["peer"]] == ["tcp://vps.example.net:11010"]

    # 5. TOML injection resistance: hostname with newlines/quotes is sanitized safely
    safe_toml = render_easytier_toml(
        cfg_fh,
        is_host=False,
        for_windows=False,
        hostname='evil"\n[flags]\nenable_exit_node = true\n',
    )
    parsed_safe = tomllib.loads(safe_toml)
    assert parsed_safe["flags"]["enable_exit_node"] is False
    assert "\n" not in parsed_safe["hostname"]

    # Forged LanRoomConfig with control chars in secret must fail closed
    forged = LanRoomConfig(
        network_name=cfg_fh.network_name,
        network_secret='K9mP2vL7qX4wZ8nR"\n[flags]\nno_tun = true',
        cidr=cfg_fh.cidr,
    )
    with pytest.raises(ValueError):
        render_easytier_toml(forged, is_host=False)


# ---------------------------------------------------------------------------
# EasyTier CLI JSON Parsers
# ---------------------------------------------------------------------------


def test_parse_easytier_peers_and_node_json() -> None:
    direct_json = json.dumps(
        [
            {
                "ipv4": "100.120.42.1/24",
                "hostname": "host-linux",
                "cost": "Local",
                "lat_ms": "-",
                "loss_rate": "0.0%",
                "tunnel_proto": "-",
                "nat_type": "OpenInternet",
                "version": "2.7.2",
            },
            {
                "ipv4": "100.120.42.2",
                "hostname": "friend-win",
                "cost": "p2p",
                "lat_ms": "14.25",
                "loss_rate": "0.0%",
                "tunnel_proto": "udp",
                "nat_type": "FullCone",
                "version": "2.7.2",
            },
            {
                "cidr": "100.120.42.3/24",
                "hostname": "friend-relay",
                "cost": "relay(2)",
                "lat_ms": 48.5,
                "loss_rate": "0.5%",
                "tunnel_proto": "tcp",
                "nat_type": "Symmetric",
                "version": "2.7.2",
            },
        ]
    )
    peers = parse_easytier_peers_json(direct_json)
    assert len(peers) == 3
    assert peers[0].is_local is True
    assert peers[0].is_p2p is False
    assert peers[0].lat_ms is None

    assert peers[1].is_local is False
    assert peers[1].is_p2p is True
    assert peers[1].lat_ms == pytest.approx(14.25)

    assert peers[2].ipv4 == "100.120.42.3/24"
    assert peers[2].cost == "relay(2)"
    assert peers[2].is_p2p is False
    assert peers[2].lat_ms == pytest.approx(48.5)

    # Multi-instance wrapper unwrap
    wrapped = json.dumps(
        [{"instance_id": "inst-1", "result": json.loads(direct_json)}]
    )
    assert parse_easytier_peers_json(wrapped) == peers

    # Corrupt / empty JSON fails resiliently to []
    assert parse_easytier_peers_json("{not-json") == []
    assert parse_easytier_peers_json("") == []

    # Node JSON unwrap + corrupt fallback
    assert parse_easytier_node_json(
        json.dumps([{"instance_id": "1", "result": {"ipv4": "100.120.42.1"}}])
    ) == {"ipv4": "100.120.42.1"}
    assert parse_easytier_node_json("corrupt") == {}


# ---------------------------------------------------------------------------
# Reachability Probing (Deterministic Socket Mocks)
# ---------------------------------------------------------------------------


def _build_stun_xor_response(tx_id: bytes, ipv4: str, port: int) -> bytes:
    cookie = 0x2112A442
    xport = port ^ (cookie >> 16)
    xip = int(ipaddress.IPv4Address(ipv4)) ^ cookie
    attr = struct.pack("!HHBBHI", 0x0020, 8, 0, 0x01, xport, xip)
    header = struct.pack("!HHI12s", 0x0101, len(attr), cookie, tx_id)
    return header + attr


def test_probe_reachability_global_ipv6_and_stun(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeSocket:
        def __init__(self, family: int, sock_type: int) -> None:
            self.family = family
            self._connected: tuple[str, int] | None = None
            self._last_tx: bytes = b""
            self._last_dest: tuple[str, int] | None = None

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def settimeout(self, timeout: float) -> None:
            pass

        def connect(self, addr: tuple[str, int]) -> None:
            self._connected = addr

        def getsockname(self) -> tuple[str, int]:
            if self.family == socket.AF_INET6:
                return ("2606:4700:1234::10", 55555)
            return ("192.168.1.50", 55555)

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            self._last_dest = addr
            if addr[1] in (3478, 19302):
                self._last_tx = data[8:20]
            return len(data)

        def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int]]:
            assert self._last_dest is not None
            if self._last_dest[1] == 1900:
                raise TimeoutError("no upnp")
            resp = _build_stun_xor_response(self._last_tx, "203.0.113.42", 41234)
            return (resp, self._last_dest)

    monkeypatch.setattr("vitrine.core.lan.socket.socket", _FakeSocket)
    report = probe_reachability(timeout=1.0, listen_port=11010)
    assert report.has_ipv6 is True
    assert report.ipv6_addr == "2606:4700:1234::10"
    assert report.public_ipv4 == "203.0.113.42"
    assert report.mapped_port == 41234
    assert report.can_friend_host is True
    assert report.recommended_mode == "friend_host"


def test_probe_reachability_link_local_ipv6_filtered_and_stun_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _OfflineSocket:
        def __init__(self, family: int, sock_type: int) -> None:
            self.family = family

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def settimeout(self, timeout: float) -> None:
            pass

        def connect(self, addr: tuple[str, int]) -> None:
            pass

        def getsockname(self) -> tuple[str, int]:
            if self.family == socket.AF_INET6:
                return ("fe80::1%eth0", 55555)
            return ("10.0.0.5", 55555)

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            return len(data)

        def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int]]:
            raise TimeoutError("timed out")

    monkeypatch.setattr("vitrine.core.lan.socket.socket", _OfflineSocket)
    report = probe_reachability(timeout=0.5, listen_port=11010)
    assert report.has_ipv6 is False
    assert report.ipv6_addr is None
    assert report.public_ipv4 is None
    assert report.upnp_available is False
    assert report.can_friend_host is False
    assert report.recommended_mode == "custom_relay"
    assert report.warnings


def test_probe_reachability_nat_with_upnp(monkeypatch: pytest.MonkeyPatch) -> None:
    class _UpnpSocket:
        def __init__(self, family: int, sock_type: int) -> None:
            self.family = family
            self._last_tx = b""
            self._last_dest: tuple[str, int] | None = None

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def settimeout(self, timeout: float) -> None:
            pass

        def connect(self, addr: tuple[str, int]) -> None:
            if self.family == socket.AF_INET6:
                raise OSError("network unreachable")

        def getsockname(self) -> tuple[str, int]:
            return ("192.168.0.10", 55555)

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            self._last_dest = addr
            if addr[1] in (3478, 19302):
                self._last_tx = data[8:20]
            return len(data)

        def recvfrom(self, bufsize: int) -> tuple[bytes, tuple[str, int]]:
            assert self._last_dest is not None
            if self._last_dest[1] == 1900:
                return (
                    b"HTTP/1.1 200 OK\r\nST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n",
                    ("192.168.0.1", 1900),
                )
            return (_build_stun_xor_response(self._last_tx, "198.51.100.9", 50000), self._last_dest)

    monkeypatch.setattr("vitrine.core.lan.socket.socket", _UpnpSocket)
    report = probe_reachability(timeout=1.0, listen_port=11010)
    assert report.has_ipv6 is False
    assert report.public_ipv4 == "198.51.100.9"
    assert report.upnp_available is True
    assert report.nat_type == "nat_upnp"
    assert report.can_friend_host is True
    assert report.recommended_mode == "friend_host"


# ---------------------------------------------------------------------------
# LanManager Lifecycle, Permissions, Secret Hygiene, and PID Reuse Protection
# ---------------------------------------------------------------------------


def _install_fake_easytier(paths_root: Path) -> tuple[Path, Path]:
    paths = resolve_paths(paths_root)
    et_dir = paths.runtimes_dir / "easytier" / "v2.7.2"
    et_dir.mkdir(parents=True, exist_ok=True)
    core_bin = et_dir / "easytier-core"
    cli_bin = et_dir / "easytier-cli"
    core_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    cli_bin.write_text("#!/bin/sh\necho '[]'\n", encoding="utf-8")
    os.chmod(core_bin, 0o755)
    os.chmod(cli_bin, 0o755)
    return core_bin, cli_bin


def _write_fake_proc_stat(proc_root: Path, pid: int, start_ticks: int, state: str = "S") -> None:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    # Fields after '(comm) ': index 0 = state, ..., index 19 = starttime
    fields = [state] + ["0"] * 18 + [str(start_ticks), "0"]
    (pdir / "stat").write_text(f"{pid} (easytier-core) {' '.join(fields)}\n", encoding="utf-8")


def test_lan_manager_start_permissions_argv_status_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    core_bin, _cli_bin = _install_fake_easytier(root)

    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "cap_net_admin")

    captured_cmd: list[str] = []

    class _FakePopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            captured_cmd.extend(cmd)
            self.pid = 42424
            self._rc: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self._rc

        def terminate(self) -> None:
            self.terminated = True
            self._rc = 0

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 0
            return 0

        def kill(self) -> None:
            self._rc = -9

    monkeypatch.setattr("vitrine.core.lan.subprocess.Popen", _FakePopen)
    monkeypatch.setattr("vitrine.core.lan._read_proc_start_ticks", lambda pid, **kw: 987654)

    cfg = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.net:11010"],
        room_name="Night Coop",
    )
    mgr = LanManager(paths, RuntimeManager(paths))
    status = mgr.start(cfg, is_host=True, foreground=False, startup_wait=0.01)

    assert status.running is True
    assert status.pid == 42424
    assert status.local_ip == cfg.host_ip

    # Verify argv safety: --disable-env-parsing, -r 127.0.0.1:<port>, NO network_secret
    assert str(core_bin) == captured_cmd[0]
    assert "--disable-env-parsing" in captured_cmd
    assert "-r" in captured_cmd
    rpc_arg = captured_cmd[captured_cmd.index("-r") + 1]
    assert rpc_arg.startswith("127.0.0.1:")
    assert all(cfg.network_secret not in arg for arg in captured_cmd)

    # Verify 0o700 dir and 0o600 files; session.json MUST NOT contain network_secret
    rt_dir = xdg_rt / "vitrine-lan"
    toml_path = rt_dir / "easytier.toml"
    session_path = rt_dir / "session.json"
    assert stat.S_IMODE(os.lstat(rt_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(toml_path).st_mode) == 0o600
    assert stat.S_IMODE(os.lstat(session_path).st_mode) == 0o600

    session_raw = session_path.read_text(encoding="utf-8")
    assert cfg.network_secret not in session_raw
    session_data = json.loads(session_raw)
    assert session_data["pid"] == 42424
    assert session_data["start_ticks"] == 987654
    assert session_data["rpc_portal"] == rpc_arg

    # Cross-process get_status() queries easytier-cli
    fake_peers = json.dumps(
        [
            {"ipv4": f"{cfg.host_ip}/24", "hostname": "me", "cost": "Local", "lat_ms": "-"},
            {"ipv4": "100.120.42.2", "hostname": "alice", "cost": "p2p", "lat_ms": 11.4},
        ]
    )

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[1:5] == ["-p", rpc_arg, "-o", "json"]
        return subprocess.CompletedProcess(cmd, 0, stdout=fake_peers, stderr="")

    monkeypatch.setattr("vitrine.core.lan.subprocess.run", _fake_run)
    status_live = mgr.get_status()
    assert status_live.running is True
    assert len(status_live.peers) == 2
    assert status_live.peers[1].hostname == "alice"
    assert status_live.peers[1].is_p2p is True

    # Stop cleans up both easytier.toml and session.json
    assert mgr.stop() is True
    assert not toml_path.exists()
    assert not session_path.exists()


def test_lan_manager_startup_crash_and_pkexec_cancel_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    core_bin, _ = _install_fake_easytier(root)

    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    class _CrashingPopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = 50001
            self._rc = 126 if "pkexec" in cmd[0] else 2

        def poll(self) -> int:
            return self._rc

    monkeypatch.setattr("vitrine.core.lan.subprocess.Popen", _CrashingPopen)
    cfg = generate_room_config(mode="friend_host")
    mgr = LanManager(paths, RuntimeManager(paths))

    # Immediate crash cleans up easytier.toml
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "cap_net_admin")
    with pytest.raises(RuntimeError, match="failed to start"):
        mgr.start(cfg, is_host=True, startup_wait=0.01)
    assert not (xdg_rt / "vitrine-lan" / "easytier.toml").exists()
    assert not (xdg_rt / "vitrine-lan" / "session.json").exists()

    # pkexec cancelled (exit 126) raises PermissionError with setcap hint and cleans up
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "pkexec")
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: "/usr/bin/pkexec")
    with pytest.raises(PermissionError, match="setcap"):
        mgr.start(cfg, is_host=True, startup_wait=0.01)
    assert not (xdg_rt / "vitrine-lan" / "easytier.toml").exists()
    assert "cap_net_admin+ep" in format_setcap_hint(core_bin)


def test_lan_manager_stop_pid_reuse_negative_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    rt_dir = xdg_rt / "vitrine-lan"
    rt_dir.mkdir(mode=0o700)
    toml_path = rt_dir / "easytier.toml"
    session_path = rt_dir / "session.json"
    toml_path.write_text("dummy = true\n", encoding="utf-8")

    # Case 1: Mismatched start_ticks (PID was reused by another process) -> MUST NOT kill!
    proc_root = tmp_path / "proc"
    _write_fake_proc_stat(proc_root, 77777, start_ticks=999999)
    session_path.write_text(
        json.dumps({"pid": 77777, "start_ticks": 111111, "rpc_portal": "127.0.0.1:19999"}),
        encoding="utf-8",
    )

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "vitrine.core.lan.os.kill",
        lambda pid, sig: killed.append((pid, int(sig))),
    )

    mgr = LanManager(paths)
    assert mgr.stop(proc_root=proc_root, wait_timeout=0.1) is False
    assert killed == []
    assert not toml_path.exists()
    assert not session_path.exists()

    # Case 2: Matching start_ticks -> MUST send SIGTERM and clean files
    toml_path.write_text("dummy = true\n", encoding="utf-8")
    session_path.write_text(
        json.dumps({"pid": 77777, "start_ticks": 999999, "rpc_portal": "127.0.0.1:19999"}),
        encoding="utf-8",
    )

    def _fake_kill_and_exit(pid: int, sig: int) -> None:
        killed.append((pid, int(sig)))
        # Simulate process exiting upon SIGTERM by removing its stat file
        (proc_root / str(pid) / "stat").unlink(missing_ok=True)

    monkeypatch.setattr("vitrine.core.lan.os.kill", _fake_kill_and_exit)
    assert mgr.stop(proc_root=proc_root, wait_timeout=0.2) is True
    assert killed == [(77777, int(signal.SIGTERM))]
    assert not toml_path.exists()
    assert not session_path.exists()


def test_lan_manager_export_windows_toml(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    mgr = LanManager(paths)
    cfg = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.net:11010"],
    )
    out = tmp_path / "export" / "friend.toml"
    mgr.export_windows_toml(cfg, out)
    assert stat.S_IMODE(os.lstat(out).st_mode) == 0o600
    parsed = tomllib.loads(out.read_text(encoding="utf-8"))
    assert parsed["dhcp"] is True
    assert "ipv4" not in parsed
    assert "dev_name" not in parsed["flags"]
    assert "rpc_portal" not in parsed


# ---------------------------------------------------------------------------
# CLI Smoke & Argument Parsing Tests
# ---------------------------------------------------------------------------


def test_cli_lan_export_status_stop_and_arg_parsing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vitrine-root"
    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    cfg = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.org:11010"],
        room_name="SmokeRoom",
    )
    invite = encode_invite(cfg)

    # export-toml to stdout
    rc = cli_main(["--root", str(root), "lan", "export-toml", invite])
    assert rc == 0
    stdout_toml = capsys.readouterr().out
    parsed = tomllib.loads(stdout_toml)
    assert parsed["dhcp"] is True
    assert "dev_name" not in parsed["flags"]
    assert parsed["network_identity"]["network_name"] == cfg.network_name

    # export-toml to file
    out_file = tmp_path / "win.toml"
    rc = cli_main(["--root", str(root), "lan", "export-toml", invite, "-o", str(out_file)])
    assert rc == 0
    assert out_file.is_file()
    capsys.readouterr()

    # status (stopped) plain and --json
    rc = cli_main(["--root", str(root), "lan", "status"])
    assert rc == 0
    assert "stopped" in capsys.readouterr().out.lower()

    rc = cli_main(["--root", str(root), "lan", "status", "--json"])
    assert rc == 0
    status_obj = json.loads(capsys.readouterr().out)
    assert status_obj["running"] is False

    # stop (when nothing running)
    rc = cli_main(["--root", str(root), "lan", "stop"])
    assert rc == 0
    assert "no active lan" in capsys.readouterr().out.lower()

    # Parser verification for create, join, install
    parser = _build_parser()
    a_create = parser.parse_args(
        [
            "lan",
            "create",
            "--mode",
            "custom_relay",
            "--relay",
            "tcp://r1.example.com:11010",
            "--relay",
            "udp://r2.example.com:11010",
            "--name",
            "LAN Party",
            "--port",
            "12000",
            "--export-toml",
            "/tmp/out.toml",
            "--foreground",
        ]
    )
    assert a_create.command == "lan"
    assert a_create.lan_command == "create"
    assert a_create.mode == "custom_relay"
    assert a_create.relay == ["tcp://r1.example.com:11010", "udp://r2.example.com:11010"]
    assert a_create.name == "LAN Party"
    assert a_create.port == 12000
    assert a_create.export_toml == Path("/tmp/out.toml")
    assert a_create.foreground is True

    a_join = parser.parse_args(["lan", "join", invite, "--foreground"])
    assert a_join.lan_command == "join"
    assert a_join.invite_uri == invite
    assert a_join.foreground is True
    assert not hasattr(a_join, "port")

    # --port was a dead no-op on join and must be rejected
    with pytest.raises(SystemExit):
        parser.parse_args(["lan", "join", invite, "--port", "11020"])

    a_inst = parser.parse_args(["lan", "install", "--tag", "v2.7.2"])
    assert a_inst.lan_command == "install"
    assert a_inst.tag == "v2.7.2"
    assert DEFAULT_LISTEN_PORT == 11010


# ---------------------------------------------------------------------------
# Wave 5 Security & Lifecycle Regression Tests (P1-3, P1-4, P2-5..P2-11)
# ---------------------------------------------------------------------------


def test_env_expansion_and_peer_uri_hardening_negative_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid_cfg = generate_room_config(
        mode="custom_relay",
        relays=["wss://relay.example.com:443/et"],
        room_name="SafeRoom",
    )
    base_payload: dict[str, Any] = {
        "v": 1,
        "n": valid_cfg.network_name,
        "s": valid_cfg.network_secret,
        "cidr": valid_cfg.cidr,
        "peers": list(valid_cfg.peers),
        "mode": valid_cfg.mode,
        "room": valid_cfg.room_name,
        "port": valid_cfg.listen_port,
    }

    # P1-4: ${ENV_VAR} expansion vectors in ws/wss path, secret, room_name, and _toml_str
    for bad_uri in (
        "wss://relay.example.com:443/${USERNAME}",
        "ws://relay.example.com:80/%24%7BUSER%7D",
        "wss://relay.example.com:443/a/../b",
        "wss://relay.example.com:443/путь",
        "tcp://relay.example.com:11010/",
        # P2-5: IPv6 zone-ID, IPv4-mapped unspecified, numeric/hex hostnames
        "tcp://[::ffff:0.0.0.0]:11010",
        "tcp://[::ffff:0:0]:11010",
        "tcp://[fe80::1%eth0]:11010",
        "tcp://[fe80::1%25eth0]:11010",
        "tcp://0:11010",
        "tcp://0x0:11010",
        "tcp://2130706433:11010",
        "tcp://0177.0.0.1:11010",
    ):
        with pytest.raises(ValueError):
            validate_peer_uri(bad_uri)
        with pytest.raises(ValueError):
            decode_invite(_craft_raw_invite(dict(base_payload, peers=[bad_uri])))

    env_secret = "K9mP2vL7qX4w${SECRET}8nR!"
    with pytest.raises(ValueError, match=r"\$"):
        validate_secret_entropy(env_secret)
    with pytest.raises(ValueError):
        decode_invite(_craft_raw_invite(dict(base_payload, s=env_secret)))

    with pytest.raises(ValueError, match=r"\$\{"):
        generate_room_config(mode="friend_host", room_name="room-${USER}")
    with pytest.raises(ValueError, match=r"\$\{"):
        decode_invite(_craft_raw_invite(dict(base_payload, room="room-${USER}")))

    with pytest.raises(ValueError, match=r"\$\{"):
        _toml_str("hello-${HOME}")

    # P2-7: Deeply nested JSON (and RecursionError from json.loads) must raise ValueError
    deep_json = ("[" * 2000 + "]" * 2000).encode("ascii")
    deep_token = INVITE_PREFIX + base64.urlsafe_b64encode(deep_json).rstrip(b"=").decode("ascii")
    assert len(deep_token.encode("utf-8")) <= MAX_INVITE_BYTES
    with pytest.raises(ValueError, match="Invalid JSON|JSON object"):
        decode_invite(deep_token)

    # Also verify RecursionError from json.loads directly (on Python versions where 2000 doesn't trip recursion)
    monkeypatch.setattr(
        "vitrine.core.lan.json.loads",
        lambda _s: (_ for _ in ()).throw(RecursionError("maximum recursion depth exceeded")),
    )
    with pytest.raises(ValueError, match="Invalid JSON"):
        decode_invite(deep_token)


def test_lan_manager_stop_elevated_eperm_fail_closed_and_pkexec_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    rt_dir = xdg_rt / "vitrine-lan"
    rt_dir.mkdir(mode=0o700)
    toml_path = rt_dir / "easytier.toml"
    session_path = rt_dir / "session.json"
    proc_root = tmp_path / "proc"

    def _seed_elevated_session() -> None:
        _write_fake_proc_stat(proc_root, 88888, start_ticks=555555)
        toml_path.write_text("instance_name = 'vitrine-lan'\n", encoding="utf-8")
        session_path.write_text(
            json.dumps(
                {
                    "pid": 88888,
                    "start_ticks": 555555,
                    "rpc_portal": "127.0.0.1:19999",
                    "elevated": True,
                }
            ),
            encoding="utf-8",
        )

    def _eperm_kill(pid: int, sig: int) -> None:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr("vitrine.core.lan.os.kill", _eperm_kill)
    mgr = LanManager(paths)

    # Case 1: EPERM + pkexec unavailable -> fail-closed! Preserve session.json and easytier.toml
    _seed_elevated_session()
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: None)
    monkeypatch.setattr("vitrine.core.lan._locate_kill_bin", lambda: None)
    with pytest.raises(PermissionError, match="sudo kill 88888"):
        mgr.stop(proc_root=proc_root, wait_timeout=0.1)
    assert session_path.is_file()
    assert toml_path.is_file()

    # Case 2: EPERM + pkexec cancelled (process still alive) -> fail-closed! Preserve files
    _seed_elevated_session()
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: "/usr/bin/pkexec")
    monkeypatch.setattr("vitrine.core.lan._locate_kill_bin", lambda: "/bin/kill")
    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 126, stdout="", stderr="cancelled"),
    )
    with pytest.raises(PermissionError, match="sudo kill 88888"):
        mgr.stop(proc_root=proc_root, wait_timeout=0.1)
    assert session_path.is_file()
    assert toml_path.is_file()

    # Case 3: EPERM + pkexec kill -TERM succeeds -> process exits, files removed, returns True
    _seed_elevated_session()
    pkexec_cmds: list[list[str]] = []

    def _pkexec_kill_ok(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        pkexec_cmds.append(list(cmd))
        (proc_root / "88888" / "stat").unlink(missing_ok=True)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr("vitrine.core.lan.subprocess.run", _pkexec_kill_ok)
    assert mgr.stop(proc_root=proc_root, wait_timeout=0.2) is True
    assert pkexec_cmds == [["/usr/bin/pkexec", "/bin/kill", "-TERM", "88888"]]
    assert not session_path.exists()
    assert not toml_path.exists()


def test_lan_manager_pkexec_delayed_cancel_timeout_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    _install_fake_easytier(root)

    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))
    cfg = generate_room_config(mode="friend_host")
    mgr = LanManager(paths, RuntimeManager(paths))

    # Case 1: pkexec takes >0.3s (0.35s) before user cancels (exit 126) -> caught as PermissionError
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "pkexec")
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: "/usr/bin/pkexec")
    monkeypatch.setattr("vitrine.core.lan._is_tcp_port_listening", lambda *_a, **_kw: False)

    class _DelayedCancelPopen:
        def __init__(self, cmd: list[str], **kwargs: Any) -> None:
            self.pid = 51111
            self._t0 = time.monotonic()

        def poll(self) -> int | None:
            if time.monotonic() - self._t0 >= 0.35:
                return 126
            return None

    monkeypatch.setattr("vitrine.core.lan.subprocess.Popen", _DelayedCancelPopen)
    with pytest.raises(PermissionError, match="pkexec exit 126"):
        mgr.start(cfg, is_host=True, startup_wait=0.05, pkexec_startup_timeout=2.0)
    assert not (xdg_rt / "vitrine-lan" / "easytier.toml").exists()
    assert not (xdg_rt / "vitrine-lan" / "session.json").exists()

    # Case 2: Crash log containing network_secret is redacted before raising RuntimeError
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "cap_net_admin")

    class _LeakingCrashPopen:
        def __init__(self, cmd: list[str], stdout: Any = None, **kwargs: Any) -> None:
            self.pid = 51112
            if stdout is not None:
                stdout.write(f"fatal config error near {cfg.network_secret}\n".encode())
                stdout.flush()

        def poll(self) -> int:
            return 2

    monkeypatch.setattr("vitrine.core.lan.subprocess.Popen", _LeakingCrashPopen)
    with pytest.raises(RuntimeError) as exc_info:
        mgr.start(cfg, is_host=True, startup_wait=0.01)
    assert "[REDACTED]" in str(exc_info.value)
    assert cfg.network_secret not in str(exc_info.value)


def test_runtime_dir_hardening_rpc_portal_validation_getcap_and_comma_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P2-8: world/group-accessible XDG_RUNTIME_DIR (0o755) is rejected -> fallback to state_dir
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    loose_xdg = tmp_path / "loose-xdg"
    loose_xdg.mkdir(mode=0o755)
    os.chmod(loose_xdg, 0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(loose_xdg))

    mgr = LanManager(paths, RuntimeManager(paths))
    assert mgr.runtime_dir == paths.state_dir / "run" / "vitrine-lan"

    # P2-8: symlinked vitrine-lan dir is rejected by get_status() and stop() without unlinking target
    strict_xdg = tmp_path / "strict-xdg"
    strict_xdg.mkdir(mode=0o700)
    os.chmod(strict_xdg, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(strict_xdg))

    victim = tmp_path / "victim"
    victim.mkdir()
    victim_file = victim / "session.json"
    victim_file.write_text('{"pid": 12345}\n', encoding="utf-8")
    (strict_xdg / "vitrine-lan").symlink_to(victim)

    st = mgr.get_status()
    assert st.running is False
    assert "Unsafe" in st.error
    with pytest.raises(RuntimeError, match="Unsafe LAN runtime directory"):
        mgr.stop()
    assert victim_file.is_file()

    # P2-8: invalid rpc_portal in session.json is NEVER passed to easytier-cli -p
    (strict_xdg / "vitrine-lan").unlink()
    rt_dir = strict_xdg / "vitrine-lan"
    rt_dir.mkdir(mode=0o700)
    _install_fake_easytier(root)
    proc_root = tmp_path / "proc"
    _write_fake_proc_stat(proc_root, 66666, start_ticks=333333)
    (rt_dir / "session.json").write_text(
        json.dumps(
            {
                "pid": 66666,
                "start_ticks": 333333,
                "rpc_portal": "0.0.0.0:11010",
                "mode": "friend_host",
                "cidr": "100.120.1.0/24",
            }
        ),
        encoding="utf-8",
    )
    cli_called: list[list[str]] = []
    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda cmd, **kw: (cli_called.append(list(cmd)), subprocess.CompletedProcess(cmd, 0, "[]", ""))[1],
    )
    st_bad_rpc = mgr.get_status(proc_root=proc_root)
    assert st_bad_rpc.running is True
    assert st_bad_rpc.rpc_portal is None
    assert cli_called == []

    # P2-9: getcap fallback MUST NOT match "ep" in username path like /home/stephen/...
    stephen_bin = Path("/home/stephen/.local/share/vitrine/easytier-core")
    monkeypatch.setattr("vitrine.core.lan.os.getxattr", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("no xattr")))
    monkeypatch.setattr("vitrine.core.lan.shutil.which", lambda name: "/sbin/getcap")
    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, f"{stephen_bin} cap_net_admin=i\n", ""),
    )
    assert _file_has_cap_net_admin(stephen_bin) is False

    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, f"{stephen_bin} cap_net_admin=ep\n", ""),
    )
    assert _file_has_cap_net_admin(stephen_bin) is True

    # P2-11: comma in easytier.toml path rejected before launching easytier-core
    comma_xdg = tmp_path / "dir,with,comma"
    comma_xdg.mkdir(mode=0o700)
    os.chmod(comma_xdg, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(comma_xdg))
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "cap_net_admin")
    cfg = generate_room_config(mode="friend_host")
    with pytest.raises(ValueError, match="commas"):
        mgr.start(cfg, is_host=True, startup_wait=0.01)


def test_cli_lan_invite_file_stdin_usage_and_stop_eperm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vitrine-root"
    cfg = generate_room_config(mode="custom_relay", relays=["tcp://relay.example.org:11010"])
    invite = encode_invite(cfg)

    inv_file = tmp_path / "invite.txt"
    inv_file.write_text(invite + "\n", encoding="utf-8")

    # export-toml via --invite-file PATH
    rc = cli_main(["--root", str(root), "lan", "export-toml", "--invite-file", str(inv_file)])
    assert rc == 0
    parsed = tomllib.loads(capsys.readouterr().out)
    assert parsed["network_identity"]["network_name"] == cfg.network_name

    # export-toml via --invite-file - (stdin)
    monkeypatch.setattr("sys.stdin", io.StringIO(invite + "\n"))
    rc = cli_main(["--root", str(root), "lan", "export-toml", "--invite-file", "-"])
    assert rc == 0
    parsed_stdin = tomllib.loads(capsys.readouterr().out)
    assert parsed_stdin["network_identity"]["network_name"] == cfg.network_name

    # Neither invite nor --invite-file -> exit 2
    assert cli_main(["--root", str(root), "lan", "export-toml"]) == 2
    assert cli_main(["--root", str(root), "lan", "join"]) == 2
    # Both invite and --invite-file -> exit 2
    assert cli_main(["--root", str(root), "lan", "export-toml", invite, "--invite-file", str(inv_file)]) == 2
    assert cli_main(["--root", str(root), "lan", "join", invite, "--invite-file", str(inv_file)]) == 2
    capsys.readouterr()

    # P1-3 CLI: lan stop returns exit 1 and prints stderr on PermissionError
    monkeypatch.setattr(
        "vitrine.cli.LanManager.stop",
        lambda self, **_kw: (_ for _ in ()).throw(PermissionError("Cannot stop elevated EasyTier process")),
    )
    rc_stop = cli_main(["--root", str(root), "lan", "stop"])
    assert rc_stop == 1
    assert "Cannot stop elevated EasyTier process" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Auto Room Resolution, Fast is_running(), and Hardened grant_cap_net_admin
# ---------------------------------------------------------------------------


def test_resolve_auto_room_params_and_generate_auto_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitrine.core.lan import ReachabilityReport, resolve_auto_room_params

    # 1. Direct P2P with global IPv6 + public IPv4 (no UPnP) -> friend_host with listen_port (NOT ephemeral STUN port!)
    rep_direct = ReachabilityReport(
        has_ipv6=True,
        ipv6_addr="2001:db8::10",
        public_ipv4="203.0.113.5",
        mapped_port=36452,
        nat_type="direct",
        upnp_available=False,
        can_friend_host=True,
        recommended_mode="friend_host",
    )
    res_direct = resolve_auto_room_params("auto", report=rep_direct, listen_port=11010)
    assert res_direct.mode == "friend_host"
    assert res_direct.fallback_reason == "direct_p2p"
    assert res_direct.relay_rtt_ms is None
    assert "tcp://[2001:db8::10]:11010" in res_direct.host_endpoints
    assert "tcp://203.0.113.5:11010" in res_direct.host_endpoints
    assert "udp://203.0.113.5:11010" in res_direct.host_endpoints
    assert all(":36452" not in ep for ep in res_direct.host_endpoints)

    cfg_direct = generate_room_config(mode="auto", reachability=rep_direct, listen_port=11010)
    assert cfg_direct.mode == "friend_host"
    assert COMMUNITY_RELAY_URI not in cfg_direct.peers
    assert "tcp://[2001:db8::10]:11010" in cfg_direct.peers
    assert "tcp://203.0.113.5:11010" in cfg_direct.peers
    assert all(":36452" not in ep for ep in cfg_direct.peers)

    # 1b. UPnP available with mapped_port -> uses mapped_port
    rep_upnp = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="1.2.3.4",
        mapped_port=22222,
        nat_type="nat_upnp",
        upnp_available=True,
        can_friend_host=True,
        recommended_mode="friend_host",
    )
    eps_upnp = host_endpoints_from_report(rep_upnp, listen_port=11010)
    assert eps_upnp == ["tcp://1.2.3.4:22222", "udp://1.2.3.4:22222"]
    res_upnp = resolve_auto_room_params("auto", report=rep_upnp, listen_port=11010)
    assert res_upnp.mode == "friend_host"
    assert res_upnp.host_endpoints == ("tcp://1.2.3.4:22222", "udp://1.2.3.4:22222")

    # 2. CGNAT / NAT without UPnP and without relay + allow_public_discovery=False -> RelayRequiredError
    rep_nat = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="198.51.100.2",
        mapped_port=45000,
        nat_type="nat",
        upnp_available=False,
        can_friend_host=False,
        recommended_mode="custom_relay",
    )
    with pytest.raises(RelayRequiredError):
        resolve_auto_room_params(
            "auto",
            report=rep_nat,
            listen_port=11010,
            allow_public_discovery=False,
        )
    with pytest.raises(RelayRequiredError):
        generate_room_config(
            mode="auto",
            reachability=rep_nat,
            allow_public_discovery=False,
        )

    # 2a. CGNAT / NAT without relay + allow_public_discovery=True -> selects best public relays
    captured_pub_kwargs: list[dict[str, Any]] = []

    def _fake_select_best_pub(**kw: Any) -> list[tuple[str, float]]:
        captured_pub_kwargs.append(kw)
        return [
            ("tcp://et.basd1.de:11010", 42.7),
            ("tcp://et1.fuis.top:11010", 88.1),
        ]

    monkeypatch.setattr(
        "vitrine.core.lan.select_best_public_relays",
        _fake_select_best_pub,
    )
    fake_core = Path("/tmp/fake-easytier-core")
    fake_cli = Path("/tmp/fake-easytier-cli")
    res_pub = resolve_auto_room_params(
        "auto",
        report=rep_nat,
        listen_port=11010,
        allow_public_discovery=True,
        easytier_core_bin=fake_core,
        easytier_cli_bin=fake_cli,
        max_public_relays=3,
    )
    assert res_pub.mode == "community_relay"
    assert res_pub.fallback_reason == "public_relay"
    assert res_pub.relays == ("tcp://et.basd1.de:11010", "tcp://et1.fuis.top:11010")
    assert res_pub.relay_rtt_ms == pytest.approx(42.7)
    assert res_pub.host_endpoints == ()
    assert captured_pub_kwargs[-1]["easytier_core_bin"] == fake_core
    assert captured_pub_kwargs[-1]["easytier_cli_bin"] == fake_cli
    assert captured_pub_kwargs[-1]["max_relays"] == 3
    assert captured_pub_kwargs[-1]["timeout"] == pytest.approx(3.5)

    cfg_pub = generate_room_config(mode="auto", reachability=rep_nat, allow_public_discovery=True)
    assert cfg_pub.mode == "community_relay"
    assert cfg_pub.peers == ("tcp://et.basd1.de:11010", "tcp://et1.fuis.top:11010")

    # 2b. CGNAT / NAT with working default_relay (live local TCP server) -> custom_relay
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live_port = srv.getsockname()[1]
        live_uri = f"tcp://127.0.0.1:{live_port}"

        res_nat_live = resolve_auto_room_params(
            "auto",
            report=rep_nat,
            default_relay=live_uri,
            verify_relays=True,
            listen_port=11010,
        )
        assert res_nat_live.mode == "custom_relay"
        assert res_nat_live.relays == (live_uri,)
        assert res_nat_live.host_endpoints == ()
        assert res_nat_live.relay_rtt_ms is None

        cfg_nat_live = generate_room_config(
            mode="auto",
            reachability=rep_nat,
            default_relay=live_uri,
            verify_relays=True,
        )
        assert cfg_nat_live.mode == "custom_relay"
        assert cfg_nat_live.peers == (live_uri,)

    # 2c. CGNAT / NAT with dead default_relay (port now closed) -> RelayUnreachableError
    # (MUST fail closed and NEVER silently leak user-configured relay to a public node)
    with pytest.raises(RelayUnreachableError):
        resolve_auto_room_params(
            "auto",
            report=rep_nat,
            default_relay=live_uri,
            verify_relays=True,
            relay_timeout=0.3,
        )

    # 3. Custom relay passed under mode="auto" (with verify_relays=False) -> custom_relay
    res_custom = resolve_auto_room_params(
        "auto",
        relays=["tcp://my-vps.example.net:11010"],
        verify_relays=False,
    )
    assert res_custom.mode == "custom_relay"
    assert res_custom.fallback_reason == "custom_relay"
    assert res_custom.relays == ("tcp://my-vps.example.net:11010",)

    # 4. Explicit mode passthrough does not trigger fallback_reason
    res_explicit = resolve_auto_room_params("friend_host", report=rep_nat)
    assert res_explicit.mode == "friend_host"
    assert res_explicit.fallback_reason == ""

    # 5. CLI parser accepts --mode auto (default), --auto-install, --no-verify-relay, --no-public-relay
    parser = _build_parser()
    parsed_auto = parser.parse_args(
        ["lan", "create", "--auto-install", "--no-verify-relay", "--no-public-relay"]
    )
    assert parsed_auto.mode == "auto"
    assert parsed_auto.auto_install is True
    assert parsed_auto.no_verify_relay is True
    assert parsed_auto.no_public_relay is True


def test_probe_and_verify_relays_reachable(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Invalid URI rejected
    ok_bad, reason_bad = probe_relay_reachable("not-a-valid-uri")
    assert ok_bad is False
    assert reason_bad
    with pytest.raises(ValueError, match="scheme"):
        verify_relays_reachable(["not-a-valid-uri"])

    # 2. Live TCP listener succeeds; closed TCP port fails
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live_port = srv.getsockname()[1]
        live_uri = f"tcp://127.0.0.1:{live_port}"

        ok_live, msg_live = probe_relay_reachable(live_uri, timeout=1.0)
        assert ok_live is True
        assert msg_live == "ok"

        # Find a closed port by binding and immediately closing
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_sock:
            closed_sock.bind(("127.0.0.1", 0))
            dead_port = closed_sock.getsockname()[1]
        dead_uri = f"tcp://127.0.0.1:{dead_port}"

        ok_dead, reason_dead = probe_relay_reachable(dead_uri, timeout=0.5)
        assert ok_dead is False
        assert "failed" in reason_dead.lower() or "refused" in reason_dead.lower()

        # verify_relays_reachable keeps working relay even when mixed with dead one
        assert verify_relays_reachable([dead_uri, live_uri], timeout=0.5) == [live_uri]

        # All dead -> RelayUnreachableError
        with pytest.raises(RelayUnreachableError):
            verify_relays_reachable([dead_uri], timeout=0.5)

    # 3. UDP-based schemes check DNS resolution only (no TCP connect)
    monkeypatch.setattr(
        "vitrine.core.lan.socket.getaddrinfo",
        lambda host, port, type=0: [(socket.AF_INET, socket.SOCK_DGRAM, 17, "", ("198.51.100.1", port))],
    )
    ok_udp, msg_udp = probe_relay_reachable("udp://relay.example.net:11010", timeout=0.5)
    assert ok_udp is True
    assert msg_udp == "ok"
    assert verify_relays_reachable(["quic://relay.example.net:11012"], timeout=0.5) == [
        "quic://relay.example.net:11012"
    ]

    # 4. DNS failure -> returns False / raises RelayUnreachableError
    def _dns_fail(*_a: Any, **_kw: Any) -> Any:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr("vitrine.core.lan.socket.getaddrinfo", _dns_fail)
    ok_nx, reason_nx = probe_relay_reachable("tcp://dead.invalid:11010", timeout=0.5)
    assert ok_nx is False
    assert "DNS" in reason_nx
    with pytest.raises(RelayUnreachableError, match="DNS"):
        verify_relays_reachable(["tcp://dead.invalid:11010"], timeout=0.5)


def test_lan_manager_start_verify_relays_fail_fast(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "vitrine-failfast")
    paths.ensure_dirs()
    mgr = LanManager(paths)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed_sock:
        closed_sock.bind(("127.0.0.1", 0))
        dead_port = closed_sock.getsockname()[1]

    cfg = generate_room_config(
        mode="custom_relay",
        relays=[f"tcp://127.0.0.1:{dead_port}"],
    )
    # verify_relays=True fails BEFORE checking EasyTier binaries or spawning anything
    with pytest.raises(RelayUnreachableError):
        mgr.start(cfg, is_host=True, verify_relays=True, relay_timeout=0.3)


def test_lan_manager_is_running_fast_no_cli_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-runtime"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    mgr = LanManager(paths)
    assert mgr.is_running() is False

    rt_dir = xdg_rt / "vitrine-lan"
    rt_dir.mkdir(mode=0o700)
    proc_root = tmp_path / "proc"
    _write_fake_proc_stat(proc_root, 61234, start_ticks=777888)
    (rt_dir / "session.json").write_text(
        json.dumps({"pid": 61234, "start_ticks": 777888, "rpc_portal": "127.0.0.1:19999"}),
        encoding="utf-8",
    )

    # subprocess.run MUST NEVER be called by is_running()
    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("is_running must not spawn CLI")),
    )
    assert mgr.is_running(proc_root=proc_root) is True

    # Mismatched start_ticks -> False
    _write_fake_proc_stat(proc_root, 61234, start_ticks=999999)
    assert mgr.is_running(proc_root=proc_root) is False


def test_grant_cap_net_admin_and_setcap_escape_negative_controls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-_setcap_escape: symlink, outside root, prefix-lookalike, wrong basename, foreign UID, pkexec codes."""
    from vitrine.core.lan import grant_cap_net_admin

    root = tmp_path / "vitrine"
    paths = resolve_paths(root)
    paths.ensure_dirs()

    pkexec_calls: list[list[str]] = []

    def _forbidden_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        pkexec_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("vitrine.core.lan.subprocess.run", _forbidden_run)

    # 1. Missing EasyTier -> FileNotFoundError
    with pytest.raises(FileNotFoundError):
        grant_cap_net_admin(paths)

    class _StubRtMgr:
        def __init__(self, target: Path | None) -> None:
            self._target = target

        def active_easytier_core(self) -> Path | None:
            return self._target

        def get_active_easytier_dir(self) -> Path | None:
            return None

    core_bin, _cli_bin = _install_fake_easytier(root)

    # 2. Symlink binary inside runtimes/easytier -> ValueError (pkexec never called)
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_bin = outside / "easytier-core"
    outside_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    sym_bin = paths.runtimes_dir / "easytier" / "v2.7.2" / "easytier-core-sym"
    sym_bin.symlink_to(outside_bin)
    with pytest.raises(ValueError, match="symlink"):
        grant_cap_net_admin(paths, runtime_manager=_StubRtMgr(sym_bin))  # type: ignore[arg-type]

    # Also symlink on disk replacing easytier-core itself
    core_bin.unlink()
    core_bin.symlink_to(outside_bin)
    with pytest.raises(ValueError, match="symlink"):
        grant_cap_net_admin(paths)
    core_bin.unlink()
    core_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(core_bin, 0o755)

    # 3. Outside runtimes/easytier -> ValueError
    with pytest.raises(ValueError, match="outside"):
        grant_cap_net_admin(paths, runtime_manager=_StubRtMgr(outside_bin))  # type: ignore[arg-type]

    # 4. Prefix-lookalike runtimes/easytier2/easytier-core -> ValueError
    lookalike_dir = paths.runtimes_dir / "easytier2"
    lookalike_dir.mkdir(parents=True)
    lookalike_bin = lookalike_dir / "easytier-core"
    lookalike_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(ValueError, match="outside"):
        grant_cap_net_admin(paths, runtime_manager=_StubRtMgr(lookalike_bin))  # type: ignore[arg-type]

    # 5. Wrong basename inside runtimes/easytier -> ValueError
    wrong_name = paths.runtimes_dir / "easytier" / "v2.7.2" / "evil-bin"
    wrong_name.write_text("#!/bin/sh\n", encoding="utf-8")
    with pytest.raises(ValueError, match="easytier-core"):
        grant_cap_net_admin(paths, runtime_manager=_StubRtMgr(wrong_name))  # type: ignore[arg-type]

    # 6. Foreign UID -> ValueError
    real_lstat = os.lstat
    core_resolved = core_bin.resolve()

    class _ForeignStat:
        def __init__(self, orig: os.stat_result) -> None:
            self.st_mode = orig.st_mode
            self.st_uid = orig.st_uid + 1000
            self.st_dev = orig.st_dev
            self.st_ino = orig.st_ino

    monkeypatch.setattr(
        "vitrine.core.lan.os.lstat",
        lambda p: _ForeignStat(real_lstat(p)) if Path(p) == core_resolved else real_lstat(p),
    )
    with pytest.raises(ValueError, match="not owned"):
        grant_cap_net_admin(paths)
    monkeypatch.setattr("vitrine.core.lan.os.lstat", real_lstat)

    assert pkexec_calls == []  # NONE of the negative controls may ever invoke pkexec!

    # 7. Already has cap_net_admin -> returns immediately without pkexec
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "cap_net_admin")
    assert grant_cap_net_admin(paths) == "cap_net_admin"
    assert pkexec_calls == []

    # 8. Missing setcap / pkexec -> FileNotFoundError
    monkeypatch.setattr("vitrine.core.lan.detect_privilege_method", lambda _p: "pkexec")
    monkeypatch.setattr("vitrine.core.lan._locate_setcap_bin", lambda: None)
    with pytest.raises(FileNotFoundError, match="setcap"):
        grant_cap_net_admin(paths)

    monkeypatch.setattr("vitrine.core.lan._locate_setcap_bin", lambda: "/usr/sbin/setcap")
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: None)
    with pytest.raises(FileNotFoundError, match="pkexec"):
        grant_cap_net_admin(paths)

    # 9. pkexec cancelled (exit 126) -> PermissionError
    monkeypatch.setattr("vitrine.core.lan._locate_pkexec_bin", lambda: "/usr/bin/pkexec")
    monkeypatch.setattr(
        "vitrine.core.lan.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 126, "", "cancelled"),
    )
    with pytest.raises(PermissionError, match="126"):
        grant_cap_net_admin(paths)

    # 10. Success flow -> invokes pkexec setcap cap_net_admin+ep <core_real> and verifies
    priv_state = {"granted": False}
    monkeypatch.setattr(
        "vitrine.core.lan.detect_privilege_method",
        lambda _p: "cap_net_admin" if priv_state["granted"] else "pkexec",
    )

    def _ok_setcap(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        pkexec_calls.append(list(cmd))
        priv_state["granted"] = True
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr("vitrine.core.lan.subprocess.run", _ok_setcap)
    assert grant_cap_net_admin(paths) == "cap_net_admin"
    assert pkexec_calls == [
        ["/usr/bin/pkexec", "/usr/sbin/setcap", "cap_net_admin+ep", str(core_bin.resolve())]
    ]


# ---------------------------------------------------------------------------
# Saved LAN Rooms (LanRoomStore), switch_room, and CLI rooms/connect/forget
# ---------------------------------------------------------------------------


def test_lan_room_store_permissions_symlink_schema_and_dedup(tmp_path: Path) -> None:
    from vitrine.core.lan import LAN_ROOMS_SCHEMA, LanRoomStore

    paths = resolve_paths(tmp_path / "vitrine-rooms")
    paths.ensure_dirs()
    store = LanRoomStore(paths)
    assert store.rooms_path == paths.config_dir / "lan_rooms.json"
    assert store.list_rooms() == []

    # 1. Save room -> strict 0o600 permissions, roundtrip intact
    cfg1 = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay1.example.net:11010"],
        room_name="Friday Coop",
    )
    saved1 = store.save_room(cfg1, is_host=True)
    assert stat.S_IMODE(os.lstat(store.rooms_path).st_mode) == 0o600
    assert saved1.name == "Friday Coop"
    assert saved1.is_host is True
    assert store.get_room(saved1.id) == saved1

    # 2. Deduplication by network_name preserves id & created_at, updates fields
    cfg1_updated = LanRoomConfig(
        network_name=cfg1.network_name,
        network_secret=cfg1.network_secret,
        cidr=cfg1.cidr,
        peers=cfg1.peers,
        mode=cfg1.mode,
        room_name="Friday Coop Renamed",
        listen_port=cfg1.listen_port,
    )
    saved1_again = store.save_room(cfg1_updated, is_host=False)
    assert saved1_again.id == saved1.id
    assert saved1_again.created_at == saved1.created_at
    assert saved1_again.name == "Friday Coop Renamed"
    assert saved1_again.is_host is False
    assert len(store.list_rooms()) == 1

    # 3. Second room sorts ahead by last_used_at desc, touch_last_used reorders
    cfg2 = generate_room_config(
        mode="community_relay",
        relays=["tcp://community.example.net:11010"],
        room_name="Weekend Squad",
    )
    saved2 = store.save_room(cfg2, is_host=True)
    assert [r.id for r in store.list_rooms()] == [saved2.id, saved1.id]

    time.sleep(0.01)
    touched = store.touch_last_used(saved1.id)
    assert touched is not None
    assert touched.last_used_at >= saved2.last_used_at
    assert [r.id for r in store.list_rooms()] == [saved1.id, saved2.id]

    # 4. Delete room
    assert store.delete_room(saved2.id) is True
    assert store.delete_room(saved2.id) is False
    assert [r.id for r in store.list_rooms()] == [saved1.id]

    # 5. Fail-closed on unsupported schema_version (2, str, bool)
    for bad_ver in (LAN_ROOMS_SCHEMA + 1, "1", True, 0):
        store.rooms_path.write_text(
            json.dumps({"schema_version": bad_ver, "rooms": []}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="schema_version"):
            store.list_rooms()

    # 6. Symlink attack at lan_rooms.json rejected on BOTH read and write, target untouched
    victim = tmp_path / "victim_rooms.json"
    victim.write_text('{"schema_version": 1, "rooms": []}\n', encoding="utf-8")
    store.rooms_path.unlink()
    store.rooms_path.symlink_to(victim)

    with pytest.raises(ValueError, match="symlink"):
        store.list_rooms()
    with pytest.raises(ValueError, match="symlink"):
        store.save_room(cfg2, is_host=True)
    assert victim.read_text(encoding="utf-8") == '{"schema_version": 1, "rooms": []}\n'


def test_lan_manager_switch_room_success_and_fail_closed_on_stop_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitrine.core.lan import LanRoomStore, LanStatus

    paths = resolve_paths(tmp_path / "vitrine-switch")
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-rt"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    store = LanRoomStore(paths)
    cfg_a = generate_room_config(
        mode="community_relay",
        relays=["tcp://community.example.net:11010"],
        room_name="Room A",
    )
    cfg_b = generate_room_config(
        mode="custom_relay",
        relays=["tcp://relay.example.org:11010"],
        room_name="Room B",
    )
    room_a = store.save_room(cfg_a, is_host=True)
    room_b = store.save_room(cfg_b, is_host=False)

    mgr = LanManager(paths)
    events: list[str] = []

    # Case 1: Fail-closed when active session fails to stop (PermissionError) -> start NEVER called!
    monkeypatch.setattr(mgr, "is_running", lambda **_kw: True)
    monkeypatch.setattr(
        mgr,
        "stop",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("Cannot stop elevated process")),
    )
    monkeypatch.setattr(
        mgr,
        "start",
        lambda *_a, **_kw: (events.append("start"), LanStatus(running=True))[1],
    )
    with pytest.raises(PermissionError, match="elevated"):
        mgr.switch_room(room_b, store=store)
    assert events == []

    # Case 2: Successful switch stops previous session, starts target room, touches last_used_at
    def _ok_stop(**_kw: Any) -> bool:
        events.append("stop")
        return True

    def _ok_start(cfg: LanRoomConfig, *, is_host: bool, **kw: Any) -> LanStatus:
        events.append(f"start:{cfg.network_name}:{is_host}:{kw.get('hostname')}")
        return LanStatus(
            running=True,
            pid=12345,
            network_name=cfg.network_name,
            mode=cfg.mode,
            cidr=cfg.cidr,
            invite_uri=encode_invite(cfg),
        )

    monkeypatch.setattr(mgr, "stop", _ok_stop)
    monkeypatch.setattr(mgr, "start", _ok_start)

    old_last_used = room_a.last_used_at
    time.sleep(0.01)
    status = mgr.switch_room(room_a, host_display_name="my-pc", store=store)
    assert status.running is True
    assert status.pid == 12345
    assert events == ["stop", f"start:{cfg_a.network_name}:True:my-pc"]
    refreshed = store.get_room(room_a.id)
    assert refreshed is not None
    assert refreshed.last_used_at > old_last_used


def test_cli_lan_rooms_connect_forget_and_no_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vitrine.core.lan import LanRoomStore, LanStatus

    root = tmp_path / "vitrine-cli-rooms"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-rt"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    def _fake_start(self: LanManager, cfg: LanRoomConfig, *, is_host: bool, **kw: Any) -> LanStatus:
        return LanStatus(
            running=True,
            pid=33333,
            local_ip=cfg.host_ip if is_host else "100.120.1.2",
            network_name=cfg.network_name,
            room_name=cfg.room_name,
            mode=cfg.mode,
            cidr=cfg.cidr,
            invite_uri=encode_invite(cfg),
        )

    monkeypatch.setattr("vitrine.cli.LanManager.start", _fake_start)

    # 1. `lan create --no-save` does NOT save
    rc = cli_main(
        [
            "--root",
            str(root),
            "lan",
            "create",
            "--mode",
            "custom_relay",
            "--relay",
            "tcp://r.example.net:11010",
            "--name",
            "TempRoom",
            "--no-save",
        ]
    )
    assert rc == 0
    capsys.readouterr()
    store = LanRoomStore(paths)
    assert store.list_rooms() == []

    # 2. `lan create` (default) auto-saves room
    rc = cli_main(
        [
            "--root",
            str(root),
            "lan",
            "create",
            "--mode",
            "custom_relay",
            "--relay",
            "tcp://r.example.net:11010",
            "--name",
            "SavedHost",
        ]
    )
    assert rc == 0
    capsys.readouterr()
    rooms = store.list_rooms()
    assert len(rooms) == 1
    host_room = rooms[0]
    assert host_room.name == "SavedHost"
    assert host_room.is_host is True

    # 3. `lan join --no-save` does not add, `lan join` saves peer room
    join_cfg = generate_room_config(
        mode="community_relay",
        relays=["tcp://community.example.net:11010"],
        room_name="FriendRoom",
    )
    join_invite = encode_invite(join_cfg)
    assert cli_main(["--root", str(root), "lan", "join", join_invite, "--no-save"]) == 0
    capsys.readouterr()
    assert len(store.list_rooms()) == 1

    assert cli_main(["--root", str(root), "lan", "join", join_invite]) == 0
    capsys.readouterr()
    assert len(store.list_rooms()) == 2

    # 4. `lan rooms` plain and --json (must NOT leak network_secret!)
    assert cli_main(["--root", str(root), "lan", "rooms"]) == 0
    plain_out = capsys.readouterr().out
    assert "SavedHost" in plain_out
    assert "FriendRoom" in plain_out
    assert join_cfg.network_secret not in plain_out

    assert cli_main(["--root", str(root), "lan", "rooms", "--json"]) == 0
    json_raw = capsys.readouterr().out
    assert join_cfg.network_secret not in json_raw
    rooms_json = json.loads(json_raw)
    assert len(rooms_json) == 2

    # 5. `lan connect <room_id>` switches via switch_room; unknown ID -> exit 1
    switched_ids: list[str] = []

    def _fake_switch(self: LanManager, saved_room: Any, **kw: Any) -> LanStatus:
        switched_ids.append(saved_room.id)
        return LanStatus(
            running=True,
            pid=44444,
            mode=saved_room.config.mode,
            cidr=saved_room.config.cidr,
            invite_uri=encode_invite(saved_room.config),
        )

    monkeypatch.setattr("vitrine.cli.LanManager.switch_room", _fake_switch)
    assert cli_main(["--root", str(root), "lan", "connect", host_room.id]) == 0
    assert switched_ids == [host_room.id]
    capsys.readouterr()

    assert cli_main(["--root", str(root), "lan", "connect", "doesnotexist"]) == 1
    capsys.readouterr()

    # 6. `lan forget <room_id>` removes room, second call exits 1
    assert cli_main(["--root", str(root), "lan", "forget", host_room.id]) == 0
    capsys.readouterr()
    assert store.get_room(host_room.id) is None
    assert cli_main(["--root", str(root), "lan", "forget", host_room.id]) == 1
    capsys.readouterr()


def test_trusted_system_binary_rejects_path_hijack(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-_path_hijack: fake executables prepended to PATH must never be selected for pkexec/setcap/kill."""
    from vitrine.core.lan import (
        _locate_kill_bin,
        _locate_pkexec_bin,
        _locate_setcap_bin,
        _resolve_trusted_system_binary,
    )

    hijack_dir = tmp_path / "hijack_bin"
    hijack_dir.mkdir(mode=0o755)
    for name in ("setcap", "pkexec", "kill"):
        fake = hijack_dir / name
        fake.write_text("#!/bin/sh\necho PWNED\n", encoding="utf-8")
        fake.chmod(0o755)

    orig_path = os.environ.get("PATH", "")
    monkeypatch.setenv("PATH", f"{hijack_dir}{os.pathsep}{orig_path}")

    for locator in (_locate_setcap_bin, _locate_pkexec_bin, _locate_kill_bin):
        resolved = locator()
        if resolved is not None:
            assert not resolved.startswith(str(hijack_dir))
            assert os.path.isabs(resolved)
            st = os.stat(resolved)
            assert st.st_uid == 0
            assert (st.st_mode & 0o022) == 0

    # Relative path is always rejected
    assert _resolve_trusted_system_binary(["relative/pkexec"]) is None
    # Non-root-owned executable is rejected (when running as non-root)
    if os.geteuid() != 0:
        assert _resolve_trusted_system_binary([str(hijack_dir / "pkexec")]) is None
    # World-writable executable is always rejected
    ww = hijack_dir / "ww_bin"
    ww.write_text("#!/bin/sh\n", encoding="utf-8")
    ww.chmod(0o777)
    assert _resolve_trusted_system_binary([str(ww)]) is None


def test_cli_lan_create_auto_relay_verification_and_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from vitrine.core.lan import LanStatus, ReachabilityReport

    root = tmp_path / "vitrine-cli-relay"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    xdg_rt = tmp_path / "xdg-rt"
    xdg_rt.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    nat_report = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="198.51.100.20",
        mapped_port=49152,
        nat_type="nat",
        upnp_available=False,
        can_friend_host=False,
        recommended_mode="custom_relay",
    )
    monkeypatch.setattr("vitrine.cli.probe_reachability", lambda **_kw: nat_report)

    started_cfgs: list[LanRoomConfig] = []

    def _fake_start(self: LanManager, cfg: LanRoomConfig, *, is_host: bool, **kw: Any) -> LanStatus:
        started_cfgs.append(cfg)
        return LanStatus(
            running=True,
            pid=77777,
            local_ip=cfg.host_ip,
            network_name=cfg.network_name,
            room_name=cfg.room_name,
            mode=cfg.mode,
            cidr=cfg.cidr,
            invite_uri=encode_invite(cfg),
        )

    monkeypatch.setattr("vitrine.cli.LanManager.start", _fake_start)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live_uri = f"tcp://127.0.0.1:{srv.getsockname()[1]}"

        # 1. --mode auto --relay <live> succeeds and remembers lan_default_relay
        rc = cli_main(["--root", str(root), "lan", "create", "--mode", "auto", "--relay", live_uri])
        assert rc == 0
        capsys.readouterr()
        assert load_config(paths).settings.lan_default_relay == live_uri
        assert started_cfgs[-1].mode == "custom_relay"
        assert started_cfgs[-1].peers == (live_uri,)

        # 2. Subsequent --mode auto (behind NAT, no --relay) picks up saved lan_default_relay
        rc2 = cli_main(["--root", str(root), "lan", "create", "--mode", "auto"])
        assert rc2 == 0
        capsys.readouterr()
        assert started_cfgs[-1].peers == (live_uri,)

    # 3. Dead relay fails fast (exit 1) when verification is enabled
    rc_dead = cli_main(["--root", str(root), "lan", "create", "--mode", "auto", "--relay", live_uri])
    assert rc_dead == 1
    assert "No reachable relay" in capsys.readouterr().err

    # 4. --no-verify-relay + --no-save bypasses live check and does NOT overwrite saved relay
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as dead_sock:
        dead_sock.bind(("127.0.0.1", 0))
        other_dead_uri = f"tcp://127.0.0.1:{dead_sock.getsockname()[1]}"
    rc_bypass = cli_main(
        [
            "--root",
            str(root),
            "lan",
            "create",
            "--mode",
            "auto",
            "--relay",
            other_dead_uri,
            "--no-verify-relay",
            "--no-save",
        ]
    )
    assert rc_bypass == 0
    capsys.readouterr()
    assert load_config(paths).settings.lan_default_relay == live_uri

    # Sanity check: update_config still works
    update_config(paths, lambda c: setattr(c.settings, "lan_default_relay", ""))
    assert load_config(paths).settings.lan_default_relay == ""

    # 5. --mode auto behind NAT with empty default_relay -> auto-selects public community relays
    #    and MUST NOT persist them to lan_default_relay
    monkeypatch.setattr(
        "vitrine.core.lan.select_best_public_relays",
        lambda **_kw: [
            ("tcp://et.basd1.de:11010", 63.4),
            ("tcp://et1.fuis.top:11010", 112.0),
        ],
    )
    rc_pub = cli_main(["--root", str(root), "lan", "create", "--mode", "auto"])
    assert rc_pub == 0
    out_pub = capsys.readouterr().out
    assert "mode=community_relay" in out_pub
    assert "tcp://et.basd1.de:11010" in out_pub
    assert "~63 ms, E2EE" in out_pub
    assert started_cfgs[-1].mode == "community_relay"
    assert started_cfgs[-1].peers == (
        "tcp://et.basd1.de:11010",
        "tcp://et1.fuis.top:11010",
    )
    assert load_config(paths).settings.lan_default_relay == ""

    # 6. --mode auto --no-public-relay behind NAT without relay -> fails with exit 1
    rc_no_pub = cli_main(
        ["--root", str(root), "lan", "create", "--mode", "auto", "--no-public-relay"]
    )
    assert rc_no_pub == 1
    assert "NAT/CGNAT" in capsys.readouterr().err

    # 7. --mode community_relay without --relay -> auto-selects public nodes, does NOT overwrite lan_default_relay
    monkeypatch.setattr(
        "vitrine.cli.select_best_public_relays",
        lambda **_kw: [
            ("tcp://et1.fuis.top:11010", 29.2),
            ("tcp://et.basd1.de:11010", 54.0),
        ],
    )
    rc_comm = cli_main(["--root", str(root), "lan", "create", "--mode", "community_relay"])
    assert rc_comm == 0
    out_comm = capsys.readouterr().out
    assert "mode=community_relay" in out_comm
    assert "tcp://et1.fuis.top:11010" in out_comm
    assert "~29 ms, E2EE" in out_comm
    assert started_cfgs[-1].mode == "community_relay"
    assert started_cfgs[-1].peers == (
        "tcp://et1.fuis.top:11010",
        "tcp://et.basd1.de:11010",
    )
    assert load_config(paths).settings.lan_default_relay == ""

    # 8. --mode community_relay --no-public-relay without --relay -> fails with exit 1
    rc_comm_no_pub = cli_main(
        [
            "--root",
            str(root),
            "lan",
            "create",
            "--mode",
            "community_relay",
            "--no-public-relay",
        ]
    )
    assert rc_comm_no_pub == 1
    assert "community_relay" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Public Community Relay Discovery, Anti-SSRF & Fastest Selection
# ---------------------------------------------------------------------------


def test_probe_relay_latency_anti_ssrf_and_dns_pinning(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. _is_public_ip rejects all non-public ranges and accepts public IPs
    for bad_ip in (
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",
        "0.0.0.0",
        "::1",
        "::",
        "fe80::1",
        "fec0::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "64:ff9b::1.2.3.4",
        "64:ff9b:1::1",
        "2002:0102:0304::1",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
    ):
        assert _is_public_ip(bad_ip) is False, f"Expected non-public: {bad_ip}"

    for good_ip in ("1.1.1.1", "8.8.8.8", "93.184.216.34", "2606:4700:4700::1111"):
        assert _is_public_ip(good_ip) is True, f"Expected public: {good_ip}"

    # 2. require_public_ip=True rejects non-public IPs AND dual-record DNS rebinding without calling connect()
    connect_calls: list[Any] = []

    class _RecordingSocket:
        def __init__(self, family: int, stype: int, proto: int) -> None:
            self.family = family
            self.stype = stype
            self.proto = proto

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def settimeout(self, _t: float) -> None:
            pass

        def connect(self, sockaddr: Any) -> None:
            connect_calls.append(sockaddr)

    monkeypatch.setattr("vitrine.core.lan.socket.socket", _RecordingSocket)
    monkeypatch.setattr(
        "vitrine.core.lan.socket.create_connection",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("create_connection must not be called")),
    )

    non_public_cases = [
        ("tcp://127.0.0.1:11010", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11010))]),
        ("tcp://10.0.0.1:11010", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 11010))]),
        ("tcp://192.168.1.1:11010", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.1", 11010))]),
        ("tcp://169.254.169.254:11010", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 11010))]),
        ("tcp://100.64.0.1:11010", [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.64.0.1", 11010))]),
        ("tcp://[::1]:11010", [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::1", 11010, 0, 0))]),
        (
            "tcp://[fec0::1]:11010",
            [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fec0::1", 11010, 0, 0))],
        ),
        (
            "tcp://[::ffff:127.0.0.1]:11010",
            [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:127.0.0.1", 11010, 0, 0))],
        ),
        # Dual-record DNS rebinding: one public IP + one loopback IP MUST be rejected before connect
        (
            "tcp://rebind.example.net:11010",
            [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 11010)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 11010)),
            ],
        ),
    ]
    for uri, infos in non_public_cases:
        monkeypatch.setattr("vitrine.core.lan.socket.getaddrinfo", lambda *_a, _i=infos, **_kw: _i)
        ok, rtt, reason = probe_relay_latency(uri, timeout=1.0, require_public_ip=True)
        assert ok is False, f"Should reject {uri}"
        assert rtt is None
        assert "non-public" in reason.lower()
        ok_r, _ = probe_relay_reachable(uri, timeout=1.0, require_public_ip=True)
        assert ok_r is False
    assert connect_calls == [], "Must never call socket.connect on rejected non-public/rebind IPs"

    # 3. Verified public IP connects directly to the resolved sockaddr IP (not hostname) and returns RTT ms
    monkeypatch.setattr(
        "vitrine.core.lan.socket.getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 11010))],
    )
    ok_pub, rtt_pub, msg_pub = probe_relay_latency(
        "tcp://relay.example.com:11010", timeout=1.0, require_public_ip=True
    )
    assert ok_pub is True
    assert rtt_pub is not None and rtt_pub >= 0.0
    assert msg_pub == "ok"
    assert connect_calls == [("93.184.216.34", 11010)]


def test_select_fastest_public_relay_seeds_fallback_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(COMMUNITY_RELAY_SEEDS) >= 5
    assert COMMUNITY_RELAY_SEEDS[0] == "tcp://et.basd1.de:11010"
    assert COMMUNITY_RELAY_DIRECTORY_URL.startswith("https://")

    # 1. Picks minimum RTT among seeds without calling discover_community_relays
    discover_called = False

    def _fail_discover(**_kw: Any) -> list[str]:
        nonlocal discover_called
        discover_called = True
        return []

    monkeypatch.setattr("vitrine.core.lan.discover_community_relays", _fail_discover)
    latencies = {
        "tcp://slow.example.net:11010": (True, 180.5, "ok"),
        "tcp://fast.example.net:11010": (True, 24.3, "ok"),
        "tcp://dead.example.net:11010": (False, None, "refused"),
    }
    seen_require_public: list[bool] = []

    def _fake_probe(
        uri: str, timeout: float = 2.0, *, require_public_ip: bool = False
    ) -> tuple[bool, float | None, str]:
        _ = timeout
        seen_require_public.append(require_public_ip)
        return latencies.get(uri, (False, None, "unknown"))

    monkeypatch.setattr("vitrine.core.lan.probe_relay_latency", _fake_probe)

    best_uri, best_rtt = select_fastest_public_relay(
        [
            "tcp://slow.example.net:11010",
            "tcp://fast.example.net:11010",
            "tcp://dead.example.net:11010",
        ],
        include_dynamic=True,
    )
    assert best_uri == "tcp://fast.example.net:11010"
    assert best_rtt == pytest.approx(24.3)
    assert discover_called is False
    assert all(seen_require_public)

    # 2. All seeds fail -> falls back to discover_community_relays and excludes already-tried seeds
    probed_uris: list[str] = []

    def _fake_probe_dyn(
        uri: str, timeout: float = 2.0, *, require_public_ip: bool = False
    ) -> tuple[bool, float | None, str]:
        _ = (timeout, require_public_ip)
        probed_uris.append(uri)
        if uri == "tcp://fresh-a.example.net:11010":
            return (True, 95.0, "ok")
        if uri == "tcp://fresh-b.example.net:11010":
            return (True, 41.2, "ok")
        return (False, None, "timed out")

    monkeypatch.setattr("vitrine.core.lan.probe_relay_latency", _fake_probe_dyn)
    monkeypatch.setattr(
        "vitrine.core.lan.discover_community_relays",
        lambda **_kw: [
            "tcp://dead-seed.example.net:11010",  # already tried -> must be skipped
            "tcp://fresh-a.example.net:11010",
            "tcp://fresh-b.example.net:11010",
        ],
    )
    dyn_uri, dyn_rtt = select_fastest_public_relay(
        ["tcp://dead-seed.example.net:11010"],
        include_dynamic=True,
    )
    assert dyn_uri == "tcp://fresh-b.example.net:11010"
    assert dyn_rtt == pytest.approx(41.2)
    assert probed_uris.count("tcp://dead-seed.example.net:11010") == 1

    # 3. All fail -> RelayUnreachableError
    monkeypatch.setattr(
        "vitrine.core.lan.probe_relay_latency",
        lambda *_a, **_kw: (False, None, "refused"),
    )
    monkeypatch.setattr("vitrine.core.lan.discover_community_relays", lambda **_kw: [])
    with pytest.raises(RelayUnreachableError):
        select_fastest_public_relay(["tcp://dead-seed.example.net:11010"], include_dynamic=True)

    # 4. Edge cases: empty candidates, malformed candidates, and UDP candidate (rtt_ms=None)
    with pytest.raises(RelayUnreachableError):
        select_fastest_public_relay((), include_dynamic=False)
    with pytest.raises(RelayUnreachableError):
        select_fastest_public_relay(["not-a-uri", "http://bad.example:80"], include_dynamic=False)

    monkeypatch.setattr(
        "vitrine.core.lan.probe_relay_latency",
        lambda *_a, **_kw: (True, None, "ok"),
    )
    with pytest.raises(RelayUnreachableError):
        select_fastest_public_relay(["udp://relay.example.net:11010"], include_dynamic=False)


def test_discover_community_relays_filtering_limits_and_ssrf(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Rejects non-HTTPS URLs, userinfo, and private-IP directory hosts without connecting
    def _must_not_connect(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Should not connect for rejected directory URL")

    monkeypatch.setattr("vitrine.core.lan._PinnedHTTPSConnection", _must_not_connect)
    assert discover_community_relays("http://info.qtet.cn/uptime/status/easytier") == []
    assert discover_community_relays("https://alice@info.qtet.cn/status") == []

    monkeypatch.setattr(
        "vitrine.core.lan.socket.getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    assert discover_community_relays("https://internal.example.net/status") == []

    # 2. Extracts valid tcp:// and wss://, rejects http://, malformed ports/queries, trailing '.' on wss://,
    #    and private literal IPs; enforces max_bytes
    sample_html = (
        b"<html><body>"
        b"http://not-allowed.example.net:80 "
        b"tcp://127.0.0.1:11010 "
        b"tcp://10.0.0.5:11010 "
        b"tcp://192.168.1.20:11010 "
        b"tcp://[::1]:11010 "
        b"tcp://host.example:110100 "
        b"tcp://query.example:11010?foo=bar "
        b"tcp://node1.example.net:11010 "
        b"See wss://relay.example:443/ws. "
        b"tcp://node1.example.net:11010 "  # duplicate
        b"tcp://93.184.216.34:11010 "
        b"<!-- tail -->"
        + b"A" * 1024
        + b" tcp://after-cap.example.net:11010</body></html>"
    )

    class _FakeResp:
        def __init__(self, status: int, data: bytes, headers: dict[str, str] | None = None) -> None:
            self.status = status
            self._buf = io.BytesIO(data)
            self._headers = headers or {}

        def getheader(self, name: str) -> str | None:
            return self._headers.get(name)

        def read(self, amt: int | None = None) -> bytes:
            return self._buf.read() if amt is None else self._buf.read(amt)

    class _FakePinnedConn:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def request(self, *_a: Any, **_kw: Any) -> None:
            pass

        def getresponse(self) -> _FakeResp:
            return _FakeResp(200, sample_html)

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        "vitrine.core.lan.socket.getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )
    monkeypatch.setattr("vitrine.core.lan._PinnedHTTPSConnection", _FakePinnedConn)

    # With max_bytes=360, tail tcp://after-cap.example.net:11010 is cut off
    found = discover_community_relays(
        "https://info.qtet.cn/uptime/status/easytier",
        max_bytes=360,
    )
    assert found == [
        "tcp://node1.example.net:11010",
        "wss://relay.example:443/ws",
        "tcp://93.184.216.34:11010",
    ]

    # 3. Redirect to http:// fails closed -> []
    class _RedirectToHttpConn(_FakePinnedConn):
        def getresponse(self) -> _FakeResp:
            return _FakeResp(302, b"", {"Location": "http://evil.example.net/relays"})

    monkeypatch.setattr("vitrine.core.lan._PinnedHTTPSConnection", _RedirectToHttpConn)
    assert discover_community_relays("https://info.qtet.cn/uptime/status/easytier") == []

    # 4. Network / SSL error fails closed -> []
    class _ErrorConn(_FakePinnedConn):
        def request(self, *_a: Any, **_kw: Any) -> None:
            raise OSError("TLS handshake failed")

    monkeypatch.setattr("vitrine.core.lan._PinnedHTTPSConnection", _ErrorConn)
    assert discover_community_relays("https://info.qtet.cn/uptime/status/easytier") == []


def test_probe_relays_with_easytier_handshake_live_stubs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_dir = tmp_path / "xdg_runtime"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))

    spawn_marker = tmp_path / "core_spawned.json"
    core_bin = tmp_path / "easytier-core"
    cli_bin = tmp_path / "easytier-cli"

    # Real executable Python stub for easytier-core
    core_bin.write_text(
        f"#!{sys.executable}\n"
        "import json, os, signal, stat, sys, time, tomllib\n"
        "from pathlib import Path\n"
        f"marker = Path({str(spawn_marker)!r})\n"
        "cfg_path = None\n"
        "for i, a in enumerate(sys.argv):\n"
        "    if a == '-c' and i + 1 < len(sys.argv):\n"
        "        cfg_path = Path(sys.argv[i + 1])\n"
        "assert cfg_path is not None\n"
        "cfg_dir = cfg_path.parent\n"
        "dir_mode = stat.S_IMODE(os.stat(cfg_dir).st_mode)\n"
        "cfg_mode = stat.S_IMODE(os.stat(cfg_path).st_mode)\n"
        "log_mode = stat.S_IMODE(os.stat(cfg_dir / 'probe.log').st_mode)\n"
        "parsed = tomllib.loads(cfg_path.read_text(encoding='utf-8'))\n"
        "peers = [p['uri'] for p in parsed.get('peer', [])]\n"
        "marker.write_text(json.dumps({\n"
        "    'dir': str(cfg_dir),\n"
        "    'dir_mode': dir_mode,\n"
        "    'cfg_mode': cfg_mode,\n"
        "    'log_mode': log_mode,\n"
        "    'peers': peers,\n"
        "    'no_tun': parsed['flags']['no_tun'],\n"
        "}), encoding='utf-8')\n"
        "if 'tcp://38.147.105.194:11010' in peers:\n"
        "    print('2026-12-29T20:14:07.223Z INFO  CORE::INSTANCE::CONNECTION: [peer_conn] new peer connection added '\n"
        "          'conn_info=PeerConnInfo { my_peer_id: 1, dst_peer_id: 1001, '\n"
        "          'tunnel_info: Some(TunnelInfo { tunnel_type: \"tcp\", local_addr: Some(Url { url: \"tcp://10.0.0.2:40001\" }), '\n"
        "          'remote_addr: Some(Url { url: \"tcp://38.147.105.194:11010\" }), '\n"
        "          'resolved_remote_addr: Some(Url { url: \"tcp://38.147.105.194:11010\" }) }) }', flush=True)\n"
        "if 'tcp://38.147.105.195:11010' in peers:\n"
        "    print('2026-12-29T20:14:07.224Z INFO  CORE::INSTANCE::CONNECTION: [peer_conn] new peer connection added '\n"
        "          'conn_info=PeerConnInfo { my_peer_id: 1, dst_peer_id: 1002, '\n"
        "          'tunnel_info: Some(TunnelInfo { tunnel_type: \"tcp\", local_addr: Some(Url { url: \"tcp://10.0.0.2:40002\" }), '\n"
        "          'remote_addr: Some(Url { url: \"tcp://38.147.105.195:11010\" }), '\n"
        "          'resolved_remote_addr: Some(Url { url: \"tcp://38.147.105.195:11010\" }) }) }', flush=True)\n"
        "if 'wss://rebind.example.net:11011' in peers:\n"
        "    print('2026-12-29T20:14:07.225Z INFO  CORE::INSTANCE::CONNECTION: [peer_conn] new peer connection added '\n"
        "          'conn_info=PeerConnInfo { my_peer_id: 1, dst_peer_id: 1003, '\n"
        "          'tunnel_info: Some(TunnelInfo { tunnel_type: \"wss\", local_addr: Some(Url { url: \"tcp://10.0.0.2:40003\" }), '\n"
        "          'remote_addr: Some(Url { url: \"wss://rebind.example.net:11011\" }), '\n"
        "          'resolved_remote_addr: Some(Url { url: \"wss://127.0.0.1:11011\" }) }) }', flush=True)\n"
        "if 'tcp://38.147.105.196:11010' in peers:\n"
        "    print('2026-12-29T20:14:07.226Z INFO  CORE::INSTANCE::CONNECTION: [peer_conn] new peer connection added '\n"
        "          'conn_info=PeerConnInfo { my_peer_id: 1, dst_peer_id: 1004, '\n"
        "          'tunnel_info: Some(TunnelInfo { tunnel_type: \"tcp\", local_addr: Some(Url { url: \"tcp://10.0.0.2:40004\" }), '\n"
        "          'remote_addr: Some(Url { url: \"tcp://38.147.105.196:11010\" }), '\n"
        "          'resolved_remote_addr: Some(Url { url: \"tcp://38.147.105.196:11010\" }) }) }', flush=True)\n"
        "    print('2026-12-29T20:14:07.227Z WARN  CORE::INSTANCE::CONNECTION: [peer_conn] peer connection removed '\n"
        "          'conn_info=PeerConnInfo { my_peer_id: 1, dst_peer_id: 1004, '\n"
        "          'tunnel_info: Some(TunnelInfo { remote_addr: Some(Url { url: \"tcp://38.147.105.196:11010\" }) }) }', flush=True)\n"
        "if 'tcp://38.147.105.198:11010' in peers:\n"
        "    print('2026-12-29T20:14:07.228Z WARN  CORE::INSTANCE::CONNECTION: manual connection failed; '\n"
        "          'retrying url=tcp://38.147.105.198:11010 error=handshake timeout after 1.989254645s', flush=True)\n"
        "if 'tcp://38.147.105.199:11010' in peers:\n"
        "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "    time.sleep(10.0)\n"
        "else:\n"
        "    time.sleep(10.0)\n",
        encoding="utf-8",
    )
    core_bin.chmod(0o755)

    cli_bin.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps([\n"
        "    {'id': '1', 'cost': 'Local', 'lat_ms': '-'},\n"
        "    {'id': '1001', 'cost': 'p2p', 'lat_ms': '188.73'},\n"
        "    {'id': '1002', 'cost': 'p2p', 'lat_ms': '41.25'},\n"
        "    {'id': '1003', 'cost': 'p2p', 'lat_ms': '1.50'},\n"
        "    {'id': '1004', 'cost': 'p2p', 'lat_ms': '12.00'},\n"
        "]))\n",
        encoding="utf-8",
    )
    cli_bin.chmod(0o755)

    dns_map = {
        "good-slow.example.net": "38.147.105.194",
        "good-fast.example.net": "38.147.105.195",
        "rebind.example.net": "38.147.105.197",
        "dropped.example.net": "38.147.105.196",
        "timeout.example.net": "38.147.105.198",
        "stubborn.example.net": "38.147.105.199",
        "private.example.net": "10.0.0.5",
        "loopback.example.net": "127.0.0.1",
        "linklocal.example.net": "169.254.1.1",
    }

    def _fake_getaddrinfo(host: str, port: int, **_kw: Any) -> list[Any]:
        ip = dns_map.get(host)
        if not ip:
            raise socket.gaierror(f"unknown host {host}")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

    monkeypatch.setattr("vitrine.core.lan.socket.getaddrinfo", _fake_getaddrinfo)

    # 1. Anti-SSRF: all-private candidates MUST return [] without spawning easytier-core
    res_priv = probe_relays_with_easytier_handshake(
        [
            "tcp://private.example.net:11010",
            "tcp://loopback.example.net:11010",
            "tcp://linklocal.example.net:11010",
        ],
        easytier_core_bin=core_bin,
        easytier_cli_bin=cli_bin,
        timeout=2.0,
        require_public_ip=True,
    )
    assert res_priv == []
    assert not spawn_marker.exists()

    # 2. Mixed candidates: filters handshake-timeout, dropped, private DNS, and DNS-rebinding;
    #    pins tcp:// hostnames to verified public IPs in probe.toml while returning original URIs.
    res = probe_relays_with_easytier_handshake(
        [
            "tcp://private.example.net:11010",
            "tcp://good-slow.example.net:11010",
            "tcp://timeout.example.net:11010",
            "tcp://good-fast.example.net:11010",
            "wss://rebind.example.net:11011",
            "tcp://dropped.example.net:11010",
        ],
        easytier_core_bin=core_bin,
        easytier_cli_bin=cli_bin,
        timeout=3.0,
        max_results=3,
        require_public_ip=True,
    )
    assert res == [
        ("tcp://good-fast.example.net:11010", pytest.approx(41.25)),
        ("tcp://good-slow.example.net:11010", pytest.approx(188.73)),
    ]

    info = json.loads(spawn_marker.read_text(encoding="utf-8"))
    assert info["dir_mode"] == 0o700
    assert info["cfg_mode"] == 0o600
    assert info["log_mode"] == 0o600
    assert info["no_tun"] is True
    assert "tcp://private.example.net:11010" not in info["peers"]
    # TCP hostnames MUST be IP-pinned in probe.toml; WSS preserves hostname for SNI
    assert "tcp://38.147.105.194:11010" in info["peers"]
    assert "tcp://good-slow.example.net:11010" not in info["peers"]
    assert "tcp://38.147.105.195:11010" in info["peers"]
    assert "tcp://good-fast.example.net:11010" not in info["peers"]
    assert "wss://rebind.example.net:11011" in info["peers"]
    # Temp probe dir must be deleted in finally
    assert not Path(info["dir"]).exists()
    assert list(runtime_dir.glob("vitrine-lan-probe-*")) == []

    # 3. max_results cap is honored
    res_capped = probe_relays_with_easytier_handshake(
        ["tcp://good-slow.example.net:11010", "tcp://good-fast.example.net:11010"],
        easytier_core_bin=core_bin,
        easytier_cli_bin=cli_bin,
        timeout=3.0,
        max_results=1,
        require_public_ip=True,
    )
    assert res_capped == [("tcp://good-fast.example.net:11010", pytest.approx(41.25))]

    # 4. Stubborn process ignoring SIGTERM is killed and temp dir is still cleaned up
    spawn_marker.unlink()
    res_stubborn = probe_relays_with_easytier_handshake(
        ["tcp://stubborn.example.net:11010"],
        easytier_core_bin=core_bin,
        easytier_cli_bin=cli_bin,
        timeout=0.3,
        max_results=3,
        require_public_ip=True,
    )
    assert res_stubborn == []
    stubborn_info = json.loads(spawn_marker.read_text(encoding="utf-8"))
    assert not Path(stubborn_info["dir"]).exists()
    assert list(runtime_dir.glob("vitrine-lan-probe-*")) == []


def test_select_best_public_relays_handshake_and_dynamic_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_core = tmp_path / "easytier-core"
    fake_cli = tmp_path / "easytier-cli"
    calls: list[list[str]] = []

    def _fake_handshake(
        candidates: Any,
        *,
        easytier_core_bin: Path,
        easytier_cli_bin: Path,
        timeout: float = 4.0,
        max_results: int = 3,
        require_public_ip: bool = True,
    ) -> list[tuple[str, float]]:
        _ = (timeout, max_results)
        assert easytier_core_bin == fake_core
        assert easytier_cli_bin == fake_cli
        assert require_public_ip is True
        cands = list(candidates)
        calls.append(cands)
        if "tcp://seed-ok.example.net:11010" in cands:
            return [("tcp://seed-ok.example.net:11010", 120.0)]
        return [
            ("tcp://dyn-fast.example.net:11010", 45.0),
            ("tcp://dyn-med.example.net:11010", 90.0),
            ("tcp://dyn-slow.example.net:11010", 210.0),
        ]

    monkeypatch.setattr(
        "vitrine.core.lan.probe_relays_with_easytier_handshake",
        _fake_handshake,
    )
    monkeypatch.setattr(
        "vitrine.core.lan.discover_community_relays",
        lambda **_kw: [
            "tcp://seed-ok.example.net:11010",  # already tried -> excluded
            "tcp://dyn-fast.example.net:11010",
            "tcp://dyn-med.example.net:11010",
            "tcp://dyn-slow.example.net:11010",
        ],
    )

    # Only 1 seed passed (< 2 target_min) -> discovers dynamic extras, merges, sorts, caps to 3
    selected = select_best_public_relays(
        ["tcp://seed-ok.example.net:11010", "tcp://seed-dead.example.net:11010"],
        include_dynamic=True,
        max_relays=3,
        easytier_core_bin=fake_core,
        easytier_cli_bin=fake_cli,
    )
    assert selected == [
        ("tcp://dyn-fast.example.net:11010", pytest.approx(45.0)),
        ("tcp://dyn-med.example.net:11010", pytest.approx(90.0)),
        ("tcp://seed-ok.example.net:11010", pytest.approx(120.0)),
    ]
    assert len(calls) == 2
    assert "tcp://seed-ok.example.net:11010" not in calls[1]

    # When handshake returns empty for both seeds and dynamic -> RelayUnreachableError
    monkeypatch.setattr(
        "vitrine.core.lan.probe_relays_with_easytier_handshake",
        lambda *_a, **_kw: [],
    )
    with pytest.raises(RelayUnreachableError):
        select_best_public_relays(
            ["tcp://seed-dead.example.net:11010"],
            include_dynamic=True,
            easytier_core_bin=fake_core,
            easytier_cli_bin=fake_cli,
        )

    # Without binaries -> preserves backward-compatible probe_relay_latency path
    monkeypatch.setattr(
        "vitrine.core.lan.probe_relay_latency",
        lambda uri, _t=2.0, *, require_public_ip=False: (
            (True, 50.0, "ok")
            if require_public_ip and "a.example" in uri
            else (True, 20.0, "ok")
            if require_public_ip and "b.example" in uri
            else (False, None, "refused")
        ),
    )
    legacy_res = select_best_public_relays(
        ["tcp://a.example.net:11010", "tcp://b.example.net:11010"],
        include_dynamic=False,
        max_relays=2,
    )
    assert legacy_res == [
        ("tcp://b.example.net:11010", pytest.approx(20.0)),
        ("tcp://a.example.net:11010", pytest.approx(50.0)),
    ]


def test_parse_probe_log_events_redos_linear_time() -> None:
    """Pathological repeated 'manual connection failed ' must parse in linear time (no ReDoS)."""
    payload = (
        "2026-12-29T20:14:07.223Z WARN  CORE::INSTANCE::CONNECTION: "
        + "manual connection failed " * 3000
    )
    candidates = frozenset({"tcp://38.147.105.194:11010"})
    t0 = time.perf_counter()
    active, failed, rejected = _parse_probe_log_events(
        payload,
        candidates,
        require_public_ip=True,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.2
    assert active == {}
    assert failed == set()
    assert rejected == set()


def test_parse_probe_log_events_rejects_unanchored_spoofing() -> None:
    """Non-CORE::INSTANCE::CONNECTION lines must not spoof connect/remove/fail events."""
    candidates = frozenset(
        {"tcp://38.147.105.194:11010", "tcp://38.147.105.195:11010"}
    )
    log_text = (
        # Legitimate connect for .194
        "2026-12-29T20:14:07.223Z INFO  CORE::INSTANCE::CONNECTION: "
        "[peer_conn] new peer connection added conn_info=PeerConnInfo { "
        "my_peer_id: 1, dst_peer_id: 1001, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://38.147.105.194:11010" }), '
        'resolved_remote_addr: Some(Url { url: "tcp://38.147.105.194:11010" }) }) }\n'
        # Spoofed removal from another subsystem
        "2026-12-29T20:14:07.224Z INFO  CORE::PEER::HOSTNAME: "
        "[peer_conn] peer connection removed conn_info=PeerConnInfo { "
        "dst_peer_id: 1001, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://38.147.105.194:11010" }) }) }\n'
        # Spoofed manual failure without structured prefix
        "INFO arbitrary line manual connection failed url=tcp://38.147.105.195:11010\n"
        # Spoofed connect from unanchored line
        "INFO new peer connection added conn_info=PeerConnInfo { "
        "dst_peer_id: 2002, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://38.147.105.195:11010" }), '
        'resolved_remote_addr: Some(Url { url: "tcp://38.147.105.195:11010" }) }) }'
    )
    active, failed, rejected = _parse_probe_log_events(
        log_text,
        candidates,
        require_public_ip=True,
    )
    assert active == {"tcp://38.147.105.194:11010": "1001"}
    assert failed == set()
    assert rejected == set()


def test_parse_probe_log_events_fail_closed_missing_resolved_remote_addr() -> None:
    """When require_public_ip=True and resolved_remote_addr is absent, only literal public IPs pass."""
    candidates = frozenset(
        {
            "wss://evil.example:11011",
            "tcp://evil.example:11010",
            "tcp://38.147.105.194:11010",
            "tcp://127.0.0.1:11010",
        }
    )
    log_text = (
        "2026-12-29T20:14:07.223Z INFO  CORE::INSTANCE::CONNECTION: "
        "[peer_conn] new peer connection added conn_info=PeerConnInfo { "
        "dst_peer_id: 1001, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "wss://evil.example:11011" }) }) }\n'
        "2026-12-29T20:14:07.224Z INFO  CORE::INSTANCE::CONNECTION: "
        "[peer_conn] new peer connection added conn_info=PeerConnInfo { "
        "dst_peer_id: 1002, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://evil.example:11010" }) }) }\n'
        "2026-12-29T20:14:07.225Z INFO  CORE::INSTANCE::CONNECTION: "
        "[peer_conn] new peer connection added conn_info=PeerConnInfo { "
        "dst_peer_id: 1003, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://38.147.105.194:11010" }) }) }\n'
        "2026-12-29T20:14:07.226Z INFO  CORE::INSTANCE::CONNECTION: "
        "[peer_conn] new peer connection added conn_info=PeerConnInfo { "
        "dst_peer_id: 1004, tunnel_info: Some(TunnelInfo { "
        'remote_addr: Some(Url { url: "tcp://127.0.0.1:11010" }) }) }'
    )
    active, failed, rejected = _parse_probe_log_events(
        log_text,
        candidates,
        require_public_ip=True,
    )
    assert active == {"tcp://38.147.105.194:11010": "1003"}
    assert failed == set()
    assert rejected == {
        "wss://evil.example:11011",
        "tcp://evil.example:11010",
        "tcp://127.0.0.1:11010",
    }


def test_parse_easytier_peer_latencies_by_id_security_bounds() -> None:
    """Reject negative RTTs, handle OverflowError on huge ints, and cap CLI JSON size."""
    assert _parse_optional_float(10**400) is None

    payload = json.dumps(
        [
            {"id": "1", "cost": "Local", "lat_ms": "-"},
            {"id": "1001", "cost": "p2p", "lat_ms": -42.5},
            {"id": "1002", "cost": "p2p", "lat_ms": 10**400},
            {"id": "1003", "cost": "p2p", "lat_ms": "18.25"},
            {"id": "1004", "cost": "p2p", "lat_ms": 0.0},
        ]
    )
    parsed = _parse_easytier_peer_latencies_by_id(payload)
    assert parsed == {
        "1001": None,
        "1002": None,
        "1003": pytest.approx(18.25),
        "1004": pytest.approx(0.0),
    }

    # parse_easytier_peers_json also survives huge ints without OverflowError
    peers = parse_easytier_peers_json(payload)
    assert len(peers) == 5
    assert peers[2].lat_ms is None

    # Oversized CLI JSON payload returns {}
    oversized = "[" + (" " * _CLI_JSON_MAX_BYTES) + "]"
    assert _parse_easytier_peer_latencies_by_id(oversized) == {}
    assert parse_easytier_peers_json(oversized) == []


