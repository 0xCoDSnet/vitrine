"""Command-line interface for Vitrine."""

from __future__ import annotations

import argparse
import dataclasses
import json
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
from vitrine.core.lan import (
    DEFAULT_LISTEN_PORT,
    MAX_INVITE_BYTES,
    LanCreateMode,
    LanManager,
    LanRoomStore,
    RelayRequiredError,
    decode_invite,
    detect_privilege_method,
    encode_invite,
    format_setcap_hint,
    generate_room_config,
    host_endpoints_from_report,
    probe_reachability,
    render_easytier_toml,
    resolve_auto_room_params,
    select_best_public_relays,
)
from vitrine.core.paths import AppPaths, resolve_paths
from vitrine.core.prefix import (
    is_prefix_running,
    resolve_managed_prefix,
    stop_prefix,
)
from vitrine.core.updater import UpdateManager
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


def _cmd_lan_install(paths: AppPaths, tag: str | None = None) -> int:
    mgr = RuntimeManager(paths)
    try:
        releases = mgr.fetch_releases("easytier")
        if not releases:
            print("No compatible EasyTier release found for this architecture.", file=sys.stderr)
            return 1
        chosen = releases[0]
        if tag:
            matches = [r for r in releases if r.tag == tag]
            if not matches:
                print(f"EasyTier release tag not found: {tag}", file=sys.stderr)
                return 1
            chosen = matches[0]
        installed_dir = mgr.install_release(chosen, set_current=True)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to install EasyTier: {exc}", file=sys.stderr)
        return 1

    print(f"Installed EasyTier {chosen.tag} -> {installed_dir}")
    bins = mgr.get_easytier_binaries()
    if bins is not None:
        core_bin, _cli_bin = bins
        method = detect_privilege_method(core_bin)
        if method not in ("root", "cap_net_admin"):
            print(
                "Tip: grant CAP_NET_ADMIN once to avoid password prompts:\n"
                f"  {format_setcap_hint(core_bin)}"
            )
    return 0


def _cmd_lan_create(
    paths: AppPaths,
    *,
    mode: LanCreateMode,
    relays: list[str],
    room_name: str,
    port: int,
    export_toml: Path | None,
    foreground: bool,
    auto_install: bool = False,
    no_save: bool = False,
    verify_relays: bool = True,
    allow_public_discovery: bool = True,
) -> int:
    rt_mgr = RuntimeManager(paths)
    if auto_install and rt_mgr.get_easytier_binaries() is None:
        install_rc = _cmd_lan_install(paths)
        if install_rc != 0:
            return install_rc
    bins = rt_mgr.get_easytier_binaries()
    core_bin, cli_bin = bins if bins is not None else (None, None)

    try:
        default_relay = load_config(paths).settings.lan_default_relay
    except Exception:  # noqa: BLE001
        default_relay = ""

    report = None
    host_endpoints: list[str] = []
    if mode == "friend_host" or (mode == "auto" and not relays):
        report = probe_reachability(listen_port=port)
        for warning in report.warnings:
            print(f"Warning: {warning}", file=sys.stderr)
        if mode == "friend_host":
            host_endpoints.extend(host_endpoints_from_report(report, port))

    try:
        effective_relays = list(relays)
        relay_rtt_ms: float | None = None
        already_verified_relay = False

        if mode == "custom_relay" and not effective_relays and default_relay:
            effective_relays = [default_relay]
        elif mode == "community_relay" and not effective_relays:
            if not allow_public_discovery:
                raise RelayRequiredError(
                    "community_relay mode requires --relay when --no-public-relay is set."
                )
            best_relays = select_best_public_relays(
                easytier_core_bin=core_bin,
                easytier_cli_bin=cli_bin,
            )
            effective_relays = [uri for uri, _ in best_relays]
            relay_rtt_ms = best_relays[0][1]
            already_verified_relay = True

        resolution = resolve_auto_room_params(
            mode,
            report=report,
            relays=effective_relays,
            default_relay=default_relay,
            verify_relays=verify_relays,
            listen_port=port,
            host_endpoints=host_endpoints,
            allow_public_discovery=allow_public_discovery,
            easytier_core_bin=core_bin,
            easytier_cli_bin=cli_bin,
        )
        if resolution.relay_rtt_ms is not None:
            relay_rtt_ms = resolution.relay_rtt_ms
        cfg = generate_room_config(
            mode=resolution.mode,
            relays=resolution.relays,
            room_name=room_name,
            listen_port=port,
            host_endpoints=resolution.host_endpoints,
            reachability=resolution.reachability,
        )
        lan_mgr = LanManager(paths)
        if export_toml is not None:
            saved = lan_mgr.export_windows_toml(cfg, export_toml.expanduser())
            print(f"Exported Windows EasyTier config: {saved}")
        # For mode=="auto" or auto-selected community_relay, relays were already verified;
        # for explicit relay modes, pass verify_relays to LanManager.start().
        verify_in_start = verify_relays and mode != "auto" and not already_verified_relay
        status = lan_mgr.start(
            cfg,
            is_host=True,
            foreground=foreground,
            verify_relays=verify_in_start,
        )
        if not no_save:
            LanRoomStore(paths).save_room(cfg, is_host=True)
            if cfg.mode == "custom_relay" and cfg.peers:
                try:
                    update_config(
                        paths,
                        lambda c: setattr(c.settings, "lan_default_relay", cfg.peers[0]),
                    )
                except (OSError, ValueError) as save_exc:
                    print(
                        f"Warning: could not save default LAN relay: {save_exc}",
                        file=sys.stderr,
                    )
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to start LAN room: {exc}", file=sys.stderr)
        return 1

    invite = status.invite_uri or encode_invite(cfg)
    print(f"LAN room started (mode={cfg.mode}, ip={cfg.host_ip}, pid={status.pid})")
    if relay_rtt_ms is not None and cfg.peers:
        print(f"Relay:  {cfg.peers[0]} (~{max(1, round(relay_rtt_ms))} ms, E2EE)")
    if cfg.room_name:
        print(f"Room:   {cfg.room_name}")
    print(f"Invite: {invite}")
    return 0


