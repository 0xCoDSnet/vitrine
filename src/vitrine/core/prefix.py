"""Wine prefix isolation, safety checks, DLL overlays, DXVK config, and process control."""

from __future__ import annotations

import errno
import os
import re
import select
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from vitrine.core.config import (
    DXVK_VSYNC_MODES,
    ID_RE,
    GameEntry,
    slugify_id,
    validate_id,
)
from vitrine.core.paths import AppPaths

MANAGED_USER_DIRS: tuple[str, ...] = (
    "Desktop",
    "Documents",
    "Downloads",
    "Music",
    "Pictures",
    "Videos",
    "Templates",
    "My Documents",
)

DXVK_DLLS: tuple[str, ...] = (
    "d3d8.dll",
    "d3d9.dll",
    "d3d10core.dll",
    "d3d11.dll",
    "dxgi.dll",
)

VKD3D_DLLS: tuple[str, ...] = (
    "d3d12.dll",
    "d3d12core.dll",
)

ORIG_SUFFIX = ".vitrine-orig"


def posix_to_wine_path(path: str | Path) -> str:
    """Convert a POSIX path into a Wine Z:\\... path."""
    s = str(path)
    if re.match(r"^[A-Za-z]:\\", s):
        return s
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = p.resolve()
    return "Z:" + str(p).replace("/", "\\")


# ---------------------------------------------------------------------------
# Managed Prefix Path Safety
# ---------------------------------------------------------------------------


def resolve_managed_prefix(paths: AppPaths, prefix_name: str) -> Path:
    """
    Resolve a managed prefix name inside paths.prefixes_dir.

    Enforces validate_id(prefix_name) and verifies that the resolved path
    is a direct child of realpath(paths.prefixes_dir).
    """
    validate_id(prefix_name)
    base_real = Path(os.path.realpath(paths.prefixes_dir))
    candidate = paths.prefixes_dir / prefix_name
    cand_real = Path(os.path.realpath(candidate))
    if cand_real.parent != base_real or cand_real == base_real:
        raise ValueError(
            f"Prefix {prefix_name!r} resolves outside managed prefixes directory"
        )
    return base_real / prefix_name


def is_managed_prefix(paths: AppPaths, prefix_path: str | Path) -> bool:
    """
    Return True iff `prefix_path` resolves to a direct child of
    realpath(paths.prefixes_dir) with a valid prefix identifier.

    Rejects prefix-lookalike directories (e.g. /prefixes2/foo), nested paths,
    and symlinks escaping paths.prefixes_dir.
    """
    try:
        p = Path(prefix_path)
        if p.is_symlink():
            return False
        base_real = Path(os.path.realpath(paths.prefixes_dir))
        p_real = Path(os.path.realpath(p))
    except (OSError, ValueError):
        return False
    return (
        p_real.parent == base_real
        and p_real != base_real
        and ID_RE.fullmatch(p_real.name) is not None
    )


# ---------------------------------------------------------------------------
# Isolation, Disk Usage, Clone, Delete
# ---------------------------------------------------------------------------


def isolate_user_dirs(prefix_path: str | Path) -> list[Path]:
    """
    Replace symlinks under drive_c/users/*/<UserDir> that point outside the
    prefix (such as $HOME) with real directories inside the prefix.

    Returns the list of newly isolated directory paths.
    """
    pfx = Path(prefix_path)
    pfx_real = Path(os.path.realpath(pfx))
    users_dir = pfx / "drive_c" / "users"
    if not users_dir.is_dir() or users_dir.is_symlink():
        return []

    isolated: list[Path] = []
    try:
        user_entries = list(users_dir.iterdir())
    except OSError:
        return []

    for user_dir in user_entries:
        if user_dir.is_symlink() or not user_dir.is_dir():
            continue
        for dirname in MANAGED_USER_DIRS:
            entry = user_dir / dirname
            if not entry.is_symlink():
                continue
            target_real = Path(os.path.realpath(entry))
            try:
                target_real.relative_to(pfx_real)
                inside = True
            except ValueError:
                inside = False
            if not inside:
                entry.unlink()
                entry.mkdir(parents=True, exist_ok=True)
                isolated.append(entry)
    return isolated


