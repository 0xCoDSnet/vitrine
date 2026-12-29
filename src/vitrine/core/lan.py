"""P2P Virtual LAN management powered by EasyTier (pure Python stdlib)."""

from __future__ import annotations

import atexit
import base64
import contextlib
import fcntl
import http.client
import ipaddress
import itertools
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import tempfile
import time
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from vitrine.core.paths import AppPaths
from vitrine.runners.manager import RuntimeManager

DEFAULT_LISTEN_PORT = 11010
COMMUNITY_RELAY_URI = "tcp://public.easytier.top:11010"
COMMUNITY_RELAY_SEEDS: tuple[str, ...] = (
    "tcp://et.basd1.de:11010",
    "tcp://us01.225284.xyz:11010",
    "tcp://et1.fuis.top:11010",
    "tcp://ethd.ruixuan.online:22020",
    "tcp://et-cn-02.kivotos.online:11010",
)
COMMUNITY_RELAY_DIRECTORY_URL = "https://info.qtet.cn/uptime/status/easytier"
INVITE_PREFIX = "vitrine-lan://v1/"
MAX_INVITE_BYTES = 8192
LAN_ROOMS_SCHEMA = 1
ALLOWED_PEER_SCHEMES = frozenset({"tcp", "udp", "quic", "wss", "ws", "faketcp", "wg"})
_TCP_PEER_SCHEMES = frozenset({"tcp", "ws", "wss", "faketcp"})
_UDP_PEER_SCHEMES = frozenset({"udp", "quic", "wg"})


class RelayRequiredError(ValueError):
    """Raised when NAT/CGNAT prevents direct hosting and no relay URI is configured."""


class RelayUnreachableError(ValueError):
    """Raised when configured relay node(s) fail live DNS/TCP reachability checks."""

LanMode = Literal["friend_host", "custom_relay", "community_relay"]
LanCreateMode = Literal["auto", "friend_host", "custom_relay", "community_relay"]
PrivilegeMethod = Literal["root", "cap_net_admin", "pkexec", "none"]

_ALLOWED_LAN_MODES = frozenset({"friend_host", "custom_relay", "community_relay"})
_INVITE_ALLOWED_KEYS = frozenset({"v", "n", "s", "cidr", "peers", "mode", "room", "port"})
_ROOM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAVED_ROOM_ALLOWED_KEYS = frozenset({"id", "name", "is_host", "config", "created_at", "last_used_at"})
_SAVED_CONFIG_ALLOWED_KEYS = frozenset(
    {"network_name", "network_secret", "cidr", "peers", "mode", "room_name", "listen_port"}
)
_NETWORK_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_BASE64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_HOSTNAME_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_WS_PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]*$", re.ASCII)
_RPC_PORTAL_RE = re.compile(r"^127\.0\.0\.1:(\d{1,5})$")
_CAP_NET_ADMIN_GETCAP_RE = re.compile(r"\bcap_net_admin(?:,[a-z0-9_]+)*[+=][a-z]*e")

_ALLOWED_PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("100.64.0.0/10"),  # RFC 6598 CGNAT
    ipaddress.IPv4Network("10.0.0.0/8"),  # RFC 1918
    ipaddress.IPv4Network("172.16.0.0/12"),  # RFC 1918
    ipaddress.IPv4Network("192.168.0.0/16"),  # RFC 1918
)
_CGNAT_NETWORK = ipaddress.IPv4Network("100.64.0.0/10")
_NAT64_WELL_KNOWN_NETWORK = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")
_DISCOVERED_RELAY_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])("
    r"tcp://(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*):[0-9]{1,5}"
    r"|wss://(?:\[[0-9A-Fa-f:]+\]|[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*):[0-9]{1,5}"
    r"(?:/(?:[A-Za-z0-9._/-]*[A-Za-z0-9_/-])?)?"
    r")(?![0-9A-Za-z_/?#@%:-])",
    re.IGNORECASE | re.ASCII,
)

_STUN_MAGIC_COOKIE = 0x2112A442
_STUN_SERVERS: tuple[tuple[str, int], ...] = (
    ("stun.cloudflare.com", 3478),
    ("stun.l.google.com", 19302),
)

_CAP_NET_ADMIN_BIT = 12
_VFS_CAP_FLAGS_EFFECTIVE = 0x000001
_MAX_PEERS = 8
_MAX_ROOM_NAME_LEN = 48
_CLI_QUERY_TIMEOUT = 2.0
_LOG_TAIL_BYTES = 4096
_PROBE_LOG_MAX_BYTES = 2 * 1024 * 1024
_CLI_JSON_MAX_BYTES = 1024 * 1024
_HANDSHAKE_CONN_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+"
    r"(?:INFO|WARN|ERROR|DEBUG|TRACE)\s+CORE::INSTANCE::CONNECTION:\s+(.*)$"
)
_HANDSHAKE_URL_KV_RE = re.compile(r"\burl=(\S+)")
_HANDSHAKE_DST_PEER_RE = re.compile(r"\bdst_peer_id:\s*(\d+)\b")
_HANDSHAKE_REMOTE_ADDR_RE = re.compile(
    r'\bremote_addr:\s*Some\(\s*Url\s*\{\s*url:\s*"([^"]+)"'
)
_HANDSHAKE_RESOLVED_ADDR_RE = re.compile(
    r'\bresolved_remote_addr:\s*Some\(\s*Url\s*\{\s*url:\s*"([^"]+)"'
)


@dataclass(frozen=True)
class LanRoomConfig:
    """Validated configuration for a Vitrine P2P Virtual LAN room."""

    network_name: str
    network_secret: str
    cidr: str
    peers: tuple[str, ...] = ()
    mode: LanMode = "friend_host"
    room_name: str = ""
    listen_port: int = DEFAULT_LISTEN_PORT

    @property
    def host_ip(self) -> str:
        net = ipaddress.IPv4Network(self.cidr, strict=False)
        return str(net.network_address + 1)

    @property
    def host_cidr(self) -> str:
        net = ipaddress.IPv4Network(self.cidr, strict=False)
        return f"{net.network_address + 1}/{net.prefixlen}"


@dataclass(frozen=True)
class PeerInfo:
    """Single peer entry parsed from `easytier-cli -o json peer`."""

    ipv4: str
    hostname: str
    cost: str
    is_local: bool
    is_p2p: bool
    lat_ms: float | None
    loss_rate: str
    tunnel_proto: str
    nat_type: str
    version: str


@dataclass
class LanStatus:
    """Current runtime status of the local Vitrine LAN daemon."""

    running: bool
    pid: int | None = None
    rpc_portal: str | None = None
    local_ip: str = ""
    network_name: str = ""
    room_name: str = ""
    mode: str = ""
    cidr: str = ""
    peers: list[PeerInfo] = field(default_factory=list)
    invite_uri: str = ""
    error: str = ""


@dataclass
class ReachabilityReport:
    """Result of local IPv6 / STUN / UPnP reachability checks."""

    has_ipv6: bool
    ipv6_addr: str | None
    public_ipv4: str | None
    mapped_port: int | None
    nat_type: str
    upnp_available: bool
    can_friend_host: bool
    recommended_mode: LanMode
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class AutoRoomResolution:
    """Resolved concrete LAN mode, host endpoints, and relays for room creation."""

    mode: LanMode
    host_endpoints: tuple[str, ...]
    reachability: ReachabilityReport | None
    fallback_reason: str = ""
    relays: tuple[str, ...] = ()
    relay_rtt_ms: float | None = None


@dataclass(frozen=True)
class SavedLanRoom:
    """Persisted LAN room configuration for 1-click connect and switching."""

    id: str
    name: str
    is_host: bool
    config: LanRoomConfig
    created_at: float
    last_used_at: float


# ---------------------------------------------------------------------------
# Validation & Sanitization Helpers
# ---------------------------------------------------------------------------


def _reject_control_chars(value: str, field_name: str) -> None:
    for ch in value:
        code = ord(ch)
        if code < 0x20 or code == 0x7F:
            raise ValueError(f"{field_name} contains forbidden control character: {ch!r}")


def _validate_network_name(name: str) -> str:
    if not isinstance(name, str) or not _NETWORK_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Invalid network_name: must match {_NETWORK_NAME_RE.pattern}"
        )
    return name


def _validate_room_name(room_name: str) -> str:
    if not isinstance(room_name, str):
        raise ValueError("room_name must be a string")  # noqa: TRY004
    _reject_control_chars(room_name, "room_name")
    if "${" in room_name:
        raise ValueError("room_name must not contain '${'")
    if len(room_name) > _MAX_ROOM_NAME_LEN:
        raise ValueError(f"room_name exceeds maximum length ({_MAX_ROOM_NAME_LEN} chars)")
    return room_name


def _validate_listen_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Invalid listen_port {port!r}: must be integer in 1..65535")
    return port


def _validate_mode(mode: str) -> LanMode:
    if not isinstance(mode, str) or mode not in _ALLOWED_LAN_MODES:
        raise ValueError(
            f"Invalid LAN mode {mode!r}: must be one of {sorted(_ALLOWED_LAN_MODES)}"
        )
    return mode  # type: ignore[return-value]


def _validate_cidr(cidr: str) -> str:
    if not isinstance(cidr, str):
        raise ValueError("cidr must be a string")  # noqa: TRY004
    _reject_control_chars(cidr, "cidr")
    try:
        net = ipaddress.IPv4Network(cidr, strict=True)
    except ValueError as exc:
        raise ValueError(f"Invalid IPv4 CIDR {cidr!r}: {exc}") from exc
    if net.prefixlen != 24:
        raise ValueError(f"LAN CIDR must be a /24 subnet, got /{net.prefixlen}")
    if not any(net.subnet_of(allowed) for allowed in _ALLOWED_PRIVATE_NETWORKS):
        raise ValueError(
            f"LAN CIDR {cidr!r} must be inside RFC 6598 (100.64.0.0/10) or RFC 1918 private space"
        )
    return str(net)


def validate_peer_uri(uri: str) -> str:
    """Strictly validate an EasyTier peer URI."""
    if not isinstance(uri, str) or not uri:
        raise ValueError("Peer URI must be a non-empty string")
    if len(uri) > 256:
        raise ValueError("Peer URI exceeds maximum length (256 chars)")
    _reject_control_chars(uri, "peer URI")
    if any(ch.isspace() for ch in uri):
        raise ValueError(f"Peer URI must not contain whitespace: {uri!r}")
    if "://" not in uri:
        raise ValueError(f"Peer URI missing scheme separator '://': {uri!r}")
    if "?" in uri or "#" in uri:
        raise ValueError(f"Peer URI must not contain query or fragment: {uri!r}")

    scheme_raw, _ = uri.split("://", 1)
    scheme = scheme_raw.lower()
    if scheme not in ALLOWED_PEER_SCHEMES:
        raise ValueError(
            f"Unsupported peer URI scheme {scheme_raw!r}; "
            f"allowed: {sorted(ALLOWED_PEER_SCHEMES)}"
        )

    parsed = urllib.parse.urlsplit(uri)
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"Peer URI must not contain userinfo '@': {uri!r}")
    if parsed.query or parsed.fragment:
        raise ValueError(f"Peer URI must not contain query or fragment: {uri!r}")

    if scheme in ("ws", "wss"):
        if parsed.path and (
            not _WS_PATH_RE.fullmatch(parsed.path) or ".." in parsed.path.split("/")
        ):
            raise ValueError(f"Peer URI path rejected: {uri!r}")
    elif parsed.path != "":
        raise ValueError(f"Peer URI scheme {scheme!r} must not include a path: {uri!r}")

    host = parsed.hostname
    if not host:
        raise ValueError(f"Peer URI missing host: {uri!r}")
    if "%" in host or "%" in parsed.netloc:
        raise ValueError(f"Peer URI host must not contain zone ID '%': {uri!r}")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Peer URI has invalid port: {uri!r}") from exc
    if port is None or not (1 <= port <= 65535):
        raise ValueError(f"Peer URI must include a valid port (1..65535): {uri!r}")

    # Validate host as IPv4, bracketed IPv6, or RFC 1123 hostname
    is_ip = False
    try:
        ip_obj = ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        ip_obj = None

    if is_ip and ip_obj is not None:
        if ip_obj.is_unspecified:
            raise ValueError(f"Peer URI host cannot be unspecified address: {uri!r}")
        if isinstance(ip_obj, ipaddress.IPv6Address):
            if ip_obj.scope_id is not None:
                raise ValueError(f"IPv6 peer URI must not include zone ID: {uri!r}")
            if ip_obj.ipv4_mapped is not None and ip_obj.ipv4_mapped.is_unspecified:
                raise ValueError(
                    f"Peer URI host cannot be unspecified IPv4-mapped address: {uri!r}"
                )
            if not parsed.netloc.startswith("["):
                raise ValueError(f"IPv6 peer URI must enclose host in brackets: {uri!r}")
            host_fmt = f"[{ip_obj.compressed}]"
        else:
            host_fmt = str(ip_obj)
    else:
        if len(host) > 253 or host.startswith(".") or host.endswith(".") or ".." in host:
            raise ValueError(f"Invalid peer URI hostname: {host!r}")
        labels = host.split(".")
        if not all(_HOSTNAME_LABEL_RE.fullmatch(label) for label in labels):
            raise ValueError(f"Invalid peer URI hostname: {host!r}")
        tld = labels[-1].lower()
        if tld.isdigit() or (
            tld.startswith("0x")
            and len(tld) > 2
            and all(c in "0123456789abcdef" for c in tld[2:])
        ):
            raise ValueError(f"Invalid numeric peer URI hostname: {host!r}")
        host_fmt = host.lower()

    path_suffix = parsed.path if (scheme in ("ws", "wss") and parsed.path not in ("", "/")) else ""
    return f"{scheme}://{host_fmt}:{port}{path_suffix}"


