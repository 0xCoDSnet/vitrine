"""Tests for Vitrine EN/RU i18n and headless GTK4 + Libadwaita UI components."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import pytest

from vitrine.core.config import GameEntry, load_config, update_config
from vitrine.core.paths import AppPaths, resolve_paths
from vitrine.i18n import TRANSLATIONS, get_language, set_language, t
from vitrine.installer.wizard import InstallCandidate

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


@pytest.fixture(autouse=True)
def _disable_auto_update_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent startup auto-update timer from making network calls during UI tests."""
    monkeypatch.setenv("VITRINE_NO_AUTO_UPDATE", "1")


# ---------------------------------------------------------------------------
# 1. i18n Tests (always run, no display server needed)
# ---------------------------------------------------------------------------


def test_i18n_en_ru_key_and_placeholder_parity() -> None:
    en_keys = set(TRANSLATIONS["en"].keys())
    ru_keys = set(TRANSLATIONS["ru"].keys())
    assert en_keys == ru_keys, (
        f"Missing in RU: {sorted(en_keys - ru_keys)}; "
        f"Missing in EN: {sorted(ru_keys - en_keys)}"
    )
    assert len(en_keys) > 50

    for key in sorted(en_keys):
        en_val = TRANSLATIONS["en"][key]
        ru_val = TRANSLATIONS["ru"][key]
        assert isinstance(en_val, str) and en_val.strip(), f"Empty EN value for {key}"
        assert isinstance(ru_val, str) and ru_val.strip(), f"Empty RU value for {key}"
        en_ph = set(_PLACEHOLDER_RE.findall(en_val))
        ru_ph = set(_PLACEHOLDER_RE.findall(ru_val))
        assert en_ph == ru_ph, f"Placeholder mismatch for {key}: EN={en_ph} vs RU={ru_ph}"
        assert "public.easytier.top" not in en_val, f"Dead public relay referenced in EN {key}"
        assert "public.easytier.top" not in ru_val, f"Dead public relay referenced in RU {key}"

    # Verify EasyTier / Virtual LAN localization keys are present in both locales
    assert "menu.lan" in en_keys
    assert any(k.startswith("lan.") for k in en_keys)
    assert any(k.startswith("runtimes.easytier_") for k in en_keys)
    for required_key in (
        "runtimes.easytier_group",
        "runtimes.easytier_desc",
        "runtimes.easytier_priv_cap",
        "runtimes.easytier_priv_pkexec",
        "runtimes.easytier_priv_none",
        "lan.title",
        "lan.mode.auto",
        "lan.mode.friend_host",
        "lan.mode.custom_relay",
        "lan.mode.community_relay",
        "lan.advanced_title",
        "lan.rooms_group",
        "lan.priv_grant_btn",
        "lan.cgnat_warning",
        "lan.copy_invite_btn",
        "lan.export_toml_btn",
        "lan.disconnect_btn",
        "lan.disconnect_failed",
        "banner.setup_auto_btn",
        "menu.check_updates",
        "update.banner_available",
        "update.btn_update_now",
        "update.btn_restart",
        "prefs.updates_group",
        "prefs.auto_check_updates",
        "prefs.auto_update_runtimes",
        "runtimes.check_updates_btn",
        "runtimes.easytier_grant_btn",
    ):
        assert required_key in en_keys and required_key in ru_keys


def test_ui_lan_modules_structure() -> None:
    """Verify lan_dialog and runtime_dialog source/structure without requiring a display."""
    import ast

    lan_src = Path(__file__).resolve().parents[1] / "src" / "vitrine" / "ui" / "lan_dialog.py"
    rt_src = Path(__file__).resolve().parents[1] / "src" / "vitrine" / "ui" / "runtime_dialog.py"

    lan_tree = ast.parse(lan_src.read_text(encoding="utf-8"))
    lan_classes = {node.name for node in ast.walk(lan_tree) if isinstance(node, ast.ClassDef)}
    assert "LanDialog" in lan_classes

    rt_text = rt_src.read_text(encoding="utf-8")
    assert '"easytier"' in rt_text
    assert "detect_privilege_method" in rt_text


def test_i18n_language_switching_and_auto_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        assert set_language("en") == "en"
        assert get_language() == "en"
        assert t("action.play") == "Play"

        assert set_language("ru") == "ru"
        assert get_language() == "ru"
        assert t("action.play") == "Играть"

        # Auto-detect Russian from LC_ALL / LC_MESSAGES / LANG
        for var in ("LC_ALL", "LC_MESSAGES", "LANG"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("LANG", "ru_RU.UTF-8")
        assert set_language("auto") == "ru"
        assert get_language() == "ru"

        # LC_ALL overrides LANG
        monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
        assert set_language("auto") == "en"

        # Formatting and fallback
        assert t("toast.launched", name="Quake") == "Launched Quake"
        assert t("nonexistent.key") == "nonexistent.key"
    finally:
        set_language("en")


# ---------------------------------------------------------------------------
# 2. Headless GTK4 + Libadwaita UI Tests
# ---------------------------------------------------------------------------


def _gtk_ready() -> bool:
    try:
        import gi  # type: ignore[import-not-found]

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk, Gtk  # type: ignore[import-not-found]

        if not Gtk.is_initialized() and not Gtk.init_check():
            return False
        Adw.init()
        return Gdk.Display.get_default() is not None
    except Exception:  # noqa: BLE001
        return False


_HAS_GTK_DISPLAY = _gtk_ready()
requires_gtk = pytest.mark.skipif(
    not _HAS_GTK_DISPLAY,
    reason="GTK4 display server unavailable (run under headless cage or desktop session)",
)


def _drain_main_loop(steps: int = 30) -> None:
    from gi.repository import GLib  # type: ignore[import-not-found]

    ctx = GLib.MainContext.default()
    for _ in range(steps):
        if not ctx.iteration(False):
            break


def _make_paths(tmp_path: Path) -> AppPaths:
    paths = resolve_paths(tmp_path / "vitrine-root")
    paths.ensure_dirs()
    return paths


def _create_fake_managed_wine(paths: AppPaths, tag: str = "wine-10.0-staging") -> Path:
    wine_dir = paths.runtimes_dir / "wine" / tag
    bin_dir = wine_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("wine", "wineserver", "wineboot"):
        script = bin_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    cur = paths.runtimes_dir / "wine" / "current"
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    os.symlink(tag, cur)
    return wine_dir


@requires_gtk
def test_main_window_empty_and_populated_autosave(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    set_language("en")
    paths = _make_paths(tmp_path)

    # Hide system wine to verify missing-runner banner appears when no runner exists
    monkeypatch.setattr("shutil.which", lambda _name: None)

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()

    assert win._library_stack.get_visible_child_name() == "empty"
    assert win._runner_banner.get_revealed() is True
    assert win._runtimes_page.get_needs_attention() is True
    win.destroy()
    _drain_main_loop()

    # Now add a managed wine runner and a game
    _create_fake_managed_wine(paths)
    pfx = paths.prefixes_dir / "demo-game"
    (pfx / "drive_c" / "Game").mkdir(parents=True)
    exe = pfx / "drive_c" / "Game" / "demo.exe"
    exe.write_bytes(b"MZ")

    entry = GameEntry(
        id="demo-game",
        name="Demo Game",
        exe=str(exe),
        workdir=str(exe.parent),
        prefix="demo-game",
        window_mode="windowed",
        resolution="1920x1080",
        renderer="dxvk",
    )
    update_config(paths, lambda c: c.games.__setitem__(entry.id, entry))

    win2 = MainWindow(app, paths)
    _drain_main_loop()

    assert win2._runner_banner.get_revealed() is False
    assert win2._runtimes_page.get_needs_attention() is False
    assert win2._library_stack.get_visible_child_name() == "games"
    assert "demo-game" in win2._game_cards
    assert "demo-game" in win2._game_list_rows

    win2.open_game_detail("demo-game")
    _drain_main_loop()
    assert win2._library_nav.get_visible_page() is win2._detail_nav_page
    assert win2._header_left_stack.get_visible_child_name() == "detail"
    assert win2._hero_title.get_text() == "Demo Game"
    assert win2._gfx_expander.get_expanded() is False
    assert win2._launch_expander.get_expanded() is False
    assert win2._launch_expander.get_title() == t("group.prefix_launch")
    assert not hasattr(win2, "_prefix_expander")
    assert win2.lookup_action("hero-winecfg") is not None
    assert win2.lookup_action("hero-clone-prefix") is not None

    # Changing a primary control auto-saves to games.json
    win2._vkd3d_switch.set_active(True)
    _drain_main_loop()
    reloaded = load_config(paths)
    assert reloaded.games["demo-game"].vkd3d is True

    win2.destroy()
    _drain_main_loop()


@requires_gtk
def test_installer_dialog_all_three_pages_and_lnk_args(tmp_path: Path) -> None:
    from vitrine.ui.installer_dialog import InstallerDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths)

    setup_exe = tmp_path / "MyGameSetup.exe"
    setup_exe.write_bytes(b"MZ")

    dlg = InstallerDialog(paths, installer_file=setup_exe)
    _drain_main_loop()

    # Page 1: Setup prefilled
    assert dlg._name_entry.get_text() == "MyGameSetup"
    assert str(paths.prefixes_dir) in dlg._prefix_preview_row.get_subtitle()
    assert dlg._vd_switch.get_active() is True
    assert dlg._start_btn.get_sensitive() is True

    # Page 2: Running
    dlg.show_page("running")
    dlg._append_log_line("wine: installing...")
    _drain_main_loop()
    buf = dlg._log_view.get_buffer()
    assert "wine: installing..." in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    # Page 3: Confirm with ranked candidates including .lnk launch arguments
    pfx = paths.prefixes_dir / "mygamesetup"
    game_dir = pfx / "drive_c" / "Program Files" / "MyGame"
    game_dir.mkdir(parents=True)
    main_exe = game_dir / "game.exe"
    main_exe.write_bytes(b"MZ")
    cfg_exe = game_dir / "config.exe"
    cfg_exe.write_bytes(b"MZ")

    candidates = [
        InstallCandidate(
            name="My Game",
            exe_path=main_exe,
            workdir=game_dir,
            args=["-opengl", "-windowed"],
            icon_path=None,
            source="lnk",
            score=115,
        ),
        InstallCandidate(
            name="config",
            exe_path=cfg_exe,
            workdir=game_dir,
            args=[],
            icon_path=None,
            source="exe",
            score=60,
        ),
    ]
    dlg._confirm_name_entry.set_text("My Game")
    dlg.populate_candidates(candidates, pfx)
    dlg.show_page("confirm")
    _drain_main_loop()

    assert len(dlg._candidate_rows) == 2
    first_row: Any = dlg._candidate_rows[0]
    subtitle = first_row.get_subtitle()
    assert "-opengl -windowed" in subtitle
    assert "Program Files/MyGame/game.exe" in subtitle

    # Saving adds game with args preserved
    dlg._active_slug = "mygamesetup"
    dlg._on_add_to_library(dlg._add_library_btn)
    _drain_main_loop()

    cfg = load_config(paths)
    assert "mygamesetup" in cfg.games
    assert cfg.games["mygamesetup"].args == ["-opengl", "-windowed"]


@requires_gtk
def test_runtime_dialog_and_auxiliary_dialogs(tmp_path: Path) -> None:
    from vitrine.ui.dialogs import (
        AddGameDialog,
        DeleteGameDialog,
        LogViewerDialog,
        PreferencesDialog,
    )
    from vitrine.ui.runtime_dialog import RuntimeDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths, "wine-10.0-staging")
    _create_fake_managed_wine(paths, "wine-9.22-staging")
    (paths.runtimes_dir / "dxvk" / "v2.6").mkdir(parents=True)

    # RuntimeDialog
    rt_dlg = RuntimeDialog(paths)
    _drain_main_loop()
    assert len(rt_dlg._group_rows["wine"]) == 2
    assert len(rt_dlg._group_rows["dxvk"]) == 1
    rt_dlg._on_set_active("wine", "wine-10.0-staging")
    _drain_main_loop()
    active_wine = rt_dlg.manager.get_active_dir("wine")
    assert active_wine is not None and active_wine.name == "wine-10.0-staging"

    # AddGameDialog
    exe_file = tmp_path / "ExistingGame.exe"
    exe_file.write_bytes(b"MZ")
    added_ids: list[str] = []
    add_dlg = AddGameDialog(paths, on_added=added_ids.append)
    add_dlg.set_exe_path(exe_file)
    add_dlg._on_add_clicked(add_dlg._add_btn)
    _drain_main_loop()
    assert added_ids == ["existinggame"]
    assert "existinggame" in load_config(paths).games

    # LogViewerDialog (missing then present)
    log_dlg_empty = LogViewerDialog(paths, "existinggame")
    _drain_main_loop()
    buf = log_dlg_empty._text_view.get_buffer()
    assert t("log_viewer.no_log") in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    log_file = paths.logs_dir / "existinggame_20260101_000000.log"
    log_file.write_text("line1\nwine ok\n", encoding="utf-8")
    log_dlg_empty.refresh()
    _drain_main_loop()
    assert "wine ok" in buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)

    # PreferencesDialog
    prefs_dlg = PreferencesDialog(paths)
    _drain_main_loop()
    prefs_dlg._vd_switch.set_active(False)
    _drain_main_loop()
    assert load_config(paths).settings.installer_virtual_desktop is False

    # DeleteGameDialog (Remove from Library keeps prefix files)
    pfx = paths.prefixes_dir / "existinggame"
    pfx.mkdir(parents=True, exist_ok=True)
    marker = pfx / "keep.txt"
    marker.write_text("keep", encoding="utf-8")

    game = load_config(paths).games["existinggame"]
    deleted_events: list[tuple[str, bool]] = []
    del_dlg = DeleteGameDialog(
        paths,
        game,
        on_deleted=lambda gid, full: deleted_events.append((gid, full)),
    )
    _drain_main_loop()
    del_dlg._on_remove_only(del_dlg._remove_btn)
    _drain_main_loop()
    assert deleted_events == [("existinggame", False)]
    assert "existinggame" not in load_config(paths).games
    assert marker.is_file()


