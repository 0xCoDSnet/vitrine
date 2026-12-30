# Vitrine Architecture

## Core Entities

- **`AppPaths`** (`src/vitrine/core/paths.py`): Immutable directory layout resolving XDG paths (`config`, `data`, `state`, `cache`) or a single portable `--root` / `VITRINE_ROOT` directory.
- **`GameEntry`** (`src/vitrine/core/config.py`): Validated per-game configuration (executable, working directory, managed prefix ID, runner, window mode, resolution, renderer, DXVK/VKD3D options, launch environment, `notes`, `favorite`, and `last_played`) stored in `games.json`.
- **`RunnerBackend` & `LaunchSpec`** (`src/vitrine/runners/base.py`): Protocol for prefix initialization and launching games or Wine tools from a self-contained `LaunchSpec` (`argv`, `env`, `cwd`, `prefix_path`, `log_file`, `dxvk_conf`).
- **`LanRoomConfig`, `LanRoomStore` & `LanManager`** (`src/vitrine/core/lan.py`): Validated P2P virtual LAN room configuration, `auto` reachability resolution, invite URI codec (`vitrine-lan://v1/...`), `0600` saved rooms store (`lan_rooms.json`) with fail-closed 1-click room switching, Windows EasyTier `.toml` export, 1-click `CAP_NET_ADMIN` grant, and hardened `easytier-core` lifecycle control.
- **`UpdateManager`** (`src/vitrine/core/updater.py`): ETag-cached GitHub Releases checker, fail-closed SHA-256 verification, AST version/syntax validation, atomic swap with full rollback for `user_install`, verified native distro package downloads, idle-only runtime auto-updates, and 1-click Wine+DXVK auto-setup.

## System Overview

```mermaid
flowchart LR
    CLI["CLI &amp; Desktop Entry (cli.py)"] --> Paths["AppPaths (paths.py)"]
    UI["GTK4 / Libadwaita UI (ui/)"] --> Config["Config Store (config.py)"]
    UI --> Wizard["Installer Wizard (wizard.py)"]
    UI --> Manager["Runtime Manager (manager.py)"]
    UI --> Updater["Auto-Updater (updater.py)"]
    UI --> Lan["P2P Virtual LAN (lan.py)"]
    CLI --> Config
    CLI --> Wizard
    CLI --> Lan
    CLI --> Updater
    CLI --> Registry["Runner Registry (base.py)"]
    Updater --> Manager
    Lan --> Manager
    Wizard --> Lnk["LNK Parser (lnk_parser.py)"]
    Wizard --> Icon["PE Icon Extractor (pe_icon.py)"]
    Wizard --> Registry
    Registry --> Wine["WineRunner (wine.py)"]
    Wine --> Prefix["Prefix &amp; Overlays (prefix.py)"]
    Manager --> Prefix
```

## Module Map

