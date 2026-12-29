"""Tests for automatic Vitrine & runtime updater, rollback, and security negative controls."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import stat
import sys
import tarfile
import urllib.error
import zipfile
from pathlib import Path
from typing import Any, Self

import pytest

from vitrine.cli import main as cli_main
from vitrine.core.paths import AppPaths, resolve_paths
from vitrine.core.updater import (
    AppUpdateInfo,
    RuntimeUpdateInfo,
    UpdateError,
    UpdateManager,
    UpdateReport,
    build_restart_argv,
    detect_distro_package_type,
    detect_install_mode,
    is_newer_version,
    parse_version,
)
from vitrine.runners.manager import ReleaseAsset, RuntimeManager

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _build_portable_tarball(
    dest: Path,
    *,
    version: str = "0.2.0",
    init_code: str | None = None,
    extra_files: dict[str, bytes] | None = None,
    wrapper_code: bytes | None = None,
    extra_members: list[tuple[tarfile.TarInfo, bytes | None]] | None = None,
) -> bytes:
    prefix = f"vitrine-{version}"
    init_src = (
        init_code
        if init_code is not None
        else f'"""Vitrine."""\n__version__ = "{version}"\n'
    ).encode("utf-8")
    wrapper_src = (
        wrapper_code
        if wrapper_code is not None
        else b"#!/usr/bin/python3\nprint('vitrine wrapper v2')\n"
    )
    members: list[tuple[tarfile.TarInfo, bytes | None]] = []

    def _add_file(rel: str, data: bytes, mode: int = 0o644) -> None:
        ti = tarfile.TarInfo(f"{prefix}/{rel}")
        ti.mode = mode
        ti.size = len(data)
        members.append((ti, data))

    _add_file("src/vitrine/__init__.py", init_src)
    _add_file("src/vitrine/cli.py", b"def main():\n    return 0\n")
    _add_file("packaging/vitrine-wrapper.py", wrapper_src, mode=0o755)
    _add_file(
        "data/applications/io.github._0xcodsnet.Vitrine.desktop",
        b"[Desktop Entry]\nName=Vitrine\n",
    )
    _add_file(
        "data/icons/hicolor/scalable/apps/io.github._0xcodsnet.Vitrine.svg",
        b"<svg></svg>\n",
    )
    _add_file(
        "data/metainfo/io.github._0xcodsnet.Vitrine.metainfo.xml",
        b"<component></component>\n",
    )

    if extra_files:
        for rel, data in extra_files.items():
            _add_file(rel, data)
    if extra_members:
        members.extend(extra_members)

    with tarfile.open(dest, "w:gz") as tf:
        for ti, data in members:
            if data is not None:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            else:
                tf.addfile(ti)

    return dest.read_bytes()


def _setup_user_install_env(tmp_path: Path) -> tuple[AppPaths, Path, Path, Path]:
    data_home = tmp_path / "xdg-data"
    bin_dir = tmp_path / "local-bin"
    bin_dir.mkdir(parents=True)

    app_pkg = data_home / "vitrine" / "app" / "vitrine"
    app_pkg.mkdir(parents=True)
    pkg_file = app_pkg / "__init__.py"
    pkg_file.write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (app_pkg / "old_marker.py").write_text("OLD = True\n", encoding="utf-8")

    wrapper = bin_dir / "vitrine"
    wrapper.write_text("#!/usr/bin/python3\nprint('old wrapper')\n", encoding="utf-8")
    os.chmod(wrapper, 0o755)

    paths = resolve_paths(tmp_path / "portable-root")
    paths.ensure_dirs()
    paths.games_config.write_text('{"version": 1, "games": {"keep": true}}\n', encoding="utf-8")
    (paths.prefixes_dir / "game1").mkdir(parents=True)
    (paths.prefixes_dir / "game1" / "save.dat").write_bytes(b"SAVEDATA")
    (paths.runtimes_dir / "dxvk" / "v2.5").mkdir(parents=True)
    return paths, data_home, bin_dir, pkg_file


# ---------------------------------------------------------------------------
# SemVer Parsing & Anti-Downgrade (m-_downgrade_prerelease)
# ---------------------------------------------------------------------------


def test_parse_version_and_anti_downgrade_negative_controls() -> None:
    assert parse_version("0.1.0") == ((0, 1, 0), False, "")
    assert parse_version("v1.2.3") == ((1, 2, 3), False, "")
    assert parse_version("V2.0.1+build.42") == ((2, 0, 1), False, "")
    assert parse_version("v1.0.0-rc.1+abc") == ((1, 0, 0), True, "rc.1")
    assert parse_version("1.2") == ((1, 2), False, "")

    for bad in (
        "",
        "   ",
        "v",
        "vv1.0.0",
        "abc",
        "1",
        "1.2.3\n",
        "1.2.3\x00",
        "1.2.3 ",
        "1.2.-alpha",
        "1.2.3-",
        "1.2.3+",
        "-1.0.0",
        "1..2",
    ):
        with pytest.raises(ValueError):
            parse_version(bad)

    # Positive upgrades
    assert is_newer_version("v0.2.0", "0.1.0") is True
    assert is_newer_version("0.1.1", "0.1.0") is True
    assert is_newer_version("1.0.0", "0.9.9") is True
    assert is_newer_version("1.2.1", "1.2") is True
    assert is_newer_version("1.0.0", "1.0.0-rc.1") is True

    # m-_downgrade_prerelease: downgrades, equal, and prereleases blocked
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("1.2.0", "1.2") is False
    assert is_newer_version("0.0.9", "0.1.0") is False
    assert is_newer_version("0.1.0", "0.2.0") is False
    assert is_newer_version("v0.2.0-rc.1", "0.1.0") is False
    assert is_newer_version("v0.2.0-alpha", "0.1.0") is False

    # Explicit prerelease opt-in
    assert is_newer_version("v0.2.0-rc.1", "0.1.0", allow_prerelease=True) is True
    assert is_newer_version("v0.2.0-rc.2", "0.2.0-rc.1", allow_prerelease=True) is True
    assert is_newer_version("v0.2.0-rc.1", "0.2.0-rc.2", allow_prerelease=True) is False


# ---------------------------------------------------------------------------
# Install Mode Detection, Distro Package Type, and Restart Argv
# ---------------------------------------------------------------------------


def test_detect_install_mode_all_variants(tmp_path: Path) -> None:
    # 1. dev_checkout (pyproject.toml / .git two levels above pkg_dir)
    repo = tmp_path / "repo"
    dev_pkg = repo / "src" / "vitrine"
    dev_pkg.mkdir(parents=True)
    (repo / "pyproject.toml").write_text("[project]\nname='vitrine'\n", encoding="utf-8")
    (dev_pkg / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    assert detect_install_mode(dev_pkg / "__init__.py", data_home=tmp_path / "data") == "dev_checkout"

    # 2. user_install
    data_home = tmp_path / "xdg-data"
    user_pkg = data_home / "vitrine" / "app" / "vitrine"
    user_pkg.mkdir(parents=True)
    (user_pkg / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    assert detect_install_mode(user_pkg / "__init__.py", data_home=data_home) == "user_install"

    # 3. pip_venv
    venv_pkg = tmp_path / "venv" / "lib" / "python3.12" / "site-packages" / "vitrine"
    venv_pkg.mkdir(parents=True)
    (venv_pkg / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    assert detect_install_mode(venv_pkg / "__init__.py", data_home=data_home) == "pip_venv"

    # 4. system_package (/usr/... or non-writable parent)
    assert detect_install_mode(Path("/usr/share/vitrine/vitrine/__init__.py"), data_home=data_home) == "system_package"
    ro_parent = tmp_path / "readonly" / "vitrine"
    ro_parent.mkdir(parents=True)
    (ro_parent / "__init__.py").write_text("__version__ = '0.1.0'\n", encoding="utf-8")
    os.chmod(ro_parent.parent, 0o555)
    try:
        assert detect_install_mode(ro_parent / "__init__.py", data_home=data_home) == "system_package"
    finally:
        os.chmod(ro_parent.parent, 0o755)


def test_detect_distro_package_type(tmp_path: Path) -> None:
    os_rel = tmp_path / "os-release"

    os_rel.write_text('ID=ubuntu\nID_LIKE=debian\n', encoding="utf-8")
    assert detect_distro_package_type(os_rel) == (".deb", "sudo apt install")

    os_rel.write_text('ID=fedora\n', encoding="utf-8")
    assert detect_distro_package_type(os_rel) == (".rpm", "sudo dnf install")

    os_rel.write_text('ID="opensuse-tumbleweed"\nID_LIKE="opensuse suse"\n', encoding="utf-8")
    assert detect_distro_package_type(os_rel) == (".rpm", "sudo zypper install")

    os_rel.write_text('ID=cachyos\nID_LIKE=arch\n', encoding="utf-8")
    assert detect_distro_package_type(os_rel) == (".pkg.tar.zst", "sudo pacman -U")

    os_rel.write_text('ID=alpine\n', encoding="utf-8")
    assert detect_distro_package_type(os_rel) is None
    assert detect_distro_package_type(tmp_path / "missing-os-release") is None


def test_build_restart_argv_symlink_guard_and_portable_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "vitrine"
    launcher.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(launcher, 0o755)

    xdg_paths = AppPaths(
        root=None,
        config_dir=tmp_path / "cfg",
        data_dir=tmp_path / "data",
        state_dir=tmp_path / "state",
        cache_dir=tmp_path / "cache",
    )
    exe, argv = build_restart_argv(xdg_paths, bin_dir=bin_dir)
    assert exe == str(launcher)
    assert argv == [str(launcher)]

    portable_paths = resolve_paths(tmp_path / "portable")
    exe_p, argv_p = build_restart_argv(portable_paths, bin_dir=bin_dir)
    assert exe_p == str(launcher)
    assert argv_p == [str(launcher), "--root", str(portable_paths.root)]

    # Symlinked ~/.local/bin/vitrine must NOT be trusted -> fallback to which / python -m
    evil = tmp_path / "evil.sh"
    evil.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(evil, 0o755)
    launcher.unlink()
    launcher.symlink_to(evil)

    monkeypatch.setattr("vitrine.core.updater.shutil.which", lambda name: None)
    exe_fb, argv_fb = build_restart_argv(portable_paths, bin_dir=bin_dir)
    assert exe_fb == sys.executable
    assert argv_fb == [sys.executable, "-m", "vitrine", "--root", str(portable_paths.root)]


# ---------------------------------------------------------------------------
# check_updates: ETag 304, Throttle Cache, Draft/Prerelease Skip, Errors
# ---------------------------------------------------------------------------


def test_check_updates_etag_throttle_draft_and_error_resilience(tmp_path: Path) -> None:
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)
    sha = "a" * 64
    release_payload = {
        "tag_name": "v0.2.0",
        "draft": False,
        "prerelease": False,
        "html_url": "https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        "body": "Release notes",
        "assets": [
            {
                "name": "vitrine-0.2.0-linux-portable.tar.gz",
                "browser_download_url": "https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
                "size": 1024,
                "digest": f"sha256:{sha}",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/SHA256SUMS.txt",
                "size": 128,
            },
        ],
    }

    calls: list[dict[str, str]] = []
    mode_state = {"behavior": "ok"}

    def fake_opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        calls.append({"url": req.full_url, "if_none_match": req.headers.get("If-none-match", "")})
        if mode_state["behavior"] == "304":
            raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {}, None)
        if mode_state["behavior"] == "error":
            raise urllib.error.URLError("offline")
        if mode_state["behavior"] == "prerelease":
            pre = dict(release_payload, prerelease=True)
            return _FakeResponse(json.dumps(pre).encode("utf-8"), 200)
        return _FakeResponse(
            json.dumps(release_payload).encode("utf-8"),
            200,
            {"ETag": '"etag-v020"'},
        )

    mgr = UpdateManager(
        paths,
        opener=fake_opener,
        check_interval=3600,
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )

    # 1. First check hits GitHub API and caches release + ETag
    r1 = mgr.check_updates(include_runtimes=False, current_version="0.1.0")
    assert r1.from_cache is False
    assert r1.error == ""
    assert r1.app is not None
    assert r1.app.latest_version == "0.2.0"
    assert r1.app.sha256 == sha
    assert r1.app.sha256sums_url is not None
    assert len(calls) == 1

    # 2. Second check within check_interval serves cache with ZERO HTTP calls
    r2 = mgr.check_updates(include_runtimes=False, current_version="0.1.0")
    assert r2.from_cache is True
    assert r2.app is not None
    assert r2.app.latest_version == "0.2.0"
    assert len(calls) == 1

    # 3. force=True sends If-None-Match and reuses cached release on HTTP 304
    mode_state["behavior"] = "304"
    r3 = mgr.check_updates(force=True, include_runtimes=False, current_version="0.1.0")
    assert r3.from_cache is True
    assert r3.error == ""
    assert r3.app is not None
    assert r3.app.latest_version == "0.2.0"
    assert len(calls) == 2
    assert calls[-1]["if_none_match"] == '"etag-v020"'

    # 4. Network error never raises; returns cached app with error message
    mode_state["behavior"] = "error"
    r4 = mgr.check_updates(force=True, include_runtimes=False, current_version="0.1.0")
    assert r4.app is not None
    assert "offline" in r4.error

    # 5. Prerelease skipped
    mode_state["behavior"] = "prerelease"
    r5 = mgr.check_updates(force=True, include_runtimes=False, current_version="0.1.0")
    assert r5.app is None


# ---------------------------------------------------------------------------
# apply_app_update: E2E Success + Negative Controls (SHA, Symlink, Rollback, Lock)
# ---------------------------------------------------------------------------


def test_apply_app_update_e2e_and_mode_guards(tmp_path: Path) -> None:
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)
    tar_bytes = _build_portable_tarball(tmp_path / "v0.2.0.tar.gz", version="0.2.0")
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    sums_body = f"{tar_sha}  vitrine-0.2.0-linux-portable.tar.gz\n".encode()

    def fake_opener(req: Any, timeout: float = 120.0) -> _FakeResponse:
        if req.full_url.endswith("SHA256SUMS.txt"):
            return _FakeResponse(sums_body, 200)
        return _FakeResponse(tar_bytes, 200, {"Content-Length": str(len(tar_bytes))})

    info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
        asset_name="vitrine-0.2.0-linux-portable.tar.gz",
        size=len(tar_bytes),
        sha256=tar_sha,
        sha256sums_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/SHA256SUMS.txt",
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="New release",
        install_mode="user_install",
    )

    progress_events: list[tuple[int, int]] = []
    mgr = UpdateManager(
        paths,
        opener=fake_opener,
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    live_pkg = mgr.apply_app_update(
        info,
        progress_cb=lambda d, t: progress_events.append((d, t)),
        current_version="0.1.0",
    )

    assert live_pkg == (data_home / "vitrine" / "app" / "vitrine").resolve()
    assert '__version__ = "0.2.0"' in (live_pkg / "__init__.py").read_text(encoding="utf-8")
    assert not (live_pkg / "old_marker.py").exists()
    assert "vitrine wrapper v2" in (bin_dir / "vitrine").read_text(encoding="utf-8")
    assert stat.S_IMODE(os.lstat(bin_dir / "vitrine").st_mode) == 0o755
    assert (data_home / "applications" / "io.github._0xcodsnet.Vitrine.desktop").is_file()
    assert progress_events and progress_events[-1][0] == len(tar_bytes)

    # User data untouched
    assert json.loads(paths.games_config.read_text(encoding="utf-8"))["games"] == {"keep": True}
    assert (paths.prefixes_dir / "game1" / "save.dat").read_bytes() == b"SAVEDATA"
    assert (paths.runtimes_dir / "dxvk" / "v2.5").is_dir()

    # Refusal for system_package and dev_checkout
    sys_info = AppUpdateInfo(**{**info.__dict__, "install_mode": "system_package"})
    with pytest.raises(UpdateError, match="user_install"):
        mgr.apply_app_update(sys_info, current_version="0.1.0")

    dev_mgr = UpdateManager(
        paths,
        opener=fake_opener,
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=Path(__file__).resolve().parents[1] / "src" / "vitrine" / "__init__.py",
    )
    with pytest.raises(UpdateError, match="user_install"):
        dev_mgr.apply_app_update(info, current_version="0.1.0")


def test_apply_app_update_sha_mismatch_negative_controls(tmp_path: Path) -> None:
    """m-_sha_mismatch: missing hash, invalid hash, digest/sums conflict, corrupt archive -> 0 disk changes."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)
    tar_bytes = _build_portable_tarball(tmp_path / "v0.2.0.tar.gz", version="0.2.0")
    tar_sha = hashlib.sha256(tar_bytes).hexdigest()
    other_sha = "b" * 64

    def _make_info(sha256: str | None, sums_url: str | None) -> AppUpdateInfo:
        return AppUpdateInfo(
            current_version="0.1.0",
            latest_version="0.2.0",
            tag="v0.2.0",
            download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
            asset_name="vitrine-0.2.0-linux-portable.tar.gz",
            size=len(tar_bytes),
            sha256=sha256,
            sha256sums_url=sums_url,
            release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
            release_notes="",
            install_mode="user_install",
        )

    sums_state = {"body": f"{other_sha}  vitrine-0.2.0-linux-portable.tar.gz\n".encode(), "dl": tar_bytes}

    def fake_opener(req: Any, timeout: float = 120.0) -> _FakeResponse:
        if req.full_url.endswith("SHA256SUMS.txt"):
            return _FakeResponse(sums_state["body"], 200)
        return _FakeResponse(sums_state["dl"], 200)

    mgr = UpdateManager(paths, opener=fake_opener, data_home=data_home, bin_dir=bin_dir, pkg_file=pkg_file)

    # 1. No sha256 and no sha256sums_url -> ValueError
    with pytest.raises(ValueError, match="SHA-256"):
        mgr.apply_app_update(_make_info(None, None), current_version="0.1.0")

    # 2. Invalid sha256 format -> ValueError
    with pytest.raises(ValueError, match="Invalid SHA-256"):
        mgr.apply_app_update(_make_info("not-a-hex-hash", None), current_version="0.1.0")

    # 3. Conflict between digest and SHA256SUMS.txt -> ValueError
    with pytest.raises(ValueError, match="mismatch"):
        mgr.apply_app_update(
            _make_info(tar_sha, "https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/SHA256SUMS.txt"),
            current_version="0.1.0",
        )

    # 4. SHA256SUMS.txt present but missing asset entry -> ValueError
    sums_state["body"] = f"{tar_sha}  unrelated-file.tar.gz\n".encode()
    with pytest.raises(ValueError, match="SHA256SUMS"):
        mgr.apply_app_update(
            _make_info(tar_sha, "https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/SHA256SUMS.txt"),
            current_version="0.1.0",
        )

    # 5. Downloaded payload tampered (checksum mismatch) -> ValueError
    sums_state["dl"] = tar_bytes + b"CORRUPTED"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mgr.apply_app_update(_make_info(tar_sha, None), current_version="0.1.0")

    # Zero disk changes verified
    assert '__version__ = "0.1.0"' in pkg_file.read_text(encoding="utf-8")
    assert (pkg_file.parent / "old_marker.py").is_file()
    assert "old wrapper" in (bin_dir / "vitrine").read_text(encoding="utf-8")


