"""Core tests: paths, config locking/schema, display, and prefix safety invariants."""

from __future__ import annotations

import json
import os
import stat
import threading
from pathlib import Path

import pytest

from vitrine.core.config import (
    CURRENT_SCHEMA,
    LIBRARY_VIEWS,
    THEMES,
    AppSettings,
    GameEntry,
    InvalidIdError,
    LibraryConfig,
    SchemaVersionError,
    load_config,
    save_config,
    slugify_id,
    update_config,
    validate_id,
)
from vitrine.core.display import (
    STANDARD_RESOLUTIONS,
    detect_resolutions,
    format_resolution,
    parse_resolution,
)
from vitrine.core.paths import resolve_paths
from vitrine.core.prefix import (
    ORIG_SUFFIX,
    apply_dll_overlays,
    clone_prefix_cow,
    delete_prefix,
    find_prefix_pids,
    is_managed_prefix,
    isolate_user_dirs,
    latest_log_for_prefix,
    list_logs_for_prefix,
    prefix_disk_usage,
    resolve_managed_prefix,
    write_dxvk_config,
)

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def test_resolve_paths_portable_explicit_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "portable"
    paths = resolve_paths(root)
    assert paths.is_portable is True
    assert paths.games_config == root.resolve() / "config" / "games.json"
    assert paths.dxvk_conf_dir == root.resolve() / "config" / "dxvk"
    assert paths.prefixes_dir == root.resolve() / "prefixes"
    assert paths.runtimes_dir == root.resolve() / "runtimes"
    assert paths.icons_dir == root.resolve() / "icons"
    assert paths.logs_dir == root.resolve() / "logs"
    assert paths.cache_dir == root.resolve() / "cache"

    paths.ensure_dirs()
    assert paths.config_dir.is_dir()
    assert paths.dxvk_conf_dir.is_dir()
    assert paths.prefixes_dir.is_dir()
    assert paths.runtimes_dir.is_dir()
    assert paths.icons_dir.is_dir()
    assert paths.logs_dir.is_dir()
    assert paths.cache_dir.is_dir()

    monkeypatch.setenv("VITRINE_ROOT", str(root))
    env_paths = resolve_paths()
    assert env_paths == paths


def test_resolve_paths_xdg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VITRINE_ROOT", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))

    paths = resolve_paths()
    assert paths.is_portable is False
    assert paths.config_dir == tmp_path / "cfg" / "vitrine"
    assert paths.prefixes_dir == tmp_path / "data" / "vitrine" / "prefixes"
    assert paths.logs_dir == tmp_path / "state" / "vitrine" / "logs"
    assert paths.cache_dir == tmp_path / "cache" / "vitrine"


# ---------------------------------------------------------------------------
# Config IDs, Schema, Locking, Corruption
# ---------------------------------------------------------------------------


def test_validate_and_slugify_id() -> None:
    assert validate_id("my-game_01") == "my-game_01"
    assert validate_id("a") == "a"

    for bad in ("../evil", "foo/bar", "", "-bad", "_bad", "UPPER", "a" * 65, "a b"):
        with pytest.raises(InvalidIdError):
            validate_id(bad)

    for raw in ("My Cool Game!!", "   ", "---", "A" * 100, "../evil/path"):
        slug = slugify_id(raw)
        assert validate_id(slug) == slug


