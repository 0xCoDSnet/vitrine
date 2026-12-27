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

    assert win._content_stack.get_visible_child_name() == "empty"
    assert win._runner_banner.get_revealed() is True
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
    assert win2._content_stack.get_visible_child_name() == "detail"
    assert win2._hero_title.get_text() == "Demo Game"
    assert win2._gfx_expander.get_expanded() is False
    assert win2._prefix_expander.get_expanded() is False
    assert win2._launch_expander.get_expanded() is False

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
            assert win._hero_title.get_text() == "Dungeons & Dragons"

            inst = InstallerDialog(paths, installer_file=exe)
            rt = RuntimeDialog(paths)
            add_dlg = AddGameDialog(paths)
            add_dlg.set_exe_path(exe)
            del_dlg = DeleteGameDialog(paths, entry)
            prefs_dlg = PreferencesDialog(paths)
            log_dlg = LogViewerDialog(paths, entry.prefix)
            _drain_main_loop()

            assert inst is not None and rt is not None
            assert del_dlg is not None and prefs_dlg is not None and log_dlg is not None
            win.destroy()
            _drain_main_loop()
    finally:
        set_language("en")