| Module | Responsibility |
| :--- | :--- |
| `src/vitrine/__init__.py` | Package version (`__version__`) |
| `src/vitrine/__main__.py` | `python -m vitrine` entry point |
| `src/vitrine/cli.py` | Argument parsing, headless commands (`install`, `run`, `stop`, `list`, `lan`, `update`), `--check-ui`, GUI handoff |
| `src/vitrine/core/paths.py` | `AppPaths` resolution for XDG Base Directory and portable `--root` / `VITRINE_ROOT` |
| `src/vitrine/core/config.py` | Backwards-compatible v1 `AppSettings` (`auto_check_updates`, `auto_update_runtimes`, `lan_default_relay`, `theme`, `library_view`), `GameEntry` (`favorite`, `last_played`, `notes`), `games.json` schema validation, `fcntl` locking, atomic saves |
| `src/vitrine/core/display.py` | Resolution parsing (`WxH`), monitor probing (`Gdk`, `xrandr`, `kscreen-doctor`, `monitors.xml`), aspect helpers |
| `src/vitrine/core/lan.py` | EasyTier P2P Virtual LAN (`LanManager`, `LanRoomStore`, `auto` mode resolution, invite codec, TOML renderer, IPv6/STUN/UPnP probe, 1-click `CAP_NET_ADMIN`/`pkexec`) |
| `src/vitrine/core/updater.py` | Automatic app & runtime updater (`UpdateManager`, fail-closed SHA-256, AST checks, atomic swap + rollback, 1-click gaming runtime setup) |
| `src/vitrine/core/prefix.py` | Prefix confinement checks, home-symlink isolation, DXVK/VKD3D DLL overlays, `dxvk.conf` generation, process shutdown |
| `src/vitrine/runners/base.py` | `RunnerBackend` protocol, `LaunchSpec`, `RunnerInfo`, `RunnerRegistry` discovery |
| `src/vitrine/runners/wine.py` | `WineRunner` implementation for Win64 prefix init, game launches, and Wine tools |
| `src/vitrine/runners/manager.py` | GitHub Releases queries, SHA-256 verification (fail-closed for EasyTier), bounded `extract_tar_safely` / `extract_zip_safely`, `current` runtime symlinks |
| `src/vitrine/installer/wizard.py` | Prefix snapshotting, `.exe`/`.msi` installer execution, candidate ranking, Windows path mapping |
| `src/vitrine/installer/lnk_parser.py` | Pure-Python MS-SHLLINK (`.lnk`) binary parser |
| `src/vitrine/installer/pe_icon.py` | Pure-Python PE32/PE32+ `RT_GROUP_ICON` / `RT_ICON` extractor |
| `src/vitrine/ui/__init__.py` | `APP_ID`, application CSS, `apply_color_scheme`, shared UI and formatting helpers |
| `src/vitrine/ui/app.py` | `VitrineApp` (`Adw.Application`) startup, CSS/icon-theme registration, global keyboard accelerators |
| `src/vitrine/ui/main_window.py` | `MainWindow`: `Adw.ViewStack` + `Adw.ViewSwitcher` / `Adw.ViewSwitcherBar` + `Adw.Breakpoint`, Library `Adw.NavigationView` (Grid/List -> Detail), inline theme switcher |
| `src/vitrine/ui/lan_dialog.py` | `LanView` embedded P2P Virtual LAN tab + backwards-compatible `LanDialog` wrapper |
| `src/vitrine/ui/runtime_dialog.py` | `RuntimeView` embedded Runtime Manager tab + backwards-compatible `RuntimeDialog` wrapper |
| `src/vitrine/ui/installer_dialog.py` | `InstallerDialog` 3-step `Adw.NavigationView` wizard (Setup -> Running -> Confirm) |
| `src/vitrine/ui/dialogs.py` | single-page `PreferencesDialog` (Appearance, General, Updates, Directories), `AddGameDialog`, `DeleteGameDialog`, `LogViewerDialog` |
| `src/vitrine/ui/shortcuts.py` | `build_shortcuts_window` (`Gtk.ShortcutsWindow` overlay) |

## Safety Invariants