def prefix_disk_usage(prefix_path: str | Path) -> int:
    """
    Compute total regular-file bytes inside `prefix_path` without following
    symlinks and without traversing `dosdevices` (so z: -> / is never scanned).
    """
    pfx = Path(prefix_path)
    if pfx.is_symlink() or not pfx.is_dir():
        return 0

    total = 0
    for dirpath, dirnames, filenames in os.walk(pfx, topdown=True, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d.lower() != "dosdevices"
            and not os.path.islink(os.path.join(dirpath, d))
        ]
        for fname in filenames:
            fpath = os.path.join(dirpath, fname)
            try:
                st = os.lstat(fpath)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def clone_prefix_cow(paths: AppPaths, src_prefix: str | Path, dst_name: str) -> Path:
    """
    Clone an existing prefix into a new managed prefix using `cp -a --reflink=auto`.

    Refuses if the source prefix is currently running or if the destination exists.
    """
    src = Path(src_prefix)
    if not src.is_dir():
        raise FileNotFoundError(f"Source prefix not found: {src}")
    if is_prefix_running(src):
        raise RuntimeError(f"Cannot clone running prefix: {src}")

    dst = resolve_managed_prefix(paths, dst_name)
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"Destination prefix already exists: {dst}")

    paths.prefixes_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir = dst.parent / f".tmp-clone-{dst.name}-{os.getpid()}"
    if tmp_dir.exists():
        shutil.rmtree(tmp_dir, ignore_errors=True)
    try:
        subprocess.run(
            ["cp", "-a", "--reflink=auto", str(src), str(tmp_dir)],
            check=True,
        )
        os.replace(tmp_dir, dst)
    except BaseException:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return dst


def delete_prefix(paths: AppPaths, prefix_path: str | Path) -> None:
    """
    Safely delete a managed Wine prefix.

    Refuses if `prefix_path` is not a managed prefix under paths.prefixes_dir
    or if the prefix is currently running. Strips read-only permissions using
    os.lstat without ever calling chmod on symlinks.
    """
    if not is_managed_prefix(paths, prefix_path):
        raise ValueError(f"Refusing to delete non-managed prefix path: {prefix_path}")
    pfx = Path(prefix_path)
    if is_prefix_running(pfx):
        raise RuntimeError(f"Cannot delete running prefix: {pfx}")
    if not pfx.exists():
        return

    root_st = os.lstat(pfx)
    if stat.S_ISLNK(root_st.st_mode):
        raise ValueError(f"Refusing to delete symlinked prefix path: {pfx}")
    if stat.S_ISDIR(root_st.st_mode):
        os.chmod(pfx, root_st.st_mode | 0o700)

    for dirpath, dirnames, filenames in os.walk(pfx, topdown=True, followlinks=False):
        safe_dirs: list[str] = []
        for d in dirnames:
            dp = os.path.join(dirpath, d)
            try:
                st = os.lstat(dp)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISDIR(st.st_mode):
                try:
                    os.chmod(dp, st.st_mode | 0o700)
                except OSError:
                    pass
                safe_dirs.append(d)
        dirnames[:] = safe_dirs

        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if stat.S_ISREG(st.st_mode):
                try:
                    os.chmod(fp, st.st_mode | 0o600)
                except OSError:
                    pass

    shutil.rmtree(pfx)


# ---------------------------------------------------------------------------
# Single-Writer DLL Overlays (DXVK / VKD3D)
# ---------------------------------------------------------------------------