def validate_secret_entropy(secret: str) -> None:
    """Validate that `secret` is printable ASCII with sufficient length and entropy."""
    if not isinstance(secret, str):
        raise ValueError("network_secret must be a string")  # noqa: TRY004
    if not (16 <= len(secret) <= 128):
        raise ValueError("network_secret length must be between 16 and 128 characters")
    if not all(0x21 <= ord(ch) <= 0x7E for ch in secret):
        raise ValueError("network_secret must contain only printable non-whitespace ASCII")
    if "$" in secret:
        raise ValueError("network_secret must not contain '$'")

    counts = Counter(secret)
    if len(counts) < 8:
        raise ValueError("network_secret has too few unique characters (minimum 8)")

    length = len(secret)
    shannon_bits = -sum((cnt / length) * math.log2(cnt / length) for cnt in counts.values()) * length
    if shannon_bits < 40.0:
        raise ValueError(
            f"network_secret entropy too low ({shannon_bits:.1f} bits < 40.0 bits)"
        )

    # Reject trivial periodic repetitions (period <= 4)
    doubled = secret + secret
    period = doubled.find(secret, 1)
    if 0 < period <= 4:
        raise ValueError("network_secret is a trivial repeating pattern")

    # Reject sequential/monotonic runs such as '1234567890123456' or 'abcdefghijklmnop'
    trivial_steps = 0
    for left, right in itertools.pairwise(secret):
        diff = abs(ord(right) - ord(left))
        if diff <= 1 or (left == "9" and right == "0") or (left == "0" and right == "9"):
            trivial_steps += 1
    if trivial_steps >= (length - 1) * 0.5:
        raise ValueError("network_secret appears sequential or low-complexity")


def _dedupe_validated_peers(uris: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in uris:
        validated = validate_peer_uri(raw)
        if validated not in seen:
            seen.add(validated)
            result.append(validated)
    if len(result) > _MAX_PEERS:
        raise ValueError(f"Too many peer URIs ({len(result)} > {_MAX_PEERS})")
    return tuple(result)


def host_endpoints_from_report(
    report: ReachabilityReport | None,
    listen_port: int = DEFAULT_LISTEN_PORT,
) -> list[str]:
    """Build direct host endpoint URIs from a ReachabilityReport.

    Uses `report.mapped_port` ONLY when `report.upnp_available` is True and
    `report.mapped_port` is set; otherwise always uses `listen_port` (never
    an ephemeral STUN source port).
    """
    validated_port = _validate_listen_port(listen_port)
    if report is None:
        return []
    endpoints: list[str] = []
    if report.ipv6_addr:
        endpoints.append(f"tcp://[{report.ipv6_addr}]:{validated_port}")
        endpoints.append(f"udp://[{report.ipv6_addr}]:{validated_port}")
    if report.public_ipv4:
        effective_port = (
            report.mapped_port
            if (report.upnp_available and report.mapped_port)
            else validated_port
        )
        endpoints.append(f"tcp://{report.public_ipv4}:{effective_port}")
        endpoints.append(f"udp://{report.public_ipv4}:{effective_port}")
    return endpoints


def _is_public_ip(ip_str: str) -> bool:
    """Return True iff `ip_str` is a globally routable public IPv4 or IPv6 address."""
    if not isinstance(ip_str, str) or not ip_str or "%" in ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(addr, ipaddress.IPv6Address):
        if addr.scope_id is not None:
            return False
        if addr.is_site_local:
            return False
        if addr.ipv4_mapped is not None:
            return False
        if addr.sixtofour is not None or addr.teredo is not None:
            return False
        if addr in _NAT64_WELL_KNOWN_NETWORK or addr in _NAT64_LOCAL_NETWORK:
            return False
    elif addr in _CGNAT_NETWORK:
        return False

    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return bool(addr.is_global)


def probe_relay_latency(
    uri: str,
    timeout: float = 2.0,
    *,
    require_public_ip: bool = False,
) -> tuple[bool, float | None, str]:
    """Validate and probe a relay URI, returning `(ok, rtt_ms, reason)`.

    When `require_public_ip=True`, every resolved address must pass `_is_public_ip()`,
    and TCP connects directly to the verified resolved `sockaddr` (no DNS re-resolution).
    """
    try:
        validated = validate_peer_uri(uri)
    except ValueError as exc:
        return (False, None, str(exc))

    parsed = urllib.parse.urlsplit(validated)
    scheme = parsed.scheme.lower()
    host = parsed.hostname
    port = parsed.port
    if not host or port is None:
        return (False, None, f"Invalid relay URI: {validated!r}")

    step_timeout = max(0.1, float(timeout))
    sock_type = socket.SOCK_STREAM if scheme in _TCP_PEER_SCHEMES else socket.SOCK_DGRAM
    try:
        infos = socket.getaddrinfo(host, port, type=sock_type)
    except socket.gaierror as exc:
        return (False, None, f"DNS lookup failed for {host}: {exc}")
    except OSError as exc:
        return (False, None, f"Address lookup failed for {host}: {exc}")

    if not infos:
        return (False, None, f"No addresses resolved for {host}")

    if require_public_ip:
        for info in infos:
            sockaddr = info[4]
            ip_str = str(sockaddr[0]) if sockaddr else ""
            if not _is_public_ip(ip_str):
                return (False, None, f"Relay {host} resolved to non-public IP {ip_str}")

    if scheme in _UDP_PEER_SCHEMES:
        return (True, None, "ok")

    deadline = time.monotonic() + step_timeout
    last_exc: OSError | None = None
    for family, stype, proto, _canonname, sockaddr in infos:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            with socket.socket(family, stype, proto) as sock:
                sock.settimeout(remaining)
                t0 = time.perf_counter()
                sock.connect(sockaddr)
                rtt_ms = (time.perf_counter() - t0) * 1000.0
                return (True, rtt_ms, "ok")
        except OSError as exc:
            last_exc = exc

    if last_exc is not None:
        return (False, None, f"TCP connect failed to {host}:{port}: {last_exc}")
    return (False, None, f"TCP connect timed out to {host}:{port}")


def probe_relay_reachable(
    uri: str,
    timeout: float = 2.0,
    *,
    require_public_ip: bool = False,
) -> tuple[bool, str]:
    """Validate and probe a relay URI (DNS + TCP connect for TCP-based schemes, no secrets sent)."""
    ok, _rtt_ms, reason = probe_relay_latency(
        uri,
        timeout=timeout,
        require_public_ip=require_public_ip,
    )
    return (ok, reason)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to pre-verified socket addresses with full TLS SNI/cert validation."""

    def __init__(
        self,
        host: str,
        port: int,
        resolved_infos: list[tuple[Any, ...]],
        *,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._resolved_infos = resolved_infos

    def connect(self) -> None:
        deadline = time.monotonic() + max(0.1, float(self.timeout or 3.0))
        last_exc: OSError | None = None
        raw_sock: socket.socket | None = None
        for family, stype, proto, _canonname, sockaddr in self._resolved_infos:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock = socket.socket(family, stype, proto)
            try:
                sock.settimeout(remaining)
                sock.connect(sockaddr)
                raw_sock = sock
                break
            except OSError as exc:
                sock.close()
                last_exc = exc
        if raw_sock is None:
            if last_exc is not None:
                raise last_exc
            raise TimeoutError(f"Timed out connecting to {self.host}:{self.port}")
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            raw_sock.close()
            raise


def _validate_https_directory_url(url: str) -> tuple[str, int, str]:
    """Validate an HTTPS directory URL (no userinfo, valid host/port). Returns (host, port, target)."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Invalid directory URL")
    _reject_control_chars(url, "directory URL")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Directory URL must use https://")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Directory URL must not contain userinfo")
    host = parsed.hostname
    if not host or "%" in host or "%" in parsed.netloc:
        raise ValueError("Directory URL missing valid host")
    port = parsed.port if parsed.port is not None else 443
    if not (1 <= port <= 65535):
        raise ValueError("Directory URL has invalid port")
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    return host, port, target


def discover_community_relays(
    url: str = COMMUNITY_RELAY_DIRECTORY_URL,
    *,
    timeout: float = 3.0,
    max_bytes: int = 524288,
    max_candidates: int = 16,
) -> list[str]:
    """Fetch public EasyTier community relay URIs (`tcp://`, `wss://`) over pinned HTTPS.

    Fails closed on any SSRF, DNS-rebinding, TLS, redirect, or network error by returning `[]`.
    """
    if max_candidates <= 0 or max_bytes <= 0:
        return []

    step_timeout = max(0.1, float(timeout))
    deadline = time.monotonic() + step_timeout
    byte_cap = int(max_bytes)
    cand_cap = int(max_candidates)
    current_url = url
    body = ""

    try:
        ssl_ctx = ssl.create_default_context()
        for _hop in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            host, port, target = _validate_https_directory_url(current_url)
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not infos:
                return []
            for info in infos:
                sockaddr = info[4]
                ip_str = str(sockaddr[0]) if sockaddr else ""
                if not _is_public_ip(ip_str):
                    return []

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return []
            conn = _PinnedHTTPSConnection(
                host,
                port,
                list(infos),
                timeout=remaining,
                context=ssl_ctx,
            )
            try:
                conn.request(
                    "GET",
                    target,
                    headers={
                        "User-Agent": "vitrine-lan-relay-discovery/1.0",
                        "Accept": "text/html,application/json,text/plain;q=0.9,*/*;q=0.1",
                        "Accept-Encoding": "identity",
                    },
                )
                resp = conn.getresponse()
                if resp.status in (301, 302, 303, 307, 308):
                    location = resp.getheader("Location")
                    if not location:
                        return []
                    current_url = urllib.parse.urljoin(current_url, location)
                    continue
                if resp.status != 200:
                    return []
                chunks: list[bytes] = []
                total_read = 0
                while total_read < byte_cap:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return []
                    sock = getattr(conn, "sock", None)
                    if sock is not None:
                        sock.settimeout(remaining)
                    chunk = resp.read(min(16384, byte_cap - total_read))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    total_read += len(chunk)
                body = b"".join(chunks).decode("utf-8", errors="ignore")
                break
            finally:
                conn.close()
        else:
            return []
    except Exception:  # noqa: BLE001
        return []

    found: list[str] = []
    seen: set[str] = set()
    for match in _DISCOVERED_RELAY_RE.finditer(body):
        raw_uri = match.group(1)
        try:
            validated = validate_peer_uri(raw_uri)
        except ValueError:
            continue
        parsed = urllib.parse.urlsplit(validated)
        if parsed.scheme.lower() not in ("tcp", "wss"):
            continue
        cand_host = parsed.hostname or ""
        try:
            ipaddress.ip_address(cand_host)
            is_literal_ip = True
        except ValueError:
            is_literal_ip = False
        if is_literal_ip and not _is_public_ip(cand_host):
            continue
        if validated not in seen:
            seen.add(validated)
            found.append(validated)
            if len(found) >= cand_cap:
                break
    return found


def _parse_probe_log_events(
    text: str,
    candidate_set: frozenset[str],
    *,
    require_public_ip: bool,
    active: dict[str, str] | None = None,
    failed: set[str] | None = None,
    rejected: set[str] | None = None,
) -> tuple[dict[str, str], set[str], set[str]]:
    """Parse EasyTier probe log lines into `(active_uri_to_peer_id, failed_uris, rejected_uris)`."""
    if active is None:
        active = {}
    if failed is None:
        failed = set()
    if rejected is None:
        rejected = set()

    for line in text.splitlines():
        conn_match = _HANDSHAKE_CONN_LINE_RE.match(line)
        if not conn_match:
            continue
        body = conn_match.group(1)

        if body.startswith("[") and "] new peer connection added " in body:
            peer_match = _HANDSHAKE_DST_PEER_RE.search(body)
            remote_match = _HANDSHAKE_REMOTE_ADDR_RE.search(body)
            if not peer_match or not remote_match:
                continue
            try:
                uri = validate_peer_uri(remote_match.group(1))
            except ValueError:
                continue
            if uri not in candidate_set:
                continue
            if require_public_ip:
                resolved_match = _HANDSHAKE_RESOLVED_ADDR_RE.search(body)
                if resolved_match:
                    resolved_host = urllib.parse.urlsplit(resolved_match.group(1)).hostname or ""
                    if not _is_public_ip(resolved_host):
                        rejected.add(uri)
                        active.pop(uri, None)
                        continue
                else:
                    remote_host = urllib.parse.urlsplit(uri).hostname or ""
                    if not _is_public_ip(remote_host):
                        rejected.add(uri)
                        active.pop(uri, None)
                        continue
            if uri in rejected:
                continue
            active[uri] = peer_match.group(1)
            failed.discard(uri)
        elif body.startswith("[") and "] peer connection removed " in body:
            remote_match = _HANDSHAKE_REMOTE_ADDR_RE.search(body)
            if remote_match:
                try:
                    uri = validate_peer_uri(remote_match.group(1))
                except ValueError:
                    uri = ""
                if uri:
                    active.pop(uri, None)
            peer_match = _HANDSHAKE_DST_PEER_RE.search(body)
            if peer_match:
                removed_id = peer_match.group(1)
                for uri in [k for k, v in active.items() if v == removed_id]:
                    active.pop(uri, None)
        elif body.startswith("manual connection failed"):
            fail_match = _HANDSHAKE_URL_KV_RE.search(body[len("manual connection failed") :])
            if not fail_match:
                continue
            raw_url = fail_match.group(1).rstrip(",);")
            try:
                uri = validate_peer_uri(raw_url)
            except ValueError:
                continue
            if uri in candidate_set and uri not in active:
                failed.add(uri)

    return (active, failed, rejected)