def _read_invite_input(
    invite_uri: str | None,
    invite_file: str | None,
) -> tuple[str | None, int]:
    """
    Resolve invite URI from positional argument or `--invite-file` (`-` for stdin).

    Returns `(invite_str, exit_code)` where `exit_code == 0` on success, `2` on
    CLI usage error (both or neither provided), or `1` on file read error.
    """
    has_uri = invite_uri is not None
    has_file = invite_file is not None
    if has_uri == has_file:
        print(
            "Usage error: specify either an invite URI argument or --invite-file PATH (not both).",
            file=sys.stderr,
        )
        return (None, 2)
    if has_uri:
        return (invite_uri, 0)

    assert invite_file is not None
    try:
        if invite_file == "-":
            raw = sys.stdin.read(MAX_INVITE_BYTES + 1)
        else:
            file_path = Path(invite_file).expanduser()
            with open(file_path, encoding="utf-8") as fh:
                raw = fh.read(MAX_INVITE_BYTES + 1)
    except OSError as exc:
        print(f"Failed to read invite file {invite_file!r}: {exc}", file=sys.stderr)
        return (None, 1)
    return (raw.strip(), 0)


def _cmd_lan_join(
    paths: AppPaths,
    invite_uri: str | None,
    *,
    invite_file: str | None = None,
    foreground: bool,
    no_save: bool = False,
) -> int:
    resolved_uri, rc = _read_invite_input(invite_uri, invite_file)
    if rc != 0 or resolved_uri is None:
        return rc
    try:
        cfg = decode_invite(resolved_uri)
        lan_mgr = LanManager(paths)
        status = lan_mgr.start(cfg, is_host=False, foreground=foreground)
        if not no_save:
            LanRoomStore(paths).save_room(cfg, is_host=False)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to join LAN room: {exc}", file=sys.stderr)
        return 1

    print(f"Joined LAN room (mode={cfg.mode}, pid={status.pid}, subnet={cfg.cidr})")
    if cfg.room_name:
        print(f"Room: {cfg.room_name}")
    return 0