def _atomic_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _apply_overlay_group(
    pfx: Path,
    src_root: Path | None,
    arch_map: tuple[tuple[tuple[str, ...], str], ...],
    dll_names: tuple[str, ...],
    enable: bool,
) -> None:
    if enable:
        if src_root is None or not Path(src_root).is_dir():
            return
        root = Path(src_root)
        for candidate_subs, win_sub in arch_map:
            src_dir: Path | None = None
            for sub in candidate_subs:
                cand = root / sub
                if cand.is_dir():
                    src_dir = cand
                    break
            if src_dir is None:
                continue
            dst_dir = pfx / "drive_c" / "windows" / win_sub
            dst_dir.mkdir(parents=True, exist_ok=True)
            for dll_name in dll_names:
                src_dll = src_dir / dll_name
                if not src_dll.is_file():
                    continue
                target = dst_dir / dll_name
                backup = dst_dir / f"{dll_name}{ORIG_SUFFIX}"
                if target.exists() and not target.is_symlink() and not backup.exists():
                    _atomic_copy_file(target, backup)

                src_st = src_dll.stat()
                need_copy = True
                if target.exists() and not target.is_symlink():
                    try:
                        tgt_st = target.stat()
                        if (
                            tgt_st.st_size == src_st.st_size
                            and int(tgt_st.st_mtime) == int(src_st.st_mtime)
                        ):
                            need_copy = False
                    except OSError:
                        need_copy = True
                if need_copy:
                    _atomic_copy_file(src_dll, target)
    else:
        for _, win_sub in arch_map:
            dst_dir = pfx / "drive_c" / "windows" / win_sub
            if not dst_dir.is_dir():
                continue
            for dll_name in dll_names:
                target = dst_dir / dll_name
                backup = dst_dir / f"{dll_name}{ORIG_SUFFIX}"
                if backup.is_file() and not backup.is_symlink():
                    os.replace(backup, target)


def apply_dll_overlays(
    prefix_path: str | Path,
    *,
    dxvk_dir: Path | None = None,
    vkd3d_dir: Path | None = None,
    enable_dxvk: bool = True,
    enable_vkd3d: bool = False,
) -> None:
    """
    Apply or revert DXVK and VKD3D-Proton DLL overlays in a Wine prefix.

    Backs up stock Wine DLLs to `<dll>.vitrine-orig` before overwriting, and
    cleanly restores `<dll>.vitrine-orig` when an overlay is disabled.
    """
    pfx = Path(prefix_path)
    _apply_overlay_group(
        pfx,
        dxvk_dir,
        ((("x64",), "system32"), (("x32",), "syswow64")),
        DXVK_DLLS,
        enable_dxvk,
    )
    _apply_overlay_group(
        pfx,
        vkd3d_dir,
        ((("x64",), "system32"), (("x86", "x32"), "syswow64")),
        VKD3D_DLLS,
        enable_vkd3d,
    )


# ---------------------------------------------------------------------------
# DXVK Anti-Freeze Config Generator
# ---------------------------------------------------------------------------


def write_dxvk_config(
    paths: AppPaths,
    game: GameEntry | Mapping[str, Any],
    conf_name: str | None = None,
) -> Path:
    """Generate an anti-freeze dxvk.conf in paths.dxvk_conf_dir."""
    paths.dxvk_conf_dir.mkdir(parents=True, exist_ok=True)

    if isinstance(game, GameEntry):
        gid = game.id
        gname = game.name
        vsync_raw = game.dxvk_vsync
        fps_raw = game.fps_limit
    else:
        gid = str(game.get("id") or "game")
        gname = str(game.get("name") or gid)
        vsync_raw = str(game.get("dxvk_vsync") or "off")
        fps_raw = game.get("fps_limit", 0)

    safe_name = slugify_id(conf_name or gid)
    out_path = paths.dxvk_conf_dir / f"{safe_name}.conf"

    vsync = vsync_raw.strip().lower()
    if vsync not in DXVK_VSYNC_MODES:
        vsync = "off"
    try:
        fps_limit = max(0, int(fps_raw))
    except (TypeError, ValueError):
        fps_limit = 0

    lines = [
        f"# Auto-generated DXVK config for {gname}",
        "dxvk.enablePresentTiming = False",
        "dxvk.allowFse = False",
        "d3d9.deviceLossOnFocusLoss = False",
    ]
    if vsync == "off":
        lines.append("d3d9.presentInterval = 0")
        lines.append("dxgi.syncInterval = 0")
    elif vsync == "on":
        lines.append("d3d9.presentInterval = 1")
        lines.append("dxgi.syncInterval = 1")

    if fps_limit > 0:
        lines.append(f"dxvk.maxFrameRate = {fps_limit}")
        lines.append(f"d3d9.maxFrameRate = {fps_limit}")
        lines.append(f"dxgi.maxFrameRate = {fps_limit}")

    content = "\n".join(lines) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=paths.dxvk_conf_dir,
            prefix=f".{safe_name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return out_path