def _parse_easytier_peer_latencies_by_id(raw: str) -> dict[str, float | None]:
    """Parse `easytier-cli -o json peer` into `{peer_id: lat_ms_or_None}` excluding local."""
    if not raw or len(raw) > _CLI_JSON_MAX_BYTES or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}

    rows: list[Any] = []
    if isinstance(data, list):
        if data and all(isinstance(item, dict) and "result" in item for item in data):
            for wrapper in data:
                inner = wrapper.get("result")
                if isinstance(inner, list):
                    rows.extend(inner)
        else:
            rows = data
    elif isinstance(data, dict) and isinstance(data.get("result"), list):
        rows = data["result"]
    else:
        return {}

    latencies: dict[str, float | None] = {}
    for item in rows:
        if not isinstance(item, dict):
            continue
        cost_lower = str(item.get("cost") or "").strip().lower()
        if cost_lower == "local":
            continue
        peer_id = str(item.get("id") or "").strip()
        if not peer_id:
            continue
        lat = _parse_optional_float(item.get("lat_ms"))
        if lat is not None and lat < 0:
            lat = None
        latencies[peer_id] = lat
    return latencies


def _read_incremental_log_lines(
    path: Path,
    offset: int,
    remainder: bytes,
    total_read: int,
    *,
    flush_partial: bool = False,
    max_bytes: int = _PROBE_LOG_MAX_BYTES,
) -> tuple[str, int, bytes, int]:
    """Read newly appended log bytes from `offset` up to a cumulative `max_bytes` cap."""
    remaining_budget = max_bytes - total_read
    chunk = b""
    if remaining_budget > 0:
        try:
            with open(path, "rb") as fh:
                fh.seek(offset)
                chunk = fh.read(remaining_budget)
        except OSError:
            chunk = b""

    new_offset = offset + len(chunk)
    new_total = total_read + len(chunk)
    combined = remainder + chunk
    if not combined:
        return ("", new_offset, b"", new_total)

    if flush_partial or new_total >= max_bytes:
        return (combined.decode("utf-8", errors="replace"), new_offset, b"", new_total)

    last_nl = combined.rfind(b"\n")
    if last_nl == -1:
        return ("", new_offset, combined, new_total)
    complete = combined[: last_nl + 1]
    new_remainder = combined[last_nl + 1 :]
    return (complete.decode("utf-8", errors="replace"), new_offset, new_remainder, new_total)


