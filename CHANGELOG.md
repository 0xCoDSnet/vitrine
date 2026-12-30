# Changelog

All notable changes to Vitrine are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.3.1] - 2026-12-30

### Fixed

- Kept the Library filter bar (`All Games` / `Favorites` / `Running`) visible above the empty-match state so selecting a filter with zero matches no longer hides the controls to return to `All Games`.
- Added a **Show All Games** reset button on the "No Matching Games" screen and `Escape` key shortcut to reset active library filters.
- Polled for `open_dialog="lan"` tab switching in `tests/test_ui.py` instead of using a fixed 150ms sleep.

## [0.3.0] - 2026-12-30

### Added

- **Library organization & personalization (`vitrine.core.config`, `vitrine.ui.main_window`)**:
  - Backwards-compatible schema v1 `AppSettings` fields (`theme`, `library_view`) and `GameEntry` fields (`favorite`, `last_played`).
  - Library Grid and List views with calm 1-click Play/Stop card actions, Favorites toggling, filtering (`All Games`, `Favorites`, `Running`), sorting (`Sort by Name`, `Recently Played`), last-played timestamps, inline per-game notes, and drag-and-drop `.exe`/`.msi` installation.
- **Appearance & keyboard shortcuts (`vitrine.ui`)**:
  - Inline `System` / `Light` / `Dark` theme switcher in the primary menu and single-page `PreferencesDialog`.
  - `Gtk.ShortcutsWindow` (`Ctrl+?` / `F1`) and global keyboard accelerators (`Ctrl+1/2/3`, `Ctrl+I`, `Ctrl+N`, `Ctrl+F`, `Ctrl+,`, `Ctrl+Q`).
- **Open-source repository hygiene**:
  - Added `SECURITY.md`, `.github/ISSUE_TEMPLATE/` forms, `.github/PULL_REQUEST_TEMPLATE.md`, refreshed `docs/screenshots/`, and AppStream `<screenshots>` metadata.

### Changed

- **GNOME HIG UI/UX redesign & simplification (`vitrine.ui`)**:
  - Replaced separate headerbar modal launches with a unified `Adw.ViewStack` (`Library`, `Virtual LAN`, `Runtimes`), `Adw.ViewSwitcher`, and responsive narrow-width `Adw.ViewSwitcherBar` via `Adw.Breakpoint` (`max-width: 720sp`) with compact header/filter bar adaptation.
  - Moved the Library from a sidebar/detail split into an `Adw.NavigationView` (Grid/List overview -> Game Detail page with 2 collapsed expander groups: `Display & Graphics` and `Prefix & Launch Options` with inline notes, plus overflow prefix tools).
  - Simplified active `LanView` into a single-screen hero card + `Connected Peers` list and refactored `lan_dialog.py` / `runtime_dialog.py` into embedded tabs while keeping `LanDialog` and `RuntimeDialog` wrappers for compatibility.
  - Collapsed `Advanced Options` in `InstallerDialog` and `AddGameDialog` and consolidated `PreferencesDialog` into a single scrollable page.

## [0.2.3] - 2026-12-30

### Fixed

- Verified public community relays using a real unprivileged `easytier-core --no-tun` protocol handshake probe (`probe_relays_with_easytier_handshake` / `select_best_public_relays`) and attached up to 3 verified relays for automatic failover instead of trusting bare TCP connects.
- Omitted the Linux host's `hostname` from exported Windows `.toml` configs by default so Windows peers appear under their own machine names.
- Fixed Linux host `listeners` dual-stack conflict (`0.0.0.0` + `[::]`) that caused `Address in use` log spam in `easytier.log`.

## [0.2.2] - 2026-12-29

### Fixed

- Fixed Linux LAN game discovery (Warcraft III, Heroes III, CS 1.6, Minecraft LAN, etc.) by emitting `routes = ["255.255.255.255/32"]` in Linux EasyTier configs so limited UDP broadcast traffic routes automatically into `vitrine0` and tears down on disconnect, while pinning `manual_routes` to prevent peer-advertised proxy route injection.

## [0.2.1] - 2026-12-29

### Added

- **Automatic public relay selection & pre-checks (`vitrine.core.lan`, `vitrine.core.config`, `vitrine.cli`)**:
  - Automatic fastest public community relay selection in `auto` and empty `community_relay` modes (parallel RTT race across curated seeds + HTTPS dynamic directory fallback with strict global-IP anti-SSRF and pinned-IP TLS checks).
  - Live fail-fast relay reachability pre-checks (`probe_relay_latency` / `verify_relays_reachable`), persisted `AppSettings.lan_default_relay` for user-provided custom relays, and `--no-public-relay` / `--no-verify-relay` CLI flags.

