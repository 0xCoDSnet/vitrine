"""Installer workflow: Windows path resolution, prefix snapshotting, execution, and candidate ranking."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from vitrine.core.paths import AppPaths
from vitrine.core.prefix import posix_to_wine_path, stop_prefix
from vitrine.installer.lnk_parser import parse_lnk
from vitrine.installer.pe_icon import extract_icon_from_pe
from vitrine.runners.base import RunnerBackend

_NOISE_PREFIXES: tuple[str, ...] = (
    "unins",
    "isuninst",
    "vcredist",
    "vc_redist",
    "dxsetup",
    "directx",
    "redist",
    "crash",
    "dotnet",
    "ndp",
    "ue4prereq",
    "physx",
    "easyanticheat",
)

_WINDOWS_DRIVE_C_RE = re.compile(r"^[cC]:[\\/](.*)$")


@dataclass(frozen=True)
class InstallCandidate:
    """Detected launchable game candidate discovered after running an installer."""

    name: str
    exe_path: Path
    workdir: Path
    args: list[str] = field(default_factory=list)
    icon_path: Path | None = None
    source: str = "exe"
    score: int = 0


def is_noise_executable(name: str) -> bool:
    """Return True if an executable filename matches known installer/redist noise."""
    lower = Path(name).name.lower()
    return any(lower.startswith(prefix) for prefix in _NOISE_PREFIXES)


def resolve_windows_path(
    prefix_path: str | Path,
    win_path: str,
    *,
    must_exist: bool = True,
) -> Path | None:
    """
    Resolve a Windows `C:\\...` path case-insensitively inside `<prefix>/drive_c`.

    Strictly rejects:
      - Non-C: drives (e.g. `Z:\\etc\\passwd`)
      - UNC paths (`\\\\server\\share`)
      - Drive-relative paths (`C:foo`)
      - Any `..` traversal or symlink escaping `drive_c`
    """
    if not isinstance(win_path, str):
        return None
    cleaned = win_path.strip().strip('"').strip()
    if not cleaned or "\x00" in cleaned:
        return None
    if cleaned.startswith(("\\\\", "//")):
        return None

    match = _WINDOWS_DRIVE_C_RE.match(cleaned)
    if not match:
        return None

    rel_raw = match.group(1)
    raw_segments = re.split(r"[\\/]+", rel_raw)
    segments: list[str] = []
    for seg in raw_segments:
        if not seg or seg == ".":
            continue
        if seg == "..":
            return None
        segments.append(seg)

    if not segments:
        return None

    drive_c = Path(prefix_path) / "drive_c"
    if not drive_c.is_dir():
        return None
    drive_c_real = Path(os.path.realpath(drive_c))

    current = drive_c_real
    for seg in segments:
        if not current.is_dir():
            return None
        exact = current / seg
        matched: Path | None = None
        if exact.exists() or exact.is_symlink():
            matched = exact
        else:
            seg_lower = seg.lower()
            try:
                for child in current.iterdir():
                    if child.name.lower() == seg_lower:
                        matched = child
                        break
            except OSError:
                return None

        if matched is None:
            if must_exist:
                return None
            current = current / seg
            continue

        matched_real = Path(os.path.realpath(matched))
        try:
            matched_real.relative_to(drive_c_real)
        except ValueError:
            return None
        current = matched_real

    try:
        Path(os.path.realpath(current)).relative_to(drive_c_real)
    except ValueError:
        return None

    if must_exist and not current.exists():
        return None
    return current


def snapshot_prefix(prefix_path: str | Path) -> set[Path]:
    """
    Snapshot all `.exe` and `.lnk` files under `<prefix>/drive_c`, walking with
    `followlinks=False` and skipping `drive_c/windows`.
    """
    drive_c = Path(prefix_path) / "drive_c"
    if not drive_c.is_dir() or drive_c.is_symlink():
        return set()

    drive_c_real = Path(os.path.realpath(drive_c))
    found: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(
        drive_c_real, topdown=True, followlinks=False
    ):
        is_top = Path(dirpath) == drive_c_real
        filtered: list[str] = []
        for d in dirnames:
            if is_top and d.lower() == "windows":
                continue
            if os.path.islink(os.path.join(dirpath, d)):
                continue
            filtered.append(d)
        dirnames[:] = filtered

        for fname in filenames:
            lower = fname.lower()
            if not lower.endswith((".exe", ".lnk")):
                continue
            fpath = os.path.join(dirpath, fname)
            if os.path.islink(fpath):
                continue
            found.add(Path(fpath))
    return found


def _is_shortcut_location(path: Path, drive_c_real: Path) -> tuple[bool, bool]:
    """Return (is_in_shortcut_dir, is_desktop)."""
    try:
        rel_parts = [p.lower() for p in path.relative_to(drive_c_real).parts]
    except ValueError:
        return False, False
    if "desktop" in rel_parts:
        return True, True
    if "start menu" in rel_parts:
        return True, False
    return False, False


def _is_temp_or_cache_path(path: Path, drive_c_real: Path) -> bool:
    try:
        rel_parts = [p.lower() for p in path.relative_to(drive_c_real).parts]
    except ValueError:
        return False
    return any(p in ("temp", "tmp", "package cache", "installer") for p in rel_parts)


def detect_candidates(
    prefix_path: str | Path,
    before_snapshot: set[Path],
    icons_dir: Path | None = None,
    game_slug: str = "game",
) -> list[InstallCandidate]:
    """
    Diff new `.lnk` and `.exe` files against `before_snapshot`, filter noise,
    rank `.lnk` candidates highest, and extract icons via PE resource parsing.
    """
    pfx = Path(prefix_path)
    drive_c_real = Path(os.path.realpath(pfx / "drive_c"))
    after_snapshot = snapshot_prefix(pfx)
    before_real = {Path(os.path.realpath(p)) for p in before_snapshot}
    new_files = sorted(after_snapshot - before_real)

    candidates: list[InstallCandidate] = []
    seen_exes: set[Path] = set()

    # 1. Process new .lnk shortcuts first (highest signal)
    for fpath in new_files:
        if fpath.suffix.lower() != ".lnk":
            continue
        in_shortcut_dir, is_desktop = _is_shortcut_location(fpath, drive_c_real)
        if not in_shortcut_dir:
            continue
        lnk = parse_lnk(fpath)
        if lnk is None or not lnk.target_path:
            continue
        resolved_exe = resolve_windows_path(pfx, lnk.target_path, must_exist=True)
        if resolved_exe is None or not resolved_exe.is_file():
            continue
        if resolved_exe.suffix.lower() != ".exe":
            continue
        if is_noise_executable(resolved_exe.name) or is_noise_executable(fpath.stem):
            continue

        exe_real = Path(os.path.realpath(resolved_exe))
        if exe_real in seen_exes:
            continue
        seen_exes.add(exe_real)

        workdir = exe_real.parent
        if lnk.working_dir:
            wd = resolve_windows_path(pfx, lnk.working_dir, must_exist=True)
            if wd is not None and wd.is_dir():
                workdir = wd

        args: list[str] = []
        if lnk.arguments:
            try:
                args = shlex.split(lnk.arguments, posix=False)
            except ValueError:
                args = lnk.arguments.split()

        icon_path: Path | None = None
        if icons_dir is not None:
            icon_src = exe_real
            if lnk.icon_location:
                ic_cand = resolve_windows_path(
                    pfx, lnk.icon_location.split(",", 1)[0], must_exist=True
                )
                if ic_cand is not None and ic_cand.is_file():
                    icon_src = ic_cand
            icon_path = extract_icon_from_pe(icon_src, icons_dir / f"{game_slug}.png")

        score = 100 + (10 if is_desktop else 0) + (5 if icon_path is not None else 0)
        candidates.append(
            InstallCandidate(
                name=fpath.stem,
                exe_path=exe_real,
                workdir=workdir,
                args=args,
                icon_path=icon_path,
                source="lnk",
                score=score,
            )
        )

    # 2. Process new raw .exe files not already represented by a .lnk
    for fpath in new_files:
        if fpath.suffix.lower() != ".exe":
            continue
        exe_real = Path(os.path.realpath(fpath))
        if exe_real in seen_exes:
            continue
        if is_noise_executable(exe_real.name):
            continue
        if _is_temp_or_cache_path(exe_real, drive_c_real):
            continue
        seen_exes.add(exe_real)

        icon_path = None
        if icons_dir is not None:
            icon_path = extract_icon_from_pe(
                exe_real, icons_dir / f"{game_slug}-{len(candidates)}.png"
            )

        score = 50
        try:
            rel_lower = str(exe_real.relative_to(drive_c_real)).lower()
            if "program files" in rel_lower or "games" in rel_lower:
                score += 10
        except ValueError:
            pass
        if icon_path is not None:
            score += 5

        candidates.append(
            InstallCandidate(
                name=exe_real.stem,
                exe_path=exe_real,
                workdir=exe_real.parent,
                args=[],
                icon_path=icon_path,
                source="exe",
                score=score,
            )
        )

    candidates.sort(key=lambda c: (-c.score, c.name.lower()))
    return candidates


class InstallerSession:
    """Runs Windows .exe/.msi installers in a prefix and discovers installed games."""

    def __init__(self, paths: AppPaths, runner: RunnerBackend) -> None:
        self.paths = paths
        self.runner = runner

    def run_installer(
        self,
        installer_path: str | Path,
        prefix_path: str | Path,
        *,
        virtual_desktop: bool = True,
        resolution: str = "1280x720",
        on_log: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
        timeout: float = 1800.0,
    ) -> int:
        """
        Execute an `.exe` or `.msi` installer inside `prefix_path`, wait for
        `wineserver -w` so self-extracting child installers finish, and honor
        `cancel_event` and `timeout`.
        """
        inst = Path(installer_path).expanduser().resolve()
        if not inst.is_file():
            raise FileNotFoundError(f"Installer not found: {inst}")
        pfx = Path(prefix_path)

        if inst.suffix.lower() == ".msi":
            spec = self.runner.build_tool_spec(
                pfx,
                "msiexec",
                ["/i", posix_to_wine_path(inst)],
                virtual_desktop=virtual_desktop,
                resolution=resolution,
                desktop_name="VitrineInstaller",
                cwd=inst.parent,
            )
        else:
            spec = self.runner.build_tool_spec(
                pfx,
                inst,
                [],
                virtual_desktop=virtual_desktop,
                resolution=resolution,
                desktop_name="VitrineInstaller",
                cwd=inst.parent,
            )

        deadline = time.monotonic() + max(1.0, float(timeout))
        proc = subprocess.Popen(
            spec.argv,
            cwd=spec.cwd or None,
            env=spec.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        reader_thread: threading.Thread | None = None
        if proc.stdout is not None:
            def _drain() -> None:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    if on_log is not None:
                        try:
                            on_log(raw_line.decode("utf-8", errors="replace").rstrip("\r\n"))
                        except Exception:  # noqa: BLE001, S110
                            pass

            reader_thread = threading.Thread(target=_drain, daemon=True)
            reader_thread.start()

        cancelled = False
        timed_out = False
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.1)

        if cancelled or timed_out:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
            stop_prefix(
                pfx,
                timeout=5.0,
                wineserver_bin=self.runner.info.wineserver_bin,
                wineboot_bin=self.runner.info.wineboot_bin,
            )
            if reader_thread is not None:
                reader_thread.join(timeout=1.0)
            if timed_out:
                raise TimeoutError(f"Installer timed out after {timeout}s")
            return -1

        rc = proc.wait()
        if reader_thread is not None:
            reader_thread.join(timeout=2.0)

        # Wait for wineserver to exit so self-extracting child installers finish
        ws_bin = self.runner.info.wineserver_bin
        if ws_bin is not None and ws_bin.is_file():
            ws_proc = subprocess.Popen(
                [str(ws_bin), "-w"],
                env=spec.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            while ws_proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    ws_proc.terminate()
                    stop_prefix(
                        pfx,
                        timeout=5.0,
                        wineserver_bin=ws_bin,
                        wineboot_bin=self.runner.info.wineboot_bin,
                    )
                    return -1
                if time.monotonic() >= deadline:
                    ws_proc.terminate()
                    stop_prefix(
                        pfx,
                        timeout=5.0,
                        wineserver_bin=ws_bin,
                        wineboot_bin=self.runner.info.wineboot_bin,
                    )
                    raise TimeoutError(f"Installer wineserver wait timed out after {timeout}s")
                time.sleep(0.1)

        return rc

    def detect_candidates(
        self,
        prefix_path: str | Path,
        before_snapshot: set[Path],
        icons_dir: Path | None = None,
        game_slug: str = "game",
    ) -> list[InstallCandidate]:
        return detect_candidates(
            prefix_path,
            before_snapshot,
            icons_dir=icons_dir if icons_dir is not None else self.paths.icons_dir,
            game_slug=game_slug,
        )
