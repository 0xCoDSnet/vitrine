"""WineRunner implementation for prefix init, game launches, and tools."""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from vitrine.core.config import GameEntry
from vitrine.core.display import format_resolution
from vitrine.core.paths import AppPaths
from vitrine.core.prefix import (
    apply_dll_overlays,
    isolate_user_dirs,
    posix_to_wine_path,
    resolve_managed_prefix,
    write_dxvk_config,
)
from vitrine.runners.base import LaunchSpec, RunnerInfo


class WineRunner:
    """RunnerBackend for managed and system Wine builds."""

    def __init__(self, info: RunnerInfo) -> None:
        self.info = info

    def _base_wine_env(
        self,
        prefix_path: Path,
        base_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        env = dict(base_env if base_env is not None else os.environ)
        env["WINEPREFIX"] = str(prefix_path)
        env["WINEARCH"] = "win64"
        env["WINEFSYNC"] = "1"
        env.setdefault("LANG", "en_US.UTF-8")
        env.setdefault("LC_ALL", "en_US.UTF-8")
        return env

    def init_prefix(
        self,
        prefix_path: Path,
        *,
        dxvk_dir: Path | None = None,
        vkd3d_dir: Path | None = None,
        enable_dxvk: bool = True,
        enable_vkd3d: bool = False,
        timeout: float = 120.0,
    ) -> Path:
        """
        Initialize a Win64 Wine prefix, wait for wineserver, isolate user dirs,
        and apply DXVK/VKD3D DLL overlays.
        """
        pfx = Path(prefix_path)
        pfx.mkdir(parents=True, exist_ok=True)

        env = self._base_wine_env(pfx)
        env["WAYLAND_DISPLAY"] = "disabled"
        env["WINEDLLOVERRIDES"] = "mscoree,mshtml=;winemenubuilder.exe=d"
        env["WINEDEBUG"] = "-all"

        if self.info.wineboot_bin is not None and self.info.wineboot_bin.is_file():
            boot_cmd = [str(self.info.wineboot_bin), "--init"]
        else:
            boot_cmd = [str(self.info.wine_bin), "wineboot", "--init"]

        subprocess.run(
            boot_cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )

        if self.info.wineserver_bin is not None and self.info.wineserver_bin.is_file():
            try:
                subprocess.run(
                    [str(self.info.wineserver_bin), "-w"],
                    check=False,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=min(30.0, timeout),
                )
            except subprocess.TimeoutExpired:
                pass

        isolate_user_dirs(pfx)
        apply_dll_overlays(
            pfx,
            dxvk_dir=dxvk_dir,
            vkd3d_dir=vkd3d_dir,
            enable_dxvk=enable_dxvk,
            enable_vkd3d=enable_vkd3d,
        )
        return pfx

    def build_launch_spec(
        self,
        game: GameEntry,
        paths: AppPaths,
        *,
        dxvk_dir: Path | None = None,
        vkd3d_dir: Path | None = None,
        log_file: str | Path | None = None,
        display_override: str | None = None,
        base_env: Mapping[str, str] | None = None,
        apply_overlays: bool = False,
    ) -> LaunchSpec:
        """Build a LaunchSpec for running `game` under Wine."""
        prefix_path = resolve_managed_prefix(paths, game.prefix)
        res_str = format_resolution(game.resolution)

        if apply_overlays:
            apply_dll_overlays(
                prefix_path,
                dxvk_dir=dxvk_dir,
                vkd3d_dir=vkd3d_dir,
                enable_dxvk=(game.renderer == "dxvk"),
                enable_vkd3d=game.vkd3d,
            )

        env = self._base_wine_env(prefix_path, base_env=base_env)

        use_virtual_desktop = game.window_mode == "virtual_desktop"
        if game.display_driver == "wayland" and not use_virtual_desktop:
            env.pop("DISPLAY", None)
            if not env.get("WAYLAND_DISPLAY") or env.get("WAYLAND_DISPLAY") == "disabled":
                env["WAYLAND_DISPLAY"] = os.environ.get("WAYLAND_DISPLAY") or "wayland-0"
        else:
            env["WAYLAND_DISPLAY"] = "disabled"
            env["DISPLAY"] = display_override or env.get("DISPLAY") or ":0"

        overrides: list[str] = []
        dxvk_conf: Path | None = None
        if game.renderer == "dxvk":
            overrides.append("d3d8,d3d9,d3d10core,d3d11,dxgi=n,b")
            dxvk_conf = write_dxvk_config(paths, game)
            env["DXVK_CONFIG_FILE"] = str(dxvk_conf)
            if game.dxvk_hud in ("fps", "full"):
                env["DXVK_HUD"] = game.dxvk_hud
            else:
                env.pop("DXVK_HUD", None)
        else:
            overrides.append("d3d8,d3d9,d3d10core,d3d11,dxgi=b")
            env.pop("DXVK_CONFIG_FILE", None)
            env.pop("DXVK_HUD", None)

        if game.vkd3d:
            overrides.append("d3d12,d3d12core=n,b")
        else:
            overrides.append("d3d12,d3d12core=b")

        overrides.append("mscoree,mshtml=")
        overrides.append("winemenubuilder.exe=d")
        env["WINEDLLOVERRIDES"] = ";".join(overrides)

        argv: list[str] = [str(self.info.wine_bin)]
        if use_virtual_desktop:
            argv.extend(["explorer", f"/desktop={game.id},{res_str}"])
        argv.append(posix_to_wine_path(game.exe))
        if game.args:
            argv.extend(game.args)

        for k, v in game.env.items():
            if k == "DISPLAY" and game.display_driver == "wayland" and not use_virtual_desktop:
                continue
            env[k] = v

        if display_override is not None and (
            game.display_driver != "wayland" or use_virtual_desktop
        ):
            env["DISPLAY"] = display_override

        if log_file is not None:
            resolved_log = Path(log_file)
        else:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            resolved_log = paths.logs_dir / f"{prefix_path.name}_{ts}.log"

        cwd = game.workdir or (str(Path(game.exe).parent) if game.exe else str(prefix_path))
        return LaunchSpec(
            game_id=game.id,
            argv=argv,
            env=env,
            cwd=cwd,
            prefix_path=prefix_path,
            log_file=resolved_log,
            dxvk_conf=dxvk_conf,
            extra={
                "runner": self.info.id,
                "window_mode": game.window_mode,
                "renderer": game.renderer,
                "vkd3d": game.vkd3d,
                "display_driver": game.display_driver,
            },
        )

    def build_tool_spec(
        self,
        prefix_path: Path,
        tool_exe: str | Path,
        tool_args: list[str] | None = None,
        *,
        virtual_desktop: bool = False,
        resolution: str = "1280x720",
        desktop_name: str = "VitrineTool",
        log_file: str | Path | None = None,
        base_env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> LaunchSpec:
        """Build a LaunchSpec for running a Wine tool (winecfg, msiexec, installer .exe)."""
        pfx = Path(prefix_path)
        env = self._base_wine_env(pfx, base_env=base_env)
        env["WAYLAND_DISPLAY"] = "disabled"
        env["DISPLAY"] = env.get("DISPLAY") or ":0"
        env["WINEDLLOVERRIDES"] = "mscoree,mshtml=;winemenubuilder.exe=d"

        argv: list[str] = [str(self.info.wine_bin)]
        if virtual_desktop:
            res_str = format_resolution(resolution)
            argv.extend(["explorer", f"/desktop={desktop_name},{res_str}"])

        tool_str = str(tool_exe)
        if "/" in tool_str or "\\" in tool_str:
            argv.append(posix_to_wine_path(tool_str))
        else:
            argv.append(tool_str)

        if tool_args:
            argv.extend(str(a) for a in tool_args)

        resolved_cwd = str(cwd) if cwd is not None else str(pfx)
        resolved_log = Path(log_file) if log_file is not None else None
        return LaunchSpec(
            game_id=f"tool:{Path(tool_str).name}",
            argv=argv,
            env=env,
            cwd=resolved_cwd,
            prefix_path=pfx,
            log_file=resolved_log,
            extra={"runner": self.info.id, "virtual_desktop": virtual_desktop},
        )

    def launch_async(
        self,
        spec: LaunchSpec,
        *,
        on_exit: Callable[[int], None] | None = None,
        inherit_stdio: bool = False,
    ) -> subprocess.Popen[bytes]:
        """Spawn a process asynchronously from a LaunchSpec."""
        if inherit_stdio or spec.log_file is None:
            proc = subprocess.Popen(
                spec.argv,
                cwd=spec.cwd or None,
                env=spec.env,
                start_new_session=True,
            )
        else:
            spec.log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(spec.log_file, "wb") as log_fh:
                proc = subprocess.Popen(
                    spec.argv,
                    cwd=spec.cwd or None,
                    env=spec.env,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )

        if on_exit is not None:
            def _waiter() -> None:
                rc = proc.wait()
                try:
                    on_exit(rc)
                except Exception:  # noqa: BLE001, S110
                    pass

            thread = threading.Thread(target=_waiter, daemon=True)
            thread.start()

        return proc
