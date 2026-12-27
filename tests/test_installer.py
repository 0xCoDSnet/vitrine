"""Installer tests: Windows path resolution, MS-SHLLINK parser, PE32 icon extractor, and candidate ranking."""

from __future__ import annotations

import os
import random
import struct
import threading
import zlib
from pathlib import Path

import pytest

from vitrine.cli import main as cli_main
from vitrine.core.paths import resolve_paths
from vitrine.installer.lnk_parser import MAX_LNK_SIZE, parse_lnk
from vitrine.installer.pe_icon import extract_ico_bytes_from_pe, extract_icon_from_pe
from vitrine.installer.wizard import (
    InstallerSession,
    detect_candidates,
    resolve_windows_path,
    snapshot_prefix,
)
from vitrine.runners.base import RunnerInfo
from vitrine.runners.wine import WineRunner

# ---------------------------------------------------------------------------
# Synthetic Builders (MS-SHLLINK, Minimal PNG, Minimal PE32 with RT_GROUP_ICON)
# ---------------------------------------------------------------------------


def _build_synthetic_lnk(
    target_path: str,
    *,
    working_dir: str = "",
    arguments: str = "",
    icon_location: str = "",
    description: str = "",
) -> bytes:
    clsid = bytes.fromhex("0114020000000000c000000000000046")
    flags = 0x00000002 | 0x00000080  # HasLinkInfo | IsUnicode
    if description:
        flags |= 0x00000004
    if working_dir:
        flags |= 0x00000010
    if arguments:
        flags |= 0x00000020
    if icon_location:
        flags |= 0x00000040

    header = struct.pack("<I", 0x4C) + clsid + struct.pack("<I", flags) + b"\x00" * 52
    assert len(header) == 0x4C

    # Build LinkInfo (ANSI LocalBasePath)
    vol_id = struct.pack("<IIII", 16, 3, 0, 0)
    local_bytes = target_path.encode("cp1252") + b"\x00"
    suffix_bytes = b"\x00"
    li_hdr_size = 0x1C
    vol_off = li_hdr_size
    local_off = vol_off + len(vol_id)
    suffix_off = local_off + len(local_bytes)
    li_total = suffix_off + len(suffix_bytes)
    link_info = (
        struct.pack(
            "<IIIIIII",
            li_total,
            li_hdr_size,
            0x00000001,  # VolumeIDAndLocalBasePath
            vol_off,
            local_off,
            0,
            suffix_off,
        )
        + vol_id
        + local_bytes
        + suffix_bytes
    )

    def _str_data(s: str) -> bytes:
        enc = s.encode("utf-16-le")
        return struct.pack("<H", len(s)) + enc

    tail = b""
    if description:
        tail += _str_data(description)
    if working_dir:
        tail += _str_data(working_dir)
    if arguments:
        tail += _str_data(arguments)
    if icon_location:
        tail += _str_data(icon_location)

    return header + link_info + tail


def _make_minimal_png(width: int = 32, height: int = 32) -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", idat)
        + _chunk(b"IEND", b"")
    )


