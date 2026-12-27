"""Pure-Python MS-SHLLINK (.lnk) binary parser with strict bounds checks."""

from __future__ import annotations

import os
import struct
from dataclasses import dataclass
from pathlib import Path

MAX_LNK_SIZE = 1024 * 1024  # 1 MiB

_HEADER_SIZE = 0x4C
_LINK_CLSID = bytes.fromhex("0114020000000000c000000000000046")

_FLAG_HAS_LINK_TARGET_ID_LIST = 0x00000001
_FLAG_HAS_LINK_INFO = 0x00000002
_FLAG_HAS_NAME = 0x00000004
_FLAG_HAS_RELATIVE_PATH = 0x00000008
_FLAG_HAS_WORKING_DIR = 0x00000010
_FLAG_HAS_ARGUMENTS = 0x00000020
_FLAG_HAS_ICON_LOCATION = 0x00000040
_FLAG_IS_UNICODE = 0x00000080

_LINK_INFO_VOLUME_AND_LOCAL = 0x00000001
_ENV_BLOCK_SIG = 0xA0000001


@dataclass(frozen=True)
class LnkInfo:
    """Extracted metadata from a Windows .lnk shortcut."""

    target_path: str
    arguments: str = ""
    working_dir: str = ""
    icon_location: str = ""
    description: str = ""


def _read_cstr(buf: bytes, offset: int, end: int) -> str:
    if offset < 0 or offset >= end:
        return ""
    nul = buf.find(b"\x00", offset, end)
    slice_end = nul if nul != -1 else end
    return buf[offset:slice_end].decode("cp1252", errors="replace").strip("\x00")


def _read_utf16_cstr(buf: bytes, offset: int, end: int) -> str:
    if offset < 0 or offset + 2 > end:
        return ""
    pos = offset
    while pos + 2 <= end:
        if buf[pos : pos + 2] == b"\x00\x00":
            break
        pos += 2
    return buf[offset:pos].decode("utf-16-le", errors="replace").strip("\x00")


def _read_counted_string(
    data: bytes,
    cursor: int,
    *,
    is_unicode: bool,
) -> tuple[str, int] | None:
    if cursor + 2 > len(data):
        return None
    count = struct.unpack_from("<H", data, cursor)[0]
    cursor += 2
    byte_len = count * 2 if is_unicode else count
    if cursor + byte_len > len(data):
        return None
    raw = data[cursor : cursor + byte_len]
    cursor += byte_len
    if is_unicode:
        text = raw.decode("utf-16-le", errors="replace")
    else:
        text = raw.decode("cp1252", errors="replace")
    return text.rstrip("\x00"), cursor


def _parse_link_info(data: bytes, start: int, end: int) -> str:
    if end - start < 0x1C:
        return ""
    header_size, flags = struct.unpack_from("<II", data, start + 4)
    if header_size < 0x1C or start + header_size > end:
        return ""
    if not (flags & _LINK_INFO_VOLUME_AND_LOCAL):
        return ""

    _, local_base_off, _, common_suffix_off = struct.unpack_from(
        "<IIII", data, start + 12
    )

    base = ""
    suffix = ""
    if header_size >= 0x24 and start + 0x24 <= end:
        local_base_u, common_suffix_u = struct.unpack_from("<II", data, start + 0x1C)
        if local_base_u and start + local_base_u < end:
            base = _read_utf16_cstr(data, start + local_base_u, end)
        if common_suffix_u and start + common_suffix_u < end:
            suffix = _read_utf16_cstr(data, start + common_suffix_u, end)

    if not base and local_base_off and start + local_base_off < end:
        base = _read_cstr(data, start + local_base_off, end)
    if not suffix and common_suffix_off and start + common_suffix_off < end:
        suffix = _read_cstr(data, start + common_suffix_off, end)

    if base and suffix:
        if base.endswith("\\") or suffix.startswith("\\"):
            return base + suffix
        return f"{base}\\{suffix}"
    return base or suffix