def _cmd_lan_rooms(paths: AppPaths, *, as_json: bool) -> int:
    store = LanRoomStore(paths)
    try:
        rooms = store.list_rooms()
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to load saved LAN rooms: {exc}", file=sys.stderr)
        return 1

    lan_mgr = LanManager(paths)
    active_net = ""
    if lan_mgr.is_running():
        st = lan_mgr.get_status()
        if st.running:
            active_net = st.network_name

    if as_json:
        payload = [
            {
                "id": room.id,
                "name": room.name,
                "is_host": room.is_host,
                "role": "host" if room.is_host else "peer",
                "mode": room.config.mode,
                "cidr": room.config.cidr,
                "network_name": room.config.network_name,
                "active": bool(active_net and room.config.network_name == active_net),
                "created_at": room.created_at,
                "last_used_at": room.last_used_at,
            }
            for room in rooms
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not rooms:
        print("No saved LAN rooms.")
        return 0

    print("ID\tROLE\tMODE\tACTIVE\tNAME")
    for room in rooms:
        role = "host" if room.is_host else "peer"
        active_flag = "yes" if (active_net and room.config.network_name == active_net) else "no"
        print(f"{room.id}\t{role}\t{room.config.mode}\t{active_flag}\t{room.name}")
    return 0


def _cmd_lan_connect(
    paths: AppPaths,
    room_id: str,
    *,
    auto_install: bool = False,
    foreground: bool = False,
) -> int:
    store = LanRoomStore(paths)
    try:
        room = store.get_room(room_id)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to load saved LAN rooms: {exc}", file=sys.stderr)
        return 1
    if room is None:
        print(f"Saved LAN room not found: {room_id}", file=sys.stderr)
        return 1

    if auto_install:
        rt_mgr = RuntimeManager(paths)
        if rt_mgr.get_easytier_binaries() is None:
            install_rc = _cmd_lan_install(paths)
            if install_rc != 0:
                return install_rc

    try:
        lan_mgr = LanManager(paths)
        status = lan_mgr.switch_room(room, store=store, foreground=foreground)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to connect to LAN room {room_id}: {exc}", file=sys.stderr)
        return 1

    role = "host" if room.is_host else "peer"
    print(
        f"Connected to saved LAN room {room.name} ({room.id}, role={role}, "
        f"mode={room.config.mode}, pid={status.pid})"
    )
    if room.is_host and status.invite_uri:
        print(f"Invite: {status.invite_uri}")
    return 0


def _cmd_lan_forget(paths: AppPaths, room_id: str) -> int:
    store = LanRoomStore(paths)
    try:
        deleted = store.delete_room(room_id)
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to forget LAN room {room_id}: {exc}", file=sys.stderr)
        return 1
    if not deleted:
        print(f"Saved LAN room not found: {room_id}", file=sys.stderr)
        return 1
    print(f"Forgot saved LAN room {room_id}.")
    return 0


def _cmd_lan_export_toml(
    paths: AppPaths,
    invite_uri: str | None,
    output_path: Path | None,
    *,
    invite_file: str | None = None,
) -> int:
    resolved_uri, rc = _read_invite_input(invite_uri, invite_file)
    if rc != 0 or resolved_uri is None:
        return rc
    try:
        cfg = decode_invite(resolved_uri)
        if output_path is not None:
            lan_mgr = LanManager(paths)
            saved = lan_mgr.export_windows_toml(cfg, output_path.expanduser())
            print(f"Exported Windows EasyTier config: {saved}")
        else:
            sys.stdout.write(render_easytier_toml(cfg, is_host=False, for_windows=True))
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to export TOML: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_lan_status(paths: AppPaths, *, as_json: bool) -> int:
    lan_mgr = LanManager(paths)
    status = lan_mgr.get_status()
    if as_json:
        print(json.dumps(dataclasses.asdict(status), ensure_ascii=False, indent=2))
        return 0

    if not status.running:
        print("LAN: stopped")
        return 0

    print(
        f"LAN: running (pid={status.pid}, ip={status.local_ip or 'pending'}, "
        f"mode={status.mode}, cidr={status.cidr})"
    )
    if status.room_name:
        print(f"Room: {status.room_name}")
    if status.error:
        print(f"Warning: {status.error}", file=sys.stderr)
    if not status.peers:
        print("Peers: none yet")
        return 0

    print("IPv4\tHOSTNAME\tROUTE\tRTT(ms)")
    for peer in status.peers:
        if peer.is_local:
            route = "Local"
        elif peer.is_p2p:
            route = "P2P"
        else:
            route = f"Relay ({peer.cost})" if peer.cost else "Relay"
        rtt = f"{peer.lat_ms:.1f}" if peer.lat_ms is not None else "-"
        print(f"{peer.ipv4 or '-'}\t{peer.hostname or '-'}\t{route}\t{rtt}")
    return 0


def _cmd_lan_stop(paths: AppPaths) -> int:
    lan_mgr = LanManager(paths)
    try:
        stopped = lan_mgr.stop()
    except PermissionError as exc:
        print(f"Failed to stop LAN: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"Failed to stop LAN: {exc}", file=sys.stderr)
        return 1
    if stopped:
        print("LAN stopped.")
    else:
        print("No active LAN session was running.")
    return 0


def _cmd_update(
    paths: AppPaths,
    *,
    apply_updates: bool,
    runtimes_only: bool,
    as_json: bool,
) -> int:
    rt_mgr = RuntimeManager(paths)
    upd_mgr = UpdateManager(paths, rt_mgr)
    report = upd_mgr.check_updates(force=True, include_runtimes=True)

    app_info = None if runtimes_only else report.app

    if not apply_updates:
        if as_json:
            payload = {
                "current_version": __version__,
                "install_mode": report.install_mode,
                "checked_at": report.checked_at,
                "from_cache": report.from_cache,
                "error": report.error,
                "app": dataclasses.asdict(app_info) if app_info is not None else None,
                "runtimes": [
                    {
                        "kind": rt.kind,
                        "installed_tag": rt.installed_tag,
                        "latest_tag": rt.latest_asset.tag,
                        "is_update": rt.is_update,
                    }
                    for rt in report.runtimes
                ],
            }
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        print(f"Vitrine {__version__} (mode={report.install_mode})")
        if not runtimes_only:
            if app_info is not None:
                print(
                    f"App update available: {app_info.current_version} -> {app_info.latest_version} "
                    f"({app_info.asset_name})"
                )
            else:
                print("App: up to date")
        if report.runtimes:
            for rt in report.runtimes:
                state = (
                    f"update available -> {rt.latest_asset.tag}"
                    if rt.is_update
                    else "up to date"
                )
                print(f"Runtime {rt.kind}: {rt.installed_tag} ({state})")
        else:
            print("Runtimes: none installed")
        if report.error:
            print(f"Warning: {report.error}", file=sys.stderr)
        return 0

    def _any_game_running() -> bool:
        cfg = load_config(paths)
        for game in cfg.games.values():
            pfx = resolve_managed_prefix(paths, game.prefix)
            if is_prefix_running(pfx):
                return True
        return False

    lan_mgr = LanManager(paths, rt_mgr)
    rt_result = upd_mgr.apply_runtime_updates(
        report,
        is_busy_cb=_any_game_running,
        is_lan_active_cb=lan_mgr.is_running,
    )

    app_outcome: dict[str, object] = {"status": "skipped"}
    rc = 0
    if not runtimes_only and app_info is not None:
        if report.install_mode == "user_install":
            try:
                installed_pkg = upd_mgr.apply_app_update(app_info)
                app_outcome = {
                    "status": "updated",
                    "version": app_info.latest_version,
                    "path": str(installed_pkg),
                }
            except Exception as exc:  # noqa: BLE001
                app_outcome = {"status": "failed", "error": str(exc)}
                rc = 1
        elif report.install_mode == "system_package" and app_info.package_download_url:
            try:
                pkg_path, install_cmd = upd_mgr.download_system_package(app_info)
                app_outcome = {
                    "status": "downloaded_package",
                    "version": app_info.latest_version,
                    "package_path": str(pkg_path),
                    "install_cmd": install_cmd,
                }
            except Exception as exc:  # noqa: BLE001
                app_outcome = {"status": "failed", "error": str(exc)}
                rc = 1
        else:
            app_outcome = {
                "status": "manual",
                "install_mode": report.install_mode,
                "release_url": app_info.release_url,
            }
    elif not runtimes_only:
        app_outcome = {"status": "up_to_date"}

    if rt_result.failed:
        rc = 1

    if as_json:
        payload = {
            "install_mode": report.install_mode,
            "app": app_outcome,
            "runtimes": dataclasses.asdict(rt_result),
            "error": report.error,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return rc

    if rt_result.updated:
        print(f"Updated runtimes: {', '.join(rt_result.updated)}")
    if rt_result.deferred:
        print(f"Deferred busy runtimes: {', '.join(rt_result.deferred)}")
    for kind, err in rt_result.failed.items():
        print(f"Failed to update runtime {kind}: {err}", file=sys.stderr)
    if rt_result.easytier_needs_cap_refresh:
        bins = rt_mgr.get_easytier_binaries()
        if bins is not None:
            print(
                "Note: EasyTier was updated; refresh CAP_NET_ADMIN if needed:\n"
                f"  {format_setcap_hint(bins[0])}"
            )

    if not runtimes_only:
        status = app_outcome.get("status")
        if status == "updated":
            print(f"Updated Vitrine to {app_outcome['version']} ({app_outcome['path']})")
        elif status == "downloaded_package":
            print(f"Downloaded verified package: {app_outcome['package_path']}")
            print(f"Install with:\n  {app_outcome['install_cmd']}")
        elif status == "manual":
            print(
                f"Update available for {report.install_mode}; see: {app_outcome['release_url']}"
            )
        elif status == "failed":
            print(f"Failed to update Vitrine: {app_outcome['error']}", file=sys.stderr)
        else:
            print("Vitrine is already up to date.")

    return rc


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

    p_lan = sub.add_parser("lan", help="Manage P2P Virtual LAN rooms (EasyTier).")
    lan_sub = p_lan.add_subparsers(dest="lan_command")

    p_lan_install = lan_sub.add_parser(
        "install", help="Download, verify SHA-256, and install EasyTier."
    )
    p_lan_install.add_argument("--tag", default=None, help="Specific EasyTier release tag.")

    p_lan_create = lan_sub.add_parser("create", help="Create and host a P2P LAN room.")
    p_lan_create.add_argument(
        "--mode",
        choices=("auto", "friend_host", "custom_relay", "community_relay"),
        default="auto",
        help="Connection mode (default: auto).",
    )
    p_lan_create.add_argument(
        "--auto-install",
        action="store_true",
        help="Automatically download and install EasyTier if not installed.",
    )
    p_lan_create.add_argument(
        "--relay",
        action="append",
        default=[],
        metavar="URI",
        help="Relay or peer URI (repeatable; required for custom_relay).",
    )
    p_lan_create.add_argument("--name", default="", help="Optional room label.")
    p_lan_create.add_argument(
        "--port",
        type=int,
        default=DEFAULT_LISTEN_PORT,
        help=f"Listen port for friend_host mode (default: {DEFAULT_LISTEN_PORT}).",
    )
    p_lan_create.add_argument(
        "--export-toml",
        type=Path,
        default=None,
        metavar="PATH",
        help="Export a Windows easytier-gui .toml config for friends.",
    )
    p_lan_create.add_argument(
        "--foreground",
        action="store_true",
        help="Run easytier-core in the foreground instead of detaching.",
    )
    p_lan_create.add_argument(
        "--no-save",
        action="store_true",
        help="Do not save this room to the saved LAN rooms list.",
    )
    p_lan_create.add_argument(
        "--no-verify-relay",
        action="store_true",
        help="Skip live DNS/TCP reachability check for relay nodes.",
    )
    p_lan_create.add_argument(
        "--no-public-relay",
        action="store_true",
        help="Disable automatic selection of public community relay nodes behind NAT/CGNAT.",
    )

    p_lan_join = lan_sub.add_parser("join", help="Join a P2P LAN room via invite URI.")
    p_lan_join.add_argument(
        "invite_uri",
        nargs="?",
        default=None,
        help="Invite URI (vitrine-lan://v1/...).",
    )
    p_lan_join.add_argument(
        "--invite-file",
        default=None,
        metavar="PATH",
        help="Read invite URI from a file (or '-' for stdin).",
    )
    p_lan_join.add_argument(
        "--foreground",
        action="store_true",
        help="Run easytier-core in the foreground instead of detaching.",
    )
    p_lan_join.add_argument(
        "--no-save",
        action="store_true",
        help="Do not save this room to the saved LAN rooms list.",
    )

    p_lan_export = lan_sub.add_parser(
        "export-toml", help="Generate a Windows easytier-gui .toml config from an invite URI."
    )
    p_lan_export.add_argument(
        "invite_uri",
        nargs="?",
        default=None,
        help="Invite URI (vitrine-lan://v1/...).",
    )
    p_lan_export.add_argument(
        "--invite-file",
        default=None,
        metavar="PATH",
        help="Read invite URI from a file (or '-' for stdin).",
    )
    p_lan_export.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        metavar="PATH",
        help="Output .toml file path (prints to stdout when omitted).",
    )

    p_lan_status = lan_sub.add_parser("status", help="Show active LAN status and peer list.")
    p_lan_status.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output status in JSON format.",
    )

    lan_sub.add_parser("stop", help="Stop the active LAN session and clean up runtime files.")

    p_lan_rooms = lan_sub.add_parser("rooms", help="List saved LAN rooms.")
    p_lan_rooms.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output saved rooms in JSON format.",
    )

    p_lan_connect = lan_sub.add_parser(
        "connect", help="Connect or switch to a saved LAN room by ID."
    )
    p_lan_connect.add_argument("room_id", help="Saved LAN room ID.")
    p_lan_connect.add_argument(
        "--auto-install",
        action="store_true",
        help="Automatically download and install EasyTier if not installed.",
    )
    p_lan_connect.add_argument(
        "--foreground",
        action="store_true",
        help="Run easytier-core in the foreground instead of detaching.",
    )

    p_lan_forget = lan_sub.add_parser("forget", help="Remove a saved LAN room by ID.")
    p_lan_forget.add_argument("room_id", help="Saved LAN room ID.")

    p_update = sub.add_parser("update", help="Check for and apply Vitrine and runtime updates.")
    p_update.add_argument(
        "--check",
        action="store_true",
        help="Check for available updates without installing (default).",
    )
    p_update.add_argument(
        "--apply",
        action="store_true",
        help="Download and apply available updates.",
    )
    p_update.add_argument(
        "--runtimes-only",
        action="store_true",
        help="Only check or apply runtime updates (skip Vitrine app update).",
    )
    p_update.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output update status or results in JSON format.",
    )
    return parser


