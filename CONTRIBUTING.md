# Contributing to Vitrine

Thank you for helping improve Vitrine. This project targets clean, predictable Linux desktop behavior with zero third-party Python runtime dependencies.

## Development Setup

Vitrine requires **Python 3.11+** and system **GTK4 + Libadwaita** GObject introspection bindings (`PyGObject`).

Install the system UI packages for your distribution:

- **Fedora / RHEL**:
  ```bash
  sudo dnf install python3 python3-gobject gtk4 libadwaita
  ```
- **Debian / Ubuntu**:
  ```bash
  sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1
  ```
- **Arch Linux**:
  ```bash
  sudo pacman -S python python-gobject gtk4 libadwaita
  ```

Clone the repository and install test/lint tools in a virtual environment (or use system Python directly when testing GTK4):

```bash
git clone https://github.com/0xCoDSnet/vitrine.git
cd vitrine
pip install pytest ruff
pip install -e . --no-deps
```

Verify GTK4 and Libadwaita availability:

```bash
/usr/bin/python3 -m vitrine --check-ui
```

## Running Checks

```bash
ruff check src tests
pytest -v
```

For headless UI tests under Xvfb:

```bash
xvfb-run -a env PYTHONPATH=src /usr/bin/python3 -m pytest tests/test_ui.py -v
```

For desktop and AppStream metadata validation:

```bash
desktop-file-validate data/applications/io.github._0xcodsnet.Vitrine.desktop
appstreamcli validate --no-net data/metainfo/io.github._0xcodsnet.Vitrine.metainfo.xml
```

## Design Rules

- **Zero pip runtime dependencies**: `pyproject.toml` keeps `dependencies = []`. Core, runner, installer, and UI modules must only use the Python 3.11+ standard library and `gi.repository` (`Gtk` 4.0, `Adw` 1, `Gio`, `GLib`, `Gdk`).
- **Path & binary safety**: Any change to `core/prefix.py`, `runners/manager.py`, `installer/lnk_parser.py`, or `installer/pe_icon.py` must preserve path-confinement checks (`realpath` inside managed directories), bounded reads/extractions, and negative tests covering malformed or escaping inputs.
- **No external network or Wine required in unit tests**: Use temporary directories (`tmp_path` or `AppPaths` with `root=tmp_path`) and local fake binaries/archives so `pytest` runs offline in seconds.
- **Commit style**: Use clear conventional commit prefixes (`feat:`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`). Keep formatting or docs updates separate from behavior changes.