def _parse_extra_env_target(data: bytes, cursor: int) -> str:
    limit = len(data)
    blocks = 0
    while cursor + 4 <= limit and blocks < 64:
        blocks += 1
        block_size = struct.unpack_from("<I", data, cursor)[0]
        if block_size < 4:
            break
        if cursor + block_size > limit:
            break
        if block_size >= 8:
            sig = struct.unpack_from("<I", data, cursor + 4)[0]
            if sig == _ENV_BLOCK_SIG and block_size >= 788:
                uni = _read_utf16_cstr(data, cursor + 268, cursor + 788)
                if uni:
                    return uni
                ansi = _read_cstr(data, cursor + 8, cursor + 268)
                if ansi:
                    return ansi
        cursor += block_size
    return ""


def parse_lnk(path_or_bytes: str | Path | bytes) -> LnkInfo | None:
    """
    Parse a Windows MS-SHLLINK (.lnk) file or byte buffer.

    Enforces a strict 1 MiB size cap and full bounds checks; returns None on
    any malformed, truncated, or unsupported input without raising.
    """
    try:
        if isinstance(path_or_bytes, (bytes, bytearray)):
            if len(path_or_bytes) > MAX_LNK_SIZE:
                return None
            data = bytes(path_or_bytes)
        else:
            p = Path(path_or_bytes)
            st = os.lstat(p)
            if st.st_size > MAX_LNK_SIZE or st.st_size < _HEADER_SIZE:
                return None
            data = p.read_bytes()
            if len(data) > MAX_LNK_SIZE:
                return None
    except OSError:
        return None

    if len(data) < _HEADER_SIZE:
        return None

    header_size = struct.unpack_from("<I", data, 0)[0]
    if header_size != _HEADER_SIZE:
        return None
    if data[4:20] != _LINK_CLSID:
        return None

    link_flags = struct.unpack_from("<I", data, 0x14)[0]
    is_unicode = bool(link_flags & _FLAG_IS_UNICODE)
    cursor = _HEADER_SIZE

    if link_flags & _FLAG_HAS_LINK_TARGET_ID_LIST:
        if cursor + 2 > len(data):
            return None
        id_list_size = struct.unpack_from("<H", data, cursor)[0]
        cursor += 2
        if cursor + id_list_size > len(data):
            return None
        cursor += id_list_size

    target_path = ""
    if link_flags & _FLAG_HAS_LINK_INFO:
        if cursor + 4 > len(data):
            return None
        link_info_size = struct.unpack_from("<I", data, cursor)[0]
        if link_info_size < 0x1C or cursor + link_info_size > len(data):
            return None
        target_path = _parse_link_info(data, cursor, cursor + link_info_size)
        cursor += link_info_size

    description = ""
    relative_path = ""
    working_dir = ""
    arguments = ""
    icon_location = ""

    if link_flags & _FLAG_HAS_NAME:
        res = _read_counted_string(data, cursor, is_unicode=is_unicode)
        if res is None:
            return None
        description, cursor = res

    if link_flags & _FLAG_HAS_RELATIVE_PATH:
        res = _read_counted_string(data, cursor, is_unicode=is_unicode)
        if res is None:
            return None
        relative_path, cursor = res

    if link_flags & _FLAG_HAS_WORKING_DIR:
        res = _read_counted_string(data, cursor, is_unicode=is_unicode)
        if res is None:
            return None
        working_dir, cursor = res

    if link_flags & _FLAG_HAS_ARGUMENTS:
        res = _read_counted_string(data, cursor, is_unicode=is_unicode)
        if res is None:
            return None
        arguments, cursor = res

    if link_flags & _FLAG_HAS_ICON_LOCATION:
        res = _read_counted_string(data, cursor, is_unicode=is_unicode)
        if res is None:
            return None
        icon_location, cursor = res

    if not target_path:
        env_target = _parse_extra_env_target(data, cursor)
        if env_target:
            target_path = env_target
        elif relative_path:
            target_path = relative_path

    if not target_path:
        return None

    return LnkInfo(
        target_path=target_path,
        arguments=arguments,
        working_dir=working_dir,
        icon_location=icon_location,
        description=description,
    )