def _build_synthetic_pe32_with_icon(
    icon_payload: bytes,
    *,
    width: int = 32,
    height: int = 32,
    entry_count: int = 1,
) -> bytes:
    """Build a minimal valid PE32 binary with .rsrc containing RT_GROUP_ICON + RT_ICON."""
    rsrc_rva = 0x2000
    rsrc_raw_ptr = 0x200

    # Construct .rsrc section layout:
    # 0x000: Root dir (2 entries: RT_ICON=3, RT_GROUP_ICON=14) -> 16 + 16 = 32 bytes
    # 0x020: Type(RT_ICON) L2 dir (1 entry: id=1) -> 24 bytes
    # 0x038: Type(RT_GROUP_ICON) L2 dir (1 entry: id=1) -> 24 bytes
    # 0x050: RT_ICON id=1 L3 dir (1 entry: lang=1033) -> 24 bytes
    # 0x068: RT_GROUP_ICON id=1 L3 dir (1 entry: lang=1033) -> 24 bytes
    # 0x080: RT_ICON data entry (16 bytes)
    # 0x090: RT_GROUP_ICON data entry (16 bytes)
    # 0x0A0: GRPICONDIR + GRPICONDIRENTRY * entry_count
    # ...  : icon_payload

    grp_entries = b"".join(
        struct.pack(
            "<BBBBHHIH",
            width & 0xFF,
            height & 0xFF,
            0,
            0,
            1,
            32,
            len(icon_payload),
            1,
        )
        for _ in range(entry_count)
    )
    grp_data = struct.pack("<HHH", 0, 1, entry_count) + grp_entries

    grp_off = 0xA0
    icon_off = grp_off + len(grp_data)

    root_dir = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, 2) + struct.pack(
        "<IIII", 3, 0x80000000 | 0x20, 14, 0x80000000 | 0x38
    )
    l2_icon = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, 1) + struct.pack(
        "<II", 1, 0x80000000 | 0x50
    )
    l2_grp = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, 1) + struct.pack(
        "<II", 1, 0x80000000 | 0x68
    )
    l3_icon = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, 1) + struct.pack("<II", 1033, 0x80)
    l3_grp = struct.pack("<IIHHHH", 0, 0, 0, 0, 0, 1) + struct.pack("<II", 1033, 0x90)

    leaf_icon = struct.pack("<IIII", rsrc_rva + icon_off, len(icon_payload), 0, 0)
    leaf_grp = struct.pack("<IIII", rsrc_rva + grp_off, len(grp_data), 0, 0)

    rsrc = root_dir + l2_icon + l2_grp + l3_icon + l3_grp + leaf_icon + leaf_grp + grp_data + icon_payload

    # DOS header (64 bytes, e_lfanew = 0x80)
    dos = bytearray(0x80)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x80)

    # PE signature + COFF header (1 section, opt_size = 224)
    pe_sig = b"PE\x00\x00"
    coff = struct.pack("<HHIIIHH", 0x014C, 1, 0, 0, 0, 224, 0x0102)

    # Optional Header PE32 (224 bytes, DataDirectory[2] at offset 96 + 16 = 112)
    opt = bytearray(224)
    struct.pack_into("<H", opt, 0, 0x10B)
    struct.pack_into("<I", opt, 92, 16)
    struct.pack_into("<II", opt, 112, rsrc_rva, len(rsrc))

    # Section header (40 bytes)
    sec = bytearray(40)
    sec[0:5] = b".rsrc"
    struct.pack_into("<IIII", sec, 8, len(rsrc), rsrc_rva, len(rsrc), rsrc_raw_ptr)

    headers = bytes(dos) + pe_sig + coff + bytes(opt) + bytes(sec)
    assert len(headers) <= rsrc_raw_ptr
    padding = b"\x00" * (rsrc_raw_ptr - len(headers))
    return headers + padding + rsrc


# ---------------------------------------------------------------------------
# resolve_windows_path Negative Controls
# ---------------------------------------------------------------------------