@requires_gtk
def test_app_activation_open_dialog_and_full_delete(tmp_path: Path) -> None:
    import time

    from gi.repository import Gio, GLib  # type: ignore[import-not-found]

    from vitrine.ui.app import VitrineApp
    from vitrine.ui.dialogs import DeleteGameDialog

    set_language("en")
    paths = _make_paths(tmp_path)

    # Verify VitrineApp activation with open_dialog="runtimes" and clean quit
    app = VitrineApp(paths, open_dialog="runtimes")
    GLib.timeout_add(150, lambda: (app.quit(), False)[1])
    rc = app.run([])
    assert rc == 0
    assert app.window is not None

    # Verify DeleteGameDialog full prefix deletion removes both config entry and prefix dir
    pfx = paths.prefixes_dir / "wipe-me"
    (pfx / "drive_c").mkdir(parents=True)
    exe = pfx / "drive_c" / "wipe.exe"
    exe.write_bytes(b"MZ")
    entry = GameEntry(
        id="wipe-me",
        name="Wipe Me",
        exe=str(exe),
        workdir=str(exe.parent),
        prefix="wipe-me",
    )
    update_config(paths, lambda c: c.games.__setitem__(entry.id, entry))

    deleted_events: list[tuple[str, bool]] = []
    del_dlg = DeleteGameDialog(
        paths,
        entry,
        on_deleted=lambda gid, full: deleted_events.append((gid, full)),
    )
    del_dlg._on_delete_all(del_dlg._delete_btn)

    deadline = time.monotonic() + 3.0
    while not deleted_events and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.02)

    assert deleted_events == [("wipe-me", True)]
    assert "wipe-me" not in load_config(paths).games
    assert not pfx.exists()

    # Verify drop handler ignores non-exe/msi files
    app2 = VitrineApp(paths)
    win = app2._ensure_window()
    txt = tmp_path / "readme.txt"
    txt.write_text("hi", encoding="utf-8")
    assert win._on_file_drop(None, Gio.File.new_for_path(str(txt)), 0.0, 0.0) is False
    win.destroy()
    _drain_main_loop()


@requires_gtk
def test_installer_dialog_closed_sets_cancel_event(tmp_path: Path) -> None:
    from vitrine.ui.installer_dialog import InstallerDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    dlg = InstallerDialog(paths)
    assert not dlg._cancel_event.is_set()
    dlg.emit("closed")
    assert dlg._cancel_event.is_set()


def _create_fake_easytier(paths: AppPaths, tag: str = "v2.4.5") -> Path:
    et_dir = paths.runtimes_dir / "easytier" / tag
    et_dir.mkdir(parents=True, exist_ok=True)
    for name in ("easytier-core", "easytier-cli"):
        script = et_dir / name
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    cur = paths.runtimes_dir / "easytier" / "current"
    if cur.is_symlink() or cur.exists():
        cur.unlink()
    os.symlink(tag, cur)
    return et_dir


