"""Runner tests: discovery, WineRunner launch specs, RuntimeManager, and safe tar extraction."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import threading
import urllib.error
from pathlib import Path
from typing import Any, Self

import pytest

from vitrine.core.config import GameEntry
from vitrine.core.paths import resolve_paths
from vitrine.runners.base import RunnerInfo, RunnerRegistry
from vitrine.runners.manager import ReleaseAsset, RuntimeManager, extract_tar_safely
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
                        "browser_download_url": "https://example.invalid/dxvk-2.5.tar.gz",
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
        download_url="https://example.invalid/dxvk-2.5.tar.gz",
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
