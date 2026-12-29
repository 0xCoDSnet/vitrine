"""Automatic application & runtime updater with fail-closed SHA-256 and atomic rollback."""

from __future__ import annotations

import ast
import contextlib
import errno
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import vitrine
from vitrine import __version__
from vitrine.core.paths import AppPaths
from vitrine.runners.manager import (
    ReleaseAsset,
    RuntimeManager,
    extract_tar_safely,
    is_runtime_in_use,
    is_valid_sha256,
    open_safe_url,
    parse_sha256_digest,
    parse_sha256sums,
    validate_download_url,
)

VITRINE_GITHUB_REPO = "0xCoDSnet/vitrine"
DEFAULT_CHECK_INTERVAL_SEC = 6 * 3600

InstallMode = Literal["user_install", "system_package", "dev_checkout", "pip_venv"]

_USER_AGENT = f"vitrine/{__version__}"
_CHUNK_SIZE = 64 * 1024
_MAX_API_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_SHA256SUMS_BYTES = 256 * 1024
_MAX_APP_ARCHIVE_BYTES = 50 * 1024 * 1024
_MAX_SYSTEM_PKG_BYTES = 100 * 1024 * 1024
_MAX_EXTRACT_BYTES = 100 * 1024 * 1024
_MAX_EXTRACT_MEMBERS = 2000

_VERSION_CORE_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)+$")
_PRERELEASE_ID_RE = re.compile(r"^[0-9A-Za-z-]+$")
_BUILD_ID_RE = re.compile(r"^[0-9A-Za-z.-]+$")
_RUNTIME_KINDS: tuple[str, ...] = ("wine", "dxvk", "vkd3d", "easytier")


class UpdateError(RuntimeError):
    """Raised when an update cannot proceed or fails and rolls back."""


@dataclass(frozen=True)
class AppUpdateInfo:
    """Available Vitrine application update parsed from GitHub Releases."""

    current_version: str
    latest_version: str
    tag: str
    download_url: str
    asset_name: str
    size: int
    sha256: str | None
    sha256sums_url: str | None
    release_url: str
    release_notes: str
    install_mode: InstallMode
    package_asset_name: str | None = None
    package_download_url: str | None = None
    package_sha256: str | None = None
    package_install_cmd: str | None = None


@dataclass(frozen=True)
class RuntimeUpdateInfo:
    """Update status for a single installed runtime kind."""

    kind: str
    installed_tag: str
    latest_asset: ReleaseAsset
    is_update: bool


@dataclass(frozen=True)
class UpdateReport:
    """Combined application and runtime update check report."""

    app: AppUpdateInfo | None
    runtimes: list[RuntimeUpdateInfo]
    install_mode: InstallMode
    checked_at: float
    from_cache: bool
    error: str = ""


@dataclass(frozen=True)
class RuntimeApplyResult:
    """Outcome of applying available runtime updates."""

    updated: list[str]
    deferred: list[str]
    failed: dict[str, str]
    easytier_needs_cap_refresh: bool = False


# ---------------------------------------------------------------------------
# SemVer Parsing & Anti-Downgrade Protection
# ---------------------------------------------------------------------------