@requires_gtk
def test_lan_dialog_states_and_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from vitrine.core.lan import (
        LanManager,
        LanRoomConfig,
        LanStatus,
        PeerInfo,
        ReachabilityReport,
        generate_room_config,
    )
    from vitrine.runners.manager import RuntimeManager
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.lan_dialog import LanDialog
    from vitrine.ui.main_window import MainWindow
    from vitrine.ui.runtime_dialog import RuntimeDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    rt_mgr = RuntimeManager(paths)
    lan_mgr = LanManager(paths, rt_mgr)

    # Stub probe_reachability for fast deterministic UI test (simulate CGNAT)
    cgnat_report = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="203.0.113.5",
        mapped_port=11010,
        nat_type="nat",
        upnp_available=False,
        can_friend_host=False,
        recommended_mode="community_relay",
        warnings=["Behind NAT/CGNAT"],
    )
    monkeypatch.setattr(
        "vitrine.ui.lan_dialog.probe_reachability",
        lambda **_kw: cgnat_report,
    )

    # 1. EasyTier missing -> NO blocking install screen; setup page active with hint
    dlg_missing = LanDialog(paths, rt_mgr, lan_mgr)
    _drain_main_loop()
    assert dlg_missing._main_stack.get_visible_child_name() == "setup"
    assert dlg_missing._engine_hint_card.get_visible() is True
    assert dlg_missing._create_btn.get_sensitive() is True
    assert dlg_missing._join_btn.get_sensitive() is True
    dlg_missing.emit("closed")
    assert dlg_missing._closed is True

    # 2. EasyTier installed -> RuntimeDialog includes easytier + privilege row
    _create_fake_easytier(paths, "v2.4.5")
    rt_dlg = RuntimeDialog(paths)
    _drain_main_loop()
    assert "easytier" in rt_dlg._group_rows
    assert len(rt_dlg._group_rows["easytier"]) == 2  # version row + privilege status row

    # 3. EasyTier installed, no active session -> setup page with default "auto" + collapsed advanced
    dlg_setup = LanDialog(paths, rt_mgr, lan_mgr)
    deadline = time.monotonic() + 2.0
    while dlg_setup._reachability is None and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_setup._main_stack.get_visible_child_name() == "setup"
    assert dlg_setup._engine_hint_card.get_visible() is False
    assert dlg_setup._selected_mode() == "auto"
    assert dlg_setup._advanced_expander.get_expanded() is False
    assert dlg_setup._cgnat_card.get_visible() is False
    assert dlg_setup._relay_entry.get_visible() is False

    # Expand Advanced Settings -> select friend_host (1) -> CGNAT warning visible
    dlg_setup._advanced_expander.set_expanded(True)
    dlg_setup._mode_combo.set_selected(1)
    _drain_main_loop()
    assert dlg_setup._selected_mode() == "friend_host"
    assert dlg_setup._cgnat_card.get_visible() is True
    assert dlg_setup._relay_entry.get_visible() is True

    # Switch to custom_relay (2) -> CGNAT warning hides, relay entry visible
    dlg_setup._mode_combo.set_selected(2)
    _drain_main_loop()
    assert dlg_setup._selected_mode() == "custom_relay"
    assert dlg_setup._cgnat_card.get_visible() is False
    assert dlg_setup._relay_entry.get_visible() is True

    # Switch to community_relay (3) -> relay entry visible (explicit relay required)
    dlg_setup._mode_combo.set_selected(3)
    _drain_main_loop()
    assert dlg_setup._selected_mode() == "community_relay"
    assert dlg_setup._relay_entry.get_visible() is True
    dlg_setup.emit("closed")

    # 4. Active session view + peer rendering + close hygiene (does not stop LAN)
    stop_called = False

    def _fake_stop(*_a: Any, **_kw: Any) -> bool:
        nonlocal stop_called
        stop_called = True
        return True

    cfg: LanRoomConfig = generate_room_config(mode="friend_host", room_name="Co-op Night")
    active_status = LanStatus(
        running=True,
        pid=99999,
        local_ip=cfg.host_ip,
        network_name=cfg.network_name,
        room_name=cfg.room_name,
        mode=cfg.mode,
        cidr=cfg.cidr,
        peers=[
            PeerInfo(
                ipv4=cfg.host_ip,
                hostname="host-pc",
                cost="Local",
                is_local=True,
                is_p2p=False,
                lat_ms=0.0,
                loss_rate="0%",
                tunnel_proto="",
                nat_type="",
                version="2.4.5",
            ),
            PeerInfo(
                ipv4="100.120.1.2",
                hostname="friend-win",
                cost="p2p",
                is_local=False,
                is_p2p=True,
                lat_ms=14.2,
                loss_rate="0%",
                tunnel_proto="udp",
                nat_type="FullCone",
                version="2.4.5",
            ),
        ],
    )
    monkeypatch.setattr(lan_mgr, "get_status", lambda **_kw: active_status)
    monkeypatch.setattr(lan_mgr, "stop", _fake_stop)

    room_holder: list[LanRoomConfig | None] = [cfg]
    dlg_active = LanDialog(
        paths,
        rt_mgr,
        lan_mgr,
        active_room_getter=lambda: room_holder[0],
        active_room_setter=lambda c: room_holder.__setitem__(0, c),
    )
    deadline = time.monotonic() + 2.0
    while len(dlg_active._peer_rows) < 2 and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_active._main_stack.get_visible_child_name() == "active"
    assert dlg_active._hero_room_label.get_text() == cfg.room_name
    assert dlg_active._hero_ip_label.get_text() == cfg.host_ip
    assert dlg_active._hero_mode_chip.get_visible() is True
    assert dlg_active._session_ip_row.get_subtitle() == cfg.host_ip
    assert len(dlg_active._peer_rows) == 2
    assert dlg_active._poll_source_id != 0

    # Copy invite works without error
    dlg_active._on_copy_invite(dlg_active._copy_invite_btn)
    _drain_main_loop()

    # Closing dialog removes timer, marks closed, and MUST NOT stop LAN
    dlg_active.emit("closed")
    assert dlg_active._closed is True
    assert dlg_active._poll_source_id == 0
    assert stop_called is False

    # Disconnect PermissionError keeps active UI state and reloads status (fail-closed)
    toasts: list[str] = []
    monkeypatch.setattr(
        lan_mgr,
        "stop",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("Cannot stop elevated EasyTier process")),
    )
    dlg_err = LanDialog(
        paths,
        rt_mgr,
        lan_mgr,
        active_room_getter=lambda: room_holder[0],
        active_room_setter=lambda c: room_holder.__setitem__(0, c),
    )
    monkeypatch.setattr(dlg_err, "_show_toast", toasts.append)
    _drain_main_loop()
    assert dlg_err._main_stack.get_visible_child_name() == "active"
    dlg_err._on_disconnect_clicked(dlg_err._disconnect_btn)
    deadline = time.monotonic() + 2.0
    while not toasts and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert toasts and "Cannot stop elevated EasyTier process" in toasts[0]
    assert room_holder[0] is cfg
    assert dlg_err._main_stack.get_visible_child_name() == "active"
    dlg_err.emit("closed")

    # Disconnect stops LAN, clears room state, notifies status callback, returns to setup
    monkeypatch.setattr(lan_mgr, "stop", _fake_stop)
    status_events: list[bool] = []
    dlg_active2 = LanDialog(
        paths,
        rt_mgr,
        lan_mgr,
        active_room_getter=lambda: room_holder[0],
        active_room_setter=lambda c: room_holder.__setitem__(0, c),
        on_status_changed=status_events.append,
    )
    _drain_main_loop()
    assert dlg_active2._main_stack.get_visible_child_name() == "active"
    dlg_active2._on_disconnect_clicked(dlg_active2._disconnect_btn)
    deadline = time.monotonic() + 2.0
    while not status_events and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert stop_called is True
    assert room_holder[0] is None
    assert status_events == [False]
    assert dlg_active2._main_stack.get_visible_child_name() == "setup"
    dlg_active2.emit("closed")

    # 5. MainWindow has lan_manager, LAN button, shutdown stops app-started LAN, open_dialog="lan"
    from gi.repository import GLib  # type: ignore[import-not-found]

    win_stop_calls: list[bool] = []
    observed_tabs: list[str | None] = []
    app = VitrineApp(paths, open_dialog="lan")

    def _on_app_activate(a: VitrineApp) -> None:
        assert a.window is not None
        monkeypatch.setattr(
            a.window.lan_manager,
            "stop",
            lambda **_kw: (win_stop_calls.append(True), True)[1],
        )
        a.window._lan_started_by_app = True

        deadline = time.monotonic() + 3.0

        def _check_and_quit() -> bool:
            assert a.window is not None
            current = a.window._view_stack.get_visible_child_name()
            if current != "lan" and time.monotonic() < deadline:
                return True
            observed_tabs.append(current)
            a.quit()
            return False

        GLib.timeout_add(30, _check_and_quit)

    app.connect_after("activate", _on_app_activate)

    rc = app.run([])
    assert rc == 0
    assert app.window is not None
    assert isinstance(app.window, MainWindow)
    assert app.window._lan_view is not None
    assert app.window._lan_header_pill is not None
    assert observed_tabs == ["lan"]
    assert win_stop_calls == [True]


@requires_gtk
def test_app_id_valid_and_no_markup_warnings_en_ru(tmp_path: Path) -> None:
    from gi.repository import Gio  # type: ignore[import-not-found]

    from vitrine.ui import APP_ID
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.dialogs import (
        AddGameDialog,
        DeleteGameDialog,
        LogViewerDialog,
        PreferencesDialog,
    )
    from vitrine.ui.installer_dialog import InstallerDialog
    from vitrine.ui.main_window import MainWindow
    from vitrine.ui.runtime_dialog import RuntimeDialog

    assert Gio.Application.id_is_valid(APP_ID)

    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths, "wine-10.4-staging&tkg")
    pfx = paths.prefixes_dir / "dnd-game"
    game_dir = pfx / "drive_c" / "Dungeons & Dragons"
    game_dir.mkdir(parents=True)
    exe = game_dir / "D&D.exe"
    exe.write_bytes(b"MZ")

    entry = GameEntry(
        id="dnd-game",
        name="Dungeons & Dragons",
        exe=str(exe),
        workdir=str(game_dir),
        prefix="dnd-game",
    )
    update_config(paths, lambda c: c.games.__setitem__(entry.id, entry))

    try:
        for lang in ("en", "ru"):
            set_language(lang)
            app = VitrineApp(paths)
            win = MainWindow(app, paths)
            _drain_main_loop()
            win.open_game_detail("dnd-game")
            _drain_main_loop()
            assert win._hero_title.get_text() == "Dungeons & Dragons"

            shortcuts = win.open_shortcuts_window()
            _drain_main_loop()
            assert shortcuts is not None
            shortcuts.destroy()

            from vitrine.ui.lan_dialog import LanDialog

            inst = InstallerDialog(paths, installer_file=exe)
            rt = RuntimeDialog(paths)
            lan = LanDialog(paths, win.runtime_manager, win.lan_manager)
            add_dlg = AddGameDialog(paths)
            add_dlg.set_exe_path(exe)
            del_dlg = DeleteGameDialog(paths, entry)
            prefs_dlg = PreferencesDialog(paths)
            log_dlg = LogViewerDialog(paths, entry.prefix)
            _drain_main_loop()

            assert inst is not None and rt is not None and lan is not None
            assert del_dlg is not None and prefs_dlg is not None and log_dlg is not None
            lan.emit("closed")
            win.destroy()
            _drain_main_loop()
    finally:
        set_language("en")


