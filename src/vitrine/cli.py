"""Command-line interface for Vitrine."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from vitrine import __version__
from vitrine.core.config import (
    GameEntry,
    load_config,
    slugify_id,
    update_config,
    validate_id,
)
from vitrine.core.paths import AppPaths, resolve_paths
from vitrine.core.prefix import (
    is_prefix_running,
    resolve_managed_prefix,
    stop_prefix,
)
from vitrine.installer.wizard import InstallerSession, snapshot_prefix
from vitrine.runners.base import RunnerRegistry
from vitrine.runners.manager import RuntimeManager


def _check_ui() -> int:
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk  # type: ignore[import-not-found]

        _ = (Gtk, Adw)
        print("GTK4 + libadwaita UI dependencies are available.")
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"UI dependencies unavailable: {exc}", file=sys.stderr)
        return 1


def _launch_gui(paths: AppPaths, installer_file: Path | None = None) -> int:
    try:
        from vitrine.ui import app as ui_app  # type: ignore[import-not-found]
    except ImportError:
        print(
            "Vitrine GUI module (vitrine.ui.app) is not installed.",
            file=sys.stderr,
        )
        return 1
    return int(ui_app.main(paths=paths, installer_file=installer_file) or 0)


def _cmd_list(paths: AppPaths) -> int:
    cfg = load_config(paths)
    if not cfg.games:
        print("No games configured.")
        return 0
    for gid in sorted(cfg.games.keys()):
        game = cfg.games[gid]
        pfx = resolve_managed_prefix(paths, game.prefix)
        status = "running" if is_prefix_running(pfx) else "stopped"
        print(f"{game.id}\t{status}\t{game.name}\t{game.exe}")
    return 0


def _cmd_run(paths: AppPaths, game_id: str) -> int:
    validate_id(game_id)
    cfg = load_config(paths)
    game = cfg.games.get(game_id)
    if game is None:
        print(f"Game not found: {game_id}", file=sys.stderr)
        return 1
    registry = RunnerRegistry(paths)
    runner_choice = game.runner if game.runner != "auto" else cfg.settings.default_runner
    runner = registry.get_backend(runner_choice)
    mgr = RuntimeManager(paths)
    dxvk_dir = mgr.get_active_dxvk_dir()
    vkd3d_dir = mgr.get_active_vkd3d_dir()
    pfx = resolve_managed_prefix(paths, game.prefix)
    if not (pfx / "drive_c").is_dir():
        runner.init_prefix(
            pfx,
            dxvk_dir=dxvk_dir,
            vkd3d_dir=vkd3d_dir,
            enable_dxvk=(game.renderer == "dxvk"),
            enable_vkd3d=game.vkd3d,
        )
    spec = runner.build_launch_spec(
        game,
        paths,
        dxvk_dir=dxvk_dir,
        vkd3d_dir=vkd3d_dir,
        apply_overlays=True,
    )
    proc = runner.launch_async(spec)
    return proc.wait()


def _cmd_stop(paths: AppPaths, game_id: str) -> int:
    validate_id(game_id)
    cfg = load_config(paths)
    game = cfg.games.get(game_id)
    if game is None:
        print(f"Game not found: {game_id}", file=sys.stderr)
        return 1
    pfx = resolve_managed_prefix(paths, game.prefix)
    registry = RunnerRegistry(paths)
    info = registry.resolve(game.runner)
    stopped = stop_prefix(
        pfx,
        wineserver_bin=info.wineserver_bin if info else None,
        wineboot_bin=info.wineboot_bin if info else None,
        runtimes_dir=paths.runtimes_dir,
    )
    if not stopped:
        print(f"Failed to stop prefix for {game_id}", file=sys.stderr)
        return 1
    print(f"Stopped {game_id}")
    return 0


def _cmd_install_headless(
    paths: AppPaths,
    installer_file: Path,
    *,
    name: str | None = None,
    game_id: str | None = None,
    virtual_desktop: bool = True,
) -> int:
    paths.ensure_dirs()
    cfg = load_config(paths)
    slug = validate_id(game_id) if game_id else slugify_id(name or installer_file.stem)
    pfx = resolve_managed_prefix(paths, slug)

    registry = RunnerRegistry(paths)
    runner = registry.get_backend(cfg.settings.default_runner)
    mgr = RuntimeManager(paths)

    if not (pfx / "drive_c").is_dir():
        runner.init_prefix(
            pfx,
            dxvk_dir=mgr.get_active_dxvk_dir(),
            vkd3d_dir=mgr.get_active_vkd3d_dir(),
            enable_dxvk=True,
        )

    before = snapshot_prefix(pfx)
    session = InstallerSession(paths, runner)
    rc = session.run_installer(
        installer_file,
        pfx,
        virtual_desktop=virtual_desktop,
        on_log=print,
    )
    candidates = session.detect_candidates(pfx, before, game_slug=slug)
    if not candidates:
        print(
            f"Installer finished (exit {rc}), but no launchable executable was detected.",
            file=sys.stderr,
        )
        return 1

    best = candidates[0]
    entry = GameEntry(
        id=slug,
        name=name or best.name,
        exe=str(best.exe_path),
        workdir=str(best.workdir),
        prefix=slug,
        icon=str(best.icon_path) if best.icon_path else "",
        args=list(best.args),
    )
    update_config(paths, lambda c: c.games.__setitem__(entry.id, entry))
    print(f"Installed {entry.name} ({entry.id}) -> {entry.exe}")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vitrine",
        description="Minimalist Linux Wine and DXVK game library manager.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"vitrine {__version__}",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Portable root directory (overrides VITRINE_ROOT and XDG paths).",
    )
    parser.add_argument(
        "--check-ui",
        action="store_true",
        help="Verify GTK4 and libadwaita availability and exit.",
    )

    sub = parser.add_subparsers(dest="command")

    p_install = sub.add_parser("install", help="Install a Windows .exe or .msi game.")
    p_install.add_argument("file", type=Path, help="Path to installer .exe or .msi.")
    p_install.add_argument(
        "--headless",
        action="store_true",
        help="Run installer without launching the GUI wizard.",
    )
    p_install.add_argument("--name", default=None, help="Display name for the game.")
    p_install.add_argument("--id", dest="game_id", default=None, help="Explicit game ID.")
    p_install.add_argument(
        "--no-virtual-desktop",
        action="store_true",
        help="Disable Wine virtual desktop during installation.",
    )

    p_run = sub.add_parser("run", help="Launch a configured game by ID.")
    p_run.add_argument("game_id", help="Game ID.")

    p_stop = sub.add_parser("stop", help="Stop a running game prefix by ID.")
    p_stop.add_argument("game_id", help="Game ID.")

    sub.add_parser("list", help="List configured games.")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Support `vitrine <file.exe|msi>` shortcut directly into GUI Installer Wizard
    if len(raw_args) == 1 and not raw_args[0].startswith("-"):
        candidate = raw_args[0]
        if candidate.lower().endswith((".exe", ".msi")) and candidate not in (
            "install",
            "run",
            "stop",
            "list",
        ):
            paths = resolve_paths()
            return _launch_gui(paths, installer_file=Path(candidate).expanduser().resolve())

    parser = _build_parser()
    args = parser.parse_args(raw_args)

    if args.check_ui:
        return _check_ui()

    paths = resolve_paths(args.root)

    if args.command == "list":
        return _cmd_list(paths)
    if args.command == "run":
        return _cmd_run(paths, args.game_id)
    if args.command == "stop":
        return _cmd_stop(paths, args.game_id)
    if args.command == "install":
        inst_path = args.file.expanduser().resolve()
        if args.headless:
            return _cmd_install_headless(
                paths,
                inst_path,
                name=args.name,
                game_id=args.game_id,
                virtual_desktop=not args.no_virtual_desktop,
            )
        return _launch_gui(paths, installer_file=inst_path)

    return _launch_gui(paths)