def probe_relays_with_easytier_handshake(
    candidates: Sequence[str],
    *,
    easytier_core_bin: Path,
    easytier_cli_bin: Path,
    timeout: float = 4.0,
    max_results: int = 3,
    require_public_ip: bool = True,
) -> list[tuple[str, float]]:
    """Probe relay candidates using a real unprivileged `easytier-core --no-tun` handshake.

    Returns up to `max_results` `(uri, lat_ms)` tuples sorted ascending by `lat_ms`.
    When `require_public_ip=True`, every candidate is DNS-resolved and verified against
    `_is_public_ip()` before spawning any process; non-TLS `tcp://` hostnames are pinned
    to their verified public IP in `probe.toml` to eliminate DNS-rebinding TOCTOU, and
    post-connect `resolved_remote_addr` is fail-closed verified as defense-in-depth.
    """
    limit = int(max_results)
    if limit <= 0:
        return []
    step_timeout = max(0.1, float(timeout))

    probe_uris: list[str] = []
    probe_uri_to_originals: dict[str, list[str]] = {}
    seen_originals: set[str] = set()
    for raw in candidates:
        try:
            validated = validate_peer_uri(raw)
        except ValueError:
            continue
        if validated in seen_originals:
            continue
        seen_originals.add(validated)

        probe_uri = validated
        if require_public_ip:
            parsed = urllib.parse.urlsplit(validated)
            scheme = parsed.scheme.lower()
            host = parsed.hostname
            port = parsed.port
            if not host or port is None:
                continue
            sock_type = socket.SOCK_STREAM if scheme in _TCP_PEER_SCHEMES else socket.SOCK_DGRAM
            try:
                infos = socket.getaddrinfo(host, port, type=sock_type)
            except OSError:
                continue
            if not infos:
                continue
            if any(not info[4] or not _is_public_ip(str(info[4][0])) for info in infos):
                continue

            if scheme == "tcp":
                try:
                    ipaddress.ip_address(host)
                    is_literal_ip = True
                except ValueError:
                    is_literal_ip = False
                if not is_literal_ip:
                    pinned_ip: str | None = None
                    pinned_is_v6 = False
                    for info in infos:
                        if info[0] == socket.AF_INET and info[4]:
                            pinned_ip = str(info[4][0])
                            pinned_is_v6 = False
                            break
                    if pinned_ip is None:
                        for info in infos:
                            if info[0] == socket.AF_INET6 and info[4]:
                                pinned_ip = str(info[4][0])
                                pinned_is_v6 = True
                                break
                    if pinned_ip is None:
                        continue
                    pinned_host = f"[{pinned_ip}]" if pinned_is_v6 else pinned_ip
                    try:
                        probe_uri = validate_peer_uri(f"tcp://{pinned_host}:{port}")
                    except ValueError:
                        continue

        if probe_uri not in probe_uri_to_originals:
            probe_uri_to_originals[probe_uri] = []
            probe_uris.append(probe_uri)
        probe_uri_to_originals[probe_uri].append(validated)

    if not probe_uris:
        return []

    candidate_set = frozenset(probe_uris)
    base_dir: str | None = None
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        xdg_path = Path(xdg)
        exists, is_safe = _inspect_runtime_dir(xdg_path)
        if exists and is_safe:
            base_dir = str(xdg_path)

    tmp_dir = Path(tempfile.mkdtemp(prefix="vitrine-lan-probe-", dir=base_dir))
    proc: subprocess.Popen[bytes] | None = None
    log_fh = None
    try:
        os.chmod(tmp_dir, 0o700)
        probe_toml = tmp_dir / "probe.toml"
        probe_log = tmp_dir / "probe.log"
        network_name = f"vitrine-probe-{secrets.token_hex(8)}"
        network_secret = secrets.token_urlsafe(24)

        toml_lines = [
            f"instance_name = {_toml_str('vitrine-probe')}",
            "dhcp = true",
            "listeners = []",
            "",
            "[network_identity]",
            f"network_name = {_toml_str(network_name)}",
            f"network_secret = {_toml_str(network_secret)}",
        ]
        for uri in probe_uris:
            toml_lines.extend(["", "[[peer]]", f"uri = {_toml_str(uri)}"])
        toml_lines.extend(
            [
                "",
                "[flags]",
                "no_tun = true",
                "private_mode = true",
                "enable_exit_node = false",
                "accept_dns = false",
                'relay_network_whitelist = ""',
                "",
            ]
        )
        _atomic_write_private(probe_toml, "\n".join(toml_lines), mode=0o600)

        log_fd = os.open(
            probe_log,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            log_fh = os.fdopen(log_fd, "wb")
        except BaseException:
            os.close(log_fd)
            raise

        rpc_port = _pick_free_loopback_port()
        t_start = time.perf_counter()
        deadline = time.monotonic() + step_timeout
        try:
            proc = subprocess.Popen(
                [
                    str(easytier_core_bin),
                    "--disable-env-parsing",
                    "-c",
                    str(probe_toml),
                    "-r",
                    f"127.0.0.1:{rpc_port}",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
            )
        except OSError:
            return []

        first_connected_ms: dict[str, float] = {}
        active_by_uri: dict[str, str] = {}
        failed_uris: set[str] = set()
        rejected_uris: set[str] = set()
        cli_latencies: dict[str, float | None] = {}
        log_offset = 0
        log_remainder = b""
        log_total_read = 0

        def _snapshot(
            remaining: float,
            *,
            flush_partial: bool = False,
        ) -> dict[str, float | None]:
            nonlocal log_offset, log_remainder, log_total_read
            log_text, log_offset, log_remainder, log_total_read = _read_incremental_log_lines(
                probe_log,
                log_offset,
                log_remainder,
                log_total_read,
                flush_partial=flush_partial,
            )
            if log_text:
                _parse_probe_log_events(
                    log_text,
                    candidate_set,
                    require_public_ip=require_public_ip,
                    active=active_by_uri,
                    failed=failed_uris,
                    rejected=rejected_uris,
                )
            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            for uri in active_by_uri:
                first_connected_ms.setdefault(uri, elapsed_ms)

            lats: dict[str, float | None] = {}
            if active_by_uri and remaining > 0.05:
                cli_timeout = min(1.5, max(0.2, remaining))
                try:
                    cli_proc = subprocess.run(
                        [
                            str(easytier_cli_bin),
                            "-p",
                            f"127.0.0.1:{rpc_port}",
                            "-o",
                            "json",
                            "peer",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=cli_timeout,
                        check=False,
                    )
                    if cli_proc.returncode == 0 and cli_proc.stdout:
                        lats = _parse_easytier_peer_latencies_by_id(cli_proc.stdout)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            return lats

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_for = min(0.35, remaining)
            time.sleep(sleep_for)

            rem_after_sleep = deadline - time.monotonic()
            exited = proc.poll() is not None
            cli_latencies = _snapshot(max(0.2, rem_after_sleep), flush_partial=exited)
            if exited:
                break
            all_settled = True
            for uri in probe_uris:
                if uri in rejected_uris:
                    continue
                peer_id = active_by_uri.get(uri)
                if peer_id is not None and cli_latencies.get(peer_id) is not None:
                    continue
                if uri in failed_uris and uri not in active_by_uri:
                    continue
                all_settled = False
                break
            if all_settled:
                break

        if proc.poll() is None:
            final_lats = _snapshot(0.5, flush_partial=True)
            if final_lats:
                cli_latencies = final_lats

        results: list[tuple[str, float]] = []
        for probe_uri, peer_id in active_by_uri.items():
            if probe_uri in rejected_uris:
                continue
            if peer_id not in cli_latencies:
                continue
            lat_ms = cli_latencies[peer_id]
            if lat_ms is None:
                lat_ms = first_connected_ms.get(probe_uri, step_timeout * 1000.0)
            for orig_uri in probe_uri_to_originals.get(probe_uri, (probe_uri,)):
                results.append((orig_uri, float(lat_ms)))

        results.sort(key=lambda item: item[1])
        return results[:limit]
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
            except OSError:
                pass
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass
        shutil.rmtree(tmp_dir, ignore_errors=True)


def select_best_public_relays(
    candidates: Sequence[str] | None = None,
    *,
    include_dynamic: bool = True,
    timeout: float = 3.5,
    max_relays: int = 3,
    max_workers: int = 8,
    easytier_core_bin: Path | None = None,
    easytier_cli_bin: Path | None = None,
) -> list[tuple[str, float]]:
    """Probe public community relay candidates and return up to `max_relays` `(uri, rtt_ms)` pairs.

    When both `easytier_core_bin` and `easytier_cli_bin` are provided, performs real
    EasyTier handshake probing (`probe_relays_with_easytier_handshake`). Otherwise falls
    back to parallel TCP connect probing (`probe_relay_latency`). Only connects to
    globally routable public IPs (`require_public_ip=True`). Raises `RelayUnreachableError`
    if no live relay is found.
    """
    step_timeout = max(0.1, float(timeout))
    limit = max(1, int(max_relays))
    target_min = min(2, limit)
    workers = max(1, min(16, int(max_workers)))

    initial_raw = COMMUNITY_RELAY_SEEDS if candidates is None else candidates
    initial_pool: list[str] = []
    seen_initial: set[str] = set()
    for raw in initial_raw:
        try:
            validated = validate_peer_uri(raw)
        except ValueError:
            continue
        if validated not in seen_initial:
            seen_initial.add(validated)
            initial_pool.append(validated)

    best_by_uri: dict[str, float] = {}

    def _merge(items: Sequence[tuple[str, float]]) -> None:
        for uri, rtt_ms in items:
            prev = best_by_uri.get(uri)
            if prev is None or rtt_ms < prev:
                best_by_uri[uri] = rtt_ms

    if easytier_core_bin is not None and easytier_cli_bin is not None:
        _merge(
            probe_relays_with_easytier_handshake(
                initial_pool,
                easytier_core_bin=easytier_core_bin,
                easytier_cli_bin=easytier_cli_bin,
                timeout=step_timeout,
                max_results=limit,
                require_public_ip=True,
            )
        )
        if len(best_by_uri) < target_min and include_dynamic:
            dyn_timeout = min(3.0, max(1.0, step_timeout))
            discovered = discover_community_relays(timeout=dyn_timeout)
            extra = [uri for uri in discovered if uri not in seen_initial]
            if extra:
                _merge(
                    probe_relays_with_easytier_handshake(
                        extra,
                        easytier_core_bin=easytier_core_bin,
                        easytier_cli_bin=easytier_cli_bin,
                        timeout=step_timeout,
                        max_results=limit,
                        require_public_ip=True,
                    )
                )
        ranked = sorted(best_by_uri.items(), key=lambda item: item[1])[:limit]
        if ranked:
            return ranked
        raise RelayUnreachableError(
            "No reachable public community relay nodes passed EasyTier handshake"
        )

    def _probe_pool(pool: Sequence[str]) -> tuple[list[tuple[str, float]], list[str]]:
        if not pool:
            return ([], [])
        successes: list[tuple[str, float]] = []
        failures: list[str] = []
        with ThreadPoolExecutor(max_workers=min(workers, len(pool))) as executor:
            futures = [
                (
                    uri,
                    executor.submit(
                        probe_relay_latency,
                        uri,
                        step_timeout,
                        require_public_ip=True,
                    ),
                )
                for uri in pool
            ]
            for uri, fut in futures:
                try:
                    ok, rtt_ms, reason = fut.result()
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{uri} ({exc})")
                    continue
                if ok and rtt_ms is not None:
                    successes.append((uri, rtt_ms))
                else:
                    failures.append(f"{uri} ({reason})")
        return (successes, failures)

    successes, failures = _probe_pool(initial_pool)
    _merge(successes)

    if len(best_by_uri) < target_min and include_dynamic:
        dyn_timeout = min(3.0, max(1.0, step_timeout * 1.5))
        discovered = discover_community_relays(timeout=dyn_timeout)
        extra = [uri for uri in discovered if uri not in seen_initial]
        dyn_successes, dyn_failures = _probe_pool(extra)
        failures.extend(dyn_failures)
        _merge(dyn_successes)

    ranked = sorted(best_by_uri.items(), key=lambda item: item[1])[:limit]
    if ranked:
        return ranked

    summary = "; ".join(failures[:5]) if failures else "no candidates available"
    raise RelayUnreachableError(f"No reachable public community relay nodes: {summary}")


def select_fastest_public_relay(
    candidates: Sequence[str] | None = None,
    *,
    include_dynamic: bool = True,
    timeout: float = 2.0,
    max_workers: int = 8,
    easytier_core_bin: Path | None = None,
    easytier_cli_bin: Path | None = None,
) -> tuple[str, float]:
    """Probe public community relay candidates in parallel and return `(best_uri, rtt_ms)`.

    Only connects to globally routable public IPs (`require_public_ip=True`). Falls back
    to `discover_community_relays()` only when all initial candidates fail and
    `include_dynamic=True`. Raises `RelayUnreachableError` if no live relay is found.
    """
    results = select_best_public_relays(
        candidates,
        include_dynamic=include_dynamic,
        timeout=timeout,
        max_relays=1,
        max_workers=max_workers,
        easytier_core_bin=easytier_core_bin,
        easytier_cli_bin=easytier_cli_bin,
    )
    return results[0]


def verify_relays_reachable(
    relays: Sequence[str],
    *,
    timeout: float = 2.0,
) -> list[str]:
    """Validate and verify relay URIs; return reachable ones or raise RelayUnreachableError."""
    validated = _dedupe_validated_peers(relays)
    if not validated:
        raise RelayRequiredError("At least one relay URI is required.")

    reachable: list[str] = []
    failures: list[str] = []
    for uri in validated:
        ok, reason = probe_relay_reachable(uri, timeout=timeout)
        if ok:
            reachable.append(uri)
        else:
            failures.append(f"{uri} ({reason})")

    if not reachable:
        raise RelayUnreachableError(f"No reachable relay nodes: {'; '.join(failures)}")
    return reachable


# ---------------------------------------------------------------------------
# Room Generation & Invite Codec
# ---------------------------------------------------------------------------


def resolve_auto_room_params(
    mode: LanCreateMode,
    *,
    report: ReachabilityReport | None = None,
    relays: Sequence[str] = (),
    default_relay: str = "",
    verify_relays: bool = True,
    relay_timeout: float | None = None,
    listen_port: int = DEFAULT_LISTEN_PORT,
    host_endpoints: Sequence[str] = (),
    allow_public_discovery: bool = True,
    include_dynamic_relays: bool = True,
    easytier_core_bin: Path | None = None,
    easytier_cli_bin: Path | None = None,
    max_public_relays: int = 3,
) -> AutoRoomResolution:
    """
    Resolve `auto` room creation mode into a concrete `LanMode`, host endpoints, and relays.

    When `mode != "auto"`, returns the validated explicit mode and provided endpoints
    without probing the network.
    """
    validated_port = _validate_listen_port(listen_port)
    if mode != "auto":
        return AutoRoomResolution(
            mode=_validate_mode(mode),
            host_endpoints=tuple(host_endpoints),
            reachability=report,
            fallback_reason="",
            relays=tuple(relays),
        )

    if host_endpoints:
        endpoints = list(host_endpoints)
        if report is not None and report.can_friend_host:
            endpoints.extend(host_endpoints_from_report(report, validated_port))
        deduped = _dedupe_validated_peers(endpoints)
        return AutoRoomResolution(
            mode="friend_host",
            host_endpoints=deduped,
            reachability=report,
            fallback_reason="direct_p2p",
        )

    actual_report = (
        report
        if report is not None
        else (None if relays else probe_reachability(listen_port=validated_port))
    )
    if actual_report is not None and actual_report.can_friend_host:
        endpoints = host_endpoints_from_report(actual_report, validated_port)
        deduped = _dedupe_validated_peers(endpoints)
        return AutoRoomResolution(
            mode="friend_host",
            host_endpoints=deduped,
            reachability=actual_report,
            fallback_reason="direct_p2p",
        )

    candidates = (
        list(relays)
        if relays
        else ([default_relay.strip()] if default_relay and default_relay.strip() else [])
    )
    if not candidates:
        if allow_public_discovery:
            has_et_bins = easytier_core_bin is not None and easytier_cli_bin is not None
            effective_timeout = (
                relay_timeout if relay_timeout is not None else (3.5 if has_et_bins else 2.0)
            )
            selected = select_best_public_relays(
                include_dynamic=include_dynamic_relays,
                timeout=effective_timeout,
                max_relays=max_public_relays,
                easytier_core_bin=easytier_core_bin,
                easytier_cli_bin=easytier_cli_bin,
            )
            return AutoRoomResolution(
                mode="community_relay",
                host_endpoints=(),
                reachability=actual_report,
                fallback_reason="public_relay",
                relays=tuple(uri for uri, _ in selected),
                relay_rtt_ms=selected[0][1],
            )
        raise RelayRequiredError(
            "Behind NAT/CGNAT without UPnP or global IPv6: a relay node (own VPS or working "
            "community node) is required, or have a friend with a public IP/IPv6 host the room "
            f"(or select friend_host manually if port {validated_port} is forwarded)."
        )

    if verify_relays:
        verify_timeout = relay_timeout if relay_timeout is not None else 2.0
        usable = verify_relays_reachable(candidates, timeout=verify_timeout)
    else:
        usable = list(_dedupe_validated_peers(candidates))

    return AutoRoomResolution(
        mode="custom_relay",
        host_endpoints=(),
        reachability=actual_report,
        fallback_reason="custom_relay" if relays else "nat_relay",
        relays=tuple(usable),
    )


def generate_room_config(
    *,
    mode: LanCreateMode = "friend_host",
    relays: Sequence[str] = (),
    default_relay: str = "",
    verify_relays: bool = True,
    relay_timeout: float | None = None,
    room_name: str = "",
    listen_port: int = DEFAULT_LISTEN_PORT,
    host_endpoints: Sequence[str] = (),
    reachability: ReachabilityReport | None = None,
    allow_public_discovery: bool = True,
    include_dynamic_relays: bool = True,
    easytier_core_bin: Path | None = None,
    easytier_cli_bin: Path | None = None,
    max_public_relays: int = 3,
) -> LanRoomConfig:
    """
    Generate a fresh high-entropy LAN room configuration.

    Mode semantics:
      - `auto`: resolves via `resolve_auto_room_params()` into a concrete `LanMode`.
      - `friend_host`: NEVER silently adds any third-party relay.
      - `custom_relay`: requires at least one validated URI in `relays`.
      - `community_relay`: requires at least one explicit validated URI in `relays`
        (no dead default public relay is injected).
    """
    validated_port = _validate_listen_port(listen_port)
    validated_room = _validate_room_name(room_name)

    if mode == "auto":
        resolution = resolve_auto_room_params(
            "auto",
            report=reachability,
            relays=relays,
            default_relay=default_relay,
            verify_relays=verify_relays,
            relay_timeout=relay_timeout,
            listen_port=validated_port,
            host_endpoints=host_endpoints,
            allow_public_discovery=allow_public_discovery,
            include_dynamic_relays=include_dynamic_relays,
            easytier_core_bin=easytier_core_bin,
            easytier_cli_bin=easytier_cli_bin,
            max_public_relays=max_public_relays,
        )
        validated_mode = resolution.mode
        effective_endpoints: Sequence[str] = resolution.host_endpoints
        effective_relays: Sequence[str] = resolution.relays
    else:
        validated_mode = _validate_mode(mode)
        effective_endpoints = host_endpoints
        effective_relays = relays

    validated_relays = _dedupe_validated_peers(effective_relays)
    validated_endpoints = _dedupe_validated_peers(effective_endpoints)

    if validated_mode == "friend_host":
        peers = _dedupe_validated_peers([*validated_endpoints, *validated_relays])
    elif validated_mode == "custom_relay":
        if not validated_relays:
            raise RelayRequiredError("custom_relay mode requires at least one relay URI")
        peers = _dedupe_validated_peers([*validated_relays, *validated_endpoints])
    else:
        if not validated_relays:
            raise RelayRequiredError(
                "community_relay mode requires an explicit relay URI "
                "(no built-in public relay server is available)"
            )
        peers = _dedupe_validated_peers([*validated_relays, *validated_endpoints])

    network_name = secrets.token_urlsafe(24)
    network_secret = secrets.token_urlsafe(24)
    subnet_octet = secrets.randbelow(254) + 1
    cidr = f"100.120.{subnet_octet}.0/24"

    return LanRoomConfig(
        network_name=network_name,
        network_secret=network_secret,
        cidr=cidr,
        peers=peers,
        mode=validated_mode,
        room_name=validated_room,
        listen_port=validated_port,
    )


def encode_invite(cfg: LanRoomConfig) -> str:
    """Encode a validated LanRoomConfig into a `vitrine-lan://v1/...` invite token."""
    network_name = _validate_network_name(cfg.network_name)
    validate_secret_entropy(cfg.network_secret)
    cidr = _validate_cidr(cfg.cidr)
    mode = _validate_mode(cfg.mode)
    room_name = _validate_room_name(cfg.room_name)
    port = _validate_listen_port(cfg.listen_port)
    peers = list(_dedupe_validated_peers(cfg.peers))

    payload: dict[str, Any] = {
        "v": 1,
        "n": network_name,
        "s": cfg.network_secret,
        "cidr": cidr,
        "peers": peers,
        "mode": mode,
        "room": room_name,
        "port": port,
    }
    raw_json = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw_json).rstrip(b"=").decode("ascii")
    token = f"{INVITE_PREFIX}{encoded}"
    if len(token.encode("utf-8")) > MAX_INVITE_BYTES:
        raise ValueError(f"Encoded invite exceeds maximum size ({MAX_INVITE_BYTES} bytes)")
    return token


def decode_invite(token: str) -> LanRoomConfig:
    """Strictly validate and decode a `vitrine-lan://v1/...` invite token."""
    if not isinstance(token, str):
        raise ValueError("Invite token must be a string")  # noqa: TRY004
    if len(token.encode("utf-8")) > MAX_INVITE_BYTES:
        raise ValueError(f"Invite token exceeds maximum size ({MAX_INVITE_BYTES} bytes)")

    cleaned = token.strip()
    _reject_control_chars(cleaned, "invite token")
    if not cleaned.startswith(INVITE_PREFIX):
        raise ValueError(f"Invite token must start with {INVITE_PREFIX!r}")

    b64_part = cleaned[len(INVITE_PREFIX) :]
    if not b64_part or not _BASE64URL_RE.fullmatch(b64_part):
        raise ValueError("Invite token contains invalid base64url characters")

    padded = b64_part + "=" * (-len(b64_part) % 4)
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError(f"Failed to base64url-decode invite token: {exc}") from exc

    if len(raw_bytes) > MAX_INVITE_BYTES:
        raise ValueError(f"Decoded invite payload exceeds maximum size ({MAX_INVITE_BYTES} bytes)")

    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"Invalid JSON in invite token: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("Invite payload must be a JSON object")  # noqa: TRY004

    unknown_keys = set(data.keys()) - _INVITE_ALLOWED_KEYS
    if unknown_keys:
        raise ValueError(f"Unknown keys in invite payload: {sorted(unknown_keys)}")

    version = data.get("v")
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"Unsupported invite version: {version!r}")

    network_name = _validate_network_name(data.get("n", ""))
    secret = data.get("s", "")
    validate_secret_entropy(secret)
    cidr = _validate_cidr(data.get("cidr", ""))
    mode = _validate_mode(data.get("mode", ""))

    raw_peers = data.get("peers")
    if not isinstance(raw_peers, list) or not all(isinstance(p, str) for p in raw_peers):
        raise ValueError("Invite 'peers' must be a list of URI strings")
    peers = _dedupe_validated_peers(raw_peers)

    room_name = _validate_room_name(data.get("room", ""))
    port = _validate_listen_port(data.get("port", DEFAULT_LISTEN_PORT))

    return LanRoomConfig(
        network_name=network_name,
        network_secret=secret,
        cidr=cidr,
        peers=peers,
        mode=mode,
        room_name=room_name,
        listen_port=port,
    )


# ---------------------------------------------------------------------------
# TOML Configuration Renderer
# ---------------------------------------------------------------------------


def _toml_str(value: str) -> str:
    """Safely format a TOML basic string, rejecting control characters and '${' env templates."""
    _reject_control_chars(value, "TOML string")
    if "${" in value:
        raise ValueError("TOML string must not contain '${'")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _sanitize_hostname(raw: str | None) -> str:
    candidate = raw if raw is not None else socket.gethostname()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(candidate or "")).strip(".-_")
    cleaned = cleaned[:32].rstrip(".-_")
    return cleaned or "vitrine-peer"


