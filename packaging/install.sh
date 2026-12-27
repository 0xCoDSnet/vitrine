#!/usr/bin/env bash
set -euo pipefail

SKIP_DEP_CHECK=0
for arg in "$@"; do
  case "$arg" in
    --skip-dep-check)
      SKIP_DEP_CHECK=1
      ;;
    -h|--help)
      cat <<'EOF'
Usage: install.sh [--skip-dep-check]

Installs Vitrine into the current user's XDG directories without root privileges:
  - App package:  ${XDG_DATA_HOME:-$HOME/.local/share}/vitrine/app/
  - Launcher:     $HOME/.local/bin/vitrine
  - Desktop/icon: ${XDG_DATA_HOME:-$HOME/.local/share}/{applications,icons,metainfo}
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -d "$SCRIPT_DIR/../src/vitrine" && -d "$SCRIPT_DIR/../data" ]]; then
  SOURCE_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
elif [[ -d "$SCRIPT_DIR/src/vitrine" && -d "$SCRIPT_DIR/data" ]]; then
  SOURCE_ROOT="$SCRIPT_DIR"
else
  echo "Error: cannot locate src/vitrine and data/ relative to $SCRIPT_DIR" >&2
  exit 1
fi

WRAPPER_SRC="$SOURCE_ROOT/packaging/vitrine-wrapper.py"
if [[ ! -f "$WRAPPER_SRC" ]]; then
  echo "Error: launcher wrapper not found at $WRAPPER_SRC" >&2
  exit 1
fi

print_dep_instructions() {
  local distro_id=""
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    distro_id="$(. /etc/os-release && echo "${ID:-} ${ID_LIKE:-}")"
  fi

  echo "" >&2
  echo "Missing system GTK4 / Libadwaita Python bindings for /usr/bin/python3." >&2
  if [[ "$distro_id" == *fedora* || "$distro_id" == *rhel* ]]; then
    echo "Install them on Fedora / RHEL with:" >&2
    echo "  sudo dnf install python3 python3-gobject gtk4 libadwaita" >&2
  elif [[ "$distro_id" == *debian* || "$distro_id" == *ubuntu* ]]; then
    echo "Install them on Debian / Ubuntu with:" >&2
    echo "  sudo apt update && sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" >&2
  elif [[ "$distro_id" == *arch* ]]; then
    echo "Install them on Arch Linux with:" >&2
    echo "  sudo pacman -S python python-gobject gtk4 libadwaita" >&2
  fi
  echo "" >&2
  echo "Distro package commands:" >&2
  echo "  Fedora/RHEL:   sudo dnf install python3 python3-gobject gtk4 libadwaita" >&2
  echo "  Debian/Ubuntu: sudo apt install python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1" >&2
  echo "  Arch Linux:    sudo pacman -S python python-gobject gtk4 libadwaita" >&2
}

if [[ "$SKIP_DEP_CHECK" -eq 0 ]]; then
  if [[ ! -x /usr/bin/python3 ]]; then
    echo "Error: /usr/bin/python3 not found." >&2
    print_dep_instructions
    exit 1
  fi
  if ! /usr/bin/python3 -c "import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); from gi.repository import Gtk, Adw" 2>/dev/null; then
    print_dep_instructions
    exit 1
  fi
fi

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_HOME/vitrine/app"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$DATA_HOME/applications"
ICONS_DIR="$DATA_HOME/icons/hicolor/scalable/apps"
METAINFO_DIR="$DATA_HOME/metainfo"

mkdir -p "$APP_DIR" "$BIN_DIR" "$APPS_DIR" "$ICONS_DIR" "$METAINFO_DIR"

rm -rf "$APP_DIR/vitrine"
cp -a "$SOURCE_ROOT/src/vitrine" "$APP_DIR/vitrine"
find "$APP_DIR/vitrine" -type d -name '__pycache__' -exec rm -rf {} +
find "$APP_DIR/vitrine" -type f -name '*.py[co]' -delete

install -m 0755 "$WRAPPER_SRC" "$BIN_DIR/vitrine"
install -m 0644 \
  "$SOURCE_ROOT/data/applications/io.github._0xcodsnet.Vitrine.desktop" \
  "$APPS_DIR/io.github._0xcodsnet.Vitrine.desktop"
install -m 0644 \
  "$SOURCE_ROOT/data/icons/hicolor/scalable/apps/io.github._0xcodsnet.Vitrine.svg" \
  "$ICONS_DIR/io.github._0xcodsnet.Vitrine.svg"
install -m 0644 \
  "$SOURCE_ROOT/data/metainfo/io.github._0xcodsnet.Vitrine.metainfo.xml" \
  "$METAINFO_DIR/io.github._0xcodsnet.Vitrine.metainfo.xml"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "Installed Vitrine:"
echo "  App:      $APP_DIR/vitrine"
echo "  Launcher: $BIN_DIR/vitrine"
echo "  Desktop:  $APPS_DIR/io.github._0xcodsnet.Vitrine.desktop"

case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo ""
    echo "Note: $BIN_DIR is not in PATH. Add it to your shell profile:"
    echo "  export PATH=\"\$HOME/.local/bin:\$PATH\""
    ;;
esac
