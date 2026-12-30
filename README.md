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
  <a href="https://github.com/0xCoDSnet/vitrine/actions/workflows/ci.yml"><img src="https://github.com/0xCoDSnet/vitrine/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab.svg" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/UI-GTK4%20%2B%20Libadwaita-4a86cf.svg" alt="GTK4 + Libadwaita">
</p>

---

## Why Vitrine

Vitrine keeps Windows games on Linux simple and inspectable:

- **GNOME HIG interface**: Unified **Library**, **Virtual LAN**, and **Runtimes** navigation (`Adw.ViewSwitcher`) with adaptive bottom bar, inline **System / Light / Dark** appearance switcher, and keyboard shortcuts (`Ctrl+I`, `Ctrl+N`, `Ctrl+F`, `Ctrl+1/2/3`, `Ctrl+,`, `Ctrl+?` / `F1`).
- **Flexible game library**: Switch between **Grid** and **List** views with 1-click **Play / Stop**, **Favorites**, filtering (`All Games`, `Favorites`, `Running`), sorting (`Sort by Name`, `Recently Played`), per-game notes, last-played tracking, and drag-and-drop `.exe` / `.msi` installation.
- **Transparent prefixes**: One plain `games.json` index and one isolated `drive_c` directory per game, with Wine's home-folder symlinks (`Documents`, `Desktop`, `Downloads`, etc.) replaced by local prefix directories.
- **One-flow installer wizard**: Open any `.exe` or `.msi` directly with `vitrine setup.exe` (or drag-and-drop into the library). Vitrine initializes a Win64 prefix, runs the installer (with an optional Wine virtual desktop), snapshots new files, parses `.lnk` shortcuts, extracts PE icons, and ranks the launch candidate.
- **Controls right on screen**: Switch window mode (`windowed`, `virtual_desktop`, `fullscreen`), resolution, renderer (`dxvk`, `opengl`, `wined3d`), VKD3D-Proton, Wayland/XWayland driver, VSync, DXVK HUD, and FPS cap (`dxvk.maxFrameRate` / `d3d9.maxFrameRate` / `dxgi.maxFrameRate`) per game without hunting through Wine registry keys.
- **One-click setup & automatic updates**: Click **Set Up Automatically** to install Wine + DXVK in one step. Vitrine checks GitHub Releases automatically, silently updates idle runtimes, and updates user-space installs in one click with fail-closed SHA-256 verification, Python AST validation, and atomic rollback.
- **Built-in P2P Virtual LAN (EasyTier)**: Play classic LAN games with friends over an encrypted virtual subnet (`100.120.x.0/24`). EasyTier downloads automatically on first use, **Auto** mode picks direct P2P or E2EE relay automatically (with *Friend-Host*, *Own VPS*, and *Community Fallback* in collapsed Advanced Settings), **My Rooms** lets you switch saved rooms in 1 click (1 active room at a time), and 1-click `CAP_NET_ADMIN` setup removes password prompts. Includes `.toml` export for friends on Windows using EasyTier GUI.
- **Zero pip runtime dependencies**: Uses only the Python 3.11+ standard library and your distribution's native PyGObject (`GTK4` + `Libadwaita`) packages.

Use Vitrine when you want a fast, native GTK4 launcher for standalone Windows installers and GOG/offline builds without heavy client frameworks or opaque databases.

## Screenshots

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/screenshots/library-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/screenshots/library.png">
    <img alt="Vitrine Library" src="docs/screenshots/library.png">
  </picture>
</p>

| Game Detail | Virtual LAN |
| :---: | :---: |
| ![Vitrine Game Detail](docs/screenshots/game-detail.png) | ![Vitrine Virtual LAN](docs/screenshots/lan.png) |
| **Runtime Manager** | **Installer Wizard** |
| ![Vitrine Runtime Manager](docs/screenshots/runtimes.png) | ![Vitrine Installer Wizard](docs/screenshots/installer.png) |

## Installation

### Native Packages (`.rpm`, `.deb`, `.pkg.tar.zst`)