def render_easytier_toml(
    cfg: LanRoomConfig,
    *,
    is_host: bool,
    for_windows: bool = False,
    hostname: str | None = None,
) -> str:
    """
    Render a hardened EasyTier TOML configuration.

    Security & compatibility invariants:
      - Never emits `rpc_portal` (must be passed via `-r` CLI flag) or `proxy_networks`.
      - `dev_name = "vitrine0"` is emitted inside `[flags]` on Linux only (omitted for Windows).
      - `routes = ["255.255.255.255/32"]` is emitted at top-level on Linux only
        (omitted for Windows) so `easytier-core` automatically routes UDP limited
        broadcasts to `vitrine0` (cleaning up on exit) and locks `manual_routes`
        against foreign peer proxy-route injection.
      - Host sets deterministic `ipv4 = "<host_ip>/24"` + `dhcp = false`.
      - Joiner and Windows export set `dhcp = true` without `ipv4`.
      - In `friend_host` mode, host omits its own `host_endpoints` from `[[peer]]`.
    """
    network_name = _validate_network_name(cfg.network_name)
    validate_secret_entropy(cfg.network_secret)
    _validate_cidr(cfg.cidr)
    mode = _validate_mode(cfg.mode)
    port = _validate_listen_port(cfg.listen_port)
    validated_peers = _dedupe_validated_peers(cfg.peers)

    lines: list[str] = [
        f"instance_name = {_toml_str('vitrine-lan')}",
    ]
    if hostname is not None or not for_windows:
        clean_host = _sanitize_hostname(hostname)
        lines.append(f"hostname = {_toml_str(clean_host)}")

    if is_host and not for_windows:
        lines.append(f"ipv4 = {_toml_str(cfg.host_cidr)}")
        lines.append("dhcp = false")
        listeners = [
            f"tcp://0.0.0.0:{port}",
            f"udp://0.0.0.0:{port}",
        ]
        listeners_lit = ", ".join(_toml_str(item) for item in listeners)
        lines.append(f"listeners = [{listeners_lit}]")
    else:
        lines.append("dhcp = true")
        lines.append("listeners = []")

    if not for_windows:
        lines.append('routes = ["255.255.255.255/32"]')

    lines.extend(
        [
            "",
            "[network_identity]",
            f"network_name = {_toml_str(network_name)}",
            f"network_secret = {_toml_str(cfg.network_secret)}",
        ]
    )

    emit_peers: tuple[str, ...]
    if is_host and not for_windows and mode == "friend_host":
        emit_peers = ()
    else:
        emit_peers = validated_peers

    for peer_uri in emit_peers:
        lines.extend(["", "[[peer]]", f"uri = {_toml_str(peer_uri)}"])

    lines.extend(["", "[flags]"])
    if not for_windows:
        lines.append(f"dev_name = {_toml_str('vitrine0')}")
    lines.extend(
        [
            "enable_encryption = true",
            'encryption_algorithm = "aes-gcm"',
            "enable_ipv6 = true",
            "private_mode = true",
            "multi_thread = true",
            "latency_first = true",
            "enable_exit_node = false",
            "accept_dns = false",
            "no_tun = false",
            "disable_p2p = false",
            "disable_udp_hole_punching = false",
            "enable_udp_broadcast_relay = true",
            'relay_network_whitelist = ""',
            "",
        ]
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Reachability Probing (IPv6 + STUN RFC 5389 + UPnP/SSDP)
# ---------------------------------------------------------------------------


def _probe_global_ipv6(timeout: float) -> str | None:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.settimeout(max(0.05, timeout))
            sock.connect(("2606:4700:4700::1111", 53))
            local_addr = sock.getsockname()[0]
    except OSError:
        return None
    try:
        ip_obj = ipaddress.IPv6Address(str(local_addr).split("%", 1)[0])
    except ValueError:
        return None
    if (
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_link_local
        and not ip_obj.is_loopback
        and not ip_obj.is_unspecified
    ):
        return ip_obj.compressed
    return None


def _probe_local_ipv4(timeout: float) -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(max(0.05, timeout))
            sock.connect(("1.1.1.1", 53))
            return str(sock.getsockname()[0])
    except OSError:
        return None


def _parse_stun_binding_response(
    data: bytes,
    tx_id: bytes,
) -> tuple[str, int] | None:
    if len(data) < 20:
        return None
    try:
        msg_type, msg_len, cookie, resp_tx = struct.unpack("!HHI12s", data[:20])
    except struct.error:
        return None
    if msg_type != 0x0101 or cookie != _STUN_MAGIC_COOKIE or resp_tx != tx_id:
        return None

    end = min(len(data), 20 + msg_len)
    offset = 20
    mapped_fallback: tuple[str, int] | None = None

    while offset + 4 <= end:
        attr_type, attr_len = struct.unpack("!HH", data[offset : offset + 4])
        val_start = offset + 4
        val_end = val_start + attr_len
        if val_end > end:
            break
        val = data[val_start:val_end]
        offset = val_start + ((attr_len + 3) & ~3)

        if attr_type == 0x0020 and len(val) >= 8 and val[1] == 0x01:
            xport = struct.unpack("!H", val[2:4])[0] ^ (_STUN_MAGIC_COOKIE >> 16)
            xip_int = struct.unpack("!I", val[4:8])[0] ^ _STUN_MAGIC_COOKIE
            return (str(ipaddress.IPv4Address(xip_int)), xport)

        if attr_type == 0x0001 and len(val) >= 8 and val[1] == 0x01:
            mport = struct.unpack("!H", val[2:4])[0]
            mip = str(ipaddress.IPv4Address(val[4:8]))
            mapped_fallback = (mip, mport)

    return mapped_fallback


def _probe_stun(deadline: float) -> tuple[str | None, int | None]:
    for host, port in _STUN_SERVERS:
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            break
        step_timeout = min(0.8, remaining)
        tx_id = os.urandom(12)
        request = struct.pack("!HHI12s", 0x0001, 0, _STUN_MAGIC_COOKIE, tx_id)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.settimeout(step_timeout)
                sock.sendto(request, (host, port))
                resp, _ = sock.recvfrom(1024)
            parsed = _parse_stun_binding_response(resp, tx_id)
            if parsed is not None:
                return parsed
        except OSError:
            continue
    return (None, None)


def _probe_upnp(deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        return False
    msearch = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 1\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n"
        "\r\n"
    ).encode("ascii")
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(min(0.4, remaining))
            sock.sendto(msearch, ("239.255.255.250", 1900))
            resp, _ = sock.recvfrom(2048)
        text = resp.decode("utf-8", errors="ignore").lower()
        return "200 ok" in text and ("internetgatewaydevice" in text or "location:" in text)
    except OSError:
        return False


def probe_reachability(
    timeout: float = 2.0,
    *,
    listen_port: int = DEFAULT_LISTEN_PORT,
) -> ReachabilityReport:
    """
    Probe local network reachability within a strict wall-clock budget.

    Never raises on network errors or offline environments.
    """
    budget = max(0.2, float(timeout))
    deadline = time.monotonic() + budget

    ipv6_addr = _probe_global_ipv6(min(0.2, budget))
    has_ipv6 = ipv6_addr is not None
    local_ipv4 = _probe_local_ipv4(min(0.2, budget))

    stun_deadline = min(deadline, time.monotonic() + min(1.0, budget * 0.6))
    public_ipv4, mapped_port = _probe_stun(stun_deadline)
    upnp_available = _probe_upnp(deadline)

    warnings: list[str] = []
    if public_ipv4 and local_ipv4 and public_ipv4 == local_ipv4:
        nat_type = "direct"
    elif public_ipv4 and upnp_available:
        nat_type = "nat_upnp"
    elif public_ipv4:
        nat_type = "nat"
    else:
        nat_type = "unknown"

    if has_ipv6 or nat_type == "direct":
        can_friend_host = True
        recommended_mode: LanMode = "friend_host"
    elif nat_type == "nat_upnp":
        can_friend_host = True
        recommended_mode = "friend_host"
        warnings.append(
            f"Behind IPv4 NAT (UPnP IGD detected). Ensure TCP/UDP port {listen_port} is "
            "reachable or forwarded on your router for friend_host mode."
        )
    else:
        can_friend_host = False
        recommended_mode = "custom_relay"
        if not has_ipv6 and public_ipv4 is None:
            warnings.append(
                "No global IPv6 and STUN probe failed (offline, firewall, or strict NAT). "
                "Direct friend_host may be unreachable; configure a custom_relay node."
            )
        else:
            warnings.append(
                f"No global IPv6 and behind IPv4 NAT/possible CGNAT without UPnP. "
                f"Forward TCP/UDP port {listen_port} for friend_host, or configure a custom_relay "
                "node."
            )

    return ReachabilityReport(
        has_ipv6=has_ipv6,
        ipv6_addr=ipv6_addr,
        public_ipv4=public_ipv4,
        mapped_port=mapped_port,
        nat_type=nat_type,
        upnp_available=upnp_available,
        can_friend_host=can_friend_host,
        recommended_mode=recommended_mode,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Privileges & EasyTier CLI JSON Parsers
# ---------------------------------------------------------------------------


def _proc_has_cap_net_admin(proc_status_path: Path = Path("/proc/self/status")) -> bool:
    try:
        text = proc_status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith("CapEff:"):
            hex_val = line.split(":", 1)[1].strip()
            try:
                mask = int(hex_val, 16)
                return bool(mask & (1 << _CAP_NET_ADMIN_BIT))
            except ValueError:
                return False
    return False


def _file_has_cap_net_admin(core_bin: Path) -> bool:
    try:
        raw = os.getxattr(core_bin, "security.capability", follow_symlinks=False)
    except OSError:
        raw = b""

    if len(raw) >= 12:
        try:
            magic_etc, permitted0, _inheritable0 = struct.unpack("<III", raw[:12])
            if (magic_etc & _VFS_CAP_FLAGS_EFFECTIVE) and (
                permitted0 & (1 << _CAP_NET_ADMIN_BIT)
            ):
                return True
        except struct.error:
            pass

    getcap_bin = shutil.which("getcap")
    if getcap_bin:
        try:
            proc = subprocess.run(
                [getcap_bin, str(core_bin)],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            core_str = str(core_bin)
            for raw_line in proc.stdout.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.startswith(core_str):
                    caps_part = line[len(core_str) :].strip().lower()
                elif " = " in line:
                    caps_part = line.split(" = ", 1)[1].strip().lower()
                else:
                    parts = line.rsplit(None, 1)
                    caps_part = parts[1].lower() if len(parts) == 2 else ""
                if _CAP_NET_ADMIN_GETCAP_RE.search(caps_part):
                    return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


_TRUSTED_PKEXEC_CANDIDATES: tuple[str, ...] = ("/usr/bin/pkexec", "/bin/pkexec")
_TRUSTED_SETCAP_CANDIDATES: tuple[str, ...] = (
    "/usr/sbin/setcap",
    "/sbin/setcap",
    "/usr/bin/setcap",
    "/bin/setcap",
)
_TRUSTED_KILL_CANDIDATES: tuple[str, ...] = ("/usr/bin/kill", "/bin/kill")


def _resolve_trusted_system_binary(candidates: Sequence[str]) -> str | None:
    """Resolve a root-owned, non-group/world-writable executable from fixed absolute paths."""
    for candidate in candidates:
        if not candidate or not os.path.isabs(candidate):
            continue
        try:
            real = os.path.realpath(candidate)
            st = os.stat(real)
        except OSError:
            continue
        if (
            stat.S_ISREG(st.st_mode)
            and st.st_uid == 0
            and (st.st_mode & 0o022) == 0
            and os.access(real, os.X_OK)
        ):
            return real
    return None


def _locate_pkexec_bin() -> str | None:
    return _resolve_trusted_system_binary(_TRUSTED_PKEXEC_CANDIDATES)


def _locate_setcap_bin() -> str | None:
    return _resolve_trusted_system_binary(_TRUSTED_SETCAP_CANDIDATES)


def _locate_kill_bin() -> str | None:
    return _resolve_trusted_system_binary(_TRUSTED_KILL_CANDIDATES)


def detect_privilege_method(core_bin: Path) -> PrivilegeMethod:
    """Detect how EasyTier can obtain CAP_NET_ADMIN to create its TUN device."""
    if os.geteuid() == 0:
        return "root"
    if _proc_has_cap_net_admin() or _file_has_cap_net_admin(core_bin):
        return "cap_net_admin"
    if _locate_pkexec_bin():
        return "pkexec"
    return "none"


def format_setcap_hint(core_bin: Path) -> str:
    """Return a shell-safe command granting CAP_NET_ADMIN to `easytier-core`."""
    return f"sudo setcap cap_net_admin+ep {shlex.quote(str(core_bin))}"


def grant_cap_net_admin(
    paths: AppPaths,
    runtime_manager: RuntimeManager | None = None,
    *,
    timeout: float = 45.0,
) -> PrivilegeMethod:
    """
    Safely grant `cap_net_admin+ep` to the managed `easytier-core` binary via `pkexec setcap`.

    Enforces strict pre-elevation path, ownership, basename, non-symlink, containment,
    and inode invariants before invoking `pkexec`.
    """
    mgr = runtime_manager or RuntimeManager(paths)
    easytier_root = paths.runtimes_dir / "easytier"
    if easytier_root.is_symlink():
        raise ValueError(f"Unsafe symlinked EasyTier runtime root: {easytier_root}")

    bin_path: Path | None = mgr.active_easytier_core()
    if bin_path is None:
        # Distinguish symlink escape/tampering inside runtimes/easytier from missing install
        if easytier_root.is_dir():
            allowed_check = easytier_root.resolve()
            current_link = easytier_root / "current"
            if current_link.is_symlink():
                try:
                    current_link.resolve().relative_to(allowed_check)
                except ValueError as exc:
                    raise ValueError(
                        f"EasyTier 'current' symlink escapes {allowed_check}"
                    ) from exc
            active_dir = mgr.get_active_easytier_dir()
            if active_dir is not None:
                for cand in (
                    active_dir / "easytier-core",
                    active_dir / "bin",
                    active_dir / "bin" / "easytier-core",
                ):
                    if cand.is_symlink():
                        raise ValueError(f"Refusing to grant capabilities to symlink: {cand}")
        raise FileNotFoundError(
            "EasyTier binary (easytier-core) not found. Install EasyTier first."
        )

    bin_path = Path(bin_path)
    st_before = os.lstat(bin_path)
    if stat.S_ISLNK(st_before.st_mode) or not stat.S_ISREG(st_before.st_mode):
        raise ValueError(f"easytier-core must be a regular file, not a symlink: {bin_path}")
    if bin_path.name != "easytier-core":
        raise ValueError(
            f"Refusing setcap on unexpected binary {bin_path.name!r}; expected 'easytier-core'"
        )
    my_uid = os.getuid()
    if st_before.st_uid != my_uid:
        raise ValueError(
            f"Refusing setcap on easytier-core not owned by current user (uid={st_before.st_uid})"
        )

    if not easytier_root.is_dir():
        raise ValueError(f"Allowed EasyTier root directory does not exist: {easytier_root}")
    allowed_root = easytier_root.resolve(strict=True)
    core_real = bin_path.resolve(strict=True)

    try:
        rel_real = core_real.relative_to(allowed_root)
    except ValueError as exc:
        raise ValueError(
            f"Refusing setcap on path outside {allowed_root}: {core_real}"
        ) from exc

    # Verify zero symlinks along path from allowed_root down to target (both unresolved & resolved)
    for base_root in (easytier_root, allowed_root):
        try:
            rel_unres = bin_path.relative_to(base_root)
        except ValueError:
            continue
        cur = base_root
        for part in rel_unres.parts:
            cur = cur / part
            if cur.is_symlink():
                raise ValueError(f"Refusing to traverse symlink component for setcap: {cur}")

    cur_real = allowed_root
    for part in rel_real.parts:
        cur_real = cur_real / part
        if cur_real.is_symlink():
            raise ValueError(f"Refusing to traverse symlink component for setcap: {cur_real}")

    # Re-verify (st_dev, st_ino), file type, basename, and ownership after resolve()
    st_after = os.lstat(core_real)
    if (
        stat.S_ISLNK(st_after.st_mode)
        or not stat.S_ISREG(st_after.st_mode)
        or core_real.name != "easytier-core"
        or st_after.st_uid != my_uid
        or (st_after.st_dev, st_after.st_ino) != (st_before.st_dev, st_before.st_ino)
    ):
        raise ValueError(f"easytier-core path identity check failed after resolve: {bin_path}")

    method = detect_privilege_method(core_real)
    if method in ("root", "cap_net_admin"):
        return method

    setcap_bin = _locate_setcap_bin()
    if not setcap_bin:
        raise FileNotFoundError("setcap executable not found (install libcap)")
    pkexec_bin = _locate_pkexec_bin()
    if not pkexec_bin:
        raise FileNotFoundError("pkexec executable not found (install polkit)")

    proc = subprocess.run(
        [pkexec_bin, setcap_bin, "cap_net_admin+ep", str(core_real)],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode in (126, 127):
        raise PermissionError(
            f"Privilege elevation cancelled or denied (pkexec exit {proc.returncode})"
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"Failed to grant CAP_NET_ADMIN (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )

    verified_method = detect_privilege_method(core_real)
    if verified_method not in ("root", "cap_net_admin"):
        raise RuntimeError(
            "setcap exited 0 but CAP_NET_ADMIN capability was not detected on easytier-core"
        )
    return verified_method


def _parse_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            fval = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return fval if math.isfinite(fval) else None
    text = str(value).strip()
    if not text or text == "-":
        return None
    try:
        fval = float(text)
    except (TypeError, ValueError, OverflowError):
        return None
    return fval if math.isfinite(fval) else None


def parse_easytier_peers_json(raw: str) -> list[PeerInfo]:
    """Resiliently parse JSON output of `easytier-cli -o json peer`."""
    if not raw or len(raw) > _CLI_JSON_MAX_BYTES or not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return []

    rows: list[Any] = []
    if isinstance(data, list):
        if data and all(isinstance(item, dict) and "result" in item for item in data):
            for wrapper in data:
                inner = wrapper.get("result")
                if isinstance(inner, list):
                    rows.extend(inner)
        else:
            rows = data
    elif isinstance(data, dict) and isinstance(data.get("result"), list):
        rows = data["result"]
    else:
        return []

    peers: list[PeerInfo] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        cost = str(item.get("cost") or "").strip()
        cost_lower = cost.lower()
        ipv4 = str(item.get("ipv4") or item.get("cidr") or "").strip()
        peers.append(
            PeerInfo(
                ipv4=ipv4,
                hostname=str(item.get("hostname") or "").strip(),
                cost=cost,
                is_local=(cost_lower == "local"),
                is_p2p=(cost_lower in {"p2p", "direct"}),
                lat_ms=_parse_optional_float(item.get("lat_ms")),
                loss_rate=str(item.get("loss_rate") or "").strip(),
                tunnel_proto=str(item.get("tunnel_proto") or "").strip(),
                nat_type=str(item.get("nat_type") or "").strip(),
                version=str(item.get("version") or "").strip(),
            )
        )
    return peers


def parse_easytier_node_json(raw: str) -> dict[str, Any]:
    """Resiliently parse JSON output of `easytier-cli -o json node`."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}

    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and isinstance(item.get("result"), dict):
                return dict(item["result"])
        return {}
    if isinstance(data, dict):
        inner = data.get("result")
        if isinstance(inner, dict):
            return dict(inner)
        return dict(data)
    return {}


# ---------------------------------------------------------------------------
# Process & Private File Helpers
# ---------------------------------------------------------------------------


def _read_proc_start_ticks(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    if pid <= 1:
        return None
    stat_path = proc_root / str(pid) / "stat"
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = text.rfind(")")
    if rparen == -1:
        return None
    fields = text[rparen + 2 :].split()
    if len(fields) <= 19:
        return None
    if fields[0] in ("Z", "X"):
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _read_proc_comm(pid: int, *, proc_root: Path = Path("/proc")) -> str | None:
    if pid <= 1:
        return None
    stat_path = proc_root / str(pid) / "stat"
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    lparen = text.find("(")
    rparen = text.rfind(")")
    if lparen == -1 or rparen == -1 or rparen <= lparen:
        return None
    return text[lparen + 1 : rparen]


def _validate_rpc_portal(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    m = _RPC_PORTAL_RE.fullmatch(value.strip())
    if not m:
        return None
    port = int(m.group(1))
    if not (1 <= port <= 65535):
        return None
    return f"127.0.0.1:{port}"


def _is_tcp_port_listening(host: str, port: int, *, timeout: float = 0.1) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _inspect_runtime_dir(rt_dir: Path) -> tuple[bool, bool]:
    """Return `(exists, is_safe)` using `lstat` (real dir owned by current UID)."""
    try:
        st = os.lstat(rt_dir)
    except FileNotFoundError:
        return (False, True)
    except OSError:
        return (True, False)
    is_safe = (
        not stat.S_ISLNK(st.st_mode)
        and stat.S_ISDIR(st.st_mode)
        and st.st_uid == os.getuid()
    )
    return (True, is_safe)


def _atomic_write_private(path: Path, content: str, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink: {path}")
    tmp_path = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, mode)
    fd_owned = True
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_owned = False
            fh.write(content)
            fh.flush()
            os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return path


def _pick_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _read_tail_text(path: Path, max_bytes: int = _LOG_TAIL_BYTES) -> str:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read(max_bytes).decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _validate_room_id(room_id: str) -> str:
    if not isinstance(room_id, str) or not _ROOM_ID_RE.fullmatch(room_id):
        raise ValueError(f"Invalid saved room id {room_id!r}: must match {_ROOM_ID_RE.pattern}")
    return room_id


def _validate_room_config(cfg: LanRoomConfig) -> LanRoomConfig:
    if not isinstance(cfg, LanRoomConfig):
        raise ValueError("config must be a LanRoomConfig instance")  # noqa: TRY004
    network_name = _validate_network_name(cfg.network_name)
    validate_secret_entropy(cfg.network_secret)
    cidr = _validate_cidr(cfg.cidr)
    mode = _validate_mode(cfg.mode)
    room_name = _validate_room_name(cfg.room_name)
    listen_port = _validate_listen_port(cfg.listen_port)
    peers = _dedupe_validated_peers(cfg.peers)
    if mode == "custom_relay" and not peers:
        raise ValueError("custom_relay room config requires at least one peer URI")
    return LanRoomConfig(
        network_name=network_name,
        network_secret=cfg.network_secret,
        cidr=cidr,
        peers=peers,
        mode=mode,
        room_name=room_name,
        listen_port=listen_port,
    )


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _assert_regular_or_missing(path: Path) -> bool:
    """Verify via lstat that `path` is either missing or a regular file (never a symlink)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing to access symlink or non-regular file: {path}")
    return True


class LanRoomStore:
    """Locked, atomic, 0o600-hardened storage for saved LAN rooms (`lan_rooms.json`)."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    @property
    def rooms_path(self) -> Path:
        return self.paths.config_dir / "lan_rooms.json"

    @property
    def lock_path(self) -> Path:
        return self.paths.config_dir / "lan_rooms.json.lock"

    @contextlib.contextmanager
    def _lock(self) -> Iterator[None]:
        self.paths.config_dir.mkdir(parents=True, exist_ok=True)
        _assert_regular_or_missing(self.lock_path)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self.lock_path, flags, 0o600)
        with os.fdopen(fd, "a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _deserialize_room(self, raw: Any) -> SavedLanRoom:
        if not isinstance(raw, dict):
            raise ValueError("Saved LAN room entry must be a JSON object")  # noqa: TRY004
        unknown_keys = set(raw.keys()) - _SAVED_ROOM_ALLOWED_KEYS
        if unknown_keys:
            raise ValueError(f"Unknown keys in saved LAN room: {sorted(unknown_keys)}")

        room_id = _validate_room_id(raw.get("id", ""))
        name = _validate_room_name(raw.get("name", ""))
        is_host = raw.get("is_host")
        if not isinstance(is_host, bool):
            raise ValueError(  # noqa: TRY004
                f"Saved LAN room {room_id!r} field 'is_host' must be a boolean"
            )

        created_raw = raw.get("created_at")
        last_used_raw = raw.get("last_used_at")
        if (
            isinstance(created_raw, bool)
            or not isinstance(created_raw, (int, float))
            or not math.isfinite(float(created_raw))
        ):
            raise ValueError(f"Saved LAN room {room_id!r} has invalid 'created_at'")
        if (
            isinstance(last_used_raw, bool)
            or not isinstance(last_used_raw, (int, float))
            or not math.isfinite(float(last_used_raw))
        ):
            raise ValueError(f"Saved LAN room {room_id!r} has invalid 'last_used_at'")

        raw_cfg = raw.get("config")
        if not isinstance(raw_cfg, dict):
            raise ValueError(  # noqa: TRY004
                f"Saved LAN room {room_id!r} field 'config' must be a JSON object"
            )
        unknown_cfg = set(raw_cfg.keys()) - _SAVED_CONFIG_ALLOWED_KEYS
        if unknown_cfg:
            raise ValueError(
                f"Unknown keys in saved LAN room {room_id!r} config: {sorted(unknown_cfg)}"
            )
        raw_peers = raw_cfg.get("peers", [])
        if not isinstance(raw_peers, list) or not all(isinstance(p, str) for p in raw_peers):
            raise ValueError(f"Saved LAN room {room_id!r} 'peers' must be a list of strings")

        cfg = _validate_room_config(
            LanRoomConfig(
                network_name=raw_cfg.get("network_name", ""),
                network_secret=raw_cfg.get("network_secret", ""),
                cidr=raw_cfg.get("cidr", ""),
                peers=tuple(raw_peers),
                mode=raw_cfg.get("mode", ""),
                room_name=raw_cfg.get("room_name", ""),
                listen_port=raw_cfg.get("listen_port", DEFAULT_LISTEN_PORT),
            )
        )

        return SavedLanRoom(
            id=room_id,
            name=name,
            is_host=is_host,
            config=cfg,
            created_at=float(created_raw),
            last_used_at=float(last_used_raw),
        )

    def _serialize_room(self, room: SavedLanRoom) -> dict[str, Any]:
        return {
            "id": room.id,
            "name": room.name,
            "is_host": room.is_host,
            "created_at": room.created_at,
            "last_used_at": room.last_used_at,
            "config": {
                "network_name": room.config.network_name,
                "network_secret": room.config.network_secret,
                "cidr": room.config.cidr,
                "peers": list(room.config.peers),
                "mode": room.config.mode,
                "room_name": room.config.room_name,
                "listen_port": room.config.listen_port,
            },
        }

    def _load_unlocked(self) -> list[SavedLanRoom]:
        if not _assert_regular_or_missing(self.rooms_path):
            return []
        try:
            raw_text = self.rooms_path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Failed to read {self.rooms_path}: {exc}") from exc

        if not isinstance(data, dict):
            raise ValueError("lan_rooms.json top-level value must be a JSON object")  # noqa: TRY004

        schema_ver = data.get("schema_version")
        if (
            isinstance(schema_ver, bool)
            or not isinstance(schema_ver, int)
            or schema_ver != LAN_ROOMS_SCHEMA
        ):
            raise ValueError(
                f"Unsupported lan_rooms.json schema_version {schema_ver!r} "
                f"(expected {LAN_ROOMS_SCHEMA})"
            )

        raw_rooms = data.get("rooms")
        if not isinstance(raw_rooms, list):
            raise ValueError("lan_rooms.json field 'rooms' must be a list")  # noqa: TRY004

        rooms = [self._deserialize_room(item) for item in raw_rooms]
        rooms.sort(key=lambda r: (r.last_used_at, r.created_at), reverse=True)
        return rooms

    def _save_unlocked(self, rooms: list[SavedLanRoom]) -> Path:
        _assert_regular_or_missing(self.rooms_path)
        ordered = sorted(rooms, key=lambda r: (r.last_used_at, r.created_at), reverse=True)
        payload = {
            "schema_version": LAN_ROOMS_SCHEMA,
            "rooms": [self._serialize_room(r) for r in ordered],
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        path = _atomic_write_private(self.rooms_path, content, mode=0o600)
        _fsync_dir(self.rooms_path.parent)
        return path

    def list_rooms(self) -> list[SavedLanRoom]:
        """Return all saved LAN rooms sorted by `last_used_at` desc, then `created_at` desc."""
        with self._lock():
            return self._load_unlocked()

    def get_room(self, room_id: str) -> SavedLanRoom | None:
        """Look up a saved LAN room by ID, returning None if absent."""
        if not isinstance(room_id, str) or not _ROOM_ID_RE.fullmatch(room_id):
            return None
        with self._lock():
            for room in self._load_unlocked():
                if room.id == room_id:
                    return room
        return None

    def save_room(
        self,
        cfg: LanRoomConfig,
        *,
        is_host: bool,
        room_id: str | None = None,
        name: str | None = None,
    ) -> SavedLanRoom:
        """Save or update a LAN room (deduplicating by `cfg.network_name` or `room_id`)."""
        validated_cfg = _validate_room_config(cfg)
        explicit_id = _validate_room_id(room_id) if room_id is not None else None
        explicit_name = _validate_room_name(name) if name is not None else None

        with self._lock():
            rooms = self._load_unlocked()
            now = time.time()

            existing_idx: int | None = None
            for idx, item in enumerate(rooms):
                if (explicit_id is not None and item.id == explicit_id) or (
                    item.config.network_name == validated_cfg.network_name
                ):
                    existing_idx = idx
                    break

            if existing_idx is not None:
                prev = rooms[existing_idx]
                resolved_name = (
                    explicit_name
                    if explicit_name is not None
                    else (validated_cfg.room_name or prev.name or validated_cfg.network_name[:12])
                )
                updated = SavedLanRoom(
                    id=prev.id,
                    name=_validate_room_name(resolved_name),
                    is_host=bool(is_host),
                    config=validated_cfg,
                    created_at=prev.created_at,
                    last_used_at=now,
                )
                rooms[existing_idx] = updated
                self._save_unlocked(rooms)
                return updated

            new_id = explicit_id or secrets.token_hex(6)
            existing_ids = {r.id for r in rooms}
            while new_id in existing_ids:
                new_id = secrets.token_hex(6)

            resolved_name = (
                explicit_name
                if explicit_name is not None
                else (validated_cfg.room_name or validated_cfg.network_name[:12])
            )
            created = SavedLanRoom(
                id=new_id,
                name=_validate_room_name(resolved_name),
                is_host=bool(is_host),
                config=validated_cfg,
                created_at=now,
                last_used_at=now,
            )
            rooms.append(created)
            self._save_unlocked(rooms)
            return created

    def delete_room(self, room_id: str) -> bool:
        """Delete a saved LAN room by ID; returns True if deleted, False if not found."""
        if not isinstance(room_id, str) or not _ROOM_ID_RE.fullmatch(room_id):
            return False
        with self._lock():
            rooms = self._load_unlocked()
            filtered = [r for r in rooms if r.id != room_id]
            if len(filtered) == len(rooms):
                return False
            self._save_unlocked(filtered)
            return True

    def touch_last_used(self, room_id: str) -> SavedLanRoom | None:
        """Update `last_used_at` for `room_id` and persist atomically."""
        if not isinstance(room_id, str) or not _ROOM_ID_RE.fullmatch(room_id):
            return None
        with self._lock():
            rooms = self._load_unlocked()
            for idx, item in enumerate(rooms):
                if item.id == room_id:
                    touched = SavedLanRoom(
                        id=item.id,
                        name=item.name,
                        is_host=item.is_host,
                        config=item.config,
                        created_at=item.created_at,
                        last_used_at=time.time(),
                    )
                    rooms[idx] = touched
                    self._save_unlocked(rooms)
                    return touched
        return None


# ---------------------------------------------------------------------------
# LanManager Lifecycle Controller
# ---------------------------------------------------------------------------


class LanManager:
    """Manages EasyTier virtual LAN daemon lifecycle, private configs, and status."""

    def __init__(
        self,
        paths: AppPaths,
        runtime_manager: RuntimeManager | None = None,
        *,
        auto_cleanup_on_exit: bool = False,
    ) -> None:
        self.paths = paths
        self.runtime_manager = runtime_manager or RuntimeManager(paths)
        self._auto_cleanup_on_exit = auto_cleanup_on_exit
        self._proc: subprocess.Popen[Any] | None = None
        self._atexit_registered = False
        self._active_invite_uri: str = ""

    def _resolve_runtime_dir_path(self) -> Path:
        xdg_rt = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if xdg_rt and os.path.isabs(xdg_rt):
            base = Path(xdg_rt)
            try:
                st = os.lstat(base)
                if (
                    not stat.S_ISLNK(st.st_mode)
                    and stat.S_ISDIR(st.st_mode)
                    and st.st_uid == os.getuid()
                    and (st.st_mode & 0o077) == 0
                ):
                    return base / "vitrine-lan"
            except OSError:
                pass
        return self.paths.state_dir / "run" / "vitrine-lan"

    def _ensure_runtime_dir(self) -> Path:
        rt_dir = self._resolve_runtime_dir_path()
        rt_dir.parent.mkdir(parents=True, exist_ok=True)
        try:
            st = os.lstat(rt_dir)
        except FileNotFoundError:
            os.mkdir(rt_dir, 0o700)
            os.chmod(rt_dir, 0o700)
            return rt_dir

        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise RuntimeError(f"Unsafe LAN runtime directory (not a real directory): {rt_dir}")
        if st.st_uid != os.getuid():
            raise PermissionError(
                f"LAN runtime directory {rt_dir} is not owned by current user"
            )
        os.chmod(rt_dir, 0o700)
        return rt_dir

    @property
    def runtime_dir(self) -> Path:
        return self._resolve_runtime_dir_path()

    def _toml_path(self, rt_dir: Path) -> Path:
        return rt_dir / "easytier.toml"

    def _session_path(self, rt_dir: Path) -> Path:
        return rt_dir / "session.json"

    def _log_path(self, rt_dir: Path) -> Path:
        return rt_dir / "easytier.log"

    def _read_session(self, rt_dir: Path) -> dict[str, Any] | None:
        spath = self._session_path(rt_dir)
        if not spath.is_file() or spath.is_symlink():
            return None
        try:
            data = json.loads(spath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _cleanup_runtime_files(self, rt_dir: Path) -> None:
        for path in (self._toml_path(rt_dir), self._session_path(rt_dir)):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        self._active_invite_uri = ""

    def _atexit_cleanup(self) -> None:
        if self._proc is not None:
            with contextlib.suppress(Exception):
                self.stop()

    def start(
        self,
        cfg: LanRoomConfig,
        *,
        is_host: bool,
        foreground: bool = False,
        auto_cleanup_on_exit: bool | None = None,
        startup_wait: float = 0.3,
        pkexec_startup_timeout: float = 45.0,
        hostname: str | None = None,
        verify_relays: bool = False,
        relay_timeout: float = 2.0,
    ) -> LanStatus:
        """Start `easytier-core` with private 0600 TOML config and loopback RPC portal."""
        if verify_relays and cfg.mode in ("custom_relay", "community_relay"):
            verify_relays_reachable(cfg.peers, timeout=relay_timeout)

        bins = self.runtime_manager.get_easytier_binaries()
        if bins is None:
            raise FileNotFoundError(
                "EasyTier runtime is not installed. Run 'vitrine lan install' first."
            )
        core_bin, _cli_bin = bins

        method = detect_privilege_method(core_bin)
        if method == "none":
            raise PermissionError(
                "EasyTier requires CAP_NET_ADMIN or pkexec to create a TUN interface. "
                f"Run:\n  {format_setcap_hint(core_bin)}"
            )

        # Stop any previous active session cleanly before starting a new one
        self.stop()

        rt_dir = self._ensure_runtime_dir()
        toml_path = self._toml_path(rt_dir)
        if "," in str(toml_path):
            raise ValueError(
                f"EasyTier config path cannot contain commas (','): {toml_path}"
            )
        session_path = self._session_path(rt_dir)
        log_path = self._log_path(rt_dir)

        rpc_port = _pick_free_loopback_port()
        rpc_portal = f"127.0.0.1:{rpc_port}"
        toml_content = render_easytier_toml(
            cfg,
            is_host=is_host,
            for_windows=False,
            hostname=hostname,
        )
        _atomic_write_private(toml_path, toml_content, mode=0o600)

        cmd: list[str] = [
            str(core_bin),
            "-c",
            str(toml_path),
            "-r",
            rpc_portal,
            "--disable-env-parsing",
        ]
        elevated = False
        if method == "pkexec":
            pkexec_bin = _locate_pkexec_bin()
            if not pkexec_bin:
                self._cleanup_runtime_files(rt_dir)
                raise PermissionError(
                    f"pkexec not found. Run:\n  {format_setcap_hint(core_bin)}"
                )
            cmd = [pkexec_bin, *cmd]
            elevated = True

        # Defense-in-depth: never leak network_secret onto process argv
        if any(cfg.network_secret in arg for arg in cmd):
            self._cleanup_runtime_files(rt_dir)
            raise RuntimeError("Refusing to pass network_secret on command line")

        log_fh = None
        try:
            if not foreground:
                if log_path.is_symlink():
                    log_path.unlink()
                log_fd = os.open(
                    log_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                    0o600,
                )
                try:
                    os.fchmod(log_fd, 0o600)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.close(log_fd)
                    raise
                log_fh = os.fdopen(log_fd, "wb")
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            else:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    start_new_session=False,
                )
        except BaseException:
            self._cleanup_runtime_files(rt_dir)
            raise
        finally:
            if log_fh is not None:
                try:
                    log_fh.close()
                except OSError:
                    pass

        # Startup check: wait for Polkit + rpc_portal readiness when elevated, else brief crash check
        rc = proc.poll()
        rpc_ready = False
        if elevated:
            wait_deadline = time.monotonic() + max(0.0, float(pkexec_startup_timeout))
            while rc is None:
                if _is_tcp_port_listening("127.0.0.1", rpc_port, timeout=0.1):
                    rpc_ready = True
                    break
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0.0:
                    rc = proc.poll()
                    break
                time.sleep(min(0.15, remaining))
                rc = proc.poll()
        else:
            wait_deadline = time.monotonic() + max(0.0, float(startup_wait))
            while rc is None and time.monotonic() < wait_deadline:
                time.sleep(min(0.05, max(0.0, wait_deadline - time.monotonic())))
                rc = proc.poll()

        if rc is not None:
            err_text = _read_tail_text(log_path)
            if not err_text and getattr(proc, "stderr", None) is not None:
                try:
                    raw_err = proc.stderr.read()
                    err_text = (
                        raw_err.decode("utf-8", errors="replace").strip()
                        if isinstance(raw_err, bytes)
                        else str(raw_err).strip()
                    )
                except Exception:  # noqa: BLE001
                    err_text = ""
            if err_text and cfg.network_secret:
                err_text = err_text.replace(cfg.network_secret, "[REDACTED]")
            self._cleanup_runtime_files(rt_dir)
            if elevated and rc in (126, 127):
                raise PermissionError(
                    f"Privilege elevation cancelled or denied (pkexec exit {rc}). "
                    f"To avoid password prompts, run:\n  {format_setcap_hint(core_bin)}"
                )
            detail = f": {err_text}" if err_text else ""
            raise RuntimeError(f"easytier-core failed to start (exit {rc}){detail}")

        if elevated and not rpc_ready:
            stopped_hanging = False
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                    stopped_hanging = True
                except subprocess.TimeoutExpired:
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=1.0)
                    stopped_hanging = proc.poll() is not None
            except (PermissionError, OSError):
                stopped_hanging = proc.poll() is not None
            if stopped_hanging:
                self._cleanup_runtime_files(rt_dir)
            raise RuntimeError("Timed out waiting for EasyTier / Polkit authentication")

        start_ticks = _read_proc_start_ticks(proc.pid)
        session_payload: dict[str, Any] = {
            "pid": int(proc.pid),
            "start_ticks": start_ticks,
            "rpc_portal": rpc_portal,
            "mode": cfg.mode,
            "cidr": cfg.cidr,
            "network_name": cfg.network_name,
            "room_name": cfg.room_name,
            "is_host": bool(is_host),
            "elevated": elevated,
            "started_at": datetime.now(UTC).isoformat(),
        }
        _atomic_write_private(
            session_path,
            json.dumps(session_payload, indent=2) + "\n",
            mode=0o600,
        )

        self._proc = proc
        self._active_invite_uri = encode_invite(cfg)

        use_atexit = (
            (foreground or self._auto_cleanup_on_exit)
            if auto_cleanup_on_exit is None
            else bool(auto_cleanup_on_exit)
        )
        if use_atexit and not self._atexit_registered:
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True

        local_ip = cfg.host_ip if is_host else ""
        status = LanStatus(
            running=True,
            pid=proc.pid,
            rpc_portal=rpc_portal,
            local_ip=local_ip,
            network_name=cfg.network_name,
            room_name=cfg.room_name,
            mode=cfg.mode,
            cidr=cfg.cidr,
            peers=[],
            invite_uri=self._active_invite_uri,
        )

        if foreground:
            try:
                proc.wait()
            except KeyboardInterrupt:
                self.stop()
            finally:
                self.stop()

        return status

    def _is_session_alive(
        self,
        pid: int,
        start_ticks: int | None,
        *,
        proc_root: Path = Path("/proc"),
    ) -> bool:
        if self._proc is not None and self._proc.pid == pid:
            return self._proc.poll() is None
        if not isinstance(pid, int) or pid <= 1:
            return False
        if start_ticks is not None:
            current_ticks = _read_proc_start_ticks(pid, proc_root=proc_root)
            return current_ticks is not None and current_ticks == start_ticks
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def is_running(self, *, proc_root: Path = Path("/proc")) -> bool:
        """Fast PID + start_ticks check without spawning `easytier-cli`."""
        rt_dir = self._resolve_runtime_dir_path()
        exists, is_safe = _inspect_runtime_dir(rt_dir)
        if not exists or not is_safe:
            return False
        session = self._read_session(rt_dir)
        if session is None:
            return False
        raw_pid = session.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        if pid is None:
            return False
        raw_ticks = session.get("start_ticks")
        start_ticks = (
            int(raw_ticks)
            if isinstance(raw_ticks, int) and not isinstance(raw_ticks, bool)
            else None
        )
        return self._is_session_alive(pid, start_ticks, proc_root=proc_root)

    def get_status(self, *, proc_root: Path = Path("/proc")) -> LanStatus:
        """Query the active LAN session status (works across CLI/UI processes)."""
        rt_dir = self._resolve_runtime_dir_path()
        exists, is_safe = _inspect_runtime_dir(rt_dir)
        if not exists:
            return LanStatus(running=False)
        if not is_safe:
            return LanStatus(
                running=False,
                error=f"Unsafe LAN runtime directory: {rt_dir}",
            )

        session = self._read_session(rt_dir)
        if session is None:
            return LanStatus(running=False)

        raw_pid = session.get("pid")
        pid = int(raw_pid) if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        raw_ticks = session.get("start_ticks")
        start_ticks = (
            int(raw_ticks)
            if isinstance(raw_ticks, int) and not isinstance(raw_ticks, bool)
            else None
        )
        raw_rpc_portal = session.get("rpc_portal")
        rpc_portal = _validate_rpc_portal(raw_rpc_portal)
        mode = str(session.get("mode") or "")
        cidr = str(session.get("cidr") or "")
        network_name = str(session.get("network_name") or "")
        room_name = str(session.get("room_name") or "")
        is_host = bool(session.get("is_host", False))

        if pid is None or not self._is_session_alive(pid, start_ticks, proc_root=proc_root):
            self._proc = None
            self._cleanup_runtime_files(rt_dir)
            return LanStatus(running=False)

        peers: list[PeerInfo] = []
        error_msg = ""
        if raw_rpc_portal and rpc_portal is None:
            error_msg = "Invalid rpc_portal in session.json"
        bins = self.runtime_manager.get_easytier_binaries()
        if bins is not None and rpc_portal:
            _core_bin, cli_bin = bins
            try:
                res = subprocess.run(
                    [str(cli_bin), "-p", rpc_portal, "-o", "json", "peer"],
                    capture_output=True,
                    text=True,
                    timeout=_CLI_QUERY_TIMEOUT,
                    check=False,
                )
                if res.returncode == 0:
                    peers = parse_easytier_peers_json(res.stdout)
                elif res.stderr.strip():
                    error_msg = res.stderr.strip()
            except (OSError, subprocess.SubprocessError) as exc:
                error_msg = str(exc)

        local_ip = ""
        for peer in peers:
            if peer.is_local and peer.ipv4:
                local_ip = peer.ipv4.split("/", 1)[0]
                break
        if not local_ip and is_host and cidr:
            try:
                net = ipaddress.IPv4Network(cidr, strict=False)
                local_ip = str(net.network_address + 1)
            except ValueError:
                local_ip = ""

        return LanStatus(
            running=True,
            pid=pid,
            rpc_portal=rpc_portal,
            local_ip=local_ip,
            network_name=network_name,
            room_name=room_name,
            mode=mode,
            cidr=cidr,
            peers=peers,
            invite_uri=self._active_invite_uri,
            error=error_msg,
        )

    def _pid_matches_session(
        self,
        pid: int,
        start_ticks: int | None,
        *,
        proc_root: Path,
    ) -> bool:
        if pid <= 1:
            return False
        if self._proc is not None and self._proc.pid == pid and self._proc.poll() is not None:
            return False
        cur_ticks = _read_proc_start_ticks(pid, proc_root=proc_root)
        if start_ticks is not None:
            return cur_ticks is not None and cur_ticks == start_ticks
        if self._proc is not None and self._proc.pid == pid:
            return self._proc.poll() is None
        return False

    def _kill_elevated_pid(
        self,
        pid: int,
        start_ticks: int | None,
        *,
        proc_root: Path,
        wait_timeout: float,
    ) -> bool:
        """Stop an elevated EasyTier process via `pkexec kill` after verifying identity."""
        pkexec_bin = _locate_pkexec_bin()
        if not pkexec_bin:
            return False
        kill_bin = _locate_kill_bin()
        if not kill_bin:
            return False

        if not self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
            return True

        comm = _read_proc_comm(pid, proc_root=proc_root)
        if comm not in {"easytier-core", "pkexec"}:
            return False

        try:
            subprocess.run(
                [pkexec_bin, kill_bin, "-TERM", str(pid)],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False

        deadline = time.monotonic() + max(0.1, float(wait_timeout))
        while time.monotonic() < deadline:
            if not self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
                return True
            time.sleep(0.05)

        if not self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
            return True

        comm_kill = _read_proc_comm(pid, proc_root=proc_root)
        if comm_kill not in {"easytier-core", "pkexec"}:
            return False

        try:
            subprocess.run(
                [pkexec_bin, kill_bin, "-KILL", str(pid)],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False

        kill_deadline = time.monotonic() + 1.0
        while time.monotonic() < kill_deadline:
            if not self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
                return True
            time.sleep(0.05)

        return not self._pid_matches_session(pid, start_ticks, proc_root=proc_root)

    def stop(
        self,
        *,
        proc_root: Path = Path("/proc"),
        wait_timeout: float = 3.0,
    ) -> bool:
        """
        Stop the active EasyTier daemon and remove private runtime files once terminated.

        Verifies `/proc/<pid>/stat` start_ticks before signaling to prevent PID-reuse kills.
        Fail-closed: preserves `session.json` and `easytier.toml` and raises PermissionError
        if an elevated EasyTier process cannot be terminated.
        """
        rt_dir = self._resolve_runtime_dir_path()
        exists, is_safe = _inspect_runtime_dir(rt_dir)
        if exists and not is_safe:
            raise RuntimeError(f"Unsafe LAN runtime directory: {rt_dir}")

        session = self._read_session(rt_dir) if exists else None
        stopped = False

        pid: int | None = None
        start_ticks: int | None = None
        elevated = False
        if session is not None:
            raw_pid = session.get("pid")
            if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
                pid = raw_pid
            raw_ticks = session.get("start_ticks")
            if isinstance(raw_ticks, int) and not isinstance(raw_ticks, bool):
                start_ticks = raw_ticks
            elevated = bool(session.get("elevated", False))

        if self._proc is not None and (pid is None or self._proc.pid == pid):
            proc = self._proc
            if proc.poll() is None:
                cur_ticks = _read_proc_start_ticks(proc.pid, proc_root=proc_root)
                ticks_mismatch = (
                    start_ticks is not None
                    and cur_ticks is not None
                    and cur_ticks != start_ticks
                )
                if not ticks_mismatch:
                    try:
                        proc.terminate()
                        try:
                            proc.wait(timeout=wait_timeout)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
                        stopped = True
                    except PermissionError:
                        if elevated:
                            stopped = self._kill_elevated_pid(
                                proc.pid,
                                start_ticks,
                                proc_root=proc_root,
                                wait_timeout=wait_timeout,
                            )
                        if self._pid_matches_session(
                            proc.pid, start_ticks, proc_root=proc_root
                        ):
                            raise PermissionError(
                                f"Cannot stop elevated EasyTier process (PID {proc.pid}); "
                                f"run: sudo kill {proc.pid}"
                            ) from None
                    except OSError:
                        pass
        elif (
            pid is not None
            and pid > 1
            and start_ticks is not None
            and self._pid_matches_session(pid, start_ticks, proc_root=proc_root)
        ):
            try:
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + max(0.1, float(wait_timeout))
                while time.monotonic() < deadline:
                    if not self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
                        break
                    time.sleep(0.05)
                if self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
                    os.kill(pid, signal.SIGKILL)
                    kill_deadline = time.monotonic() + 1.0
                    while time.monotonic() < kill_deadline:
                        if not self._pid_matches_session(
                            pid, start_ticks, proc_root=proc_root
                        ):
                            break
                        time.sleep(0.05)
                stopped = True
            except ProcessLookupError:
                stopped = False
            except PermissionError:
                if elevated:
                    stopped = self._kill_elevated_pid(
                        pid,
                        start_ticks,
                        proc_root=proc_root,
                        wait_timeout=wait_timeout,
                    )
                if self._pid_matches_session(pid, start_ticks, proc_root=proc_root):
                    raise PermissionError(
                        f"Cannot stop elevated EasyTier process (PID {pid}); "
                        f"run: sudo kill {pid}"
                    ) from None

        # Only remove session.json and easytier.toml once process is confirmed gone
        self._proc = None
        if exists:
            self._cleanup_runtime_files(rt_dir)
        else:
            self._active_invite_uri = ""

        return stopped

    def switch_room(
        self,
        saved_room: SavedLanRoom,
        *,
        host_display_name: str | None = None,
        listen_port: int | None = None,
        store: LanRoomStore | None = None,
        foreground: bool = False,
        startup_wait: float = 0.3,
        pkexec_startup_timeout: float = 45.0,
    ) -> LanStatus:
        """
        Fail-closed 1-click switch to a saved LAN room.

        Stops any active/lingering LAN session first; if `stop()` raises (e.g.
        `PermissionError` on an elevated daemon), refuses to start the new room.
        """
        cfg = _validate_room_config(saved_room.config)
        if listen_port is not None:
            validated_port = _validate_listen_port(listen_port)
            cfg = LanRoomConfig(
                network_name=cfg.network_name,
                network_secret=cfg.network_secret,
                cidr=cfg.cidr,
                peers=cfg.peers,
                mode=cfg.mode,
                room_name=cfg.room_name,
                listen_port=validated_port,
            )

        rt_dir = self._resolve_runtime_dir_path()
        exists, is_safe = _inspect_runtime_dir(rt_dir)
        has_session = (exists and not is_safe) or (
            exists and is_safe and self._read_session(rt_dir) is not None
        )
        if self.is_running() or has_session:
            self.stop()

        status = self.start(
            cfg,
            is_host=saved_room.is_host,
            foreground=foreground,
            startup_wait=startup_wait,
            pkexec_startup_timeout=pkexec_startup_timeout,
            hostname=host_display_name,
        )
        if store is not None:
            store.touch_last_used(saved_room.id)
        return status

    def export_windows_toml(self, cfg: LanRoomConfig, output_path: Path) -> Path:
        """Atomically write a Windows-compatible EasyTier `.toml` file (mode 0600)."""
        toml_text = render_easytier_toml(cfg, is_host=False, for_windows=True)
        return _atomic_write_private(Path(output_path), toml_text, mode=0o600)