1. **Prefix confinement (`core/prefix.py`)**: All game and prefix IDs must match `^[a-z0-9][a-z0-9_-]{0,63}$`. `resolve_managed_prefix` and `is_managed_prefix` check `os.path.realpath` to ensure operations never escape `paths.prefixes_dir` via `..` or symlinks.
2. **Home directory isolation (`isolate_user_dirs`)**: Wine's default symlinks under `drive_c/users/*/{Desktop,Documents,Downloads,Music,Pictures,Videos,Templates,My Documents}` pointing outside the prefix are unlinked and replaced with real directories inside `drive_c`.
3. **Atomic locked config (`core/config.py`)**: `games.json` updates acquire an advisory lock on `games.json.lock` (`fcntl.flock`), write to a sibling temporary file, flush and `fsync`, then `os.replace`. Unknown future schema versions raise `SchemaVersionError` instead of overwriting newer configs.
4. **Safe archive extraction (`extract_tar_safely`, `extract_zip_safely`)**: Rejects absolute paths, `..` traversal, encrypted zip entries, device/FIFO nodes, symlinks or hardlinks targeting outside `dest_dir`, and writes through symlinked parent directories (`O_NOFOLLOW`), while capping total uncompressed bytes and member count. EasyTier downloads enforce fail-closed SHA-256 verification against release digests or `SHA256SUMS`.
5. **Bounded binary parsing**: `lnk_parser.py` caps `.lnk` reads at 1 MiB and bounds every offset/length; `pe_icon.py` validates PE/COFF headers, caps section and directory counts, and caps icon dimensions and payloads.
6. **Non-destructive DLL overlays**: Copying DXVK/VKD3D DLLs backs up existing Wine system DLLs with a `.vitrine-orig` suffix and restores them when overlays are disabled.
7. **Hardened P2P Virtual LAN (`core/lan.py`)**: Network secrets are generated with high entropy, never passed on `easytier-core` argv (written atomically to mode `0600` TOML inside a `0700` runtime directory under `$XDG_RUNTIME_DIR/vitrine-lan`), and deleted on stop/exit. `easytier-core` runs with `--disable-env-parsing`, loopback-only `-r 127.0.0.1:<port>` RPC, `private_mode = true`, `enable_exit_node = false`, `accept_dns = false`, and PID start-tick verification before termination. Behind NAT/CGNAT without a custom relay, `select_fastest_public_relay()` probes curated community seeds in parallel (with a pinned-IP HTTPS fallback directory) while enforcing strict anti-SSRF / DNS-rebinding public-IP pinning before any TCP or TLS connection. Saved rooms live in locked, `0600` `lan_rooms.json` with strict schema validation and fail-closed 1-click switching (only one active room at a time). One-click `grant_cap_net_admin` verifies ownership, regular-file `lstat`, zero symlinks, containment inside `runtimes/easytier`, and inode identity before invoking `pkexec setcap`.
8. **Fail-closed auto-updater (`core/updater.py`)**: Enforces HTTPS GitHub-only allowlist, strict SemVer anti-downgrade (skipping drafts/prereleases), fail-closed SHA-256 verification (against release digest and `SHA256SUMS`), `O_NOFOLLOW` symlink checks, full Python AST syntax & `__version__` verification before atomic `os.rename` swap with full rollback under `fcntl.flock`, and deferred runtime upgrades whenever games or LAN sessions are active. Restart aborts fail-closed if an elevated LAN process cannot be stopped cleanly.

## Adding a New `RunnerBackend`

To add another runtime backend such as `UmuProtonRunner` (`src/vitrine/runners/umu.py`):

1. Implement the `RunnerBackend` protocol from `src/vitrine/runners/base.py`:
   - Expose `info: RunnerInfo`.
   - Implement `init_prefix(...)` to initialize and isolate a prefix.
   - Implement `build_launch_spec(game: GameEntry, paths: AppPaths, **kwargs) -> LaunchSpec` mapping `GameEntry` display/renderer/DXVK fields into environment variables and command arguments.
   - Implement `build_tool_spec(...)` for prefix utilities (such as `winecfg` or `regedit`).
   - Implement `launch_async(spec, on_exit=..., inherit_stdio=...) -> subprocess.Popen[bytes]`.
2. Register runtime discovery in `RunnerRegistry.discover()` (`src/vitrine/runners/base.py`), returning a `RunnerInfo` with a distinct `kind` (for example `"umu"` or `"proton"`).
3. Update `RunnerRegistry.get_backend()` to dispatch on `info.kind` and instantiate your backend class.
4. Add unit tests in `tests/test_runners.py` verifying `LaunchSpec` generation and discovery without invoking external binaries.