_KNOWN_SUBCOMMANDS = frozenset({"install", "run", "stop", "list", "lan", "update"})


def main(argv: list[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # Support `vitrine <file.exe|msi>` shortcut directly into GUI Installer Wizard
    if len(raw_args) == 1 and not raw_args[0].startswith("-"):
        candidate = raw_args[0]
        if candidate.lower().endswith((".exe", ".msi")) and candidate not in _KNOWN_SUBCOMMANDS:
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
    if args.command == "update":
        if args.check and args.apply:
            print(
                "Usage error: --check and --apply are mutually exclusive.",
                file=sys.stderr,
            )
            return 2
        return _cmd_update(
            paths,
            apply_updates=bool(args.apply),
            runtimes_only=bool(args.runtimes_only),
            as_json=bool(args.as_json),
        )
    if args.command == "lan":
        if args.lan_command == "install":
            return _cmd_lan_install(paths, tag=args.tag)
        if args.lan_command == "create":
            return _cmd_lan_create(
                paths,
                mode=args.mode,
                relays=list(args.relay or []),
                room_name=args.name,
                port=args.port,
                export_toml=args.export_toml,
                foreground=args.foreground,
                auto_install=bool(args.auto_install),
                no_save=bool(args.no_save),
                verify_relays=not bool(args.no_verify_relay),
                allow_public_discovery=not bool(args.no_public_relay),
            )
        if args.lan_command == "join":
            return _cmd_lan_join(
                paths,
                args.invite_uri,
                invite_file=args.invite_file,
                foreground=args.foreground,
                no_save=bool(args.no_save),
            )
        if args.lan_command == "export-toml":
            return _cmd_lan_export_toml(
                paths,
                args.invite_uri,
                args.output,
                invite_file=args.invite_file,
            )
        if args.lan_command == "status":
            return _cmd_lan_status(paths, as_json=args.as_json)
        if args.lan_command == "stop":
            return _cmd_lan_stop(paths)
        if args.lan_command == "rooms":
            return _cmd_lan_rooms(paths, as_json=bool(args.as_json))
        if args.lan_command == "connect":
            return _cmd_lan_connect(
                paths,
                args.room_id,
                auto_install=bool(args.auto_install),
                foreground=bool(args.foreground),
            )
        if args.lan_command == "forget":
            return _cmd_lan_forget(paths, args.room_id)
        parser.parse_args(["lan", "--help"])
        return 0

    return _launch_gui(paths)