def parse_version(raw: str) -> tuple[tuple[int, ...], bool, str]:
    """
    Strictly parse a SemVer-style version string.

    Strips a single optional leading `v`/`V` and optional `+build` metadata,
    detects `-prerelease` suffixes, and rejects control characters, whitespace,
    or malformed input with `ValueError`.
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Invalid version string: {raw!r}")
    for ch in raw:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch.isspace():
            raise ValueError(f"Version contains forbidden character: {raw!r}")

    text = raw[1:] if raw[0] in ("v", "V") else raw
    if not text:
        raise ValueError(f"Empty version string: {raw!r}")

    if "+" in text:
        text, build_meta = text.split("+", 1)
        if not build_meta or "+" in build_meta or not _BUILD_ID_RE.fullmatch(build_meta):
            raise ValueError(f"Invalid build metadata in version: {raw!r}")

    prerelease = ""
    if "-" in text:
        core, prerelease = text.split("-", 1)
        if not prerelease:
            raise ValueError(f"Empty prerelease identifier in version: {raw!r}")
        pre_parts = prerelease.split(".")
        if not all(part and _PRERELEASE_ID_RE.fullmatch(part) for part in pre_parts):
            raise ValueError(f"Invalid prerelease identifier in version: {raw!r}")
    else:
        core = text

    if not _VERSION_CORE_RE.fullmatch(core):
        raise ValueError(f"Invalid numeric version core: {raw!r}")

    nums = tuple(int(part) for part in core.split("."))
    return (nums, bool(prerelease), prerelease)


def _prerelease_sort_key(pre: str) -> tuple[tuple[int, int | str], ...]:
    key: list[tuple[int, int | str]] = []
    for part in pre.split("."):
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return tuple(key)


def is_newer_version(
    candidate: str,
    current: str,
    *,
    allow_prerelease: bool = False,
) -> bool:
    """
    Return True iff `candidate` is strictly newer than `current`.

    Zero-pads numeric tuples for comparison, blocks prerelease candidates unless
    `allow_prerelease=True`, and rejects downgrades and equal versions.
    """
    cand_nums, cand_pre, cand_pre_str = parse_version(candidate)
    curr_nums, curr_pre, curr_pre_str = parse_version(current)

    if cand_pre and not allow_prerelease:
        return False

    width = max(len(cand_nums), len(curr_nums))
    cand_pad = cand_nums + (0,) * (width - len(cand_nums))
    curr_pad = curr_nums + (0,) * (width - len(curr_nums))

    if cand_pad != curr_pad:
        return cand_pad > curr_pad

    if curr_pre and not cand_pre:
        return True
    if not curr_pre and not cand_pre:
        return False
    if not curr_pre and cand_pre:
        return False
    return _prerelease_sort_key(cand_pre_str) > _prerelease_sort_key(curr_pre_str)


# ---------------------------------------------------------------------------
# Install Mode, Distro Detection, and Restart Argv Helpers
# ---------------------------------------------------------------------------


def _resolve_xdg_data_home(data_home: Path | None = None) -> Path:
    if data_home is not None:
        return Path(data_home).expanduser()
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if raw and os.path.isabs(raw):
        return Path(raw)
    return Path.home() / ".local" / "share"


def detect_install_mode(
    pkg_file: Path | None = None,
    *,
    data_home: Path | None = None,
) -> InstallMode:
    """Detect how Vitrine is installed: dev_checkout, user_install, system_package, or pip_venv."""
    target_file = Path(pkg_file) if pkg_file is not None else Path(vitrine.__file__)
    pkg_dir = target_file.resolve().parent
    resolved_data_home = _resolve_xdg_data_home(data_home).resolve()

    # 1. Source checkout (src/vitrine/__init__.py under a git/pyproject repo)
    if len(pkg_dir.parents) >= 2:
        repo_root = pkg_dir.parents[1]
        if (repo_root / ".git").exists() or (repo_root / "pyproject.toml").is_file():
            return "dev_checkout"

    # 2. Portable user-space installation (~/.local/share/vitrine/app/vitrine)
    expected_app_dir = (resolved_data_home / "vitrine" / "app").resolve()
    if pkg_dir.parent == expected_app_dir and os.access(pkg_dir.parent, os.W_OK):
        return "user_install"

    # 3. System package (/usr/..., /opt/..., or non-writable parent)
    pkg_str = str(pkg_dir)
    if (
        pkg_str.startswith(("/usr/", "/opt/"))
        or pkg_dir in (Path("/usr"), Path("/opt"))
        or not os.access(pkg_dir.parent, os.W_OK)
    ):
        return "system_package"

    # 4. Virtualenv / pip install
    if "site-packages" in pkg_dir.parts or "dist-packages" in pkg_dir.parts:
        return "pip_venv" if os.access(pkg_dir.parent, os.W_OK) else "system_package"

    return "system_package"


def detect_distro_package_type(
    os_release: Path = Path("/etc/os-release"),
) -> tuple[str, str] | None:
    """Detect native Linux package extension and install command from `/etc/os-release`."""
    try:
        text = Path(os_release).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    fields: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        fields[key.strip().upper()] = val.strip().strip('"').strip("'").lower()

    tokens: list[str] = []
    if fields.get("ID"):
        tokens.append(fields["ID"])
    if fields.get("ID_LIKE"):
        tokens.extend(fields["ID_LIKE"].split())

    for tok in tokens:
        if tok.startswith(("opensuse", "suse")) or tok == "sles":
            return (".rpm", "sudo zypper install")
        if tok in {"fedora", "rhel", "centos", "rocky", "almalinux", "nobara", "bazzite"}:
            return (".rpm", "sudo dnf install")
        if tok in {
            "debian",
            "ubuntu",
            "linuxmint",
            "pop",
            "elementary",
            "zorin",
            "kali",
            "raspbian",
            "neon",
        }:
            return (".deb", "sudo apt install")
        if tok in {
            "arch",
            "manjaro",
            "endeavouros",
            "cachyos",
            "garuda",
            "steamos",
            "artix",
        }:
            return (".pkg.tar.zst", "sudo pacman -U")

    return None


def build_restart_argv(
    paths: AppPaths,
    *,
    bin_dir: Path | None = None,
) -> tuple[str, list[str]]:
    """
    Build safe `(executable, argv)` for restarting Vitrine after an update.

    Prefers `~/.local/bin/vitrine` (verified via `lstat` as a regular executable
    file, never a symlink) -> `shutil.which("vitrine")` -> `python3 -m vitrine`.
    Propagates `--root` only when `paths.is_portable` is True.
    """
    resolved_bin_dir = (
        Path(bin_dir).expanduser() if bin_dir is not None else Path.home() / ".local" / "bin"
    )
    local_launcher = resolved_bin_dir / "vitrine"

    executable: str
    argv: list[str]
    use_local = False
    try:
        st = os.lstat(local_launcher)
        if (
            not stat.S_ISLNK(st.st_mode)
            and stat.S_ISREG(st.st_mode)
            and os.access(local_launcher, os.X_OK)
        ):
            use_local = True
    except OSError:
        use_local = False

    if use_local:
        executable = str(local_launcher)
        argv = [str(local_launcher)]
    else:
        which_bin = shutil.which("vitrine")
        if which_bin:
            executable = which_bin
            argv = [which_bin]
        else:
            executable = sys.executable
            argv = [sys.executable, "-m", "vitrine"]

    if paths.is_portable and paths.root is not None:
        argv.extend(["--root", str(paths.root)])

    return (executable, argv)


# ---------------------------------------------------------------------------
# Internal Filesystem, AST, and Checksum Helpers
# ---------------------------------------------------------------------------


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


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(path.parent)
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)


def _atomic_copy_file(src: Path, dest: Path, *, mode: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        st_dest = os.lstat(dest)
        if stat.S_ISLNK(st_dest.st_mode) or not stat.S_ISREG(st_dest.st_mode):
            raise ValueError(f"Refusing to overwrite non-regular file or symlink: {dest}")
    except FileNotFoundError:
        pass

    data = src.read_bytes()
    tmp_path = dest.parent / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(tmp_path, flags, mode)
    fd_owned = True
    try:
        with os.fdopen(fd, "wb") as out_fh:
            fd_owned = False
            out_fh.write(data)
            out_fh.flush()
            os.fchmod(out_fh.fileno(), mode)
            os.fsync(out_fh.fileno())
        os.replace(tmp_path, dest)
        _fsync_dir(dest.parent)
    except BaseException:
        if fd_owned:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _assert_no_symlinks_in_path(root: Path, target: Path) -> None:
    rel = target.relative_to(root)
    cur = root
    if cur.is_symlink():
        raise ValueError(f"Symlink rejected in staged update: {cur}")
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Symlink rejected in staged update: {cur}")


def _assert_no_symlinks_in_tree(tree_root: Path) -> None:
    if tree_root.is_symlink() or not tree_root.is_dir():
        raise ValueError(f"Expected real directory in staged update: {tree_root}")
    for dirpath, dirnames, filenames in os.walk(tree_root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            cand = base / name
            if cand.is_symlink():
                raise ValueError(f"Symlinked directory rejected in staged update: {cand}")
        for name in filenames:
            cand = base / name
            if cand.is_symlink():
                raise ValueError(f"Symlinked file rejected in staged update: {cand}")


def _extract_version_from_ast(tree: ast.Module) -> str | None:
    """Extract a single, unique top-level string literal `__version__` assignment."""
    found: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Assign):
            has_version_target = any(
                isinstance(n, ast.Name) and n.id == "__version__"
                for target in node.targets
                for n in ast.walk(target)
            )
            if has_version_target:
                if (
                    len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "__version__"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    found.append(node.value.value)
                else:
                    raise ValueError("Non-literal or unsupported __version__ assignment in __init__.py")
        elif isinstance(node, ast.AnnAssign):
            has_version_target = any(
                isinstance(n, ast.Name) and n.id == "__version__"
                for n in ast.walk(node.target)
            )
            if has_version_target:
                if (
                    isinstance(node.target, ast.Name)
                    and node.target.id == "__version__"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                ):
                    found.append(node.value.value)
                else:
                    raise ValueError("Non-literal or unsupported __version__ assignment in __init__.py")

    total_writes = sum(
        1
        for n in ast.walk(tree)
        if isinstance(n, ast.Name)
        and n.id == "__version__"
        and isinstance(n.ctx, (ast.Store, ast.Del))
    )
    if total_writes == 0:
        return None
    if len(found) != 1 or total_writes != 1:
        raise ValueError(
            "Expected exactly one top-level string literal __version__ assignment in __init__.py"
        )
    return found[0]


def _validate_staged_python_and_version(
    stage_pkg: Path,
    stage_wrapper: Path,
    *,
    expected_version: str,
    current_version: str,
) -> str:
    stage_init = stage_pkg / "__init__.py"
    for req_file in (stage_init, stage_wrapper):
        try:
            st = os.lstat(req_file)
        except FileNotFoundError as exc:
            raise ValueError(f"Staged update missing required file: {req_file.name}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Staged update file is not a regular file: {req_file}")

    py_files: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(stage_pkg, followlinks=False):
        for fname in filenames:
            if fname.endswith(".py"):
                py_files.append(Path(dirpath) / fname)

    if stage_init not in py_files:
        raise ValueError("Staged update missing src/vitrine/__init__.py")

    staged_version: str | None = None
    for py_path in [*py_files, stage_wrapper]:
        try:
            source = py_path.read_text(encoding="utf-8")
            parsed = ast.parse(source, filename=str(py_path))
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            raise ValueError(f"Syntax or read error in staged file {py_path.name}: {exc}") from exc
        if py_path == stage_init:
            staged_version = _extract_version_from_ast(parsed)

    if not staged_version:
        raise ValueError("Could not extract string literal __version__ from staged __init__.py")

    norm_expected = expected_version[1:] if expected_version[:1] in ("v", "V") else expected_version
    norm_staged = staged_version[1:] if staged_version[:1] in ("v", "V") else staged_version
    if norm_staged != norm_expected or parse_version(staged_version) != parse_version(expected_version):
        raise ValueError(
            f"Staged __version__ ({staged_version!r}) does not match expected ({expected_version!r})"
        )
    if not is_newer_version(staged_version, current_version):
        raise ValueError(
            f"Staged version ({staged_version!r}) is not newer than current ({current_version!r})"
        )

    return staged_version


def _strip_pycache(tree_root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(tree_root, topdown=False, followlinks=False):
        base = Path(dirpath)
        for fname in filenames:
            if fname.endswith((".pyc", ".pyo")):
                with contextlib.suppress(OSError):
                    (base / fname).unlink()
        for dname in dirnames:
            if dname == "__pycache__":
                shutil.rmtree(base / dname, ignore_errors=True)


def _select_sha256sums_url(assets: list[dict[str, Any]]) -> str | None:
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = asset.get("browser_download_url")
        if name.upper() in ("SHA256SUMS", "SHA256SUMS.TXT") and isinstance(url, str) and url:
            try:
                return validate_download_url(url)
            except ValueError:
                continue
    return None


def _select_portable_asset(
    assets: list[dict[str, Any]],
    latest_version: str,
) -> dict[str, Any] | None:
    expected_name = f"vitrine-{latest_version}-linux-portable.tar.gz".lower()
    fallback: dict[str, Any] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = asset.get("browser_download_url")
        if not name or not isinstance(url, str) or not url:
            continue
        try:
            validate_download_url(url)
        except ValueError:
            continue
        lower = name.lower()
        if lower == expected_name:
            return asset
        if fallback is None and fnmatch.fnmatch(lower, "vitrine-*-linux-portable.tar.gz"):
            fallback = asset
    return fallback


def _select_distro_package_asset(
    assets: list[dict[str, Any]],
    ext: str,
) -> dict[str, Any] | None:
    ext_lower = ext.lower()
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        url = asset.get("browser_download_url")
        if not name or not isinstance(url, str) or not url:
            continue
        if not name.lower().endswith(ext_lower):
            continue
        try:
            validate_download_url(url)
        except ValueError:
            continue
        return asset
    return None


def _validate_safe_filename(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValueError(f"Invalid asset filename: {name!r}")
    return name


# ---------------------------------------------------------------------------
# UpdateManager
# ---------------------------------------------------------------------------


class UpdateManager:
    """Checks for and safely applies Vitrine app and runtime updates."""

    def __init__(
        self,
        paths: AppPaths,
        runtime_manager: RuntimeManager | None = None,
        *,
        opener: urllib.request.OpenerDirector | Callable[..., Any] | None = None,
        check_interval: float = DEFAULT_CHECK_INTERVAL_SEC,
        data_home: Path | None = None,
        bin_dir: Path | None = None,
        pkg_file: Path | None = None,
    ) -> None:
        self.paths = paths
        self._opener = opener
        self._check_interval = max(0.0, float(check_interval))
        self._data_home = Path(data_home).expanduser() if data_home is not None else None
        self._bin_dir = Path(bin_dir).expanduser() if bin_dir is not None else None
        self._pkg_file = Path(pkg_file) if pkg_file is not None else None

        if runtime_manager is not None:
            self.runtime_manager = runtime_manager
        elif opener is not None:
            self.runtime_manager = RuntimeManager(paths, opener=self._open)
        else:
            self.runtime_manager = RuntimeManager(paths)

    def _open(self, req: urllib.request.Request, timeout: float = 30.0) -> Any:
        validate_download_url(req.full_url)
        if self._opener is None:
            return open_safe_url(req, timeout=timeout)
        if hasattr(self._opener, "open") and callable(self._opener.open):
            return self._opener.open(req, timeout=timeout)
        return self._opener(req, timeout=timeout)

    def _cache_path(self) -> Path:
        return self.paths.cache_dir / "update_check.json"

    def _lock_path(self) -> Path:
        return self.paths.cache_dir / "update.lock"

    def _read_cache(self) -> tuple[str | None, float, dict[str, Any] | None, list[dict[str, Any]]]:
        cpath = self._cache_path()
        if not cpath.is_file() or cpath.is_symlink():
            return (None, 0.0, None, [])
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return (None, 0.0, None, [])
        if not isinstance(raw, dict):
            return (None, 0.0, None, [])
        etag = raw.get("etag")
        checked_at_raw = raw.get("checked_at")
        checked_at = (
            float(checked_at_raw)
            if isinstance(checked_at_raw, (int, float)) and not isinstance(checked_at_raw, bool)
            else 0.0
        )
        release = raw.get("release")
        runtimes = raw.get("runtimes")
        return (
            str(etag) if isinstance(etag, str) and etag else None,
            checked_at,
            release if isinstance(release, dict) else None,
            runtimes if isinstance(runtimes, list) else [],
        )

    def _write_cache(
        self,
        etag: str | None,
        checked_at: float,
        release: dict[str, Any] | None,
        runtimes: list[RuntimeUpdateInfo] | None = None,
        *,
        raw_runtimes: list[dict[str, Any]] | None = None,
    ) -> None:
        serialized_runtimes: list[dict[str, Any]] = []
        if runtimes is not None:
            for item in runtimes:
                asset = item.latest_asset
                serialized_runtimes.append(
                    {
                        "kind": item.kind,
                        "installed_tag": item.installed_tag,
                        "asset": {
                            "kind": asset.kind,
                            "tag": asset.tag,
                            "name": asset.name,
                            "download_url": asset.download_url,
                            "size": asset.size,
                            "sha256": asset.sha256,
                            "published_at": asset.published_at,
                            "sha256sums_url": asset.sha256sums_url,
                        },
                    }
                )
        elif raw_runtimes is not None:
            serialized_runtimes = list(raw_runtimes)
        payload: dict[str, Any] = {
            "etag": etag,
            "checked_at": float(checked_at),
            "release": release,
            "runtimes": serialized_runtimes,
        }
        _atomic_write_json(self._cache_path(), payload)

    def _parse_release_info(
        self,
        release: dict[str, Any] | None,
        *,
        current_version: str,
        install_mode: InstallMode,
    ) -> AppUpdateInfo | None:
        if not isinstance(release, dict):
            return None
        if release.get("draft") or release.get("prerelease"):
            return None

        tag = str(release.get("tag_name") or "").strip()
        if not tag:
            return None
        try:
            if not is_newer_version(tag, current_version):
                return None
        except ValueError:
            return None

        latest_version = tag[1:] if tag[:1] in ("v", "V") else tag
        assets = release.get("assets")
        if not isinstance(assets, list):
            return None

        portable = _select_portable_asset(assets, latest_version)
        sums_url = _select_sha256sums_url(assets)

        pkg_asset_name: str | None = None
        pkg_download_url: str | None = None
        pkg_sha256: str | None = None
        pkg_install_cmd: str | None = None
        if install_mode == "system_package":
            distro_pkg = detect_distro_package_type()
            if distro_pkg is not None:
                ext, install_cmd = distro_pkg
                pkg_asset = _select_distro_package_asset(assets, ext)
                if pkg_asset is not None:
                    pkg_asset_name = str(pkg_asset["name"])
                    pkg_download_url = str(pkg_asset["browser_download_url"])
                    pkg_sha256 = parse_sha256_digest(pkg_asset)
                    pkg_install_cmd = install_cmd

        if portable is None and pkg_download_url is None:
            return None

        download_url = (
            str(portable["browser_download_url"])
            if portable is not None
            else (pkg_download_url or "")
        )
        asset_name = (
            str(portable["name"]) if portable is not None else (pkg_asset_name or "")
        )
        size = int((portable or {}).get("size") or 0)
        sha256 = parse_sha256_digest(portable) if portable is not None else pkg_sha256

        raw_html = release.get("html_url")
        release_url = f"https://github.com/{VITRINE_GITHUB_REPO}/releases/tag/{tag}"
        if isinstance(raw_html, str) and raw_html:
            with contextlib.suppress(ValueError):
                release_url = validate_download_url(raw_html)

        return AppUpdateInfo(
            current_version=current_version,
            latest_version=latest_version,
            tag=tag,
            download_url=download_url,
            asset_name=asset_name,
            size=size,
            sha256=sha256,
            sha256sums_url=sums_url,
            release_url=release_url,
            release_notes=str(release.get("body") or ""),
            install_mode=install_mode,
            package_asset_name=pkg_asset_name,
            package_download_url=pkg_download_url,
            package_sha256=pkg_sha256,
            package_install_cmd=pkg_install_cmd,
        )

    def _installed_tag_for(self, kind: str) -> str | None:
        installed = self.runtime_manager.list_installed(kind)
        if not installed:
            return None
        active = self.runtime_manager.get_active_dir(kind)
        if active is not None and active.name in installed:
            return active.name
        return installed[0]

    def _restore_cached_runtimes(
        self,
        cached_runtimes: list[dict[str, Any]],
    ) -> list[RuntimeUpdateInfo]:
        result: list[RuntimeUpdateInfo] = []
        for entry in cached_runtimes:
            if not isinstance(entry, dict):
                continue
            kind = entry.get("kind")
            raw_asset = entry.get("asset")
            if not isinstance(kind, str) or kind not in _RUNTIME_KINDS or not isinstance(raw_asset, dict):
                continue
            installed_tag = self._installed_tag_for(kind)
            if installed_tag is None:
                continue
            try:
                asset = ReleaseAsset(
                    kind=str(raw_asset["kind"]),
                    tag=str(raw_asset["tag"]),
                    name=str(raw_asset["name"]),
                    download_url=validate_download_url(str(raw_asset["download_url"])),
                    size=int(raw_asset.get("size") or 0),
                    sha256=raw_asset.get("sha256"),
                    published_at=str(raw_asset.get("published_at") or ""),
                    sha256sums_url=raw_asset.get("sha256sums_url"),
                )
            except (KeyError, TypeError, ValueError):
                continue
            result.append(
                RuntimeUpdateInfo(
                    kind=kind,
                    installed_tag=installed_tag,
                    latest_asset=asset,
                    is_update=(asset.tag != installed_tag),
                )
            )
        return result

    def check_updates(
        self,
        *,
        force: bool = False,
        include_runtimes: bool = True,
        timeout: float = 15.0,
        current_version: str = __version__,
    ) -> UpdateReport:
        """Check GitHub Releases for Vitrine and installed runtime updates with ETag + throttle."""
        install_mode = detect_install_mode(self._pkg_file, data_home=self._data_home)
        cached_etag, cached_at, cached_release, cached_runtimes_raw = self._read_cache()
        now = time.time()

        if not force and cached_at > 0 and (now - cached_at) < self._check_interval:
            app_info = self._parse_release_info(
                cached_release,
                current_version=current_version,
                install_mode=install_mode,
            )
            runtimes = (
                self._restore_cached_runtimes(cached_runtimes_raw) if include_runtimes else []
            )
            return UpdateReport(
                app=app_info,
                runtimes=runtimes,
                install_mode=install_mode,
                checked_at=cached_at,
                from_cache=True,
                error="",
            )

        url = f"https://api.github.com/repos/{VITRINE_GITHUB_REPO}/releases/latest"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        }
        if cached_etag:
            headers["If-None-Match"] = cached_etag

        req = urllib.request.Request(url, headers=headers)
        release_data = cached_release
        new_etag = cached_etag
        from_cache = False
        errors: list[str] = []
        cache_dirty = False

        try:
            with self._open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 304:
                    from_cache = True
                    cache_dirty = True
                else:
                    raw_body = resp.read(_MAX_API_RESPONSE_BYTES + 1)
                    if len(raw_body) > _MAX_API_RESPONSE_BYTES:
                        raise ValueError("GitHub release API response exceeds size cap")
                    parsed = json.loads(raw_body.decode("utf-8"))
                    if isinstance(parsed, dict):
                        release_data = parsed
                        resp_headers = getattr(resp, "headers", None)
                        if resp_headers is not None:
                            etag_hdr = resp_headers.get("ETag") or resp_headers.get("etag")
                            if etag_hdr:
                                new_etag = str(etag_hdr)
                        from_cache = False
                        cache_dirty = True
                    else:
                        raise ValueError("Unexpected GitHub release response format")
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                from_cache = True
                cache_dirty = True
            else:
                errors.append(f"GitHub API error (HTTP {exc.code}): {exc.reason}")
                from_cache = cached_release is not None
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            json.JSONDecodeError,
            ValueError,
        ) as exc:
            errors.append(str(exc))
            from_cache = cached_release is not None

        app_info = self._parse_release_info(
            release_data,
            current_version=current_version,
            install_mode=install_mode,
        )

        runtimes: list[RuntimeUpdateInfo] = []
        if include_runtimes:
            for kind in _RUNTIME_KINDS:
                installed_tag = self._installed_tag_for(kind)
                if installed_tag is None:
                    continue
                try:
                    releases = self.runtime_manager.fetch_releases(
                        kind,
                        limit=5,
                        force_refresh=force,
                        timeout=timeout,
                    )
                    if releases:
                        latest = releases[0]
                        runtimes.append(
                            RuntimeUpdateInfo(
                                kind=kind,
                                installed_tag=installed_tag,
                                latest_asset=latest,
                                is_update=(latest.tag != installed_tag),
                            )
                        )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{kind}: {exc}")

        if cache_dirty:
            with contextlib.suppress(OSError):
                self._write_cache(
                    new_etag,
                    now,
                    release_data,
                    runtimes if include_runtimes else None,
                    raw_runtimes=None if include_runtimes else cached_runtimes_raw,
                )

        return UpdateReport(
            app=app_info,
            runtimes=runtimes,
            install_mode=install_mode,
            checked_at=now if cache_dirty else cached_at,
            from_cache=from_cache,
            error="; ".join(errors),
        )

    def _resolve_expected_sha256(
        self,
        *,
        asset_name: str,
        raw_digest: str | None,
        sha256sums_url: str | None,
        timeout: float,
    ) -> str:
        """Fail-closed SHA-256 verification combining release digest and SHA256SUMS."""
        digest_sha: str | None = None
        if raw_digest is not None and raw_digest != "":
            digest_sha = parse_sha256_digest(raw_digest)
            if digest_sha is None:
                raise ValueError(f"Invalid SHA-256 digest for {asset_name!r}: {raw_digest!r}")

        sums_sha: str | None = None
        if sha256sums_url:
            safe_sums_url = validate_download_url(sha256sums_url)
            req = urllib.request.Request(safe_sums_url, headers={"User-Agent": _USER_AGENT})
            with self._open(req, timeout=min(timeout, 30.0)) as resp:
                raw_sums = resp.read(_MAX_SHA256SUMS_BYTES + 1)
            if len(raw_sums) > _MAX_SHA256SUMS_BYTES:
                raise ValueError(
                    f"SHA256SUMS exceeds maximum allowed size ({_MAX_SHA256SUMS_BYTES} bytes)"
                )
            sums_sha = parse_sha256sums(raw_sums.decode("utf-8", errors="replace"), asset_name)
            if sums_sha is None:
                raise ValueError(
                    f"SHA256SUMS manifest does not contain a unique valid checksum for {asset_name!r}"
                )

        if digest_sha is not None and sums_sha is not None and digest_sha != sums_sha:
            raise ValueError(
                f"SHA-256 mismatch between release digest ({digest_sha}) and SHA256SUMS ({sums_sha})"
            )

        expected = digest_sha or sums_sha
        if not is_valid_sha256(expected):
            raise ValueError(
                f"Missing or invalid SHA-256 checksum for {asset_name!r}; refusing unverified update"
            )
        assert expected is not None
        return expected.lower()

    def _download_verified_file(
        self,
        *,
        url: str,
        dest_tmp: Path,
        expected_sha256: str,
        expected_size: int = 0,
        max_bytes: int,
        progress_cb: Callable[[int, int], None] | None = None,
        timeout: float = 120.0,
    ) -> None:
        safe_url = validate_download_url(url)
        req = urllib.request.Request(safe_url, headers={"User-Agent": _USER_AGENT})
        hasher = hashlib.sha256()
        downloaded = 0

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(dest_tmp, flags, 0o600)
        fd_owned = True
        try:
            with self._open(req, timeout=timeout) as resp, os.fdopen(fd, "wb") as out_fh:
                fd_owned = False
                total = expected_size
                if not total and getattr(resp, "headers", None) is not None:
                    with contextlib.suppress(ValueError):
                        total = int(resp.headers.get("Content-Length") or 0)
                if total > max_bytes:
                    raise ValueError(f"Download exceeds maximum allowed size ({max_bytes} bytes)")
                while True:
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError(
                            f"Download exceeds maximum allowed size ({max_bytes} bytes)"
                        )
                    out_fh.write(chunk)
                    hasher.update(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
                out_fh.flush()
                os.fsync(out_fh.fileno())
        except BaseException:
            if fd_owned:
                with contextlib.suppress(OSError):
                    os.close(fd)
            raise

        actual = hasher.hexdigest().lower()
        if actual != expected_sha256.lower():
            raise ValueError(
                f"SHA-256 mismatch: expected {expected_sha256}, got {actual}"
            )

    def _install_wrapper(self, stage_wrapper: Path, wrapper_path: Path) -> None:
        _atomic_copy_file(stage_wrapper, wrapper_path, mode=0o755)

    def _update_desktop_assets_best_effort(
        self,
        stage_root: Path,
        data_home: Path,
    ) -> None:
        mappings = (
            (
                stage_root / "data" / "applications" / "io.github._0xcodsnet.Vitrine.desktop",
                data_home / "applications" / "io.github._0xcodsnet.Vitrine.desktop",
            ),
            (
                stage_root
                / "data"
                / "icons"
                / "hicolor"
                / "scalable"
                / "apps"
                / "io.github._0xcodsnet.Vitrine.svg",
                data_home
                / "icons"
                / "hicolor"
                / "scalable"
                / "apps"
                / "io.github._0xcodsnet.Vitrine.svg",
            ),
            (
                stage_root / "data" / "metainfo" / "io.github._0xcodsnet.Vitrine.metainfo.xml",
                data_home / "metainfo" / "io.github._0xcodsnet.Vitrine.metainfo.xml",
            ),
        )
        for src, dst in mappings:
            try:
                if not src.exists() or src.is_symlink() or not src.is_file():
                    continue
                _assert_no_symlinks_in_path(stage_root, src)
                _atomic_copy_file(src, dst, mode=0o644)
            except (OSError, ValueError):
                continue

        apps_dir = data_home / "applications"
        icons_dir = data_home / "icons" / "hicolor"
        update_db = shutil.which("update-desktop-database")
        if update_db and apps_dir.is_dir():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [update_db, str(apps_dir)],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
        icon_cache = shutil.which("gtk-update-icon-cache")
        if icon_cache and icons_dir.is_dir():
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [icon_cache, "-f", "-t", str(icons_dir)],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )

    def apply_app_update(
        self,
        info: AppUpdateInfo,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
        timeout: float = 120.0,
        current_version: str = __version__,
    ) -> Path:
        """
        Safely download, verify, stage, validate, and atomically apply a Vitrine update.

        Supported strictly for `user_install`. Guarantees rollback on any swap failure
        and never touches `prefixes/`, `games.json`, `runtimes/`, `icons/`, or `logs/`.
        """
        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(
            self._lock_path(),
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        try:
            lock_fh = os.fdopen(lock_fd, "r+", encoding="utf-8")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(lock_fd)
            raise
        try:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise UpdateError("Another Vitrine update is already in progress") from exc
                raise

            actual_mode = detect_install_mode(self._pkg_file, data_home=self._data_home)
            if info.install_mode != "user_install" or actual_mode != "user_install":
                raise UpdateError(
                    f"Self-update is only supported for user_install (detected: {actual_mode})"
                )

            if not is_newer_version(info.latest_version, current_version):
                raise ValueError(
                    f"Refusing downgrade or equal version: {info.latest_version} <= {current_version}"
                )

            resolved_data_home = _resolve_xdg_data_home(self._data_home).resolve()
            vitrine_data_dir = resolved_data_home / "vitrine"
            app_dir = vitrine_data_dir / "app"

            if vitrine_data_dir.is_symlink():
                raise ValueError(f"Refusing to update through symlinked directory: {vitrine_data_dir}")

            try:
                app_st = os.lstat(app_dir)
            except FileNotFoundError as exc:
                raise UpdateError(f"Application directory does not exist: {app_dir}") from exc
            if (
                stat.S_ISLNK(app_st.st_mode)
                or not stat.S_ISDIR(app_st.st_mode)
                or app_st.st_uid != os.getuid()
                or not os.access(app_dir, os.W_OK)
            ):
                raise UpdateError(f"Unsafe or unwritable application directory: {app_dir}")

            live_pkg = app_dir / "vitrine"
            if live_pkg.is_symlink():
                raise ValueError(f"Refusing to replace symlinked package directory: {live_pkg}")

            resolved_bin_dir = (
                self._bin_dir if self._bin_dir is not None else Path.home() / ".local" / "bin"
            )
            if resolved_bin_dir.is_symlink():
                raise ValueError(f"Refusing to write wrapper into symlinked bin_dir: {resolved_bin_dir}")
            wrapper_path = resolved_bin_dir / "vitrine"
            try:
                w_st = os.lstat(wrapper_path)
                if stat.S_ISLNK(w_st.st_mode) or not stat.S_ISREG(w_st.st_mode):
                    raise ValueError(
                        f"Refusing to overwrite symlink or non-regular launcher: {wrapper_path}"
                    )
            except FileNotFoundError:
                pass

            expected_sha = self._resolve_expected_sha256(
                asset_name=info.asset_name,
                raw_digest=info.sha256,
                sha256sums_url=info.sha256sums_url,
                timeout=timeout,
            )

            dl_path = app_dir / f".update-dl-{uuid.uuid4().hex}.tar.gz"
            staging_dir = app_dir / f".update-staging-{uuid.uuid4().hex}"
            backup_pkg = app_dir / f".vitrine.bak.{uuid.uuid4().hex}"
            wrapper_backup: Path | None = None

            try:
                self._download_verified_file(
                    url=info.download_url,
                    dest_tmp=dl_path,
                    expected_sha256=expected_sha,
                    expected_size=info.size,
                    max_bytes=_MAX_APP_ARCHIVE_BYTES,
                    progress_cb=progress_cb,
                    timeout=timeout,
                )

                extract_tar_safely(
                    dl_path,
                    staging_dir,
                    max_bytes=_MAX_EXTRACT_BYTES,
                    max_members=_MAX_EXTRACT_MEMBERS,
                )

                if (staging_dir / "src" / "vitrine" / "__init__.py").exists():
                    stage_root = staging_dir
                else:
                    children = list(staging_dir.iterdir())
                    if (
                        len(children) == 1
                        and not children[0].is_symlink()
                        and children[0].is_dir()
                    ):
                        stage_root = children[0]
                    else:
                        raise ValueError("Invalid update archive structure: missing vitrine root")

                stage_pkg = stage_root / "src" / "vitrine"
                stage_wrapper = stage_root / "packaging" / "vitrine-wrapper.py"

                _assert_no_symlinks_in_path(staging_dir, stage_pkg)
                _assert_no_symlinks_in_path(staging_dir, stage_wrapper)
                _assert_no_symlinks_in_tree(stage_pkg)

                _validate_staged_python_and_version(
                    stage_pkg,
                    stage_wrapper,
                    expected_version=info.latest_version,
                    current_version=current_version,
                )
                _strip_pycache(stage_pkg)

                # Atomic swap with full rollback
                had_live_pkg = live_pkg.exists()
                swapped_pkg = False
                swapped_wrapper = False

                try:
                    if had_live_pkg:
                        os.rename(live_pkg, backup_pkg)
                    os.rename(stage_pkg, live_pkg)
                    swapped_pkg = True

                    resolved_bin_dir.mkdir(parents=True, exist_ok=True)
                    if wrapper_path.exists():
                        wrapper_backup = resolved_bin_dir / f".vitrine.bak.{uuid.uuid4().hex}"
                        _atomic_copy_file(wrapper_path, wrapper_backup, mode=0o755)

                    self._install_wrapper(stage_wrapper, wrapper_path)
                    swapped_wrapper = True

                    self._update_desktop_assets_best_effort(stage_root, resolved_data_home)
                except BaseException as swap_exc:
                    if swapped_wrapper:
                        if wrapper_backup is not None and wrapper_backup.exists():
                            with contextlib.suppress(OSError):
                                os.replace(wrapper_backup, wrapper_path)
                        else:
                            with contextlib.suppress(OSError):
                                wrapper_path.unlink(missing_ok=True)
                    elif wrapper_backup is not None:
                        with contextlib.suppress(OSError):
                            wrapper_backup.unlink(missing_ok=True)

                    if swapped_pkg:
                        failed_pkg = app_dir / f".vitrine.failed.{uuid.uuid4().hex}"
                        with contextlib.suppress(OSError):
                            os.rename(live_pkg, failed_pkg)
                            shutil.rmtree(failed_pkg, ignore_errors=True)
                        if had_live_pkg and backup_pkg.exists():
                            with contextlib.suppress(OSError):
                                os.rename(backup_pkg, live_pkg)
                    elif had_live_pkg and backup_pkg.exists() and not live_pkg.exists():
                        with contextlib.suppress(OSError):
                            os.rename(backup_pkg, live_pkg)

                    raise UpdateError(
                        f"App update failed and was rolled back: {swap_exc}"
                    ) from swap_exc

                # Clean up backups ONLY after complete success
                if backup_pkg.exists():
                    shutil.rmtree(backup_pkg, ignore_errors=True)
                if wrapper_backup is not None and wrapper_backup.exists():
                    with contextlib.suppress(OSError):
                        wrapper_backup.unlink(missing_ok=True)

                return live_pkg
            finally:
                with contextlib.suppress(OSError):
                    dl_path.unlink(missing_ok=True)
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                lock_fh.close()

    def download_system_package(
        self,
        info: AppUpdateInfo,
        *,
        progress_cb: Callable[[int, int], None] | None = None,
        timeout: float = 120.0,
    ) -> tuple[Path, str]:
        """Download and SHA-256 verify a native distro package into `cache/updates/`."""
        if not info.package_download_url or not info.package_asset_name or not info.package_install_cmd:
            raise UpdateError("No native system package asset is available for this distribution")

        safe_name = _validate_safe_filename(info.package_asset_name)
        expected_sha = self._resolve_expected_sha256(
            asset_name=safe_name,
            raw_digest=info.package_sha256,
            sha256sums_url=info.sha256sums_url,
            timeout=timeout,
        )

        updates_dir = self.paths.cache_dir / "updates"
        updates_dir.mkdir(parents=True, exist_ok=True)
        dest_path = updates_dir / safe_name
        if dest_path.is_symlink():
            raise ValueError(f"Refusing to overwrite symlinked package path: {dest_path}")

        tmp_path = updates_dir / f".pkg-{uuid.uuid4().hex}-{safe_name}"
        try:
            self._download_verified_file(
                url=info.package_download_url,
                dest_tmp=tmp_path,
                expected_sha256=expected_sha,
                max_bytes=_MAX_SYSTEM_PKG_BYTES,
                progress_cb=progress_cb,
                timeout=timeout,
            )
            os.replace(tmp_path, dest_path)
            _fsync_dir(updates_dir)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

        install_cmd = f"{info.package_install_cmd} {shlex.quote(str(dest_path))}"
        return (dest_path, install_cmd)

    def apply_runtime_updates(
        self,
        report: UpdateReport,
        *,
        is_busy_cb: Callable[[], bool] | None = None,
        is_lan_active_cb: Callable[[], bool] | None = None,
        progress_cb: Callable[[str, int, int], None] | None = None,
    ) -> RuntimeApplyResult:
        """Install newer versions of already-installed runtimes while deferring busy ones."""
        updated: list[str] = []
        deferred: list[str] = []
        failed: dict[str, str] = {}
        easytier_needs_cap_refresh = False

        for item in report.runtimes:
            if not item.is_update:
                continue
            if not self.runtime_manager.list_installed(item.kind):
                continue

            active_dir = self.runtime_manager.get_active_dir(item.kind)
            busy = bool(is_busy_cb and is_busy_cb())
            in_use = bool(active_dir is not None and is_runtime_in_use(active_dir))
            lan_active = bool(
                item.kind == "easytier" and is_lan_active_cb and is_lan_active_cb()
            )
            if busy or in_use or lan_active:
                deferred.append(item.kind)
                continue

            def _rt_progress(
                downloaded: int,
                total: int,
                _kind: str = item.kind,
            ) -> None:
                if progress_cb is not None:
                    progress_cb(_kind, downloaded, total)

            try:
                self.runtime_manager.install_release(
                    item.latest_asset,
                    set_current=True,
                    progress_cb=_rt_progress if progress_cb is not None else None,
                    require_sha256=(item.kind == "easytier"),
                )
            except Exception as exc:  # noqa: BLE001
                failed[item.kind] = str(exc)
                continue

            updated.append(item.kind)
            if item.kind == "easytier":
                easytier_needs_cap_refresh = True

        return RuntimeApplyResult(
            updated=updated,
            deferred=deferred,
            failed=failed,
            easytier_needs_cap_refresh=easytier_needs_cap_refresh,
        )

    def auto_setup_gaming_runtimes(
        self,
        *,
        progress_cb: Callable[[int, int, str, int, int], None] | None = None,
        include_vkd3d: bool = False,
    ) -> list[ReleaseAsset]:
        """Automatically download and activate missing managed Wine, DXVK, and optional VKD3D."""
        missing: list[str] = []
        if not self.runtime_manager.list_installed("wine"):
            missing.append("wine")
        if not self.runtime_manager.list_installed("dxvk"):
            missing.append("dxvk")
        if include_vkd3d and not self.runtime_manager.list_installed("vkd3d"):
            missing.append("vkd3d")

        if not missing:
            return []

        installed: list[ReleaseAsset] = []
        total_steps = len(missing)
        for step_idx, kind in enumerate(missing, start=1):
            releases = self.runtime_manager.fetch_releases(kind, limit=5)
            if not releases:
                raise UpdateError(f"No compatible {kind} release found on GitHub")
            asset = releases[0]

            if progress_cb is not None:
                progress_cb(step_idx, total_steps, kind, 0, asset.size)

            def _step_progress(
                downloaded: int,
                total: int,
                _step: int = step_idx,
                _kind: str = kind,
            ) -> None:
                if progress_cb is not None:
                    progress_cb(_step, total_steps, _kind, downloaded, total)

            self.runtime_manager.install_release(
                asset,
                set_current=True,
                progress_cb=_step_progress if progress_cb is not None else None,
            )
            installed.append(asset)

        return installed
