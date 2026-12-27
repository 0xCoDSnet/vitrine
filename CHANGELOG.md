# Changelog

All notable changes to Vitrine are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