# ---------------------------------------------------------------------------
# Process Lifecycle
# ---------------------------------------------------------------------------


def wineserver_socket_path(prefix_path: str | Path) -> Path | None:
    """Return the expected Wine server Unix socket path for an existing prefix."""
    p = Path(prefix_path)
    try:
        st = os.stat(p)
    except OSError:
        return None
    return Path(f"/tmp/.wine-{os.getuid()}/server-{st.st_dev:x}-{st.st_ino:x}/socket")


def is_wineserver_running(prefix_path: str | Path) -> bool:
    """Check if a prefix's wineserver is actively listening via AF_UNIX connect."""
    sock_path = wineserver_socket_path(prefix_path)
    if sock_path is None or not sock_path.exists():
        return False

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.setblocking(False)
        try:
            sock.connect(str(sock_path))
            return True
        except OSError as exc:
            if exc.errno in (errno.EINPROGRESS, errno.EAGAIN, errno.EWOULDBLOCK):
                _, writable, _ = select.select([], [sock], [], 0.2)
                if writable:
                    err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    return err == 0
                return False
            return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _is_wine_process(proc_dir: Path, runtimes_dir: Path | None = None) -> bool:
    """Return True if /proc/<pid> belongs to a Wine binary or Windows .exe."""
    rt_root: Path | None = None
    if runtimes_dir is not None:
        try:
            rt_root = Path(os.path.realpath(runtimes_dir))
        except OSError:
            rt_root = None

    try:
        exe_real = Path(os.path.realpath(proc_dir / "exe"))
        exe_name = exe_real.name.lower()
        if rt_root is not None:
            try:
                exe_real.relative_to(rt_root)
                return True
            except ValueError:
                pass
        if exe_name.startswith("wine") or exe_name == "wineserver":
            return True
    except OSError:
        pass

    try:
        cmdline_raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return False
    if not cmdline_raw:
        return False

    argv0 = cmdline_raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()
    if not argv0:
        return False
    if rt_root is not None:
        try:
            Path(os.path.realpath(argv0)).relative_to(rt_root)
            return True
        except (OSError, ValueError):
            pass

    base0 = argv0.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base0.startswith("wine") or base0 == "wineserver" or base0.endswith(".exe")