def test_apply_app_update_tar_symlink_slip_negative_controls(tmp_path: Path) -> None:
    """m-_tar_symlink_slip: ../ traversal, intra-pkg symlink, and symlinked launcher rejected."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)

    # Case 1: ../ path traversal in tarball
    ti_trav = tarfile.TarInfo("../pwned.txt")
    tar_trav = _build_portable_tarball(
        tmp_path / "trav.tar.gz",
        version="0.2.0",
        extra_members=[(ti_trav, b"evil")],
    )
    sha_trav = hashlib.sha256(tar_trav).hexdigest()
    mgr1 = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(tar_trav, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    with pytest.raises(ValueError, match="traversal"):
        mgr1.apply_app_update(
            AppUpdateInfo(
                current_version="0.1.0",
                latest_version="0.2.0",
                tag="v0.2.0",
                download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/trav.tar.gz",
                asset_name="trav.tar.gz",
                size=len(tar_trav),
                sha256=sha_trav,
                sha256sums_url=None,
                release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
                release_notes="",
                install_mode="user_install",
            ),
            current_version="0.1.0",
        )

    # Case 2: Intra-archive symlink inside src/vitrine
    ti_sym = tarfile.TarInfo("vitrine-0.2.0/src/vitrine/sneaky.py")
    ti_sym.type = tarfile.SYMTYPE
    ti_sym.linkname = "__init__.py"
    tar_sym = _build_portable_tarball(
        tmp_path / "sym.tar.gz",
        version="0.2.0",
        extra_members=[(ti_sym, None)],
    )
    sha_sym = hashlib.sha256(tar_sym).hexdigest()
    mgr2 = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(tar_sym, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    with pytest.raises(ValueError, match="Symlink"):
        mgr2.apply_app_update(
            AppUpdateInfo(
                current_version="0.1.0",
                latest_version="0.2.0",
                tag="v0.2.0",
                download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/sym.tar.gz",
                asset_name="sym.tar.gz",
                size=len(tar_sym),
                sha256=sha_sym,
                sha256sums_url=None,
                release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
                release_notes="",
                install_mode="user_install",
            ),
            current_version="0.1.0",
        )

    # Case 3: Symlink at ~/.local/bin/vitrine rejected before any modification
    victim = tmp_path / "victim_file"
    victim.write_text("DO NOT OVERWRITE", encoding="utf-8")
    (bin_dir / "vitrine").unlink()
    (bin_dir / "vitrine").symlink_to(victim)
    good_tar = _build_portable_tarball(tmp_path / "good.tar.gz", version="0.2.0")
    good_sha = hashlib.sha256(good_tar).hexdigest()
    mgr3 = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(good_tar, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    with pytest.raises(ValueError, match="symlink"):
        mgr3.apply_app_update(
            AppUpdateInfo(
                current_version="0.1.0",
                latest_version="0.2.0",
                tag="v0.2.0",
                download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/good.tar.gz",
                asset_name="good.tar.gz",
                size=len(good_tar),
                sha256=good_sha,
                sha256sums_url=None,
                release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
                release_notes="",
                install_mode="user_install",
            ),
            current_version="0.1.0",
        )
    assert victim.read_text(encoding="utf-8") == "DO NOT OVERWRITE"
    assert '__version__ = "0.1.0"' in pkg_file.read_text(encoding="utf-8")


def test_apply_app_update_ast_version_and_wrapper_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-_corrupt_rollback: broken syntax, forged __version__, and mid-swap wrapper failure."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)

    def _run_with_tar(tar_bytes: bytes, mgr: UpdateManager) -> None:
        sha = hashlib.sha256(tar_bytes).hexdigest()
        info = AppUpdateInfo(
            current_version="0.1.0",
            latest_version="0.2.0",
            tag="v0.2.0",
            download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/pkg.tar.gz",
            asset_name="pkg.tar.gz",
            size=len(tar_bytes),
            sha256=sha,
            sha256sums_url=None,
            release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
            release_notes="",
            install_mode="user_install",
        )
        mgr.apply_app_update(info, current_version="0.1.0")

    # 1. SyntaxError inside staged .py rejected via AST before swap
    bad_syntax = _build_portable_tarball(
        tmp_path / "syntax.tar.gz",
        version="0.2.0",
        extra_files={"src/vitrine/broken.py": b"def broken(:\n    pass\n"},
    )
    mgr_syn = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(bad_syntax, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    with pytest.raises(ValueError, match="Syntax"):
        _run_with_tar(bad_syntax, mgr_syn)
    assert (pkg_file.parent / "old_marker.py").is_file()

    # 2. Forged __version__ inside staged __init__.py rejected
    forged_ver = _build_portable_tarball(
        tmp_path / "forged.tar.gz",
        version="0.2.0",
        init_code='__version__ = "0.1.0"\n',
    )
    mgr_ver = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(forged_ver, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    with pytest.raises(ValueError, match="__version__"):
        _run_with_tar(forged_ver, mgr_ver)
    assert (pkg_file.parent / "old_marker.py").is_file()

    # 3. Failure while installing wrapper -> full atomic rollback of app/vitrine and wrapper
    good_tar = _build_portable_tarball(tmp_path / "rollback.tar.gz", version="0.2.0")
    mgr_rb = UpdateManager(
        paths,
        opener=lambda req, timeout=120.0: _FakeResponse(good_tar, 200),
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )
    monkeypatch.setattr(
        mgr_rb,
        "_install_wrapper",
        lambda _src, _dst: (_ for _ in ()).throw(OSError("simulated ENOSPC on wrapper")),
    )
    with pytest.raises(UpdateError, match="rolled back"):
        _run_with_tar(good_tar, mgr_rb)

    # Original v0.1.0 package, wrapper, and user data must be 100% restored/intact
    assert '__version__ = "0.1.0"' in pkg_file.read_text(encoding="utf-8")
    assert (pkg_file.parent / "old_marker.py").is_file()
    assert "old wrapper" in (bin_dir / "vitrine").read_text(encoding="utf-8")
    assert json.loads(paths.games_config.read_text(encoding="utf-8"))["games"] == {"keep": True}
    assert (paths.prefixes_dir / "game1" / "save.dat").read_bytes() == b"SAVEDATA"
    assert (paths.runtimes_dir / "dxvk" / "v2.5").is_dir()


def test_apply_app_update_concurrent_flock_blocked(tmp_path: Path) -> None:
    """m-_concurrent_lock: active flock raises UpdateError immediately."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)
    lock_file = paths.cache_dir / "update.lock"
    mgr = UpdateManager(paths, data_home=data_home, bin_dir=bin_dir, pkg_file=pkg_file)

    info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/pkg.tar.gz",
        asset_name="pkg.tar.gz",
        size=10,
        sha256="a" * 64,
        sha256sums_url=None,
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="user_install",
    )

    with open(lock_file, "a+", encoding="utf-8") as held_fh:
        fcntl.flock(held_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(UpdateError, match="already in progress"):
                mgr.apply_app_update(info, current_version="0.1.0")
        finally:
            fcntl.flock(held_fh.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# Runtime Updates (m-_busy_defer), Auto-Setup, and System Package Download
# ---------------------------------------------------------------------------


def test_apply_runtime_updates_busy_defer_and_safe_upgrade(tmp_path: Path) -> None:
    """m-_busy_defer: active game or active LAN defers update; idle updates without deleting old."""
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    # Pre-install old dxvk and easytier
    (paths.runtimes_dir / "dxvk" / "v2.4").mkdir(parents=True)
    (paths.runtimes_dir / "dxvk" / "v2.4" / "d3d9.dll").write_bytes(b"OLD")
    (paths.runtimes_dir / "easytier" / "v2.6.0").mkdir(parents=True)
    (paths.runtimes_dir / "easytier" / "v2.6.0" / "easytier-core").write_bytes(b"OLD")
    (paths.runtimes_dir / "easytier" / "v2.6.0" / "easytier-cli").write_bytes(b"OLD")

    # Prepare new dxvk tar and easytier zip
    dxvk_tar_path = tmp_path / "dxvk-2.5.tar.gz"
    with tarfile.open(dxvk_tar_path, "w:gz") as tf:
        ti = tarfile.TarInfo("dxvk-2.5/x64/d3d9.dll")
        ti.size = 3
        tf.addfile(ti, io.BytesIO(b"NEW"))
    dxvk_bytes = dxvk_tar_path.read_bytes()
    dxvk_sha = hashlib.sha256(dxvk_bytes).hexdigest()

    et_zip_path = tmp_path / "easytier-linux-x86_64-v2.7.2.zip"
    with zipfile.ZipFile(et_zip_path, "w") as zf:
        zf.writestr("easytier/easytier-core", b"NEWCORE")
        zf.writestr("easytier/easytier-cli", b"NEWCLI")
    et_bytes = et_zip_path.read_bytes()
    et_sha = hashlib.sha256(et_bytes).hexdigest()

    def fake_opener(req: Any, timeout: float = 120.0) -> _FakeResponse:
        if req.full_url.endswith(".zip"):
            return _FakeResponse(et_bytes, 200)
        return _FakeResponse(dxvk_bytes, 200)

    rt_mgr = RuntimeManager(paths, opener=fake_opener)
    upd_mgr = UpdateManager(paths, rt_mgr, opener=fake_opener)

    report = UpdateReport(
        app=None,
        runtimes=[
            RuntimeUpdateInfo(
                kind="dxvk",
                installed_tag="v2.4",
                latest_asset=ReleaseAsset(
                    kind="dxvk",
                    tag="v2.5",
                    name="dxvk-2.5.tar.gz",
                    download_url="https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz",
                    size=len(dxvk_bytes),
                    sha256=dxvk_sha,
                ),
                is_update=True,
            ),
            RuntimeUpdateInfo(
                kind="easytier",
                installed_tag="v2.6.0",
                latest_asset=ReleaseAsset(
                    kind="easytier",
                    tag="v2.7.2",
                    name="easytier-linux-x86_64-v2.7.2.zip",
                    download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.7.2/et.zip",
                    size=len(et_bytes),
                    sha256=et_sha,
                ),
                is_update=True,
            ),
        ],
        install_mode="user_install",
        checked_at=100.0,
        from_cache=False,
    )

    # 1. Busy game defers all runtimes
    res_busy = upd_mgr.apply_runtime_updates(report, is_busy_cb=lambda: True)
    assert res_busy.updated == []
    assert res_busy.deferred == ["dxvk", "easytier"]
    assert res_busy.failed == {}
    assert res_busy.easytier_needs_cap_refresh is False
    assert rt_mgr.list_installed("dxvk") == ["v2.4"]

    # 2. Active LAN defers easytier while allowing dxvk to update
    res_lan = upd_mgr.apply_runtime_updates(
        report,
        is_busy_cb=lambda: False,
        is_lan_active_cb=lambda: True,
    )
    assert res_lan.updated == ["dxvk"]
    assert res_lan.deferred == ["easytier"]
    assert res_lan.easytier_needs_cap_refresh is False
    assert set(rt_mgr.list_installed("dxvk")) == {"v2.4", "v2.5"}  # old preserved!

    # 3. Idle LAN allows easytier update and sets easytier_needs_cap_refresh=True
    res_et = upd_mgr.apply_runtime_updates(
        UpdateReport(
            app=None,
            runtimes=[report.runtimes[1]],
            install_mode="user_install",
            checked_at=100.0,
            from_cache=False,
        ),
        is_busy_cb=lambda: False,
        is_lan_active_cb=lambda: False,
    )
    assert res_et.updated == ["easytier"]
    assert res_et.deferred == []
    assert res_et.easytier_needs_cap_refresh is True
    assert set(rt_mgr.list_installed("easytier")) == {"v2.6.0", "v2.7.2"}


def test_auto_setup_gaming_runtimes_and_idempotency(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    def _make_tar(name: str, inner_path: str, payload: bytes) -> tuple[bytes, str]:
        p = tmp_path / name
        with tarfile.open(p, "w:gz") as tf:
            ti = tarfile.TarInfo(inner_path)
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        b = p.read_bytes()
        return b, hashlib.sha256(b).hexdigest()

    wine_b, wine_sha = _make_tar("wine.tar.gz", "wine-10/bin/wine", b"WINE")
    dxvk_b, dxvk_sha = _make_tar("dxvk.tar.gz", "dxvk-2.5/x64/d3d9.dll", b"DXVK")

    wine_json = json.dumps(
        [
            {
                "tag_name": "wine-10.0",
                "assets": [
                    {
                        "name": "wine-10.0-staging-tkg-amd64-wow64.tar.xz",
                        "browser_download_url": "https://github.com/Kron4ek/Wine-Builds/releases/download/wine-10.0/wine.tar.gz",
                        "size": len(wine_b),
                        "digest": f"sha256:{wine_sha}",
                    }
                ],
            }
        ]
    ).encode("utf-8")
    dxvk_json = json.dumps(
        [
            {
                "tag_name": "v2.5",
                "assets": [
                    {
                        "name": "dxvk-2.5.tar.gz",
                        "browser_download_url": "https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk.tar.gz",
                        "size": len(dxvk_b),
                        "digest": f"sha256:{dxvk_sha}",
                    }
                ],
            }
        ]
    ).encode("utf-8")

    def fake_opener(req: Any, timeout: float = 120.0) -> _FakeResponse:
        url = req.full_url
        if "api.github.com" in url and "Kron4ek/Wine-Builds/releases" in url:
            return _FakeResponse(wine_json, 200)
        if "api.github.com" in url and "doitsujin/dxvk/releases" in url:
            return _FakeResponse(dxvk_json, 200)
        if url.endswith("wine.tar.gz"):
            return _FakeResponse(wine_b, 200)
        if url.endswith("dxvk.tar.gz"):
            return _FakeResponse(dxvk_b, 200)
        raise AssertionError(f"Unexpected URL: {url}")

    rt_mgr = RuntimeManager(paths, opener=fake_opener)
    upd_mgr = UpdateManager(paths, rt_mgr, opener=fake_opener)

    steps: list[tuple[int, int, str, int, int]] = []
    installed = upd_mgr.auto_setup_gaming_runtimes(
        progress_cb=lambda s, tot, k, d, sz: steps.append((s, tot, k, d, sz))
    )
    assert [a.kind for a in installed] == ["wine", "dxvk"]
    assert rt_mgr.list_installed("wine") == ["wine-10.0"]
    assert rt_mgr.list_installed("dxvk") == ["v2.5"]
    assert any(s == 1 and tot == 2 and k == "wine" for s, tot, k, _, _ in steps)
    assert any(s == 2 and tot == 2 and k == "dxvk" for s, tot, k, _, _ in steps)

    # Idempotent second call installs nothing
    assert upd_mgr.auto_setup_gaming_runtimes() == []


def test_download_system_package_sha256_verified(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    deb_bytes = b"!<arch>\ndebian-binary"
    deb_sha = hashlib.sha256(deb_bytes).hexdigest()
    sums_txt = f"{deb_sha}  vitrine_0.2.0_all.deb\n".encode()

    def fake_opener(req: Any, timeout: float = 120.0) -> _FakeResponse:
        if req.full_url.endswith("SHA256SUMS.txt"):
            return _FakeResponse(sums_txt, 200)
        return _FakeResponse(deb_bytes, 200)

    upd_mgr = UpdateManager(paths, opener=fake_opener)
    info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
        asset_name="vitrine-0.2.0-linux-portable.tar.gz",
        size=100,
        sha256=None,
        sha256sums_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/SHA256SUMS.txt",
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="system_package",
        package_asset_name="vitrine_0.2.0_all.deb",
        package_download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine_0.2.0_all.deb",
        package_sha256=deb_sha,
        package_install_cmd="sudo apt install",
    )

    dest, cmd = upd_mgr.download_system_package(info)
    assert dest == paths.cache_dir / "updates" / "vitrine_0.2.0_all.deb"
    assert dest.read_bytes() == deb_bytes
    assert cmd.startswith("sudo apt install ")
    assert str(dest) in cmd

    # Tampered hash fails closed
    bad_info = AppUpdateInfo(**{**info.__dict__, "package_sha256": "0" * 64})
    with pytest.raises(ValueError, match="mismatch"):
        upd_mgr.download_system_package(bad_info)


# ---------------------------------------------------------------------------
# CLI `vitrine update` Subcommand
# ---------------------------------------------------------------------------


def test_cli_update_check_json_and_mutually_exclusive_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "vitrine-root"

    # --check and --apply are mutually exclusive -> exit 2
    rc_bad = cli_main(["--root", str(root), "update", "--check", "--apply"])
    assert rc_bad == 2
    assert "mutually exclusive" in capsys.readouterr().err

    fake_report = UpdateReport(
        app=AppUpdateInfo(
            current_version="0.1.0",
            latest_version="0.2.0",
            tag="v0.2.0",
            download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
            asset_name="vitrine-0.2.0-linux-portable.tar.gz",
            size=512,
            sha256="a" * 64,
            sha256sums_url=None,
            release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
            release_notes="fixes",
            install_mode="user_install",
        ),
        runtimes=[],
        install_mode="user_install",
        checked_at=1234.0,
        from_cache=False,
    )
    monkeypatch.setattr(
        "vitrine.cli.UpdateManager.check_updates",
        lambda self, **kw: fake_report,
    )

    rc = cli_main(["--root", str(root), "update", "--check", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["install_mode"] == "user_install"
    assert data["app"]["latest_version"] == "0.2.0"

    # --runtimes-only hides app update
    rc_rt = cli_main(["--root", str(root), "update", "--check", "--runtimes-only", "--json"])
    assert rc_rt == 0
    data_rt = json.loads(capsys.readouterr().out)
    assert data_rt["app"] is None


def test_extract_version_from_ast_requires_unique_literal() -> None:
    """_extract_version_from_ast must reject duplicate, non-literal, or nested __version__ writes."""
    import ast

    from vitrine.core.updater import _extract_version_from_ast

    assert _extract_version_from_ast(ast.parse('__version__ = "1.2.3"\n')) == "1.2.3"
    assert _extract_version_from_ast(ast.parse('__version__: str = "1.2.3"\n')) == "1.2.3"
    assert _extract_version_from_ast(ast.parse('__version__ = "1.2.3"\nOTHER = __version__\n')) == "1.2.3"
    assert _extract_version_from_ast(ast.parse("X = 1\n")) is None

    invalid_sources = [
        '__version__ = "2.0.0"\n__version__ = "0.1.0"\n',
        '__version__ = "2.0.0"\n__version__: str = "2.0.0"\n',
        '__version__ = "2.0.0"\nif True:\n    __version__ = "0.1.0"\n',
        '__version__ = "2.0.0"\n__version__ += ".1"\n',
        "__version__ = get_ver()\n",
        "__version__: str\n",
        '__version__, other = "2.0.0", "x"\n',
    ]
    for src in invalid_sources:
        with pytest.raises(ValueError, match="__version__"):
            _extract_version_from_ast(ast.parse(src))


def test_apply_app_update_lock_rejects_symlink_and_uses_0600(tmp_path: Path) -> None:
    """update.lock must be opened with O_NOFOLLOW and mode 0o600."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)
    mgr = UpdateManager(paths, data_home=data_home, bin_dir=bin_dir, pkg_file=pkg_file)

    info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/pkg.tar.gz",
        asset_name="pkg.tar.gz",
        size=10,
        sha256="a" * 64,
        sha256sums_url=None,
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="user_install",
    )

    victim = tmp_path / "victim.txt"
    victim.write_text("KEEP", encoding="utf-8")
    lock_file = paths.cache_dir / "update.lock"
    lock_file.symlink_to(victim)

    with pytest.raises(OSError):
        mgr.apply_app_update(info, current_version="0.1.0")
    assert victim.read_text(encoding="utf-8") == "KEEP"

    # Regular lock creation uses 0o600 (even when update fails later on version check)
    lock_file.unlink()
    with pytest.raises(ValueError, match="downgrade"):
        mgr.apply_app_update(info, current_version="0.2.0")
    assert stat.S_IMODE(os.lstat(lock_file).st_mode) == 0o600


def test_check_updates_include_runtimes_false_preserves_cached_runtimes(tmp_path: Path) -> None:
    """check_updates(include_runtimes=False) must preserve previously cached runtimes."""
    paths, data_home, bin_dir, pkg_file = _setup_user_install_env(tmp_path)

    # Install a fake DXVK v2.4 so RuntimeManager reports it as installed
    dxvk_dir = paths.runtimes_dir / "dxvk" / "v2.4"
    dxvk_dir.mkdir(parents=True, exist_ok=True)
    rt_mgr = RuntimeManager(paths)
    rt_mgr.set_current("dxvk", "v2.4")

    app_release = {
        "tag_name": "v0.2.0",
        "html_url": "https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        "assets": [
            {
                "name": "vitrine-0.2.0-portable.tar.gz",
                "browser_download_url": "https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-portable.tar.gz",
                "size": 100,
                "digest": "sha256:" + ("a" * 64),
            }
        ],
    }
    dxvk_releases = [
        {
            "tag_name": "v2.5",
            "published_at": "2026-01-01T00:00:00Z",
            "assets": [
                {
                    "name": "dxvk-2.5.tar.gz",
                    "browser_download_url": "https://github.com/doitsujin/dxvk/releases/download/v2.5/dxvk-2.5.tar.gz",
                    "size": 200,
                }
            ],
        }
    ]

    def _opener(req: Any, timeout: float = 15.0) -> _FakeResponse:
        if "doitsujin/dxvk" in req.full_url:
            return _FakeResponse(json.dumps(dxvk_releases).encode("utf-8"), 200)
        return _FakeResponse(
            json.dumps(app_release).encode("utf-8"),
            200,
            headers={"ETag": '"etag-v2"'},
        )

    rt_mgr_net = RuntimeManager(paths, opener=_opener)
    mgr = UpdateManager(
        paths,
        runtime_manager=rt_mgr_net,
        opener=_opener,
        data_home=data_home,
        bin_dir=bin_dir,
        pkg_file=pkg_file,
    )

    # 1. Populate cache with both app and runtimes
    rep1 = mgr.check_updates(force=True, include_runtimes=True, current_version="0.1.0")
    assert len(rep1.runtimes) == 1
    assert rep1.runtimes[0].kind == "dxvk"

    # 2. Force app-only check (include_runtimes=False) must NOT wipe cached runtimes
    rep2 = mgr.check_updates(force=True, include_runtimes=False, current_version="0.1.0")
    assert rep2.runtimes == []

    # 3. Subsequent throttled check with include_runtimes=True still sees cached dxvk runtime
    rep3 = mgr.check_updates(force=False, include_runtimes=True, current_version="0.1.0")
    assert rep3.from_cache is True
    assert len(rep3.runtimes) == 1
    assert rep3.runtimes[0].kind == "dxvk"
    assert rep3.runtimes[0].latest_asset.tag == "v2.5"