Download the package for your distribution from [GitHub Releases](https://github.com/0xCoDSnet/vitrine/releases):

- **Fedora / RHEL**:
  ```bash
  sudo dnf install ./vitrine-0.3.1-1.noarch.rpm
  ```
- **Debian / Ubuntu**:
  ```bash
  sudo apt install ./vitrine_0.3.1_all.deb
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -U ./vitrine-0.3.1-1-any.pkg.tar.zst
  ```

### User-Space Installer (No `sudo` Required)

Install system GTK4 bindings once (if not already installed):

- Fedora: `sudo dnf install python3 python3-gobject gtk4 libadwaita`
- Ubuntu / Debian: `sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`
- Arch Linux: `sudo pacman -S python python-gobject gtk4 libadwaita`

Then run the user-space installer from a release tarball (`vitrine-0.3.1-linux-portable.tar.gz`) or git checkout:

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
| `vitrine lan install [--tag TAG]` | Download, verify SHA-256, and install EasyTier |
| `vitrine lan create [FLAGS]` | Host a P2P LAN room (`--mode auto\|friend_host\|custom_relay\|community_relay`, `--auto-install`, `--relay URI`, `--no-public-relay`, `--name`, `--export-toml PATH`, `--no-save`) |
| `vitrine lan join <invite_uri> \| --invite-file PATH` | Join a room from a `vitrine-lan://v1/...` invite code (or file / `-` stdin; auto-saves unless `--no-save`) |
| `vitrine lan rooms [--json]` | List saved LAN rooms (`lan_rooms.json`) |
| `vitrine lan connect <room_id> [--auto-install]` | Connect or switch in 1 step to a saved LAN room (fail-closed stop of active room first) |
| `vitrine lan forget <room_id>` | Remove a saved LAN room |
| `vitrine lan export-toml <uri> \| --invite-file PATH [-o PATH]` | Export a Windows EasyTier GUI `.toml` config from an invite |
| `vitrine lan status [--json]` | Show active LAN IP, route type (`Local`/`P2P`/`Relay`), and peer RTT |
| `vitrine lan stop` | Stop the active LAN daemon and remove temporary `0600` runtime files |
| `vitrine update [--check\|--apply] [--runtimes-only] [--json]` | Check for or apply Vitrine and runtime updates (fail-closed SHA-256 + atomic rollback) |
| `--root PATH` | Use a portable root directory (overrides `VITRINE_ROOT` and XDG paths) |
| `--check-ui` | Verify GTK4 and Libadwaita bindings and exit |
| `--version` | Print `vitrine 0.3.1` and exit |

## Automatic Updates & 1-Click Setup

- **1-Click Gaming Setup**: When no Wine runner is installed, Vitrine displays a banner with **Set Up Automatically** that downloads and activates the latest Wine-Staging and DXVK builds automatically.
- **Automatic App & Runtime Updates**: Enabled by default in **Preferences → Updates** (or run `vitrine update --apply` in CLI).
  - **User-space installs** (`./packaging/install.sh`): Updates download, verify SHA-256 (fail-closed), parse every `.py` file via AST + verify `__version__`, swap atomically with full rollback on error, and offer a **Restart Vitrine** button (aborting safely if an elevated LAN session cannot stop).
  - **System packages** (`.deb`/`.rpm`/`.pkg.tar.zst`): Downloads and SHA-256-verifies the matching package and copies the install command (`sudo dnf/apt/pacman ...`) to the clipboard.
  - **Idle runtimes**: Installed Wine, DXVK, VKD3D-Proton, and EasyTier builds update automatically only when no game or LAN session is using them.

## P2P Virtual LAN (EasyTier)

Open the **Virtual LAN** tab in the headerbar switcher (or press `Ctrl+2`, or use `vitrine lan ...`) to play LAN-capable games with friends:

- **Zero-barrier Auto Mode**: EasyTier downloads automatically on first room creation or join. The default **Auto** mode probes IPv6/STUN/UPnP and picks direct P2P (*Friend-Host*) when reachable, uses your saved relay if configured, or automatically selects the fastest live public E2EE community node behind NAT/CGNAT (with anti-SSRF public-IP pinning; disable via `--no-public-relay` in CLI). Manual modes (*Friend-Host*, *Own VPS / Relay*, *Community Relay*), custom ports, and reachability diagnostics live inside collapsed **Advanced Settings**.
- **My Rooms (1-click switching)**: Created and joined rooms are saved locally in `0600` `lan_rooms.json`. Switch between saved rooms with one click (only one room stays active at a time so Wine UDP broadcasts never conflict), copy invites, export Windows `.toml`, or remove rooms.
- **Windows friends**: Click **Save .toml for Windows (EasyTier GUI)** (or run `vitrine lan export-toml`) and send the file to friends on Windows — they import it in EasyTier GUI, click Start, and join your Virtual IP in-game.
- **Security model**: EasyTier archives require fail-closed SHA-256 verification. Room configs are written atomically with `0600` permissions in a `0700` runtime directory, secrets never appear on process command lines, and temporary files are removed when the session stops. Click **Enable passwordless start (1 click)** in LAN or Runtime Manager to grant `CAP_NET_ADMIN` once via `pkexec setcap` (with fallback to `pkexec`).

## Directory Layout

By default Vitrine follows the XDG Base Directory specification. Passing `--root <dir>` or setting `VITRINE_ROOT=<dir>` switches to a single self-contained directory tree.

| Purpose | Standard XDG Path | Portable Mode (`--root <dir>`) |
| :--- | :--- | :--- |
| Library index | `~/.config/vitrine/games.json` | `<dir>/config/games.json` |
| Saved LAN rooms (`0600`) | `~/.config/vitrine/lan_rooms.json` | `<dir>/config/lan_rooms.json` |
| Per-game DXVK config | `~/.config/vitrine/dxvk/<id>.conf` | `<dir>/config/dxvk/<id>.conf` |
| Wine prefixes | `~/.local/share/vitrine/prefixes/<id>/` | `<dir>/prefixes/<id>/` |
| Downloaded runtimes | `~/.local/share/vitrine/runtimes/{wine,dxvk,vkd3d,easytier}/` | `<dir>/runtimes/{wine,dxvk,vkd3d,easytier}/` |
| Extracted icons | `~/.local/share/vitrine/icons/` | `<dir>/icons/` |
| Launch logs | `~/.local/state/vitrine/logs/` | `<dir>/logs/` |
| Download cache | `~/.cache/vitrine/` | `<dir>/cache/` |

## Roadmap

- **v0.1**: Managed `Kron4ek/Wine-Builds` & system Wine runners, DXVK / VKD3D-Proton runtime manager, guided `.exe`/`.msi` installer wizard, isolated prefixes, per-game display and frame-cap controls, CLI, `.deb`/`.rpm`/`.pkg.tar.zst` packages.
- **v0.2**: EasyTier P2P Virtual LAN (saved rooms, Auto mode, Windows `.toml` export, 1-click `CAP_NET_ADMIN`), safe automatic updates (fail-closed SHA-256 + atomic rollback), 1-click Wine + DXVK setup, and Runtime Manager hardening.
- **v0.3** (current): GNOME HIG UI/UX redesign (`Adw.ViewStack` unified Library, Virtual LAN, and Runtimes navigation, Grid/List views, favorites/filters, inline notes, System/Light/Dark themes, keyboard shortcuts, and open-source launch prep).
- **v0.4** (planned): `umu-run` + GE-Proton runner backend (`UmuProtonRunner`), Flatpak packaging, and controller / GameMode integration.

## Security & Contributing

- **Security**: See [SECURITY.md](SECURITY.md) for the security model, trust boundaries, and private vulnerability reporting instructions.
- **Contributing**: See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, test commands, and design rules.

## License

Vitrine is free software licensed under the [GNU General Public License v3.0 or later](LICENSE).