def _pid_matches_prefix(
    pid: int,
    resolved_prefix: Path,
    *,
    proc_root: Path = Path("/proc"),
    runtimes_dir: Path | None = None,
) -> bool:
    """Verify UID, non-zombie state, exact WINEPREFIX match, and Wine binary filter."""
    if pid == os.getpid() or pid == os.getppid():
        return False
    proc_dir = proc_root / str(pid)
    try:
        st = os.stat(proc_dir)
    except OSError:
        return False
    if st.st_uid != os.getuid():
        return False

    try:
        stat_txt = (proc_dir / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    rparen = stat_txt.rfind(")")
    if rparen == -1:
        return False
    rest = stat_txt[rparen + 2 :].lstrip()
    if not rest or rest[0] == "Z":
        return False

    try:
        env_raw = (proc_dir / "environ").read_bytes()
    except OSError:
        return False

    matched_prefix = False
    for kv in env_raw.split(b"\x00"):
        if not kv.startswith(b"WINEPREFIX="):
            continue
        raw_val = kv.split(b"=", 1)[1].decode("utf-8", errors="replace").strip()
        if not raw_val:
            continue
        try:
            if Path(os.path.realpath(raw_val)) == resolved_prefix:
                matched_prefix = True
                break
        except (OSError, RuntimeError, ValueError):
            continue
    if not matched_prefix:
        return False

    return _is_wine_process(proc_dir, runtimes_dir=runtimes_dir)


def find_prefix_pids(
    prefix_path: str | Path,
    *,
    proc_root: Path = Path("/proc"),
    runtimes_dir: Path | None = None,
) -> list[int]:
    """Scan /proc/<pid> for live Wine processes belonging to `prefix_path`."""
    if not proc_root.is_dir():
        return []
    try:
        resolved_prefix = Path(os.path.realpath(prefix_path))
    except (OSError, RuntimeError, ValueError):
        return []

    pids: list[int] = []
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if _pid_matches_prefix(
            pid,
            resolved_prefix,
            proc_root=proc_root,
            runtimes_dir=runtimes_dir,
        ):
            pids.append(pid)
    pids.sort()
    return pids


def is_prefix_running(
    prefix_path: str | Path,
    *,
    proc_root: Path = Path("/proc"),
    runtimes_dir: Path | None = None,
) -> bool:
    """Return True if a prefix's wineserver socket or any Wine process is running."""
    return is_wineserver_running(prefix_path) or bool(
        find_prefix_pids(prefix_path, proc_root=proc_root, runtimes_dir=runtimes_dir)
    )


def _wait_pids_gone(
    prefix_path: Path,
    deadline: float,
    *,
    proc_root: Path = Path("/proc"),
    runtimes_dir: Path | None = None,
) -> bool:
    while time.monotonic() < deadline:
        if not find_prefix_pids(
            prefix_path, proc_root=proc_root, runtimes_dir=runtimes_dir
        ):
            return True
        time.sleep(0.1)
    return not find_prefix_pids(
        prefix_path, proc_root=proc_root, runtimes_dir=runtimes_dir
    )


def stop_prefix(
    prefix_path: str | Path,
    timeout: float = 6.0,
    wineserver_bin: str | Path | None = None,
    *,
    wineboot_bin: str | Path | None = None,
    proc_root: Path = Path("/proc"),
    runtimes_dir: Path | None = None,
) -> bool:
    """
    Reliably stop a running Wine prefix:
      1. If wineserver is listening and wineserver_bin is available:
         wineserver -k -> wineboot -f -k -> wineserver -k9.
      2. Sweep remaining Wine processes via find_prefix_pids: SIGTERM then SIGKILL.
    Returns True if stopped (or not running), False if still alive after timeout.
    """
    pfx = Path(prefix_path)
    if not is_prefix_running(pfx, proc_root=proc_root, runtimes_dir=runtimes_dir):
        return True

    env = os.environ.copy()
    env["WAYLAND_DISPLAY"] = "disabled"
    env.update(
        {
            "WINEPREFIX": str(pfx),
            "WINEARCH": "win64",
            "WINEDLLOVERRIDES": "mscoree,mshtml=;winemenubuilder.exe=d",
            "WINEDEBUG": "-all",
        }
    )

    ws_path: Path | None = Path(wineserver_bin) if wineserver_bin else None
    if ws_path is None:
        sys_ws = shutil.which("wineserver")
        ws_path = Path(sys_ws) if sys_ws else None

    wb_path: Path | None = Path(wineboot_bin) if wineboot_bin else None
    if wb_path is None and ws_path is not None:
        cand = ws_path.parent / "wineboot"
        if cand.is_file():
            wb_path = cand

    total_deadline = time.monotonic() + max(0.5, float(timeout))

    if is_wineserver_running(pfx) and ws_path is not None and ws_path.is_file():
        try:
            subprocess.run(
                [str(ws_path), "-k"],
                check=False,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2.0,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        stage_end = min(total_deadline, time.monotonic() + 1.5)
        while time.monotonic() < stage_end:
            if not is_prefix_running(pfx, proc_root=proc_root, runtimes_dir=runtimes_dir):
                return True
            if not is_wineserver_running(pfx):
                break
            time.sleep(0.1)

        if is_wineserver_running(pfx) and wb_path is not None and wb_path.is_file():
            rem = max(0.3, total_deadline - time.monotonic())
            try:
                subprocess.run(
                    [str(wb_path), "-f", "-k"],
                    check=False,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=min(2.0, rem),
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            stage_end = min(total_deadline, time.monotonic() + 1.5)
            while time.monotonic() < stage_end:
                if not is_prefix_running(
                    pfx, proc_root=proc_root, runtimes_dir=runtimes_dir
                ):
                    return True
                if not is_wineserver_running(pfx):
                    break
                time.sleep(0.1)

        if is_wineserver_running(pfx):
            try:
                subprocess.run(
                    [str(ws_path), "-k9"],
                    check=False,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=2.0,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            stage_end = min(total_deadline, time.monotonic() + 1.0)
            while time.monotonic() < stage_end:
                if not is_prefix_running(
                    pfx, proc_root=proc_root, runtimes_dir=runtimes_dir
                ):
                    return True
                if not is_wineserver_running(pfx):
                    break
                time.sleep(0.1)

    resolved_pfx = Path(os.path.realpath(pfx))
    pids = find_prefix_pids(pfx, proc_root=proc_root, runtimes_dir=runtimes_dir)
    if pids:
        for pid in pids:
            if _pid_matches_prefix(
                pid, resolved_pfx, proc_root=proc_root, runtimes_dir=runtimes_dir
            ):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
        _wait_pids_gone(
            pfx,
            max(time.monotonic() + 0.3, min(total_deadline, time.monotonic() + 1.0)),
            proc_root=proc_root,
            runtimes_dir=runtimes_dir,
        )

        survivors = find_prefix_pids(pfx, proc_root=proc_root, runtimes_dir=runtimes_dir)
        if survivors:
            for pid in survivors:
                if _pid_matches_prefix(
                    pid, resolved_pfx, proc_root=proc_root, runtimes_dir=runtimes_dir
                ):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
            _wait_pids_gone(
                pfx,
                max(time.monotonic() + 0.3, min(total_deadline, time.monotonic() + 1.0)),
                proc_root=proc_root,
                runtimes_dir=runtimes_dir,
            )

    return not is_prefix_running(pfx, proc_root=proc_root, runtimes_dir=runtimes_dir)


# ---------------------------------------------------------------------------
# Prefix Logs
# ---------------------------------------------------------------------------


def list_logs_for_prefix(paths: AppPaths, prefix_name: str) -> list[Path]:
    """Return log files matching `<prefix_name>_*.log` sorted newest first."""
    if not paths.logs_dir.is_dir():
        return []
    matches: list[tuple[float, Path]] = []
    prefix_pat = f"{prefix_name}_"
    try:
        entries = list(paths.logs_dir.iterdir())
    except OSError:
        return []
    for p in entries:
        if p.is_file() and p.name.startswith(prefix_pat) and p.suffix == ".log":
            try:
                matches.append((p.stat().st_mtime, p))
            except OSError:
                continue
    matches.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in matches]


def latest_log_for_prefix(paths: AppPaths, prefix_name: str) -> Path | None:
    """Return the most recent log file for `prefix_name`, or None."""
    logs = list_logs_for_prefix(paths, prefix_name)
    return logs[0] if logs else None