@requires_gtk
def test_main_window_update_banner_restart_and_auto_setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from vitrine.core.updater import (
        AppUpdateInfo,
        RuntimeApplyResult,
        RuntimeUpdateInfo,
        UpdateReport,
    )
    from vitrine.runners.manager import ReleaseAsset
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    set_language("en")
    paths = _make_paths(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    toasts: list[str] = []
    monkeypatch.setattr(win, "show_toast", toasts.append)
    _drain_main_loop()

    # 1. 1-click auto-setup on _runner_banner
    assert win._runner_banner.get_revealed() is True
    assert win._runner_banner.get_button_label() == t("banner.setup_auto_btn")

    def _fake_auto_setup(*, progress_cb: Any = None, **_kw: Any) -> list[ReleaseAsset]:
        if progress_cb is not None:
            progress_cb(1, 2, "wine", 50, 100)
            progress_cb(2, 2, "dxvk", 100, 100)
        _create_fake_managed_wine(paths, "wine-10.5-staging")
        return [
            ReleaseAsset(
                kind="wine",
                tag="wine-10.5-staging",
                name="wine.tar.xz",
                download_url="https://github.com/Kron4ek/Wine-Builds/releases/download/wine-10.5/wine.tar.xz",
                size=100,
            ),
            ReleaseAsset(
                kind="dxvk",
                tag="v2.6",
                name="dxvk-2.6.tar.gz",
                download_url="https://github.com/doitsujin/dxvk/releases/download/v2.6/dxvk-2.6.tar.gz",
                size=100,
            ),
        ]

    monkeypatch.setattr(win.update_manager, "auto_setup_gaming_runtimes", _fake_auto_setup)
    win._on_auto_setup_clicked(win._runner_banner)

    deadline = time.monotonic() + 2.0
    while win._auto_setup_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    _drain_main_loop()

    assert win._runner_banner.get_revealed() is False
    assert any("Wine wine-10.5-staging" in msg for msg in toasts)

    # 2. Startup/manual update check: user_install app update + background runtime auto-update
    toasts.clear()
    et_asset = ReleaseAsset(
        kind="easytier",
        tag="v2.5.0",
        name="easytier-linux-x86_64-v2.5.0.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.5.0/easytier-linux-x86_64-v2.5.0.zip",
        size=1024,
        sha256="a" * 64,
    )
    app_info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0-linux-portable.tar.gz",
        asset_name="vitrine-0.2.0-linux-portable.tar.gz",
        size=1024,
        sha256="b" * 64,
        sha256sums_url=None,
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="user_install",
    )
    report = UpdateReport(
        app=app_info,
        runtimes=[
            RuntimeUpdateInfo(
                kind="easytier",
                installed_tag="v2.4.5",
                latest_asset=et_asset,
                is_update=True,
            )
        ],
        install_mode="user_install",
        checked_at=time.time(),
        from_cache=False,
    )
    monkeypatch.setattr(win.update_manager, "check_updates", lambda **_kw: report)
    monkeypatch.setattr(
        win.update_manager,
        "apply_runtime_updates",
        lambda _rep, **_kw: RuntimeApplyResult(
            updated=["easytier"],
            deferred=[],
            failed={},
            easytier_needs_cap_refresh=True,
        ),
    )

    win._on_startup_update_check()
    deadline = time.monotonic() + 2.0
    while (win._update_busy or not win._update_banner.get_revealed()) and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert win._update_banner.get_revealed() is True
    assert "0.2.0" in win._update_banner.get_title()
    assert win._update_banner.get_button_label() == t("update.btn_update_now")
    assert any("EasyTier v2.5.0" in msg for msg in toasts)

    # 3. Clicking "Update Now" applies update and flips banner button to "Restart Vitrine"
    def _fake_apply_app(info: AppUpdateInfo, *, progress_cb: Any = None, **_kw: Any) -> Path:
        if progress_cb is not None:
            progress_cb(512, 1024)
            progress_cb(1024, 1024)
        return tmp_path / "app" / "vitrine"

    monkeypatch.setattr(win.update_manager, "apply_app_update", _fake_apply_app)
    win._on_update_banner_clicked(win._update_banner)
    deadline = time.monotonic() + 2.0
    while (win._update_busy or not win._update_ready_restart) and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert win._update_ready_restart is True
    assert win._update_banner.get_button_label() == t("update.btn_restart")

    # 4. Restart MUST abort fail-closed if elevated LAN stop() raises PermissionError
    execv_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr("os.execv", lambda exe, argv: execv_calls.append((exe, list(argv))))
    monkeypatch.setattr(win.lan_manager, "is_running", lambda **_kw: True)
    monkeypatch.setattr(
        win.lan_manager,
        "stop",
        lambda **_kw: (_ for _ in ()).throw(PermissionError("elevated easytier")),
    )
    toasts.clear()
    win._on_update_banner_clicked(win._update_banner)
    assert execv_calls == []
    assert any("elevated easytier" in msg for msg in toasts)

    # 5. Restart proceeds cleanly once LAN is not running
    monkeypatch.setattr(win.lan_manager, "is_running", lambda **_kw: False)
    win._on_update_banner_clicked(win._update_banner)
    assert len(execv_calls) == 1

    # Reset simulated post-execv state before testing system_package flow on the same window
    win._update_ready_restart = False

    # 6. Manual check with system_package shows "Download Package" and downloads on click
    pkg_info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0.rpm",
        asset_name="vitrine-0.2.0.rpm",
        size=2048,
        sha256="e" * 64,
        sha256sums_url=None,
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="system_package",
        package_asset_name="vitrine-0.2.0.rpm",
        package_download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine-0.2.0.rpm",
        package_sha256="e" * 64,
        package_install_cmd="sudo dnf install",
    )
    pkg_report = UpdateReport(
        app=pkg_info,
        runtimes=[],
        install_mode="system_package",
        checked_at=time.time(),
        from_cache=False,
    )
    monkeypatch.setattr(win.update_manager, "check_updates", lambda **_kw: pkg_report)
    pkg_dl_calls: list[str] = []
    monkeypatch.setattr(
        win.update_manager,
        "download_system_package",
        lambda info, **_kw: (
            pkg_dl_calls.append(info.tag),
            (tmp_path / "vitrine-0.2.0.rpm", "sudo dnf install /tmp/vitrine-0.2.0.rpm"),
        )[1],
    )
    toasts.clear()
    win.check_for_updates(force=True)
    deadline = time.monotonic() + 2.0
    while win._update_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert win._update_banner.get_button_label() == t("update.btn_download_pkg")

    win._on_update_banner_clicked(win._update_banner)
    deadline = time.monotonic() + 2.0
    while (win._update_busy or not pkg_dl_calls) and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert pkg_dl_calls == ["v0.2.0"]
    assert any("sudo dnf install" in msg for msg in toasts)

    # 7. When auto_update_runtimes=False and only runtime updates exist, banner offers 1-click runtime update
    update_config(paths, lambda c: setattr(c.settings, "auto_update_runtimes", False))
    rt_only_report = UpdateReport(
        app=None,
        runtimes=[
            RuntimeUpdateInfo(
                kind="easytier",
                installed_tag="v2.4.5",
                latest_asset=et_asset,
                is_update=True,
            )
        ],
        install_mode="dev_checkout",
        checked_at=time.time(),
        from_cache=False,
    )
    monkeypatch.setattr(win.update_manager, "check_updates", lambda **_kw: rt_only_report)
    win.check_for_updates(force=True)
    deadline = time.monotonic() + 2.0
    while win._update_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert win._update_banner.get_revealed() is True
    assert win._update_banner.get_button_label() == t("update.btn_update_runtimes")

    win.destroy()
    _drain_main_loop()