def test_resolve_windows_path_case_insensitive_and_security(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    game_exe = pfx / "drive_c" / "Program Files" / "MyGame" / "Game.exe"
    game_exe.parent.mkdir(parents=True)
    game_exe.write_bytes(b"MZ")

    resolved = resolve_windows_path(pfx, r"C:\program files\MYGAME\GAME.EXE")
    assert resolved == game_exe.resolve()

    # Reject Z:\, UNC, traversal, drive-relative, and symlink escapes
    assert resolve_windows_path(pfx, r"Z:\etc\passwd") is None
    assert resolve_windows_path(pfx, r"\\server\share\game.exe") is None
    assert resolve_windows_path(pfx, r"C:\..\..\etc\passwd") is None
    assert resolve_windows_path(pfx, r"C:Program Files\MyGame\Game.exe") is None

    outside = tmp_path / "outside.exe"
    outside.write_bytes(b"MZ")
    (pfx / "drive_c" / "escape.exe").symlink_to(outside)
    assert resolve_windows_path(pfx, r"C:\escape.exe") is None


# ---------------------------------------------------------------------------
# parse_lnk Valid + Fuzz Negative Controls
# ---------------------------------------------------------------------------


def test_parse_lnk_valid_and_fuzzed_inputs(tmp_path: Path) -> None:
    raw = _build_synthetic_lnk(
        r"C:\Program Files\MyGame\Game.exe",
        working_dir=r"C:\Program Files\MyGame",
        arguments="-fullscreen -nosound",
        icon_location=r"C:\Program Files\MyGame\Game.exe",
        description="Launch MyGame",
    )
    lnk_file = tmp_path / "MyGame.lnk"
    lnk_file.write_bytes(raw)

    info = parse_lnk(lnk_file)
    assert info is not None
    assert info.target_path == r"C:\Program Files\MyGame\Game.exe"
    assert info.working_dir == r"C:\Program Files\MyGame"
    assert info.arguments == "-fullscreen -nosound"
    assert info.description == "Launch MyGame"

    # Negative controls: truncated, bad magic, oversized, random fuzz
    assert parse_lnk(b"") is None
    assert parse_lnk(raw[:40]) is None
    assert parse_lnk(b"X" * 100) is None
    assert parse_lnk(b"\x00" * (MAX_LNK_SIZE + 1)) is None

    rng = random.Random(1337)
    for size in (1, 16, 76, 128, 512):
        # Mutate valid header bytes and random payloads — must never crash
        assert parse_lnk(rng.randbytes(size)) is None
        corrupted = bytearray(raw)
        corrupted[0x4C:] = rng.randbytes(len(corrupted) - 0x4C)
        parse_lnk(bytes(corrupted))


# ---------------------------------------------------------------------------
# extract_icon_from_pe Valid + Malformed/Oversized Negative Controls
# ---------------------------------------------------------------------------


def test_extract_icon_from_pe_valid_and_malformed(tmp_path: Path) -> None:
    png = _make_minimal_png(32, 32)
    pe_bytes = _build_synthetic_pe32_with_icon(png, width=32, height=32)
    pe_path = tmp_path / "game.exe"
    pe_path.write_bytes(pe_bytes)

    ico_bytes = extract_ico_bytes_from_pe(pe_path)
    assert ico_bytes is not None
    assert ico_bytes[:6] == struct.pack("<HHH", 0, 1, 1)

    out_png = extract_icon_from_pe(pe_path, tmp_path / "icons" / "game.png")
    assert out_png is not None
    assert out_png.suffix == ".png"
    assert out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # Negative control: oversized PNG dimensions (> 1024) must be rejected
    oversized_png = _make_minimal_png(2048, 2048)
    bad_dim_pe = tmp_path / "bad_dim.exe"
    bad_dim_pe.write_bytes(_build_synthetic_pe32_with_icon(oversized_png, width=0, height=0))
    assert extract_icon_from_pe(bad_dim_pe, tmp_path / "icons" / "bad_dim.png") is None

    # Negative control: > 64 entries rejected
    many_pe = tmp_path / "many.exe"
    many_pe.write_bytes(_build_synthetic_pe32_with_icon(png, entry_count=65))
    assert extract_icon_from_pe(many_pe, tmp_path / "icons" / "many.png") is None

    # Negative control: truncated/garbage PE
    garbage = tmp_path / "garbage.exe"
    garbage.write_bytes(b"MZ" + b"\x00" * 100)
    assert extract_icon_from_pe(garbage, tmp_path / "icons" / "garbage.png") is None


# ---------------------------------------------------------------------------
# detect_candidates & InstallerSession
# ---------------------------------------------------------------------------


def test_detect_candidates_filters_noise_and_ranks_lnk_first(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
    (pfx / "drive_c" / "windows" / "system32" / "notepad.exe").write_bytes(b"MZ")

    before = snapshot_prefix(pfx)
    assert not any("notepad.exe" in str(p) for p in before)

    # Simulate installer writing game exe, noise exes, and Desktop .lnk
    game_dir = pfx / "drive_c" / "Program Files" / "CoolGame"
    game_dir.mkdir(parents=True)
    pe_bytes = _build_synthetic_pe32_with_icon(_make_minimal_png(32, 32))
    main_exe = game_dir / "CoolGame.exe"
    main_exe.write_bytes(pe_bytes)
    (game_dir / "unins000.exe").write_bytes(b"MZ")
    (game_dir / "vcredist_x64.exe").write_bytes(b"MZ")
    (game_dir / "DXSETUP.exe").write_bytes(b"MZ")
    (game_dir / "HelperTool.exe").write_bytes(b"MZ")

    desktop = pfx / "drive_c" / "users" / "Public" / "Desktop"
    desktop.mkdir(parents=True)
    lnk_bytes = _build_synthetic_lnk(
        r"C:\Program Files\CoolGame\CoolGame.exe",
        working_dir=r"C:\Program Files\CoolGame",
        arguments="-skipintro",
    )
    (desktop / "Cool Game.lnk").write_bytes(lnk_bytes)

    icons_dir = tmp_path / "icons"
    candidates = detect_candidates(pfx, before, icons_dir=icons_dir, game_slug="cool-game")

    names = [c.exe_path.name for c in candidates]
    assert "unins000.exe" not in names
    assert "vcredist_x64.exe" not in names
    assert "DXSETUP.exe" not in names

    # .lnk candidate MUST rank highest over raw HelperTool.exe
    assert len(candidates) == 2
    assert candidates[0].source == "lnk"
    assert candidates[0].name == "Cool Game"
    assert candidates[0].exe_path == main_exe.resolve()
    assert candidates[0].args == ["-skipintro"]
    assert candidates[0].icon_path is not None and candidates[0].icon_path.is_file()
    assert candidates[1].source == "exe"
    assert candidates[1].exe_path.name == "HelperTool.exe"


def test_installer_session_run_and_cancel(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    bin_dir = tmp_path / "fake_wine" / "bin"
    bin_dir.mkdir(parents=True)
    wine_bin = bin_dir / "wine"
    wine_bin.write_text('#!/bin/sh\necho "installing $*"\nexit 0\n', encoding="utf-8")
    os.chmod(wine_bin, 0o755)
    ws_bin = bin_dir / "wineserver"
    ws_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(ws_bin, 0o755)

    runner = WineRunner(
        RunnerInfo(
            id="fake",
            name="Fake Wine",
            kind="wine",
            root=bin_dir.parent,
            wine_bin=wine_bin,
            wineserver_bin=ws_bin,
        )
    )
    session = InstallerSession(paths, runner)
    pfx = paths.prefixes_dir / "inst-test"
    (pfx / "drive_c").mkdir(parents=True)

    setup_msi = tmp_path / "setup.msi"
    setup_msi.write_bytes(b"MSI")
    logs: list[str] = []
    rc = session.run_installer(setup_msi, pfx, virtual_desktop=True, on_log=logs.append)
    assert rc == 0
    assert any("msiexec /i" in line for line in logs)

    # Cancel event test
    wine_bin.write_text("#!/bin/sh\nsleep 10\n", encoding="utf-8")
    cancel = threading.Event()
    cancel.set()
    rc_cancel = session.run_installer(setup_msi, pfx, cancel_event=cancel)
    assert rc_cancel == -1


def test_cli_list_and_version(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli_main(["--root", str(tmp_path / "root"), "list"])
    assert rc == 0
    assert "No games configured" in capsys.readouterr().out
