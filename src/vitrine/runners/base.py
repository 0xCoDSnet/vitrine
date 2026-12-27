"""Runner protocol, launch specification, and runner discovery registry."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from vitrine.core.config import GameEntry
from vitrine.core.paths import AppPaths


@dataclass
class LaunchSpec:
    """Complete specification for launching a game or Wine tool."""

    game_id: str
    argv: list[str]
    env: dict[str, str]
    cwd: str
    prefix_path: Path
    log_file: Path | None = None
    dxvk_conf: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerInfo:
    """Metadata for a discovered Wine or Proton runner."""

    id: str
    name: str
    kind: str
    root: Path | None
    wine_bin: Path
    wineserver_bin: Path | None = None
    wineboot_bin: Path | None = None
    is_managed: bool = False
    is_current: bool = False


@runtime_checkable
class RunnerBackend(Protocol):
    """Protocol implemented by WineRunner (and future UmuProtonRunner)."""

    info: RunnerInfo

    def init_prefix(
        self,
        prefix_path: Path,
        *,
        dxvk_dir: Path | None = None,
        vkd3d_dir: Path | None = None,
        enable_dxvk: bool = True,
        enable_vkd3d: bool = False,
        timeout: float = 120.0,
    ) -> Path: ...

    def build_launch_spec(
        self,
        game: GameEntry,
        paths: AppPaths,
        **kwargs: Any,
    ) -> LaunchSpec: ...

    def build_tool_spec(
        self,
        prefix_path: Path,
        tool_exe: str | Path,
        tool_args: list[str] | None = None,
        **kwargs: Any,
    ) -> LaunchSpec: ...

    def launch_async(
        self,
        spec: LaunchSpec,
        *,
        on_exit: Callable[[int], None] | None = None,
        inherit_stdio: bool = False,
    ) -> subprocess.Popen[bytes]: ...


class RunnerRegistry:
    """Discovers managed Wine builds and system Wine, resolving 'auto'."""

    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths

    def discover(self) -> list[RunnerInfo]:
        """Return all valid managed Wine runtimes plus system Wine if present."""
        runners: list[RunnerInfo] = []
        wine_root = self.paths.runtimes_dir / "wine"

        current_target: Path | None = None
        current_link = wine_root / "current"
        if current_link.exists():
            try:
                current_target = Path(os.path.realpath(current_link))
            except OSError:
                current_target = None

        if wine_root.is_dir():
            try:
                entries = sorted(wine_root.iterdir(), key=lambda p: p.name, reverse=True)
            except OSError:
                entries = []
            for entry in entries:
                if entry.name == "current" or entry.name.startswith("."):
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    continue
                wine_bin = entry / "bin" / "wine"
                if not (wine_bin.is_file() and os.access(wine_bin, os.X_OK)):
                    continue
                ws_cand = entry / "bin" / "wineserver"
                wb_cand = entry / "bin" / "wineboot"
                entry_real = Path(os.path.realpath(entry))
                is_cur = current_target is not None and entry_real == current_target
                runners.append(
                    RunnerInfo(
                        id=entry.name,
                        name=f"Wine ({entry.name})",
                        kind="wine",
                        root=entry,
                        wine_bin=wine_bin,
                        wineserver_bin=ws_cand if ws_cand.is_file() else None,
                        wineboot_bin=wb_cand if wb_cand.is_file() else None,
                        is_managed=True,
                        is_current=is_cur,
                    )
                )

        sys_wine = shutil.which("wine")
        if sys_wine:
            sys_ws = shutil.which("wineserver")
            sys_wb = shutil.which("wineboot")
            runners.append(
                RunnerInfo(
                    id="system",
                    name="System Wine",
                    kind="wine",
                    root=None,
                    wine_bin=Path(sys_wine),
                    wineserver_bin=Path(sys_ws) if sys_ws else None,
                    wineboot_bin=Path(sys_wb) if sys_wb else None,
                    is_managed=False,
                    is_current=False,
                )
            )
        return runners

    def resolve(self, runner_id: str = "auto") -> RunnerInfo | None:
        """Resolve a runner ID ('auto', managed tag, or 'system')."""
        runners = self.discover()
        if not runners:
            return None

        req = (runner_id or "auto").strip()
        if req == "auto":
            for r in runners:
                if r.is_managed and r.is_current:
                    return r
            for r in runners:
                if r.is_managed:
                    return r
            for r in runners:
                if r.id == "system":
                    return r
            return runners[0]

        for r in runners:
            if r.id == req:
                return r
        return None

    def get_backend(self, runner_id: str = "auto") -> RunnerBackend:
        """Instantiate the RunnerBackend for `runner_id`."""
        from vitrine.runners.wine import WineRunner

        info = self.resolve(runner_id)
        if info is None:
            raise FileNotFoundError(
                f"No Wine runner available for selection {runner_id!r}"
            )
        return WineRunner(info)