@requires_gtk
def test_lan_dialog_saved_rooms_auto_install_and_privileges(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from vitrine.core.lan import (
        LanManager,
        LanRoomConfig,
        LanRoomStore,
        LanStatus,
        ReachabilityReport,
        SavedLanRoom,
        generate_room_config,
    )
    from vitrine.runners.manager import ReleaseAsset, RuntimeManager
    from vitrine.ui.lan_dialog import LanDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    rt_mgr = RuntimeManager(paths)
    lan_mgr = LanManager(paths, rt_mgr)
    store = LanRoomStore(paths)

    direct_report = ReachabilityReport(
        has_ipv6=True,
        ipv6_addr="2001:db8::1",
        public_ipv4="203.0.113.10",
        mapped_port=11010,
        nat_type="full_cone",
        upnp_available=True,
        can_friend_host=True,
        recommended_mode="friend_host",
        warnings=[],
    )
    monkeypatch.setattr(
        "vitrine.ui.lan_dialog.probe_reachability",
        lambda **_kw: direct_report,
    )

    # 1. Saved rooms display, active badge, 1-click switch, and delete
    _create_fake_easytier(paths, "v2.4.5")
    cfg_a = generate_room_config(mode="friend_host", room_name="Alpha Squad")
    cfg_b = generate_room_config(
        mode="community_relay",
        relays=["tcp://community.example.net:11010"],
        room_name="Beta Relay",
    )
    room_a = store.save_room(cfg_a, is_host=True)
    room_b = store.save_room(cfg_b, is_host=False)

    monkeypatch.setattr("vitrine.ui.lan_dialog.detect_privilege_method", lambda _p: "pkexec")
    monkeypatch.setattr(
        lan_mgr,
        "get_status",
        lambda **_kw: LanStatus(
            running=True,
            pid=4242,
            local_ip=cfg_a.host_ip,
            network_name=cfg_a.network_name,
            room_name=cfg_a.room_name,
            mode=cfg_a.mode,
            cidr=cfg_a.cidr,
        ),
    )

    switched_ids: list[str] = []

    def _fake_switch(saved: SavedLanRoom, *, store: LanRoomStore | None = None, **_kw: Any) -> LanStatus:
        switched_ids.append(saved.id)
        if store is not None:
            store.touch_last_used(saved.id)
        return LanStatus(
            running=True,
            pid=4343,
            local_ip=saved.config.host_ip,
            network_name=saved.config.network_name,
            room_name=saved.config.room_name,
            mode=saved.config.mode,
            cidr=saved.config.cidr,
        )

    monkeypatch.setattr(lan_mgr, "switch_room", _fake_switch)

    room_holder: list[LanRoomConfig | None] = [cfg_a]
    dlg = LanDialog(
        paths,
        rt_mgr,
        lan_mgr,
        room_store=store,
        active_room_getter=lambda: room_holder[0],
        active_room_setter=lambda c: room_holder.__setitem__(0, c),
    )
    _drain_main_loop()

    assert dlg._main_stack.get_visible_child_name() == "active"
    assert len(dlg._active_room_rows) == 2
    assert dlg._priv_group.get_visible() is True

    # 1-click switch to Room B
    dlg._on_connect_saved_room(room_b)
    deadline = time.monotonic() + 2.0
    while (dlg._busy_action or not switched_ids) and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert switched_ids == [room_b.id]
    assert room_holder[0] == cfg_b

    # Delete Room A -> 1 saved room left
    dlg._on_delete_saved_room(room_a)
    _drain_main_loop()
    assert len(store.list_rooms()) == 1
    assert len(dlg._active_room_rows) == 1

    # 1-click CAP_NET_ADMIN grant button hides prompt on success
    priv_state = {"method": "pkexec"}
    monkeypatch.setattr(
        "vitrine.ui.lan_dialog.detect_privilege_method",
        lambda _p: priv_state["method"],
    )

    def _fake_grant(_paths: AppPaths, _rt: Any = None, **_kw: Any) -> str:
        priv_state["method"] = "cap_net_admin"
        return "cap_net_admin"

    monkeypatch.setattr("vitrine.ui.lan_dialog.grant_cap_net_admin", _fake_grant)
    dlg._on_grant_cap_clicked(dlg._grant_cap_btn)
    deadline = time.monotonic() + 2.0
    while dlg._grant_priv_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert dlg._priv_group.get_visible() is False
    dlg.emit("closed")

    # 2. Auto-install EasyTier on Create when EasyTier is missing
    import shutil as _shutil

    _shutil.rmtree(paths.runtimes_dir / "easytier")
    assert rt_mgr.get_easytier_binaries() is None

    install_calls: list[bool] = []
    et_asset = ReleaseAsset(
        kind="easytier",
        tag="v2.5.0",
        name="easytier-linux-x86_64-v2.5.0.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.5.0/easytier-linux-x86_64-v2.5.0.zip",
        size=1024,
        sha256="c" * 64,
    )
    monkeypatch.setattr(rt_mgr, "fetch_releases", lambda kind, **_kw: [et_asset] if kind == "easytier" else [])

    def _fake_install(asset: ReleaseAsset, *, require_sha256: bool | None = None, **_kw: Any) -> Path:
        install_calls.append(bool(require_sha256))
        return _create_fake_easytier(paths, asset.tag)

    monkeypatch.setattr(rt_mgr, "install_release", _fake_install)
    monkeypatch.setattr(
        lan_mgr,
        "get_status",
        lambda **_kw: LanStatus(running=False),
    )
    monkeypatch.setattr(
        lan_mgr,
        "start",
        lambda cfg, **_kw: LanStatus(
            running=True,
            pid=5555,
            local_ip=cfg.host_ip,
            network_name=cfg.network_name,
            room_name=cfg.room_name,
            mode=cfg.mode,
            cidr=cfg.cidr,
        ),
    )

    dlg_auto = LanDialog(paths, rt_mgr, lan_mgr, room_store=store)
    _drain_main_loop()
    assert dlg_auto._engine_hint_card.get_visible() is True
    assert dlg_auto._create_btn.get_sensitive() is True

    dlg_auto._room_name_entry.set_text("Auto Squad")
    dlg_auto._on_create_clicked(dlg_auto._create_btn)
    deadline = time.monotonic() + 2.0
    while (dlg_auto._busy_action or dlg_auto._main_stack.get_visible_child_name() != "active") and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert install_calls == [True]
    assert dlg_auto._main_stack.get_visible_child_name() == "active"
    assert dlg_auto._engine_hint_card.get_visible() is False
    assert any(r.name == "Auto Squad" for r in store.list_rooms())
    dlg_auto.emit("closed")


@requires_gtk
def test_runtime_dialog_updates_grant_and_preferences_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from vitrine.core.updater import RuntimeApplyResult, RuntimeUpdateInfo, UpdateReport
    from vitrine.runners.manager import ReleaseAsset
    from vitrine.ui.dialogs import PreferencesDialog
    from vitrine.ui.runtime_dialog import RuntimeDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_easytier(paths, "v2.4.5")

    priv_state = {"method": "pkexec"}
    monkeypatch.setattr(
        "vitrine.ui.runtime_dialog.detect_privilege_method",
        lambda _p: priv_state["method"],
    )

    rt_dlg = RuntimeDialog(paths)
    _drain_main_loop()

    assert len(rt_dlg._group_rows["easytier"]) == 2
    assert rt_dlg._easytier_grant_btn is not None
    assert rt_dlg._check_updates_btn.get_label() == t("runtimes.check_updates_btn")

    # Test 1-click grant button in RuntimeDialog
    def _fake_grant(_paths: AppPaths, _mgr: Any = None, **_kw: Any) -> str:
        priv_state["method"] = "cap_net_admin"
        return "cap_net_admin"

    monkeypatch.setattr("vitrine.ui.runtime_dialog.grant_cap_net_admin", _fake_grant)
    rt_dlg._on_grant_easytier_priv("sudo setcap ...")
    deadline = time.monotonic() + 2.0
    while rt_dlg._grant_priv_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert rt_dlg._easytier_grant_btn is None
    assert len(rt_dlg._group_rows["easytier"]) == 2

    # Test Check Updates -> Update All flow in RuntimeDialog
    et_asset = ReleaseAsset(
        kind="easytier",
        tag="v2.5.0",
        name="easytier-linux-x86_64-v2.5.0.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.5.0/easytier-linux-x86_64-v2.5.0.zip",
        size=1024,
        sha256="d" * 64,
    )
    rt_report = UpdateReport(
        app=None,
        runtimes=[
            RuntimeUpdateInfo(
                kind="easytier",
                installed_tag="v2.4.5",
                latest_asset=et_asset,
                is_update=True,
            )
        ],
        install_mode="dev_checkout",
        checked_at=time.time(),
        from_cache=False,
    )
    monkeypatch.setattr(rt_dlg.update_manager, "check_updates", lambda **_kw: rt_report)
    applied: list[bool] = []
    monkeypatch.setattr(
        rt_dlg.update_manager,
        "apply_runtime_updates",
        lambda _rep, **_kw: (
            applied.append(True),
            RuntimeApplyResult(updated=["easytier"], deferred=[], failed={}),
        )[1],
    )

    rt_dlg._on_check_or_update_all(rt_dlg._check_updates_btn)
    deadline = time.monotonic() + 2.0
    while rt_dlg._update_check_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert rt_dlg._check_updates_btn.get_label() == t("runtimes.update_all_btn")

    rt_dlg._on_check_or_update_all(rt_dlg._check_updates_btn)
    deadline = time.monotonic() + 2.0
    while rt_dlg._update_check_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert applied == [True]
    assert rt_dlg._check_updates_btn.get_label() == t("runtimes.check_updates_btn")
    rt_dlg.emit("closed")

    # Test PreferencesDialog update settings persistence + check button callback
    check_clicked: list[bool] = []
    prefs = PreferencesDialog(paths, on_check_updates=lambda: check_clicked.append(True))
    _drain_main_loop()
    assert prefs._auto_check_switch.get_active() is True
    assert prefs._auto_rt_switch.get_active() is True

    prefs._auto_check_switch.set_active(False)
    prefs._auto_rt_switch.set_active(False)
    _drain_main_loop()
    reloaded = load_config(paths)
    assert reloaded.settings.auto_check_updates is False
    assert reloaded.settings.auto_update_runtimes is False

    prefs._on_check_now_clicked(prefs._check_updates_btn)
    assert check_clicked == [True]


@requires_gtk
def test_ui_remediation_restart_banner_lan_save_error_and_runtime_lan_cb(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify: (7) restart banner preserved on re-check, (8) LanDialog enters active view on save_room error, (9) RuntimeDialog forwards is_lan_active_cb."""
    import time

    from vitrine.core.lan import LanStatus, ReachabilityReport
    from vitrine.core.updater import (
        AppUpdateInfo,
        RuntimeApplyResult,
        RuntimeUpdateInfo,
        UpdateReport,
    )
    from vitrine.runners.manager import ReleaseAsset
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.lan_dialog import LanDialog
    from vitrine.ui.main_window import MainWindow
    from vitrine.ui.runtime_dialog import RuntimeDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_easytier(paths, "v2.4.5")

    # (7) MainWindow: check_for_updates must not reset "Restart Vitrine" banner
    app_info = AppUpdateInfo(
        current_version="0.1.0",
        latest_version="0.2.0",
        tag="v0.2.0",
        download_url="https://github.com/0xCoDSnet/vitrine/releases/download/v0.2.0/vitrine.tar.gz",
        asset_name="vitrine.tar.gz",
        size=100,
        sha256="a" * 64,
        sha256sums_url=None,
        release_url="https://github.com/0xCoDSnet/vitrine/releases/tag/v0.2.0",
        release_notes="",
        install_mode="user_install",
    )
    report = UpdateReport(
        app=app_info,
        runtimes=[],
        install_mode="user_install",
        checked_at=time.time(),
        from_cache=False,
    )

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()
    win._update_ready_restart = True
    win._update_banner.set_title(t("update.banner_ready_restart", version="0.2.0"))
    win._update_banner.set_button_label(t("update.btn_restart"))
    win._update_banner.set_revealed(True)

    monkeypatch.setattr(win.update_manager, "check_updates", lambda **_kw: report)
    win.check_for_updates(force=True)
    deadline = time.monotonic() + 2.0
    while win._update_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert win._update_ready_restart is True
    assert win._update_banner.get_button_label() == t("update.btn_restart")
    assert win._update_banner.get_revealed() is True

    # (9) MainWindow.open_runtime_dialog passes lan_manager.is_running, and embedded RuntimeView forwards it
    from vitrine.ui.runtime_dialog import RuntimeView

    captured_cb: list[Any] = []
    rt_view = win.open_runtime_dialog()
    _drain_main_loop()
    assert isinstance(rt_view, RuntimeView)
    assert win._view_stack.get_visible_child_name() == "runtimes"
    assert rt_view._is_lan_active_cb == win.lan_manager.is_running

    et_asset = ReleaseAsset(
        kind="easytier",
        tag="v2.5.0",
        name="easytier-linux-x86_64-v2.5.0.zip",
        download_url="https://github.com/EasyTier/EasyTier/releases/download/v2.5.0/easytier-linux-x86_64-v2.5.0.zip",
        size=1024,
        sha256="d" * 64,
    )
    rt_report = UpdateReport(
        app=None,
        runtimes=[
            RuntimeUpdateInfo(
                kind="easytier",
                installed_tag="v2.4.5",
                latest_asset=et_asset,
                is_update=True,
            )
        ],
        install_mode="dev_checkout",
        checked_at=time.time(),
        from_cache=False,
    )

    def _fake_apply(rep: Any, **kw: Any) -> RuntimeApplyResult:
        captured_cb.append(kw.get("is_lan_active_cb"))
        return RuntimeApplyResult(updated=[], deferred=["easytier"], failed={})

    monkeypatch.setattr(rt_view.update_manager, "apply_runtime_updates", _fake_apply)
    rt_view._apply_all_runtime_updates(rt_report)
    deadline = time.monotonic() + 2.0
    while rt_view._update_check_busy and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert captured_cb == [win.lan_manager.is_running]

    # Standalone RuntimeDialog defaults to LanManager(paths).is_running
    standalone_dlg = RuntimeDialog(paths)
    assert callable(standalone_dlg._is_lan_active_cb)
    standalone_dlg.emit("closed")
    win.destroy()
    _drain_main_loop()

    # (8) LanDialog: save_room() raising OSError after start() still enters active view
    from vitrine.core.lan import LanManager
    from vitrine.runners.manager import RuntimeManager

    def _fake_probe(**_kw: Any) -> ReachabilityReport:
        return ReachabilityReport(
            has_ipv6=True,
            ipv6_addr="2001:db8::42",
            public_ipv4="1.2.3.4",
            mapped_port=36452,
            nat_type="direct",
            upnp_available=False,
            can_friend_host=True,
            recommended_mode="friend_host",
        )

    monkeypatch.setattr("vitrine.ui.lan_dialog.probe_reachability", _fake_probe)
    monkeypatch.setattr("vitrine.core.lan.probe_reachability", _fake_probe)

    rt_mgr = RuntimeManager(paths)
    lan_mgr = LanManager(paths, rt_mgr)
    lan_dlg = LanDialog(paths, rt_mgr, lan_mgr)
    _drain_main_loop()
    monkeypatch.setattr(
        lan_dlg.lan_manager,
        "start",
        lambda cfg, **kw: LanStatus(
            running=True,
            pid=12345,
            mode=cfg.mode,
            cidr=cfg.cidr,
            invite_uri="vitrine-lan://v1/test",
        ),
    )
    monkeypatch.setattr(
        lan_dlg._room_store,
        "save_room",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("read-only fs")),
    )
    lan_dlg._on_create_clicked(lan_dlg._create_btn)
    deadline = time.monotonic() + 2.0
    while lan_dlg._busy_action and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)
    assert lan_dlg._main_stack.get_visible_child_name() == "active"
    lan_dlg.emit("closed")
    _drain_main_loop()


@requires_gtk
def test_lan_dialog_relay_required_expander_persistence_and_white_ipv4_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket
    import time

    from vitrine.core.lan import LanManager, LanStatus, ReachabilityReport
    from vitrine.runners.manager import RuntimeManager
    from vitrine.ui.lan_dialog import LanDialog

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_easytier(paths, "v2.4.5")
    rt_mgr = RuntimeManager(paths)
    lan_mgr = LanManager(paths, rt_mgr)

    # 1. White IPv4 without UPnP -> _build_host_endpoints uses listen_port (11010), NOT mapped_port (36452)
    white_ipv4_report = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="1.2.3.4",
        mapped_port=36452,
        nat_type="direct",
        upnp_available=False,
        can_friend_host=True,
        recommended_mode="friend_host",
    )
    monkeypatch.setattr("vitrine.ui.lan_dialog.probe_reachability", lambda **_kw: white_ipv4_report)
    dlg_port = LanDialog(paths, rt_mgr, lan_mgr)
    dlg_port._reachability = white_ipv4_report
    relays, eps = dlg_port._build_host_endpoints("friend_host", "", 11010)
    assert relays == []
    assert eps == ["tcp://1.2.3.4:11010", "udp://1.2.3.4:11010"]

    upnp_report = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="1.2.3.4",
        mapped_port=22222,
        nat_type="nat_upnp",
        upnp_available=True,
        can_friend_host=True,
        recommended_mode="friend_host",
    )
    dlg_port._reachability = upnp_report
    _, eps_upnp = dlg_port._build_host_endpoints("friend_host", "", 11010)
    assert eps_upnp == ["tcp://1.2.3.4:22222", "udp://1.2.3.4:22222"]
    dlg_port.emit("closed")
    _drain_main_loop()

    # 2. NAT without relay in auto mode -> auto-selects fastest public community node in 1 click,
    #    keeps advanced_expander collapsed, does NOT overwrite lan_default_relay, and shows RTT toast
    nat_report = ReachabilityReport(
        has_ipv6=False,
        ipv6_addr=None,
        public_ipv4="198.51.100.5",
        mapped_port=41000,
        nat_type="nat",
        upnp_available=False,
        can_friend_host=False,
        recommended_mode="custom_relay",
    )
    monkeypatch.setattr("vitrine.ui.lan_dialog.probe_reachability", lambda **_kw: nat_report)
    monkeypatch.setattr("vitrine.core.lan.probe_reachability", lambda **_kw: nat_report)
    fake_core_bin = tmp_path / "bin" / "easytier-core"
    fake_cli_bin = tmp_path / "bin" / "easytier-cli"
    monkeypatch.setattr(
        rt_mgr,
        "get_easytier_binaries",
        lambda: (fake_core_bin, fake_cli_bin),
    )
    seen_pub_bins: list[tuple[Any, Any]] = []

    def _fake_select_best_auto(**kw: Any) -> list[tuple[str, float]]:
        seen_pub_bins.append((kw.get("easytier_core_bin"), kw.get("easytier_cli_bin")))
        return [
            ("tcp://et.basd1.de:11010", 84.6),
            ("tcp://et1.fuis.top:11010", 140.2),
        ]

    monkeypatch.setattr(
        "vitrine.core.lan.select_best_public_relays",
        _fake_select_best_auto,
    )

    dlg_pub = LanDialog(paths, rt_mgr, lan_mgr)
    deadline = time.monotonic() + 2.0
    while dlg_pub._reachability is None and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    pub_toasts: list[str] = []
    monkeypatch.setattr(dlg_pub, "_show_toast", lambda msg: pub_toasts.append(msg))
    started_pub_cfgs: list[Any] = []
    monkeypatch.setattr(
        dlg_pub.lan_manager,
        "start",
        lambda cfg, **kw: (
            started_pub_cfgs.append(cfg),
            LanStatus(
                running=True,
                pid=54320,
                local_ip=cfg.host_ip,
                network_name=cfg.network_name,
                room_name=cfg.room_name,
                mode=cfg.mode,
                cidr=cfg.cidr,
            ),
        )[1],
    )

    assert dlg_pub._selected_mode() == "auto"
    assert dlg_pub._advanced_expander.get_expanded() is False
    # Verify text typed in hidden _relay_entry under friend_host does NOT leak when switched back to auto
    from vitrine.ui import select_combo_key

    select_combo_key(dlg_pub._mode_combo, dlg_pub._mode_keys, "friend_host")
    dlg_pub._relay_entry.set_text("tcp://10.0.0.99:11010")
    select_combo_key(dlg_pub._mode_combo, dlg_pub._mode_keys, "auto")
    dlg_pub._on_create_clicked(dlg_pub._create_btn)
    deadline = time.monotonic() + 2.0
    while dlg_pub._busy_action and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_pub._main_stack.get_visible_child_name() == "active"
    assert dlg_pub._advanced_expander.get_expanded() is False
    assert started_pub_cfgs[-1].mode == "community_relay"
    assert started_pub_cfgs[-1].peers == (
        "tcp://et.basd1.de:11010",
        "tcp://et1.fuis.top:11010",
    )
    assert seen_pub_bins[-1] == (fake_core_bin, fake_cli_bin)
    assert load_config(paths).settings.lan_default_relay == ""
    assert any("85" in msg and "E2EE" in msg for msg in pub_toasts)
    dlg_pub.emit("closed")
    _drain_main_loop()

    # 2b. community_relay with empty relay field auto-selects public nodes without overwriting lan_default_relay
    seen_comm_bins: list[tuple[Any, Any]] = []

    def _fake_select_best_comm(**kw: Any) -> list[tuple[str, float]]:
        seen_comm_bins.append((kw.get("easytier_core_bin"), kw.get("easytier_cli_bin")))
        return [
            ("tcp://et1.fuis.top:11010", 37.1),
            ("tcp://et.basd1.de:11010", 92.5),
        ]

    monkeypatch.setattr(
        "vitrine.ui.lan_dialog.select_best_public_relays",
        _fake_select_best_comm,
    )
    dlg_comm = LanDialog(paths, rt_mgr, lan_mgr)
    _drain_main_loop()
    comm_toasts: list[str] = []
    monkeypatch.setattr(dlg_comm, "_show_toast", lambda msg: comm_toasts.append(msg))
    started_comm_cfgs: list[Any] = []
    monkeypatch.setattr(
        dlg_comm.lan_manager,
        "start",
        lambda cfg, **kw: (
            started_comm_cfgs.append(cfg),
            LanStatus(
                running=True,
                pid=54322,
                local_ip=cfg.host_ip,
                network_name=cfg.network_name,
                room_name=cfg.room_name,
                mode=cfg.mode,
                cidr=cfg.cidr,
            ),
        )[1],
    )
    select_combo_key(dlg_comm._mode_combo, dlg_comm._mode_keys, "community_relay")
    dlg_comm._relay_entry.set_text("")
    dlg_comm._on_create_clicked(dlg_comm._create_btn)
    deadline = time.monotonic() + 2.0
    while dlg_comm._busy_action and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_comm._main_stack.get_visible_child_name() == "active"
    assert started_comm_cfgs[-1].mode == "community_relay"
    assert started_comm_cfgs[-1].peers == (
        "tcp://et1.fuis.top:11010",
        "tcp://et.basd1.de:11010",
    )
    assert seen_comm_bins[-1] == (fake_core_bin, fake_cli_bin)
    assert load_config(paths).settings.lan_default_relay == ""
    assert any("37" in msg and "E2EE" in msg for msg in comm_toasts)
    dlg_comm.emit("closed")
    _drain_main_loop()

    # 2c. NAT without relay when all public community relays are unreachable ->
    #     RelayUnreachableError expands advanced_expander & selects custom_relay
    from vitrine.core.lan import RelayUnreachableError

    monkeypatch.setattr(
        "vitrine.core.lan.select_best_public_relays",
        lambda **_kw: (_ for _ in ()).throw(RelayUnreachableError("all public nodes down")),
    )
    dlg_nat = LanDialog(paths, rt_mgr, lan_mgr)
    deadline = time.monotonic() + 2.0
    while dlg_nat._reachability is None and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_nat._selected_mode() == "auto"
    assert dlg_nat._advanced_expander.get_expanded() is False
    dlg_nat._on_create_clicked(dlg_nat._create_btn)
    deadline = time.monotonic() + 2.0
    while dlg_nat._busy_action and time.monotonic() < deadline:
        _drain_main_loop(10)
        time.sleep(0.01)

    assert dlg_nat._main_stack.get_visible_child_name() == "setup"
    assert dlg_nat._advanced_expander.get_expanded() is True
    assert dlg_nat._selected_mode() == "custom_relay"
    assert dlg_nat._create_btn.get_sensitive() is True

    # 3. Enter a live local TCP relay -> succeeds and persists lan_default_relay in games.json
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        live_uri = f"tcp://127.0.0.1:{srv.getsockname()[1]}"

        monkeypatch.setattr(
            dlg_nat.lan_manager,
            "start",
            lambda cfg, **kw: LanStatus(
                running=True,
                pid=54321,
                local_ip=cfg.host_ip,
                network_name=cfg.network_name,
                room_name=cfg.room_name,
                mode=cfg.mode,
                cidr=cfg.cidr,
            ),
        )
        dlg_nat._relay_entry.set_text(live_uri)
        dlg_nat._on_create_clicked(dlg_nat._create_btn)
        deadline = time.monotonic() + 2.0
        while dlg_nat._busy_action and time.monotonic() < deadline:
            _drain_main_loop(10)
            time.sleep(0.01)

        assert dlg_nat._main_stack.get_visible_child_name() == "active"
        assert load_config(paths).settings.lan_default_relay == live_uri
        dlg_nat.emit("closed")
        _drain_main_loop()

        # 4. Reopening LanDialog pre-populates _relay_entry from saved lan_default_relay
        dlg_reopen = LanDialog(paths, rt_mgr, lan_mgr)
        _drain_main_loop()
        assert dlg_reopen._relay_entry.get_text() == live_uri
        dlg_reopen.emit("closed")
        _drain_main_loop()


@requires_gtk
def test_main_window_view_stack_tabs_and_attention_indicators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.lan_dialog import LanView
    from vitrine.ui.main_window import MainWindow
    from vitrine.ui.runtime_dialog import RuntimeView

    set_language("en")
    paths = _make_paths(tmp_path)
    monkeypatch.setattr("shutil.which", lambda _name: None)

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()

    assert win._view_stack.get_visible_child_name() == "library"
    assert win._header_left_stack.get_visible_child_name() == "library"
    assert win._runtimes_page.get_needs_attention() is True
    assert win._lan_page.get_needs_attention() is False

    # Switch to LAN via open_lan_dialog()
    lan_view = win.open_lan_dialog()
    _drain_main_loop()
    assert isinstance(lan_view, LanView)
    assert win._view_stack.get_visible_child_name() == "lan"
    assert win._header_left_stack.get_visible_child_name() == "lan"

    # LAN header pill is hidden when offline, visible only when connected
    assert win._lan_header_pill.get_visible() is False
    win._apply_lan_ui(True)
    assert win._lan_page.get_needs_attention() is True
    assert win._lan_header_pill.get_visible() is True
    assert win._lan_header_pill.get_text() == t("lan.status_online_short")
    win._apply_lan_ui(False)
    assert win._lan_page.get_needs_attention() is False
    assert win._lan_header_pill.get_visible() is False

    # Switch to Runtimes via open_runtime_dialog()
    rt_view = win.open_runtime_dialog()
    _drain_main_loop()
    assert isinstance(rt_view, RuntimeView)
    assert win._view_stack.get_visible_child_name() == "runtimes"
    assert win._header_left_stack.get_visible_child_name() == "runtimes"
    assert rt_view._sys_group.get_visible() is True

    # Installing Wine clears runtimes needs_attention and hides System Wine group when absent
    _create_fake_managed_wine(paths)
    win._refresh_runners()
    rt_view.refresh()
    _drain_main_loop()
    assert win._runtimes_page.get_needs_attention() is False
    assert rt_view._sys_group.get_visible() is False

    # Switch back to Library via show_tab()
    win.show_tab("library")
    _drain_main_loop()
    assert win._view_stack.get_visible_child_name() == "library"
    assert win._header_left_stack.get_visible_child_name() == "library"

    win.destroy()
    _drain_main_loop()


@requires_gtk
def test_main_window_library_grid_list_favorites_filter_sort_notes_and_detail(
    tmp_path: Path,
) -> None:
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths)

    games = [
        GameEntry(
            id="zelda-clone",
            name="Zelda Clone",
            exe="/tmp/zelda.exe",
            workdir="/tmp",
            prefix="zelda-clone",
            favorite=False,
            last_played="2026-03-10T12:00:00Z",
        ),
        GameEntry(
            id="alpha-quest",
            name="Alpha Quest",
            exe="/tmp/alpha.exe",
            workdir="/tmp",
            prefix="alpha-quest",
            favorite=True,
            last_played="",
        ),
        GameEntry(
            id="mid-runner",
            name="Mid Runner",
            exe="/tmp/mid.exe",
            workdir="/tmp",
            prefix="mid-runner",
            favorite=False,
            last_played="2026-05-01T18:30:00Z",
        ),
    ]
    update_config(paths, lambda c: c.games.update({g.id: g for g in games}))

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()

    # Default Grid view, sorted by name, Sort-only header popover
    from gi.repository import Adw  # type: ignore[import-not-found]

    assert win._library_stack.get_visible_child_name() == "games"
    assert win._view_mode_stack.get_visible_child_name() == "grid"
    assert win._filter_btn.get_tooltip_text() == t("library.sort_tooltip")
    assert set(win._popover_sort_btns.keys()) == {"name", "recent"}
    assert not hasattr(win, "_popover_filter_btns")
    assert [g.id for g in win._filtered_sorted_games()] == [
        "alpha-quest",
        "mid-runner",
        "zelda-clone",
    ]

    # Calm tonal Play buttons on card & list row (no suggested-action, start icon)
    alpha_card = win._game_cards["alpha-quest"]
    alpha_row = win._game_list_rows["alpha-quest"]
    assert not alpha_card._play_btn.has_css_class("suggested-action")
    assert not alpha_card._play_btn.has_css_class("destructive-action")
    card_content = alpha_card._play_btn.get_child()
    assert isinstance(card_content, Adw.ButtonContent)
    assert card_content.get_icon_name() == "media-playback-start-symbolic"
    assert not alpha_row._play_btn.has_css_class("suggested-action")
    row_content = alpha_row._play_btn.get_child()
    assert isinstance(row_content, Adw.ButtonContent)
    assert row_content.get_icon_name() == "media-playback-start-symbolic"

    # Busy state disables Play button and restores icon content when cleared
    alpha_card.set_play_busy(t("action.starting"))
    assert alpha_card._play_btn.get_sensitive() is False
    alpha_card.set_play_busy(None)
    assert alpha_card._play_btn.get_sensitive() is True
    assert isinstance(alpha_card._play_btn.get_child(), Adw.ButtonContent)

    # Toggle Grid -> List and persist to games.json
    win._on_toggle_view_mode(win._view_mode_btn)
    _drain_main_loop()
    assert win._view_mode_stack.get_visible_child_name() == "list"
    assert load_config(paths).settings.library_view == "list"

    # Toggle back List -> Grid
    win.set_library_view("grid")
    _drain_main_loop()
    assert win._view_mode_stack.get_visible_child_name() == "grid"
    assert load_config(paths).settings.library_view == "grid"

    # Sort by recently played: mid-runner (May) -> zelda-clone (Mar) -> alpha-quest (never)
    win.set_library_sort("recent")
    _drain_main_loop()
    assert [g.id for g in win._filtered_sorted_games()] == [
        "mid-runner",
        "zelda-clone",
        "alpha-quest",
    ]

    # Filter: favorites
    win.set_library_filter("favorites")
    _drain_main_loop()
    assert list(win._game_cards.keys()) == ["alpha-quest"]

    # Toggle favorite on mid-runner -> persists and appears in favorites filter
    win.toggle_favorite("mid-runner")
    _drain_main_loop()
    assert load_config(paths).games["mid-runner"].favorite is True
    assert set(win._game_cards.keys()) == {"alpha-quest", "mid-runner"}

    # Filter: running (none -> no_matches, then one running -> games)
    win.set_library_filter("running")
    _drain_main_loop()
    assert win._library_stack.get_visible_child_name() == "no_matches"

    win._running_map["zelda-clone"] = True
    win._rebuild_library_views()
    _drain_main_loop()
    assert win._library_stack.get_visible_child_name() == "games"
    assert list(win._game_cards.keys()) == ["zelda-clone"]
    zelda_card = win._game_cards["zelda-clone"]
    zelda_row = win._game_list_rows["zelda-clone"]
    assert zelda_card._play_btn.has_css_class("destructive-action")
    zelda_card_content = zelda_card._play_btn.get_child()
    assert isinstance(zelda_card_content, Adw.ButtonContent)
    assert zelda_card_content.get_icon_name() == "media-playback-stop-symbolic"
    assert zelda_row._play_btn.has_css_class("destructive-action")
    zelda_row_content = zelda_row._play_btn.get_child()
    assert isinstance(zelda_row_content, Adw.ButtonContent)
    assert zelda_row_content.get_icon_name() == "media-playback-stop-symbolic"

    # Reset filter to all and open Game Detail
    win.set_library_filter("all")
    win.open_game_detail("mid-runner")
    _drain_main_loop()
    assert win._library_nav.get_visible_page() is win._detail_nav_page
    assert win._header_left_stack.get_visible_child_name() == "detail"
    assert win._play_stop_btn.has_css_class("suggested-action")
    assert win._hero_last_played_lbl.get_visible() is True
    assert "2026-05-01" in win._hero_last_played_lbl.get_text()
    assert win._hero_notes_lbl.get_visible() is False

    # Edit notes -> updates .notes-banner live, and pop back flushes debounced save
    win._notes_entry.set_text("Use -opengl for co-op")
    _drain_main_loop()
    assert win._hero_notes_lbl.get_visible() is True
    assert win._hero_notes_lbl.get_text() == "Use -opengl for co-op"
    win._on_back_to_library()
    _drain_main_loop()
    assert win._library_nav.get_visible_page() is win._overview_nav_page
    assert win._header_left_stack.get_visible_child_name() == "library"
    assert load_config(paths).games["mid-runner"].notes == "Use -opengl for co-op"

    # Re-opening detail shows persisted notes banner, clearing hides it
    win.open_game_detail("mid-runner")
    _drain_main_loop()
    assert win._hero_notes_lbl.get_visible() is True
    assert win._hero_notes_lbl.get_text() == "Use -opengl for co-op"
    win._notes_entry.set_text("   ")
    _drain_main_loop()
    assert win._hero_notes_lbl.get_visible() is False

    win.destroy()
    _drain_main_loop()


@requires_gtk
def test_main_window_theme_switching_and_shortcuts_en_ru(tmp_path: Path) -> None:
    from gi.repository import Gtk  # type: ignore[import-not-found]

    from vitrine.ui import select_combo_key
    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    paths = _make_paths(tmp_path)
    set_language("en")

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()

    # Default theme is system
    assert win._theme_buttons["system"].get_active() is True

    # Switch to dark via MainWindow
    win.set_theme("dark")
    _drain_main_loop()
    assert load_config(paths).settings.theme == "dark"
    assert win._theme_buttons["dark"].get_active() is True

    # Switch to light via PreferencesDialog -> syncs back to MainWindow theme selector
    prefs = win.open_preferences_dialog()
    _drain_main_loop()
    select_combo_key(prefs._theme_combo, prefs._theme_keys, "light")
    _drain_main_loop()
    assert load_config(paths).settings.theme == "light"
    assert win._theme_buttons["light"].get_active() is True
    prefs.close()

    # Shortcuts window renders cleanly in EN and RU
    try:
        for lang in ("en", "ru"):
            set_language(lang)
            sc = win.open_shortcuts_window()
            _drain_main_loop()
            assert isinstance(sc, Gtk.ShortcutsWindow)
            sc.destroy()
            _drain_main_loop()
    finally:
        set_language("en")

    win.destroy()
    _drain_main_loop()


@requires_gtk
def test_main_window_narrow_responsive_no_overflow_warnings(tmp_path: Path) -> None:
    from gi.repository import GLib, Gtk  # type: ignore[import-not-found]

    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths)
    for idx in range(4):
        game = GameEntry(
            id=f"narrow-game-{idx}",
            name=f"Long Title Game Edition {idx}",
            exe="/tmp/game.exe",
            workdir="/tmp",
            prefix=f"narrow-game-{idx}",
            notes="Helpful launch notes for narrow viewport testing",
        )
        update_config(paths, lambda c, g=game: c.games.__setitem__(g.id, g))

    adw_warnings: list[str] = []

    def _on_adw_log(_domain: str, _level: int, message: str) -> None:
        adw_warnings.append(message)

    handler_id = GLib.log_set_handler(
        "Adwaita",
        GLib.LogLevelFlags.LEVEL_WARNING | GLib.LogLevelFlags.LEVEL_CRITICAL,
        _on_adw_log,
    )
    try:
        for lang in ("en", "ru"):
            set_language(lang)
            app = VitrineApp(paths)
            win = MainWindow(app, paths)
            assert win._game_grid.get_min_children_per_line() == 1
            win.set_default_size(560, 720)
            win.present()
            _drain_main_loop(40)

            # Simulate narrow breakpoint active state and verify min width fits 560px
            win._header_bar.set_title_widget(win._narrow_title)
            win._switcher_bar.set_reveal(True)
            win._hero_card.set_orientation(Gtk.Orientation.VERTICAL)
            _drain_main_loop(20)

            grid_min, *_ = win._toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert grid_min <= 560, f"[{lang}] Library grid min width {grid_min} > 560"

            win.set_library_view("list")
            _drain_main_loop(20)
            list_min, *_ = win._toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert list_min <= 560, f"[{lang}] Library list min width {list_min} > 560"

            win.open_game_detail("narrow-game-0")
            _drain_main_loop(20)
            detail_min, *_ = win._toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert detail_min <= 560, f"[{lang}] Detail min width {detail_min} > 560"

            win.show_tab("runtimes")
            _drain_main_loop(20)
            rt_min, *_ = win._toast_overlay.measure(Gtk.Orientation.HORIZONTAL, -1)
            assert rt_min <= 560, f"[{lang}] Runtimes min width {rt_min} > 560"

            win.destroy()
            _drain_main_loop(20)
    finally:
        GLib.log_remove_handler("Adwaita", handler_id)
        set_language("en")

    overflow_warnings = [
        msg for msg in adw_warnings if "exceeds" in msg or "AdwToastOverlay" in msg
    ]
    assert overflow_warnings == [], f"Unexpected Adwaita overflow warnings: {overflow_warnings}"


@requires_gtk
def test_library_filter_bar_stays_visible_on_no_matches_and_resets(tmp_path: Path) -> None:
    from gi.repository import Gdk  # type: ignore[import-not-found]

    from vitrine.ui.app import VitrineApp
    from vitrine.ui.main_window import MainWindow

    set_language("en")
    paths = _make_paths(tmp_path)
    _create_fake_managed_wine(paths)

    game = GameEntry(
        id="solo-game",
        name="Solo Game",
        exe="/tmp/solo.exe",
        workdir="/tmp",
        prefix="solo-game",
        favorite=False,
    )
    update_config(paths, lambda c: c.games.__setitem__(game.id, game))

    app = VitrineApp(paths)
    win = MainWindow(app, paths)
    _drain_main_loop()

    # Initial state: 1 game -> games page, filter bar visible
    assert win._library_stack.get_visible_child_name() == "games"
    assert win._filter_bar_clamp.get_visible() is True
    assert "solo-game" in win._game_cards

    # Click Favorites (0 favorites) -> no_matches, filter bar & All Games pill stay visible
    win._quick_filter_btns["favorites"].emit("clicked")
    _drain_main_loop()
    assert win._library_filter == "favorites"
    assert win._library_stack.get_visible_child_name() == "no_matches"
    assert win._filter_bar_clamp.get_visible() is True
    assert win._quick_filter_btns["all"].get_visible() is True

    # Click All Games pill -> restores games view with solo-game card
    win._quick_filter_btns["all"].emit("clicked")
    _drain_main_loop()
    assert win._library_filter == "all"
    assert win._library_stack.get_visible_child_name() == "games"
    assert "solo-game" in win._game_cards

    # Click Running (0 running) -> no_matches + filter bar visible -> click Reset button
    win._quick_filter_btns["running"].emit("clicked")
    _drain_main_loop()
    assert win._library_filter == "running"
    assert win._library_stack.get_visible_child_name() == "no_matches"
    assert win._filter_bar_clamp.get_visible() is True

    win._reset_filters_btn.emit("clicked")
    _drain_main_loop()
    assert win._library_filter == "all"
    assert win._library_stack.get_visible_child_name() == "games"
    assert "solo-game" in win._game_cards

    # Escape resets active filter back to "all" when search bar is closed
    win._quick_filter_btns["favorites"].emit("clicked")
    _drain_main_loop()
    assert win._library_filter == "favorites"
    handled = win._on_key_pressed(None, Gdk.KEY_Escape, 0, Gdk.ModifierType(0))  # type: ignore[arg-type]
    _drain_main_loop()
    assert handled is True
    assert win._library_filter == "all"
    assert win._library_stack.get_visible_child_name() == "games"

    # With 0 games -> empty state and filter bar hidden
    update_config(paths, lambda c: c.games.clear())
    win._reload_library()
    _drain_main_loop()
    assert win._library_stack.get_visible_child_name() == "empty"
    assert win._filter_bar_clamp.get_visible() is False

    win.destroy()
    _drain_main_loop()
