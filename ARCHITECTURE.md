# Vitrine Architecture

## Core Entities

- **`AppPaths`** (`src/vitrine/core/paths.py`): Immutable directory layout resolving XDG paths (`config`, `data`, `state`, `cache`) or a single portable `--root` / `VITRINE_ROOT` directory.
- **`GameEntry`** (`src/vitrine/core/config.py`): Validated per-game configuration (executable, working directory, managed prefix ID, runner, window mode, resolution, renderer, DXVK/VKD3D options, and launch environment) stored in `games.json`.
- **`RunnerBackend` & `LaunchSpec`** (`src/vitrine/runners/base.py`): Protocol for prefix initialization and launching games or Wine tools from a self-contained `LaunchSpec` (`argv`, `env`, `cwd`, `prefix_path`, `log_file`, `dxvk_conf`).

## System Overview

```mermaid
flowchart LR
    CLI["CLI &amp; Desktop Entry (cli.py)"] --> Paths["AppPaths (paths.py)"]
    UI["GTK4 / Libadwaita UI (ui/)"] --> Config["Config Store (config.py)"]
    UI --> Wizard["Installer Wizard (wizard.py)"]
    UI --> Manager["Runtime Manager (manager.py)"]
    CLI --> Config
    CLI --> Wizard
    CLI --> Registry["Runner Registry (base.py)"]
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
| `src/vitrine/cli.py` | Argument parsing, headless commands (`install`, `run`, `stop`, `list`), `--check-ui`, GUI handoff |
| `src/vitrine/core/paths.py` | `AppPaths` resolution for XDG Base Directory and portable `--root` / `VITRINE_ROOT` |
| `src/vitrine/core/config.py` | `AppSettings`, `GameEntry`, `games.json` schema validation, `fcntl` locking, atomic saves |
| `src/vitrine/core/display.py` | Resolution parsing (`WxH`), monitor probing (`Gdk`, `xrandr`, `kscreen-doctor`, `monitors.xml`), aspect helpers |
| `src/vitrine/core/prefix.py` | Prefix confinement checks, home-symlink isolation, DXVK/VKD3D DLL overlays, `dxvk.conf` generation, process shutdown |
| `src/vitrine/runners/base.py` | `RunnerBackend` protocol, `LaunchSpec`, `RunnerInfo`, `RunnerRegistry` discovery |
| `src/vitrine/runners/wine.py` | `WineRunner` implementation for Win64 prefix init, game launches, and Wine tools |
| `src/vitrine/runners/manager.py` | GitHub Releases queries, SHA-256 verification, bounded `extract_tar_safely`, `current` runtime symlinks |
| `src/vitrine/installer/wizard.py` | Prefix snapshotting, `.exe`/`.msi` installer execution, candidate ranking, Windows path mapping |
| `src/vitrine/installer/lnk_parser.py` | Pure-Python MS-SHLLINK (`.lnk`) binary parser |
| `src/vitrine/installer/pe_icon.py` | Pure-Python PE32/PE32+ `RT_GROUP_ICON` / `RT_ICON` extractor |
| `src/vitrine/ui/` | GTK4 / Libadwaita application window, library grid, installer wizard dialog, runtime preferences |

## Safety Invariants

1. **Prefix confinement (`core/prefix.py`)**: All game and prefix IDs must match `^[a-z0-9][a-z0-9_-]{0,63}$`. `resolve_managed_prefix` and `is_managed_prefix` check `os.path.realpath` to ensure operations never escape `paths.prefixes_dir` via `..` or symlinks.
2. **Home directory isolation (`isolate_user_dirs`)**: Wine's default symlinks under `drive_c/users/*/{Desktop,Documents,Downloads,Music,Pictures,Videos,Templates,My Documents}` pointing outside the prefix are unlinked and replaced with real directories inside `drive_c`.
3. **Atomic locked config (`core/config.py`)**: `games.json` updates acquire an advisory lock on `games.json.lock` (`fcntl.flock`), write to a sibling temporary file, flush and `fsync`, then `os.replace`. Unknown future schema versions raise `SchemaVersionError` instead of overwriting newer configs.
4. **Safe archive extraction (`extract_tar_safely`)**: Rejects absolute paths, `..` traversal, device/FIFO nodes, symlinks or hardlinks targeting outside `dest_dir`, and writes through symlinked parent directories (`O_NOFOLLOW`), while capping total uncompressed bytes (2 GiB) and member count (50,000).
5. **Bounded binary parsing**: `lnk_parser.py` caps `.lnk` reads at 1 MiB and bounds every offset/length; `pe_icon.py` validates PE/COFF headers, caps section and directory counts, and caps icon dimensions and payloads.
6. **Non-destructive DLL overlays**: Copying DXVK/VKD3D DLLs backs up existing Wine system DLLs with a `.vitrine-orig` suffix and restores them when overlays are disabled.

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