### Fixed

- **LAN relay fallback & endpoint mapping (`vitrine.core.lan`)**:
  - Removed deprecated `public.easytier.top` auto-fallback and fixed white-IPv4 `friend_host` endpoint port mapping (only use `mapped_port` when UPnP is active; otherwise use `listen_port`).

## [0.2.0] - 2026-12-29

### Added

- **EasyTier P2P Virtual LAN (`vitrine.core.lan`, `vitrine.ui.lan_dialog`)**:
  - Saved LAN rooms (`0600` `lan_rooms.json`) with 1-click switching (enforcing a single active room at a time).
  - Auto mode probing connectivity for direct P2P or E2EE relay, alongside manual *Friend-Host*, *Own VPS*, and *Community Fallback* options.
  - `vitrine-lan://v1/...` invite URI codec and Windows `easytier-gui` `.toml` config export.
  - 1-click `CAP_NET_ADMIN` capability setup via `pkexec setcap`, `vitrine lan` CLI commands, and `LanDialog` GTK4 UI.
- **Safe automatic updates & 1-click setup (`vitrine.core.updater`)**:
  - `vitrine update` CLI and Preferences update controls with fail-closed SHA-256 verification, Python AST/`__version__` validation, and atomic swap with rollback for user-space installs.
  - Automatic background updates for idle runtimes (Wine, DXVK, VKD3D-Proton, EasyTier) and a 1-click Wine + DXVK setup banner.

### Security

- **Runtime Manager hardening (`vitrine.runners.manager`)**:
  - Safe bounded `.zip` extraction, fail-closed SHA-256 verification for EasyTier downloads, strict GitHub HTTPS host/redirect allowlist, and prerelease filtering.

## [0.1.0] - 2026-12-27

### Added

- **Core configuration and layout (`vitrine.core`)**:
  - XDG Base Directory layout plus portable `--root` / `VITRINE_ROOT` mode via `AppPaths`.
  - Schema-versioned `games.json` persistence with `fcntl` file locking and atomic temp-file replacement.
  - Strict game/prefix ID validation (`^[a-z0-9][a-z0-9_-]{0,63}$`) and `realpath`-verified prefix confinement.
  - Wine prefix isolation replacing external user-directory symlinks (`Desktop`, `Documents`, `Downloads`, etc.) with local prefix directories.
  - Per-game DXVK config generation (`dxvk.maxFrameRate`, `d3d9.maxFrameRate`, `dxgi.maxFrameRate`, `dxgi.syncInterval`), DLL overlay management with `.vitrine-orig` backup/restore, and clean `wineserver` / `SIGTERM` / `SIGKILL` shutdown.
  - Display resolution parser, GDK/X11/Wayland/KScreen/monitors.xml resolution probing, and aspect-ratio helpers.
- **Runner & runtime management (`vitrine.runners`)**:
  - `RunnerBackend` protocol and `RunnerRegistry` supporting managed Wine builds under `runtimes/wine` and system `wine`.
  - `WineRunner` supporting Win64 prefix initialization, `windowed` / `virtual_desktop` / `fullscreen` modes, `dxvk` / `opengl` / `wined3d` renderers, `xwayland` / `wayland` display drivers, and DXVK HUD toggles.
  - GitHub Releases runtime downloader (`Kron4ek/Wine-Builds`, `doitsujin/dxvk`, `HansKristian-Work/vkd3d-proton`) with optional SHA-256 verification and bounded tar extraction (`O_NOFOLLOW`, traversal/symlink/hardlink rejection, size and member limits).
- **Installer pipeline (`vitrine.installer`)**:
  - Prefix snapshotting, `.exe`/`.msi` installer execution, and ranked game candidate detection.
  - Pure-Python MS-SHLLINK (`.lnk`) parser and PE32/PE32+ resource icon extractor with strict bounds checks.
- **CLI, packaging, and metadata**:
  - CLI commands: `vitrine`, `vitrine <file>`, `install` (GUI or `--headless`), `run`, `stop`, `list`, `--root`, `--check-ui`, `--version`.
  - Desktop entry, AppStream metainfo, scalable SVG icon, user-space `install.sh` / `uninstall.sh`, and nFPM `.deb` / `.rpm` / `.pkg.tar.zst` packaging.
