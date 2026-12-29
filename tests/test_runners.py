"""Runner tests: discovery, WineRunner launch specs, RuntimeManager, and safe tar extraction."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Self

import pytest

from vitrine.core.config import GameEntry
from vitrine.core.paths import resolve_paths
from vitrine.runners.base import RunnerInfo, RunnerRegistry
from vitrine.runners.manager import (
    ReleaseAsset,
    RuntimeManager,
    _find_easytier_binaries,
    _SafeGitHubRedirectHandler,
    _validate_download_url,
    extract_tar_safely,
    extract_zip_safely,
    parse_sha256sums,
)
from vitrine.runners.wine import WineRunner


def _make_fake_wine(root: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    wine = bin_dir / "wine"
    wine.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(wine, 0o755)
    ws = bin_dir / "wineserver"
    ws.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(ws, 0o755)
    wb = bin_dir / "wineboot"
    wb.write_text(
        '#!/bin/sh\nmkdir -p "$WINEPREFIX/drive_c/windows/system32"\nexit 0\n',
        encoding="utf-8",
    )
    os.chmod(wb, 0o755)
    return wine


def test_runner_registry_discovery_and_auto_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    monkeypatch.setattr("shutil.which", lambda name: None)

    w1 = paths.runtimes_dir / "wine" / "wine-10.1"
    w2 = paths.runtimes_dir / "wine" / "wine-10.2"
    _make_fake_wine(w1)
    _make_fake_wine(w2)
    (paths.runtimes_dir / "wine" / "current").symlink_to("wine-10.1")

    reg = RunnerRegistry(paths)
    discovered = reg.discover()
    assert len(discovered) == 2

    # auto prefers managed 'current'
    auto = reg.resolve("auto")
    assert auto is not None
    assert auto.id == "wine-10.1"
    assert auto.is_current is True

    # explicit selection
    explicit = reg.resolve("wine-10.2")
    assert explicit is not None
    assert explicit.id == "wine-10.2"


def test_wine_runner_build_launch_spec_and_init_prefix(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    wine_root = paths.runtimes_dir / "wine" / "wine-10.5"
    wine_bin = _make_fake_wine(wine_root)
    info = RunnerInfo(
        id="wine-10.5",
        name="Wine 10.5",
        kind="wine",
        root=wine_root,
        wine_bin=wine_bin,
        wineserver_bin=wine_root / "bin" / "wineserver",
        wineboot_bin=wine_root / "bin" / "wineboot",
        is_managed=True,
        is_current=True,
    )
    runner = WineRunner(info)

    pfx = paths.prefixes_dir / "demo"
    runner.init_prefix(pfx, enable_dxvk=False)
    assert (pfx / "drive_c" / "windows" / "system32").is_dir()

    game = GameEntry(
        id="demo",
        name="Demo Game",
        exe="/games/demo/demo.exe",
        workdir="/games/demo",
        prefix="demo",
        window_mode="virtual_desktop",
        resolution="1280x720",
        renderer="dxvk",
        vkd3d=True,
        dxvk_hud="fps",
        args=["-novid"],
        env={"CUSTOM_VAR": "42"},
    )
    spec = runner.build_launch_spec(game, paths)
    assert spec.argv[0] == str(wine_bin)
    assert "explorer" in spec.argv
    assert "/desktop=demo,1280x720" in spec.argv
    assert spec.argv[-1] == "-novid"
    assert spec.env["WAYLAND_DISPLAY"] == "disabled"
    assert "d3d8,d3d9,d3d10core,d3d11,dxgi=n,b" in spec.env["WINEDLLOVERRIDES"]
    assert "d3d12,d3d12core=n,b" in spec.env["WINEDLLOVERRIDES"]
    assert spec.env["DXVK_HUD"] == "fps"
    assert spec.env["CUSTOM_VAR"] == "42"
    assert spec.dxvk_conf is not None and spec.dxvk_conf.is_file()

    # Pure wayland mode pops DISPLAY
    game_wl = GameEntry(
        id="demo",
        name="Demo Game",
        exe="/games/demo/demo.exe",
        workdir="/games/demo",
        prefix="demo",
        window_mode="windowed",
        renderer="wined3d",
        display_driver="wayland",
    )
    spec_wl = runner.build_launch_spec(
        game_wl, paths, base_env={"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-1"}
    )
    assert "DISPLAY" not in spec_wl.env
    assert spec_wl.env["WAYLAND_DISPLAY"] == "wayland-1"
    assert "DXVK_CONFIG_FILE" not in spec_wl.env
    assert "d3d8,d3d9,d3d10core,d3d11,dxgi=b" in spec_wl.env["WINEDLLOVERRIDES"]

    # Launch async + on_exit callback
    done = threading.Event()
    exit_codes: list[int] = []
    tool_spec = runner.build_tool_spec(pfx, "winecfg", virtual_desktop=False)
    proc = runner.launch_async(tool_spec, on_exit=lambda rc: (exit_codes.append(rc), done.set()))
    assert proc.wait(timeout=5) == 0
    assert done.wait(timeout=5)
    assert exit_codes == [0]


# ---------------------------------------------------------------------------
# Safe Tar Extraction Negative Controls
# ---------------------------------------------------------------------------


def _write_tar(path: Path, members: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
    mode = "w:gz" if path.name.endswith(".gz") else "w"
    with tarfile.open(path, mode) as tf:
        for info, data in members:
            if data is not None:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.addfile(info)
    return path


def test_extract_tar_safely_rejects_traversal_and_absolute(tmp_path: Path) -> None:
    ti_rel = tarfile.TarInfo("../escape.txt")
    tar_rel = _write_tar(tmp_path / "rel.tar.gz", [(ti_rel, b"pwn")])
    with pytest.raises(ValueError, match="traversal"):
        extract_tar_safely(tar_rel, tmp_path / "out1")

    ti_abs = tarfile.TarInfo("/etc/evil")
    tar_abs = _write_tar(tmp_path / "abs.tar.gz", [(ti_abs, b"pwn")])
    with pytest.raises(ValueError, match="Absolute"):
        extract_tar_safely(tar_abs, tmp_path / "out2")


def test_extract_tar_safely_rejects_symlink_and_hardlink_escapes(tmp_path: Path) -> None:
    sym = tarfile.TarInfo("dir/link")
    sym.type = tarfile.SYMTYPE
    sym.linkname = "../../../outside"
    tar_sym = _write_tar(tmp_path / "sym.tar.gz", [(sym, None)])
    with pytest.raises(ValueError, match="Symlink"):
        extract_tar_safely(tar_sym, tmp_path / "out_sym")

    hard = tarfile.TarInfo("hard")
    hard.type = tarfile.LNKTYPE
    hard.linkname = "../outside"
    tar_hard = _write_tar(tmp_path / "hard.tar.gz", [(hard, None)])
    with pytest.raises(ValueError, match="traversal|Hardlink"):
        extract_tar_safely(tar_hard, tmp_path / "out_hard")


def test_extract_tar_safely_rejects_member_and_byte_bombs(tmp_path: Path) -> None:
    many = [(tarfile.TarInfo(f"f{i}.txt"), b"x") for i in range(10)]
    tar_many = _write_tar(tmp_path / "many.tar.gz", many)
    with pytest.raises(ValueError, match="member limit"):
        extract_tar_safely(tar_many, tmp_path / "out_many", max_members=5)

    big = [(tarfile.TarInfo("big.bin"), b"A" * 2048)]
    tar_big = _write_tar(tmp_path / "big.tar.gz", big)
    with pytest.raises(ValueError, match="byte budget"):
        extract_tar_safely(tar_big, tmp_path / "out_big", max_bytes=1024)


def test_extract_tar_safely_supports_valid_gz_and_zst(tmp_path: Path) -> None:
    inner = tarfile.TarInfo("pkg/bin/tool")
    inner.mode = 0o755
    tar_gz = _write_tar(tmp_path / "good.tar.gz", [(inner, b"#!/bin/sh\n")])
    out_gz = extract_tar_safely(tar_gz, tmp_path / "extract_gz")
    extracted = out_gz / "pkg" / "bin" / "tool"
    assert extracted.read_bytes() == b"#!/bin/sh\n"
    assert os.access(extracted, os.X_OK)

    # Also test .tar.zst using system zstd or Python 3.14+ compression.zstd
    raw_tar = _write_tar(tmp_path / "good.tar", [(tarfile.TarInfo("pkg/hello.txt"), b"zstd-ok")])
    zst_path = tmp_path / "good.tar.zst"
    try:
        import compression.zstd as zstd_mod  # type: ignore[import-not-found]

        zst_path.write_bytes(zstd_mod.compress(raw_tar.read_bytes()))
    except ImportError:
        subprocess.run(["zstd", "-q", "-f", str(raw_tar), "-o", str(zst_path)], check=True)

    out_zst = extract_tar_safely(zst_path, tmp_path / "extract_zst")
    assert (out_zst / "pkg" / "hello.txt").read_text(encoding="utf-8") == "zstd-ok"


# ---------------------------------------------------------------------------
# RuntimeManager: ETag Cache, SHA256 Verification, In-Use Delete Guard
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_runtime_manager_etag_cache_install_and_delete_guard(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    # Build a valid DXVK tarball
    ti = tarfile.TarInfo("dxvk-2.5/x64/d3d9.dll")
    tar_path = _write_tar(tmp_path / "dxvk-2.5.tar.gz", [(ti, b"DXVK-BIN")])
    tar_bytes = tar_path.read_bytes()
    good_sha = hashlib.sha256(tar_bytes).hexdigest()

    releases_json = json.dumps(
        [
            {
                "tag_name": "v2.5",
                "published_at": "2025-01-01T00:00:00Z",
                "assets": [
                    {
                        "name": "dxvk-2.5.tar.gz",
                        "browser_download_url": "https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz",
                        "size": len(tar_bytes),
                        "digest": f"sha256:{good_sha}",
                    }
                ],
            }
        ]
    ).encode("utf-8")

    call_count = {"api": 0}

    def fake_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        url = req.full_url
        if "api.github.com" in url:
            call_count["api"] += 1
            if call_count["api"] == 1:
                return _FakeResponse(releases_json, 200, {"ETag": '"etag-1"'})
            assert req.headers.get("If-none-match") == '"etag-1"'
            raise urllib.error.HTTPError(url, 304, "Not Modified", {}, None)
        return _FakeResponse(tar_bytes, 200, {"Content-Length": str(len(tar_bytes))})

    mgr = RuntimeManager(paths, opener=fake_opener)
    assets = mgr.fetch_releases("dxvk")
    assert len(assets) == 1
    assert assets[0].tag == "v2.5"
    assert assets[0].sha256 == good_sha

    # Second call hits HTTP 304 and serves cached release
    cached_assets = mgr.fetch_releases("dxvk")
    assert len(cached_assets) == 1
    assert cached_assets[0].tag == "v2.5"

    # Bad SHA256 must fail closed
    bad_asset = ReleaseAsset(
        kind="dxvk",
        tag="v2.5-bad",
        name="dxvk-2.5.tar.gz",
        download_url="https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz",
        size=len(tar_bytes),
        sha256="0" * 64,
    )
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        mgr.install_release(bad_asset)

    # Good SHA256 installs and sets current
    installed_dir = mgr.install_release(assets[0], set_current=True)
    assert (installed_dir / "x64" / "d3d9.dll").read_bytes() == b"DXVK-BIN"
    assert mgr.get_active_dxvk_dir() == installed_dir.resolve()
    assert mgr.list_installed("dxvk") == ["v2.5"]

    # Refuse deleting runtime when a live process executes from inside it
    fake_proc = tmp_path / "proc"
    pid_dir = fake_proc / "77777"
    pid_dir.mkdir(parents=True)
    (pid_dir / "stat").write_text("77777 (wine) S 1 1 1", encoding="utf-8")
    (pid_dir / "exe").symlink_to(installed_dir / "x64" / "d3d9.dll")

    with pytest.raises(RuntimeError, match="currently in use"):
        mgr.delete_runtime("dxvk", "v2.5", proc_root=fake_proc)

    # Once no process uses it, deletion succeeds cleanly
    (pid_dir / "exe").unlink()
    mgr.delete_runtime("dxvk", "v2.5", proc_root=fake_proc)
    assert mgr.list_installed("dxvk") == []
    assert mgr.get_active_dxvk_dir() is None


def test_extract_tar_safely_rejects_dir_over_existing_symlink(tmp_path: Path) -> None:
    dest = tmp_path / "out_dir_sym"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (dest / "pkg").symlink_to(outside)

    dir_member = tarfile.TarInfo("pkg")
    dir_member.type = tarfile.DIRTYPE
    tar_path = _write_tar(tmp_path / "dir_sym.tar.gz", [(dir_member, None)])

    with pytest.raises(ValueError, match="symlink"):
        extract_tar_safely(tar_path, dest)


def test_open_tar_stream_zstd_does_not_mask_inner_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins
    import shutil

    from vitrine.runners.manager import _open_tar_stream

    zstd_bin = shutil.which("zstd")
    if not zstd_bin:
        pytest.skip("zstd CLI not available")

    # Large enough payload so zstd still writes when stdout closes early (SIGPIPE)
    raw_tar = _write_tar(
        tmp_path / "big.tar",
        [(tarfile.TarInfo("pkg/blob.bin"), b"X" * (512 * 1024))],
    )
    zst_path = tmp_path / "big.tar.zst"
    subprocess.run([zstd_bin, "-q", "-f", str(raw_tar), "-o", str(zst_path)], check=True)

    real_import = builtins.__import__

    def _no_stdlib_zstd(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "compression.zstd":
            raise ImportError("forced subprocess fallback")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_stdlib_zstd)

    with pytest.raises(ValueError, match="inner-caller-error"), _open_tar_stream(zst_path) as tf:
        next(iter(tf))
        raise ValueError("inner-caller-error")


def test_cli_run_initializes_missing_prefix(tmp_path: Path) -> None:
    from vitrine.cli import main as cli_main
    from vitrine.core.config import update_config

    root = tmp_path / "vitrine-root"
    paths = resolve_paths(root)
    paths.ensure_dirs()
    _make_fake_wine(paths.runtimes_dir / "wine" / "wine-test")

    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    entry = GameEntry(
        id="cli-run-test",
        name="CLI Run Test",
        exe=str(exe),
        workdir=str(exe.parent),
        prefix="cli-run-test",
        runner="wine-test",
        renderer="wined3d",
    )
    update_config(paths, lambda c: c.games.__setitem__(entry.id, entry))

    pfx = paths.prefixes_dir / "cli-run-test"
    assert not (pfx / "drive_c").is_dir()

    rc = cli_main(["--root", str(root), "run", "cli-run-test"])
    assert rc == 0
    assert (pfx / "drive_c").is_dir()


# ---------------------------------------------------------------------------
# Safe Zip Extraction & EasyTier RuntimeManager Tests
# ---------------------------------------------------------------------------


def _write_zip(
    path: Path,
    entries: list[tuple[str | zipfile.ZipInfo, bytes]],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
) -> Path:
    with zipfile.ZipFile(path, "w", compression=compression) as zf:
        for entry, data in entries:
            zf.writestr(entry, data)
    return path


def test_extract_zip_safely_valid_and_permissions(tmp_path: Path) -> None:
    info_exec = zipfile.ZipInfo("easytier-linux-x86_64/easytier-core")
    info_exec.external_attr = (stat.S_IFREG | 0o755) << 16
    info_plain = zipfile.ZipInfo("easytier-linux-x86_64/README.txt")
    info_plain.external_attr = (stat.S_IFREG | 0o644) << 16
    zp = _write_zip(
        tmp_path / "good.zip",
        [(info_exec, b"#!/bin/sh\necho ok\n"), (info_plain, b"hello")],
    )
    out = extract_zip_safely(zp, tmp_path / "out_ok")
    core = out / "easytier-linux-x86_64" / "easytier-core"
    readme = out / "easytier-linux-x86_64" / "README.txt"
    assert core.read_bytes() == b"#!/bin/sh\necho ok\n"
    assert os.access(core, os.X_OK)
    assert readme.read_text(encoding="utf-8") == "hello"
    assert stat.S_IMODE(os.lstat(readme).st_mode) == 0o644


def test_extract_zip_safely_rejects_traversal_absolute_and_backslash(tmp_path: Path) -> None:
    zp_rel = _write_zip(tmp_path / "rel.zip", [("../escape.txt", b"pwn")])
    with pytest.raises(ValueError, match="traversal"):
        extract_zip_safely(zp_rel, tmp_path / "out_rel")

    zp_abs = _write_zip(tmp_path / "abs.zip", [("/etc/evil", b"pwn")])
    with pytest.raises(ValueError, match="Absolute"):
        extract_zip_safely(zp_abs, tmp_path / "out_abs")

    zp_drive = _write_zip(tmp_path / "drive.zip", [("C:\\Windows\\evil.dll", b"pwn")])
    with pytest.raises(ValueError, match="Absolute"):
        extract_zip_safely(zp_drive, tmp_path / "out_drive")

    zp_bs = _write_zip(tmp_path / "bs.zip", [("foo\\..\\..\\escape.txt", b"pwn")])
    with pytest.raises(ValueError, match="traversal"):
        extract_zip_safely(zp_bs, tmp_path / "out_bs")


def test_extract_zip_safely_rejects_symlink_special_and_encrypted(tmp_path: Path) -> None:
    sym = zipfile.ZipInfo("pkg/link")
    sym.external_attr = (stat.S_IFLNK | 0o777) << 16
    zp_sym = _write_zip(tmp_path / "sym.zip", [(sym, b"/etc/passwd")])
    with pytest.raises(ValueError, match="Symlink"):
        extract_zip_safely(zp_sym, tmp_path / "out_sym")

    fifo = zipfile.ZipInfo("pkg/pipe")
    fifo.external_attr = (stat.S_IFIFO | 0o600) << 16
    zp_fifo = _write_zip(tmp_path / "fifo.zip", [(fifo, b"")])
    with pytest.raises(ValueError, match="Special file"):
        extract_zip_safely(zp_fifo, tmp_path / "out_fifo")

    zp_enc = _write_zip(tmp_path / "enc.zip", [("pkg/secret.bin", b"cipher")])
    # Set bit 0 (encrypted) in both local file header (PK\x03\x04 + 6) and central dir (PK\x01\x02 + 8)
    raw_zip = bytearray(zp_enc.read_bytes())
    local_idx = raw_zip.index(b"PK\x03\x04")
    raw_zip[local_idx + 6] |= 0x01
    cd_idx = raw_zip.index(b"PK\x01\x02")
    raw_zip[cd_idx + 8] |= 0x01
    zp_enc.write_bytes(bytes(raw_zip))
    with pytest.raises(ValueError, match="Encrypted"):
        extract_zip_safely(zp_enc, tmp_path / "out_enc")


def test_extract_zip_safely_rejects_zip_bomb_and_file_limit(tmp_path: Path) -> None:
    # Highly compressed payload (~160 bytes on disk, 128 KiB decompressed) must trip streaming budget
    bomb_zip = _write_zip(tmp_path / "bomb.zip", [("bomb.bin", b"\x00" * (128 * 1024))])
    assert bomb_zip.stat().st_size < 4096
    with pytest.raises(ValueError, match="byte budget"):
        extract_zip_safely(bomb_zip, tmp_path / "out_bomb", max_bytes=4096)
    assert not (tmp_path / "out_bomb" / "bomb.bin").exists()

    many_zip = _write_zip(tmp_path / "many.zip", [(f"f{i}.txt", b"x") for i in range(6)])
    with pytest.raises(ValueError, match="file limit"):
        extract_zip_safely(many_zip, tmp_path / "out_many", max_files=5)


def test_parse_sha256sums() -> None:
    h1 = "a" * 64
    h2 = "b" * 64
    content = (
        "# EasyTier checksums\n"
        f"{h1}  easytier-linux-x86_64-v2.7.2.zip\n"
        f"{h2} *./easytier-linux-aarch64-v2.7.2.zip\n"
    )
    assert parse_sha256sums(content, "easytier-linux-x86_64-v2.7.2.zip") == h1
    assert parse_sha256sums(content, "easytier-linux-aarch64-v2.7.2.zip") == h2
    assert parse_sha256sums(content, "missing.zip") is None

    # Conflicting duplicate entries for the same filename must fail closed (None)
    conflict = f"{h1}  foo.zip\n{h2}  foo.zip\n"
    assert parse_sha256sums(conflict, "foo.zip") is None


def test_runtime_manager_easytier_arch_selection_and_sha256_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    # Build x86_64 and aarch64 EasyTier zip archives (intentionally non-executable mode 0644)
    def _make_et_zip(arch: str) -> bytes:
        zpath = tmp_path / f"easytier-linux-{arch}-v2.7.2.zip"
        info_core = zipfile.ZipInfo(f"easytier-linux-{arch}/easytier-core")
        info_core.external_attr = (stat.S_IFREG | 0o644) << 16
        info_cli = zipfile.ZipInfo(f"easytier-linux-{arch}/easytier-cli")
        info_cli.external_attr = (stat.S_IFREG | 0o644) << 16
        _write_zip(zpath, [(info_core, b"CORE"), (info_cli, b"CLI")])
        return zpath.read_bytes()

    x86_bytes = _make_et_zip("x86_64")
    arm_bytes = _make_et_zip("aarch64")
    x86_sha = hashlib.sha256(x86_bytes).hexdigest()
    arm_sha = hashlib.sha256(arm_bytes).hexdigest()

    sums_body = (
        f"{x86_sha}  easytier-linux-x86_64-v2.7.2.zip\n"
        f"{arm_sha}  easytier-linux-aarch64-v2.7.2.zip\n"
    ).encode()

    release_payload = json.dumps(
        [
            {
                "tag_name": "v2.7.2",
                "published_at": "2026-01-01T00:00:00Z",
                "assets": [
                    {
                        "name": "easytier-linux-x86_64-v2.7.2.zip",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et-x86.zip",
                        "size": len(x86_bytes),
                        "digest": f"sha256:{x86_sha}",
                    },
                    {
                        "name": "easytier-linux-aarch64-v2.7.2.zip",
                        "browser_download_url": "https://objects.githubusercontent.com/easytier/et-arm.zip",
                        "size": len(arm_bytes),
                    },
                    {
                        "name": "SHA256SUMS",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/SHA256SUMS",
                        "size": len(sums_body),
                    },
                ],
            }
        ]
    ).encode("utf-8")

    def fake_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        url = req.full_url
        if "api.github.com" in url:
            return _FakeResponse(release_payload, 200)
        if url.endswith("SHA256SUMS"):
            return _FakeResponse(sums_body, 200)
        if url.endswith("et-x86.zip"):
            return _FakeResponse(x86_bytes, 200)
        if url.endswith("et-arm.zip"):
            return _FakeResponse(arm_bytes, 200)
        raise AssertionError(f"Unexpected URL: {url}")

    mgr = RuntimeManager(paths, opener=fake_opener)

    # 1. x86_64 selection + digest verification + chmod 0o755
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    x86_assets = mgr.fetch_releases("easytier", force_refresh=True)
    assert len(x86_assets) == 1
    assert x86_assets[0].name == "easytier-linux-x86_64-v2.7.2.zip"
    assert x86_assets[0].sha256 == x86_sha
    assert x86_assets[0].sha256sums_url == (
        "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/SHA256SUMS"
    )

    inst_x86 = mgr.install_release(x86_assets[0], set_current=True)
    bins = mgr.get_easytier_binaries()
    assert bins is not None
    core_bin, cli_bin = bins
    assert core_bin == inst_x86.resolve() / "easytier-core"
    assert cli_bin == inst_x86.resolve() / "easytier-cli"
    assert stat.S_IMODE(os.lstat(core_bin).st_mode) == 0o755
    assert stat.S_IMODE(os.lstat(cli_bin).st_mode) == 0o755

    # 2. aarch64 selection + SHA256SUMS fallback (no asset.digest)
    monkeypatch.setattr("platform.machine", lambda: "aarch64")
    arm_assets = mgr.fetch_releases("easytier", force_refresh=True)
    assert len(arm_assets) == 1
    assert arm_assets[0].name == "easytier-linux-aarch64-v2.7.2.zip"
    assert arm_assets[0].sha256 is None
    assert arm_assets[0].sha256sums_url == (
        "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/SHA256SUMS"
    )

    arm_asset_v2 = ReleaseAsset(
        kind="easytier",
        tag="v2.7.2-arm",
        name=arm_assets[0].name,
        download_url=arm_assets[0].download_url,
        size=arm_assets[0].size,
        sha256=None,
        sha256sums_url=arm_assets[0].sha256sums_url,
    )
    inst_arm = mgr.install_release(arm_asset_v2, set_current=True)
    assert mgr.get_active_easytier_dir() == inst_arm.resolve()

    # 3. Fail-closed when BOTH digest and SHA256SUMS are absent
    unverified_et = ReleaseAsset(
        kind="easytier",
        tag="v2.7.2-nohash",
        name="easytier-linux-x86_64-v2.7.2.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et-x86.zip",
        size=len(x86_bytes),
        sha256=None,
        sha256sums_url=None,
    )
    with pytest.raises(ValueError, match="SHA256 checksum is required"):
        mgr.install_release(unverified_et)
    assert not (paths.runtimes_dir / "easytier" / "v2.7.2-nohash").exists()

    # 4. Fail-closed on SHA256 mismatch
    mismatch_et = ReleaseAsset(
        kind="easytier",
        tag="v2.7.2-badhash",
        name="easytier-linux-x86_64-v2.7.2.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et-x86.zip",
        size=len(x86_bytes),
        sha256="f" * 64,
    )
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        mgr.install_release(mismatch_et)
    assert not (paths.runtimes_dir / "easytier" / "v2.7.2-badhash").exists()

    # 5. Missing binaries inside archive fails closed and leaves no broken dir
    bad_zip_path = _write_zip(tmp_path / "empty_et.zip", [("easytier/readme.txt", b"no bins")])
    bad_zip_bytes = bad_zip_path.read_bytes()
    bad_zip_sha = hashlib.sha256(bad_zip_bytes).hexdigest()
    mgr_bad = RuntimeManager(
        paths,
        opener=lambda req, timeout=15.0: _FakeResponse(bad_zip_bytes, 200),
    )
    with pytest.raises(ValueError, match="missing required binaries"):
        mgr_bad.install_release(
            ReleaseAsset(
                kind="easytier",
                tag="v2.7.2-empty",
                name="easytier-linux-x86_64-v2.7.2.zip",
                download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/empty.zip",
                size=len(bad_zip_bytes),
                sha256=bad_zip_sha,
            )
        )
    assert not (paths.runtimes_dir / "easytier" / "v2.7.2-empty").exists()

    # 6. Legacy dxvk without SHA256 continues to work (backward compatibility)
    dxvk_tar = _write_tar(
        tmp_path / "dxvk-legacy.tar.gz",
        [(tarfile.TarInfo("dxvk-2.4/x64/d3d11.dll"), b"DXVK")],
    )
    dxvk_bytes = dxvk_tar.read_bytes()
    mgr_dxvk = RuntimeManager(
        paths,
        opener=lambda req, timeout=15.0: _FakeResponse(dxvk_bytes, 200),
    )
    dxvk_inst = mgr_dxvk.install_release(
        ReleaseAsset(
            kind="dxvk",
            tag="v2.4-legacy",
            name="dxvk-2.4.tar.gz",
            download_url="https://github.com/doitsujin/dxvk/releases/download/v2.4/dxvk.tar.gz",
            size=len(dxvk_bytes),
            sha256=None,
        )
    )
    assert (dxvk_inst / "x64" / "d3d11.dll").read_bytes() == b"DXVK"


def test_fetch_releases_skips_easytier_nightly_prerelease_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    monkeypatch.setattr("platform.machine", lambda: "x86_64")

    payload = json.dumps(
        [
            {
                "tag_name": "nightly",
                "prerelease": True,
                "draft": False,
                "published_at": "2026-02-01T00:00:00Z",
                "assets": [
                    {
                        "name": "easytier-linux-x86_64-nightly.zip",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/nightly/easytier-linux-x86_64-nightly.zip",
                        "size": 100,
                    }
                ],
            },
            {
                "tag_name": "v2.7.2",
                "prerelease": False,
                "draft": False,
                "published_at": "2026-01-15T00:00:00Z",
                "assets": [
                    {
                        "name": "easytier-linux-x86_64-v2.7.2.zip",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/easytier-linux-x86_64-v2.7.2.zip",
                        "size": 200,
                    }
                ],
            },
        ]
    ).encode("utf-8")

    mgr = RuntimeManager(paths, opener=lambda req, timeout=15.0: _FakeResponse(payload, 200))
    stable = mgr.fetch_releases("easytier", force_refresh=True)
    assert [a.tag for a in stable] == ["v2.7.2"]

    with_pre = mgr.fetch_releases("easytier", force_refresh=True, include_prereleases=True)
    assert [a.tag for a in with_pre] == ["nightly", "v2.7.2"]


def test_download_url_allowlist_redirect_guard_and_size_cap(tmp_path: Path) -> None:
    # Allowed GitHub URLs pass
    for good in (
        "https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et.zip",
        "https://api.github.com/repos/EasyTier/EasyTier/releases",
        "https://objects.githubusercontent.com/github-production-release-asset/123",
    ):
        assert _validate_download_url(good) == good

    # Disallowed schemes, hosts, userinfo, control/space chars fail closed
    for bad in (
        "http://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et.zip",
        "file:///etc/passwd",
        "https://evil.example/et.zip",
        "https://evilgithub.com/et.zip",
        "https://alice@github.com/et.zip",
        "https://github.com/et.zip\r\nX-Inject: 1",
        "https://github.com/et zip",
    ):
        with pytest.raises(ValueError):
            _validate_download_url(bad)

    # Redirect handler rejects https->http downgrade, file://, and non-GitHub hosts
    handler = _SafeGitHubRedirectHandler()
    orig_req = urllib.request.Request("https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et.zip")
    for bad_redir in (
        "http://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et.zip",
        "file:///etc/passwd",
        "https://evil.example/et.zip",
    ):
        with pytest.raises(ValueError):
            handler.redirect_request(orig_req, None, 302, "Found", {}, bad_redir)

    ok_req = handler.redirect_request(
        orig_req,
        None,
        302,
        "Found",
        {},
        "https://objects.githubusercontent.com/release-asset/et.zip",
    )
    assert ok_req is not None
    assert ok_req.full_url == "https://objects.githubusercontent.com/release-asset/et.zip"

    # install_release enforces URL validation and max_download_bytes
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    mgr = RuntimeManager(
        paths,
        opener=lambda req, timeout=15.0: _FakeResponse(b"A" * 2048, 200),
    )
    with pytest.raises(ValueError, match="allowlist|https"):
        mgr.install_release(
            ReleaseAsset(
                kind="dxvk",
                tag="v2.5-evil",
                name="dxvk.tar.gz",
                download_url="https://evil.example/dxvk.tar.gz",
                size=10,
            )
        )

    with pytest.raises(ValueError, match="maximum allowed size"):
        mgr.install_release(
            ReleaseAsset(
                kind="dxvk",
                tag="v2.5-huge",
                name="dxvk.tar.gz",
                download_url="https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk.tar.gz",
                size=0,
            ),
            max_download_bytes=512,
        )
    assert list(paths.cache_dir.glob(".dl-*")) == []


def test_easytier_symlink_bin_and_current_escape_rejected(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    outside = tmp_path / "outside_bins"
    outside.mkdir()
    for name in ("easytier-core", "easytier-cli"):
        f = outside / name
        f.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        f.chmod(0o755)

    # Case 1: bin/ inside runtime dir is a symlink pointing outside -> rejected
    et_dir = paths.runtimes_dir / "easytier" / "v2.7.2"
    et_dir.mkdir(parents=True)
    (et_dir / "bin").symlink_to(outside)
    assert _find_easytier_binaries(et_dir) is None

    mgr = RuntimeManager(paths)
    assert mgr.get_easytier_binaries() is None

    # Case 2: current symlink points outside runtimes/easytier -> get_active_dir returns None
    current_link = paths.runtimes_dir / "easytier" / "current"
    current_link.symlink_to(outside)
    assert mgr.get_active_dir("easytier") is None
    assert mgr.get_easytier_binaries() is None


def test_sha256sums_txt_matching_and_public_aliases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitrine.runners.manager import (
        SafeGitHubRedirectHandler,
        _is_runtime_in_use,
        _is_valid_sha256,
        _open_safe_url,
        _parse_sha256_digest,
        _SafeGitHubRedirectHandler,
        _validate_download_url,
        is_runtime_in_use,
        is_valid_sha256,
        open_safe_url,
        parse_sha256_digest,
        validate_download_url,
    )

    assert validate_download_url is _validate_download_url
    assert open_safe_url is _open_safe_url
    assert parse_sha256_digest is _parse_sha256_digest
    assert is_valid_sha256 is _is_valid_sha256
    assert is_runtime_in_use is _is_runtime_in_use
    assert SafeGitHubRedirectHandler is _SafeGitHubRedirectHandler

    # parse_sha256_digest supports both GitHub asset dicts and digest strings
    sample_hex = "a" * 64
    assert parse_sha256_digest({"digest": f"sha256:{sample_hex}"}) == sample_hex
    assert parse_sha256_digest(f"sha256:{sample_hex}") == sample_hex
    assert parse_sha256_digest(sample_hex) == sample_hex
    assert parse_sha256_digest("not-a-digest") is None

    # SHA256SUMS.txt (in addition to SHA256SUMS) is selected by fetch_releases
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    monkeypatch.setattr("platform.machine", lambda: "x86_64")

    payload = json.dumps(
        [
            {
                "tag_name": "v2.8.0",
                "assets": [
                    {
                        "name": "easytier-linux-x86_64-v2.8.0.zip",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/v2.8.0/et.zip",
                        "size": 100,
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/EasyTier/EasyTier/releases/download/v2.8.0/SHA256SUMS.txt",
                        "size": 80,
                    },
                ],
            }
        ]
    ).encode("utf-8")

    mgr = RuntimeManager(paths, opener=lambda req, timeout=15.0: _FakeResponse(payload, 200))
    releases = mgr.fetch_releases("easytier", force_refresh=True)
    assert len(releases) == 1
    assert releases[0].sha256sums_url == (
        "https://github.com/EasyTier/EasyTier/releases/download/v2.8.0/SHA256SUMS.txt"
    )


def test_extract_tar_safely_rejects_chained_relative_symlinks(tmp_path: Path) -> None:
    """Chained relative symlinks (sub/d -> .. + sub/e -> d/..) must be rejected in both orders."""
    d_sym = tarfile.TarInfo("sub/d")
    d_sym.type = tarfile.SYMTYPE
    d_sym.linkname = ".."

    e_sym = tarfile.TarInfo("sub/e")
    e_sym.type = tarfile.SYMTYPE
    e_sym.linkname = "d/.."

    # Forward order: sub/d -> .., then sub/e -> d/..
    tar_fwd = _write_tar(tmp_path / "chain_fwd.tar.gz", [(d_sym, None), (e_sym, None)])
    with pytest.raises(ValueError, match="Symlink"):
        extract_tar_safely(tar_fwd, tmp_path / "out_fwd")

    # Reverse order: sub/e -> d/.., then sub/d -> ..
    tar_rev = _write_tar(tmp_path / "chain_rev.tar.gz", [(e_sym, None), (d_sym, None)])
    with pytest.raises(ValueError, match="Symlink"):
        extract_tar_safely(tar_rev, tmp_path / "out_rev")
    assert not (tmp_path / "out_rev" / "sub" / "e").is_symlink()


def test_fetch_releases_enforces_json_size_cap_and_sha256_cross_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch_releases rejects oversized JSON; install_release cross-checks sha256 vs SHA256SUMS."""
    from vitrine.runners import manager as mgr_mod

    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    # 1. Oversized releases JSON raises ValueError
    monkeypatch.setattr(mgr_mod, "MAX_RELEASES_JSON_BYTES", 64)
    big_json = b"[" + b" " * 128 + b"]"
    mgr_big = RuntimeManager(paths, opener=lambda req, timeout=15.0: _FakeResponse(big_json, 200))
    with pytest.raises(ValueError, match="exceeds maximum allowed size"):
        mgr_big.fetch_releases("dxvk", force_refresh=True)

    # 2. Both asset.sha256 and asset.sha256sums_url set with conflicting hashes -> ValueError
    archive_bytes = b"dummy-payload"
    good_sha = hashlib.sha256(archive_bytes).hexdigest()
    bad_sha = "f" * 64
    sums_body = f"{bad_sha}  easytier-linux-x86_64-v2.9.0.zip\n".encode()
    downloaded_archive = False

    def _conflict_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        nonlocal downloaded_archive
        if req.full_url.endswith("SHA256SUMS"):
            return _FakeResponse(sums_body, 200)
        downloaded_archive = True
        return _FakeResponse(archive_bytes, 200)

    mgr_conflict = RuntimeManager(paths, opener=_conflict_opener)
    conflict_asset = ReleaseAsset(
        kind="easytier",
        tag="v2.9.0",
        name="easytier-linux-x86_64-v2.9.0.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.9.0/easytier-linux-x86_64-v2.9.0.zip",
        size=len(archive_bytes),
        sha256=good_sha,
        sha256sums_url="https://github.com/EasyTier/EasyTier/releases/download/v2.9.0/SHA256SUMS",
    )
    with pytest.raises(ValueError, match="SHA256 mismatch between release digest"):
        mgr_conflict.install_release(conflict_asset)
    assert downloaded_archive is False
