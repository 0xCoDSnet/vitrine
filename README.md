<p align="right">
  <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <img src="data/icons/hicolor/scalable/apps/io.github._0xcodsnet.Vitrine.svg" width="96" height="96" alt="Vitrine icon">
</p>

<h1 align="center">Vitrine</h1>

<p align="center">
  Minimalist Linux Wine and DXVK game library manager built with GTK4 and Libadwaita.
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg" alt="License: GPL-3.0-or-later"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-4a86cf.svg" alt="GTK4 + Libadwaita">
</p>

---

## Why Vitrine

Vitrine keeps Windows games on Linux simple and inspectable:

- **Transparent prefixes**: One plain `games.json` index and one isolated `drive_c` directory per game, with Wine's home-folder symlinks (`Documents`, `Desktop`, `Downloads`, etc.) replaced by local prefix directories.
- **One-flow installer wizard**: Open any `.exe` or `.msi` directly with `vitrine setup.exe`. Vitrine initializes a Win64 prefix, runs the installer (with an optional Wine virtual desktop), snapshots new files, parses `.lnk` shortcuts, extracts PE icons, and ranks the launch candidate.
- **Controls right on screen**: Switch window mode (`windowed`, `virtual_desktop`, `fullscreen`), resolution, renderer (`dxvk`, `opengl`, `wined3d`), VKD3D-Proton, Wayland/XWayland driver, VSync, DXVK HUD, and FPS cap (`dxvk.maxFrameRate` / `d3d9.maxFrameRate` / `dxgi.maxFrameRate`) per game without hunting through Wine registry keys.
- **Zero pip runtime dependencies**: Uses only the Python 3.11+ standard library and your distribution's native PyGObject (`GTK4` + `Libadwaita`) packages.

Use Vitrine when you want a fast, native GTK4 launcher for standalone Windows installers and GOG/offline builds without heavy client frameworks or opaque databases.

## Screenshots

| Library View | Installer Wizard | Runtime Manager |
| :---: | :---: | :---: |
| ![Vitrine Library](docs/screenshots/library.png) | ![Vitrine Installer Wizard](docs/screenshots/installer.png) | ![Vitrine Runtime Manager](docs/screenshots/runtimes.png) |

## Installation

### Native Packages (`.rpm`, `.deb`, `.pkg.tar.zst`)

Download the package for your distribution from [GitHub Releases](https://github.com/0xCoDSnet/vitrine/releases):

- **Fedora / RHEL**:
  ```bash
  sudo dnf install ./vitrine-0.1.0-1.noarch.rpm
  ```
- **Debian / Ubuntu**:
  ```bash
  sudo apt install ./vitrine_0.1.0_all.deb
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -U ./vitrine-0.1.0-1-any.pkg.tar.zst
  ```

### User-Space Installer (No `sudo` Required)

Install system GTK4 bindings once (if not already installed):

- Fedora: `sudo dnf install python3 python3-gobject gtk4 libadwaita`
- Ubuntu / Debian: `sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`
- Arch Linux: `sudo pacman -S python python-gobject gtk4 libadwaita`

Then run the user-space installer from a release tarball (`vitrine-0.1.0-linux-portable.tar.gz`) or git checkout:

```bash
./packaging/install.sh
```

This installs the application into `~/.local/share/vitrine/app`, the `vitrine` launcher into `~/.local/bin/vitrine`, and desktop/icon metadata into `~/.local/share/`.

To uninstall without deleting your game prefixes or configuration:

```bash
./packaging/uninstall.sh
```

Pass `--purge-data` to `uninstall.sh` if you also want to remove prefixes, downloaded runtimes, config, and logs.

### From Source

```bash
git clone https://github.com/0xCoDSnet/vitrine.git
cd vitrine
PYTHONPATH=src /usr/bin/python3 -m vitrine --check-ui
PYTHONPATH=src /usr/bin/python3 -m vitrine
```

## Usage & CLI Reference

```text
vitrine [OPTIONS] [COMMAND]
```

| Command / Option | Description |
| :--- | :--- |
| `vitrine` | Open the GTK4 library window |
| `vitrine <file.exe\|msi>` | Launch the GUI Installer Wizard directly for the given installer |
| `vitrine install <file> [FLAGS]` | Run the installer (`--headless`, `--name NAME`, `--id ID`, `--no-virtual-desktop`) |
| `vitrine run <game_id>` | Launch a configured game by ID |
| `vitrine stop <game_id>` | Stop a running game prefix cleanly via `wineserver -k` / fallback signals |
| `vitrine list` | List configured games with prefix running state |
| `--root PATH` | Use a portable root directory (overrides `VITRINE_ROOT` and XDG paths) |
| `--check-ui` | Verify GTK4 and Libadwaita bindings and exit |
| `--version` | Print `vitrine 0.1.0` and exit |

## Directory Layout

By default Vitrine follows the XDG Base Directory specification. Passing `--root <dir>` or setting `VITRINE_ROOT=<dir>` switches to a single self-contained directory tree.

| Purpose | Standard XDG Path | Portable Mode (`--root <dir>`) |
| :--- | :--- | :--- |
| Library index | `~/.config/vitrine/games.json` | `<dir>/config/games.json` |
| Per-game DXVK config | `~/.config/vitrine/dxvk/<id>.conf` | `<dir>/config/dxvk/<id>.conf` |
| Wine prefixes | `~/.local/share/vitrine/prefixes/<id>/` | `<dir>/prefixes/<id>/` |
| Downloaded runtimes | `~/.local/share/vitrine/runtimes/{wine,dxvk,vkd3d}/` | `<dir>/runtimes/{wine,dxvk,vkd3d}/` |
| Extracted icons | `~/.local/share/vitrine/icons/` | `<dir>/icons/` |
| Launch logs | `~/.local/state/vitrine/logs/` | `<dir>/logs/` |
| Download cache | `~/.cache/vitrine/` | `<dir>/cache/` |

## Roadmap

- **v0.1** (current): Managed `Kron4ek/Wine-Builds` & system Wine runners, DXVK / VKD3D-Proton runtime manager, guided `.exe`/`.msi` installer wizard, isolated prefixes, per-game display and frame-cap controls, CLI, `.deb`/`.rpm`/`.pkg.tar.zst` packages.
- **v0.2** (planned): `umu-run` + GE-Proton runner backend (`UmuProtonRunner`), Flatpak packaging, and controller / GameMode integration.

## License

Vitrine is free software licensed under the [GNU General Public License v3.0 or later](LICENSE).