def test_app_settings_lan_default_relay_roundtrip_and_legacy_compat(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA == 1
    paths = resolve_paths(tmp_path / "relay-settings")
    paths.ensure_dirs()

    # 1. Legacy v1 games.json without lan_default_relay loads cleanly with ""
    legacy_payload = {
        "version": 1,
        "settings": {
            "language": "ru",
            "default_runner": "auto",
            "default_window_mode": "windowed",
        },
        "games": {},
    }
    paths.games_config.write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded_legacy = load_config(paths)
    assert loaded_legacy.version == 1
    assert loaded_legacy.settings.language == "ru"
    assert loaded_legacy.settings.lan_default_relay == ""

    # 2. Round-trip with surrounding whitespace stripped
    update_config(
        paths,
        lambda c: setattr(c.settings, "lan_default_relay", "  tcp://relay.example.net:11010  "),
    )
    loaded = load_config(paths)
    assert loaded.settings.lan_default_relay == "tcp://relay.example.net:11010"
    assert loaded.to_dict()["settings"]["lan_default_relay"] == "tcp://relay.example.net:11010"

    # 3. Corrupt/control-char or non-string value clamped to "" without breaking load
    assert AppSettings.from_dict({"lan_default_relay": "tcp://evil\n.host:11010"}).lan_default_relay == ""
    assert AppSettings.from_dict({"lan_default_relay": "tcp://has space:11010"}).lan_default_relay == ""
    assert AppSettings.from_dict({"lan_default_relay": 12345}).lan_default_relay == ""


def test_config_roundtrip_and_invalid_id_rejected(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    entry = GameEntry(
        id="hollow-knight",
        name="Hollow Knight",
        exe="/games/hk/hollow_knight.exe",
        workdir="/games/hk",
        prefix="hollow-knight",
        fps_limit=144,
        args=["-windowed"],
        env={"DXVK_ASYNC": "1"},
    )
    cfg = LibraryConfig(
        version=CURRENT_SCHEMA,
        settings=AppSettings(language="en", default_resolution="1920x1080"),
        games={entry.id: entry},
    )
    save_config(paths, cfg)
    loaded = load_config(paths)
    assert loaded.version == CURRENT_SCHEMA
    assert loaded.settings.language == "en"
    assert loaded.games["hollow-knight"].fps_limit == 144
    assert loaded.games["hollow-knight"].args == ["-windowed"]

    with pytest.raises(InvalidIdError):
        GameEntry(id="../evil", name="Evil", exe="/a.exe", workdir="/", prefix="evil")
    with pytest.raises(InvalidIdError):
        GameEntry(id="foo/bar", name="Evil", exe="/a.exe", workdir="/", prefix="evil")


def test_config_concurrent_writes_under_lock(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    errors: list[BaseException] = []
    num_threads = 12

    def worker(idx: int) -> None:
        try:
            gid = f"game-{idx:02d}"
            entry = GameEntry(
                id=gid,
                name=f"Game {idx}",
                exe=f"/games/{gid}/game.exe",
                workdir=f"/games/{gid}",
                prefix=gid,
            )
            update_config(paths, lambda c: c.games.__setitem__(gid, entry))
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert paths.games_lock.exists()
    final_cfg = load_config(paths)
    assert len(final_cfg.games) == num_threads
    for i in range(num_threads):
        assert f"game-{i:02d}" in final_cfg.games


def test_config_schema_downgrade_fails_closed_without_wiping(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    future_payload = {"version": 99, "settings": {}, "games": {"future": {"id": "future"}}}
    raw_bytes = json.dumps(future_payload, indent=2)
    paths.games_config.write_text(raw_bytes, encoding="utf-8")

    with pytest.raises(SchemaVersionError):
        load_config(paths)

    # Original file must remain intact and no .corrupt backup should be created
    assert paths.games_config.read_text(encoding="utf-8") == raw_bytes
    assert not list(paths.config_dir.glob("games.json.corrupt.*"))


def test_config_corrupt_json_backs_up_and_resets(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    paths.games_config.write_text("{not valid json!!!", encoding="utf-8")

    cfg = load_config(paths)
    assert cfg.version == CURRENT_SCHEMA
    assert cfg.games == {}

    backups = list(paths.config_dir.glob("games.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{not valid json!!!"
    assert json.loads(paths.games_config.read_text(encoding="utf-8"))["version"] == CURRENT_SCHEMA


# ---------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------


def test_display_resolution_parsing_and_monitors_xml(tmp_path: Path) -> None:
    assert parse_resolution("1920x1080") == (1920, 1080)
    assert format_resolution((2560, 1440)) == "2560x1440"
    with pytest.raises(ValueError):
        parse_resolution("100x100")
    with pytest.raises(ValueError):
        parse_resolution("not-a-res")

    mon_xml = tmp_path / "monitors.xml"
    mon_xml.write_text(
        "<monitors><configuration><logicalmonitor><monitor><mode>"
        "<width>3440</width><height>1440</height>"
        "</mode></monitor></logicalmonitor></configuration></monitors>",
        encoding="utf-8",
    )
    res_list = detect_resolutions(monitors_xml=mon_xml)
    assert "3440x1440" in res_list
    assert res_list[0] == "3440x1440"
    for std in STANDARD_RESOLUTIONS:
        assert std in res_list


# ---------------------------------------------------------------------------
# Prefix Safety, Isolation, Disk Usage, Delete, DLL Overlays, DXVK Config
# ---------------------------------------------------------------------------


def test_managed_prefix_rejects_escapes_and_lookalikes(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    valid = resolve_managed_prefix(paths, "my-game")
    valid.mkdir()
    assert is_managed_prefix(paths, valid) is True

    # Prefix lookalike directory (/prefixes2/my-game)
    lookalike_root = paths.prefixes_dir.parent / "prefixes2"
    lookalike_pfx = lookalike_root / "my-game"
    lookalike_pfx.mkdir(parents=True)
    assert is_managed_prefix(paths, lookalike_pfx) is False

    # Symlink escaping prefixes_dir
    outside = tmp_path / "outside"
    outside.mkdir()
    esc_link = paths.prefixes_dir / "escape-link"
    esc_link.symlink_to(outside)
    assert is_managed_prefix(paths, esc_link) is False
    with pytest.raises(ValueError):
        resolve_managed_prefix(paths, "escape-link")

    # Invalid ID
    with pytest.raises(InvalidIdError):
        resolve_managed_prefix(paths, "../outside")


def test_isolate_user_dirs_unlinks_external_symlinks(tmp_path: Path) -> None:
    ext_home = tmp_path / "fake_home"
    ext_docs = ext_home / "Documents"
    ext_docs.mkdir(parents=True)
    sentinel = ext_docs / "important.txt"
    sentinel.write_text("keep me", encoding="utf-8")

    pfx = tmp_path / "pfx"
    user_dir = pfx / "drive_c" / "users" / "player"
    user_dir.mkdir(parents=True)
    (user_dir / "Documents").symlink_to(ext_docs)
    (user_dir / "Desktop").mkdir()

    isolated = isolate_user_dirs(pfx)
    assert user_dir / "Documents" in isolated
    assert not (user_dir / "Documents").is_symlink()
    assert (user_dir / "Documents").is_dir()
    assert sentinel.read_text(encoding="utf-8") == "keep me"


def test_prefix_disk_usage_skips_dosdevices_and_symlinks(tmp_path: Path) -> None:
    external = tmp_path / "external_root"
    external.mkdir()
    (external / "huge.bin").write_bytes(b"X" * 100_000)

    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "game").mkdir(parents=True)
    (pfx / "drive_c" / "game" / "data.bin").write_bytes(b"A" * 1234)
    (pfx / "dosdevices").mkdir()
    (pfx / "dosdevices" / "z:").symlink_to(external)
    (pfx / "drive_c" / "link_outside").symlink_to(external)

    usage = prefix_disk_usage(pfx)
    assert usage == 1234


def test_delete_prefix_safety_and_readonly_symlink_guard(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()

    # External sentinel file/dir that MUST NOT be modified or deleted
    ext_dir = tmp_path / "home_secret"
    ext_dir.mkdir()
    ext_file = ext_dir / "readonly.txt"
    ext_file.write_text("do not touch", encoding="utf-8")
    os.chmod(ext_file, 0o444)
    os.chmod(ext_dir, 0o555)

    try:
        # 1. Refuse deleting outside prefixes_dir and lookalike prefixes2
        lookalike = paths.prefixes_dir.parent / "prefixes2" / "game"
        lookalike.mkdir(parents=True)
        with pytest.raises(ValueError):
            delete_prefix(paths, lookalike)
        with pytest.raises(ValueError):
            delete_prefix(paths, ext_dir)

        # 2. Managed prefix with read-only files + symlink to external read-only file/dir
        pfx = resolve_managed_prefix(paths, "ro-game")
        ro_sub = pfx / "drive_c" / "readonly_dir"
        ro_sub.mkdir(parents=True)
        ro_file = ro_sub / "locked.dll"
        ro_file.write_bytes(b"dll")
        (pfx / "drive_c" / "link_to_ext_file").symlink_to(ext_file)
        (pfx / "drive_c" / "link_to_ext_dir").symlink_to(ext_dir)
        os.chmod(ro_file, 0o444)
        os.chmod(ro_sub, 0o555)

        delete_prefix(paths, pfx)
        assert not pfx.exists()

        # External target permissions and content MUST be completely unchanged
        assert ext_file.read_text(encoding="utf-8") == "do not touch"
        assert stat.S_IMODE(os.lstat(ext_file).st_mode) == 0o444
        assert stat.S_IMODE(os.lstat(ext_dir).st_mode) == 0o555
    finally:
        os.chmod(ext_dir, 0o755)
        os.chmod(ext_file, 0o644)


def test_clone_prefix_cow(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    paths.ensure_dirs()
    src = resolve_managed_prefix(paths, "base-pfx")
    (src / "drive_c").mkdir(parents=True)
    (src / "drive_c" / "hello.txt").write_text("hi", encoding="utf-8")

    cloned = clone_prefix_cow(paths, src, "cloned-pfx")
    assert (cloned / "drive_c" / "hello.txt").read_text(encoding="utf-8") == "hi"

    with pytest.raises(FileExistsError):
        clone_prefix_cow(paths, src, "cloned-pfx")


def test_apply_dll_overlays_backups_and_restores_stock_dlls(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    sys32 = pfx / "drive_c" / "windows" / "system32"
    syswow = pfx / "drive_c" / "windows" / "syswow64"
    sys32.mkdir(parents=True)
    syswow.mkdir(parents=True)

    # Stock Wine DLLs
    (sys32 / "d3d9.dll").write_bytes(b"WINE-STOCK-D3D9-64")
    (sys32 / "dxgi.dll").write_bytes(b"WINE-STOCK-DXGI-64")
    (syswow / "d3d9.dll").write_bytes(b"WINE-STOCK-D3D9-32")
    (sys32 / "d3d12.dll").write_bytes(b"WINE-STOCK-D3D12-64")

    # Fake DXVK & VKD3D directories
    dxvk_dir = tmp_path / "dxvk"
    (dxvk_dir / "x64").mkdir(parents=True)
    (dxvk_dir / "x32").mkdir(parents=True)
    (dxvk_dir / "x64" / "d3d9.dll").write_bytes(b"DXVK-D3D9-64")
    (dxvk_dir / "x64" / "dxgi.dll").write_bytes(b"DXVK-DXGI-64")
    (dxvk_dir / "x32" / "d3d9.dll").write_bytes(b"DXVK-D3D9-32")

    vkd3d_dir = tmp_path / "vkd3d"
    (vkd3d_dir / "x64").mkdir(parents=True)
    (vkd3d_dir / "x64" / "d3d12.dll").write_bytes(b"VKD3D-D3D12-64")

    # Enable DXVK + VKD3D
    apply_dll_overlays(
        pfx, dxvk_dir=dxvk_dir, vkd3d_dir=vkd3d_dir, enable_dxvk=True, enable_vkd3d=True
    )
    assert (sys32 / "d3d9.dll").read_bytes() == b"DXVK-D3D9-64"
    assert (sys32 / f"d3d9.dll{ORIG_SUFFIX}").read_bytes() == b"WINE-STOCK-D3D9-64"
    assert (syswow / "d3d9.dll").read_bytes() == b"DXVK-D3D9-32"
    assert (sys32 / "d3d12.dll").read_bytes() == b"VKD3D-D3D12-64"

    # Re-applying DXVK must NOT clobber .vitrine-orig backup!
    (dxvk_dir / "x64" / "d3d9.dll").write_bytes(b"DXVK-D3D9-64-V2")
    apply_dll_overlays(pfx, dxvk_dir=dxvk_dir, enable_dxvk=True, enable_vkd3d=False)
    assert (sys32 / "d3d9.dll").read_bytes() == b"DXVK-D3D9-64-V2"
    assert (sys32 / f"d3d9.dll{ORIG_SUFFIX}").read_bytes() == b"WINE-STOCK-D3D9-64"
    # VKD3D was disabled -> restored to stock!
    assert (sys32 / "d3d12.dll").read_bytes() == b"WINE-STOCK-D3D12-64"
    assert not (sys32 / f"d3d12.dll{ORIG_SUFFIX}").exists()

    # Disable DXVK (switch back to wined3d) -> stock Wine DLLs cleanly restored!
    apply_dll_overlays(pfx, enable_dxvk=False, enable_vkd3d=False)
    assert (sys32 / "d3d9.dll").read_bytes() == b"WINE-STOCK-D3D9-64"
    assert (sys32 / "dxgi.dll").read_bytes() == b"WINE-STOCK-DXGI-64"
    assert (syswow / "d3d9.dll").read_bytes() == b"WINE-STOCK-D3D9-32"
    assert not (sys32 / f"d3d9.dll{ORIG_SUFFIX}").exists()


def test_write_dxvk_config_and_logs(tmp_path: Path) -> None:
    paths = resolve_paths(tmp_path / "root")
    game = GameEntry(
        id="test-game",
        name="Test Game",
        exe="/g/test.exe",
        workdir="/g",
        prefix="test-game",
        dxvk_vsync="off",
        fps_limit=120,
    )
    conf = write_dxvk_config(paths, game)
    text = conf.read_text(encoding="utf-8")
    assert "dxvk.enablePresentTiming = False" in text
    assert "dxvk.allowFse = False" in text
    assert "d3d9.deviceLossOnFocusLoss = False" in text
    assert "d3d9.presentInterval = 0" in text
    assert "dxgi.maxFrameRate = 120" in text

    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    old_log = paths.logs_dir / "test-game_20250101_000000.log"
    new_log = paths.logs_dir / "test-game_20250102_000000.log"
    old_log.write_text("old", encoding="utf-8")
    new_log.write_text("new", encoding="utf-8")
    os.utime(old_log, (1000, 1000))
    os.utime(new_log, (2000, 2000))

    assert latest_log_for_prefix(paths, "test-game") == new_log
    assert list_logs_for_prefix(paths, "test-game") == [new_log, old_log]


def test_find_prefix_pids_synthetic_proc(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "99999"
    pid_dir.mkdir(parents=True)
    (pid_dir / "stat").write_text("99999 (wine64) S 1 1 1", encoding="utf-8")
    (pid_dir / "environ").write_bytes(f"WINEPREFIX={pfx}\x00HOME=/tmp\x00".encode())
    (pid_dir / "cmdline").write_bytes(b"C:\\game\\game.exe\x00")

    # Unrelated non-wine process with same WINEPREFIX must NOT match
    other_dir = proc_root / "99998"
    other_dir.mkdir(parents=True)
    (other_dir / "stat").write_text("99998 (bash) S 1 1 1", encoding="utf-8")
    (other_dir / "environ").write_bytes(f"WINEPREFIX={pfx}\x00".encode())
    (other_dir / "cmdline").write_bytes(b"/bin/bash\x00")

    assert find_prefix_pids(pfx, proc_root=proc_root) == [99999]


def test_app_settings_update_fields_and_legacy_compat(tmp_path: Path) -> None:
    # Defaults are True
    default_settings = AppSettings()
    assert default_settings.auto_check_updates is True
    assert default_settings.auto_update_runtimes is True

    # Legacy games.json without the new fields loads with True defaults
    paths = resolve_paths(tmp_path / "legacy-root")
    paths.ensure_dirs()
    legacy_payload = {
        "version": CURRENT_SCHEMA,
        "settings": {
            "language": "ru",
            "default_runner": "auto",
            "default_window_mode": "windowed",
            "default_resolution": "",
            "installer_virtual_desktop": True,
        },
        "games": {},
    }
    paths.games_config.write_text(json.dumps(legacy_payload), encoding="utf-8")
    loaded_legacy = load_config(paths)
    assert loaded_legacy.settings.language == "ru"
    assert loaded_legacy.settings.auto_check_updates is True
    assert loaded_legacy.settings.auto_update_runtimes is True

    # Explicit False persists and roundtrips cleanly
    loaded_legacy.settings.auto_check_updates = False
    loaded_legacy.settings.auto_update_runtimes = False
    save_config(paths, loaded_legacy)
    reloaded = load_config(paths)
    assert reloaded.settings.auto_check_updates is False
    assert reloaded.settings.auto_update_runtimes is False

    # Safe bool coercion in from_dict (including None -> True default)
    coerced = AppSettings.from_dict(
        {"auto_check_updates": 0, "auto_update_runtimes": None}
    )
    assert coerced.auto_check_updates is False
    assert coerced.auto_update_runtimes is True


def test_theme_library_view_and_game_favorite_last_played(tmp_path: Path) -> None:
    assert CURRENT_SCHEMA == 1
    assert THEMES == ("system", "light", "dark")
    assert LIBRARY_VIEWS == ("grid", "list")

    # 1. Minimal v1 JSON without new keys loads cleanly with defaults
    paths = resolve_paths(tmp_path / "ui-foundation")
    paths.ensure_dirs()
    minimal_v1 = {
        "version": 1,
        "settings": {"language": "en"},
        "games": {
            "quake": {
                "id": "quake",
                "name": "Quake",
                "exe": "/games/quake/quake.exe",
                "workdir": "/games/quake",
                "prefix": "quake",
            }
        },
    }
    paths.games_config.write_text(json.dumps(minimal_v1), encoding="utf-8")
    loaded = load_config(paths)
    assert loaded.settings.theme == "system"
    assert loaded.settings.library_view == "grid"
    assert loaded.games["quake"].favorite is False
    assert loaded.games["quake"].last_played == ""

    # 2. Valid round-trip for theme, library_view, favorite, and last_played
    loaded.settings.theme = "dark"
    loaded.settings.library_view = "list"
    loaded.games["quake"].favorite = True
    loaded.games["quake"].last_played = "  2026-12-30T05:00:00Z  "
    save_config(paths, loaded)

    reloaded = load_config(paths)
    assert reloaded.settings.theme == "dark"
    assert reloaded.settings.library_view == "list"
    assert reloaded.games["quake"].favorite is True
    assert reloaded.games["quake"].last_played == "2026-12-30T05:00:00Z"
    serialized = reloaded.to_dict()
    assert serialized["settings"]["theme"] == "dark"
    assert serialized["settings"]["library_view"] == "list"
    assert serialized["games"]["quake"]["favorite"] is True
    assert serialized["games"]["quake"]["last_played"] == "2026-12-30T05:00:00Z"

    # 3. Clamping & sanitization for invalid/corrupt inputs
    norm = AppSettings.from_dict({"theme": "  LIGHT ", "library_view": " LIST "})
    assert norm.theme == "light"
    assert norm.library_view == "list"

    clamped = AppSettings.from_dict({"theme": "neon-pink", "library_view": "carousel"})
    assert clamped.theme == "system"
    assert clamped.library_view == "grid"

    bad_types = AppSettings.from_dict({"theme": 123, "library_view": None})
    assert bad_types.theme == "system"
    assert bad_types.library_view == "grid"

    for bad_ts in (
        "2026-12-30T05:00:00Z\ninjected",
        "2026-12-30\x00bad",
        "2026-12-30\x7fbad",
        "x" * 65,
        12345,
    ):
        entry = GameEntry.from_dict(
            "quake",
            {
                "id": "quake",
                "name": "Quake",
                "exe": "/games/quake/quake.exe",
                "favorite": 1,
                "last_played": bad_ts,
            },
        )
        assert entry.favorite is True
        assert entry.last_played == ""
