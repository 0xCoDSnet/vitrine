#!/usr/bin/env bash
set -euo pipefail

PURGE_DATA=0
ASSUME_YES=0

for arg in "$@"; do
  case "$arg" in
    --purge-data)
      PURGE_DATA=1
      ;;
    -y|--yes)
      ASSUME_YES=1
      ;;
    -h|--help)
      cat <<'EOF'
Usage: uninstall.sh [--purge-data [--yes]]

Removes the user-space Vitrine installation (app code, launcher, desktop entry,
icon, and AppStream metadata) without touching game prefixes or config.

Options:
  --purge-data   Also delete all Vitrine prefixes, runtimes, config, logs, and cache.
                 Requires interactive confirmation unless --yes is also passed.
  -y, --yes      Confirm --purge-data non-interactively.
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
STATE_HOME="${XDG_STATE_HOME:-$HOME/.local/state}"
CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"

APP_DIR="$DATA_HOME/vitrine/app"
BIN_PATH="$HOME/.local/bin/vitrine"
DESKTOP_PATH="$DATA_HOME/applications/io.github._0xcodsnet.Vitrine.desktop"
ICON_PATH="$DATA_HOME/icons/hicolor/scalable/apps/io.github._0xcodsnet.Vitrine.svg"
METAINFO_PATH="$DATA_HOME/metainfo/io.github._0xcodsnet.Vitrine.metainfo.xml"

rm -rf "$APP_DIR"
rm -f "$BIN_PATH" "$DESKTOP_PATH" "$ICON_PATH" "$METAINFO_PATH"

# Remove data/vitrine only if empty so prefixes/runtimes/icons remain intact.
rmdir "$DATA_HOME/vitrine" 2>/dev/null || true

if command -v update-desktop-database >/dev/null 2>&1 && [[ -d "$DATA_HOME/applications" ]]; then
  update-desktop-database "$DATA_HOME/applications" || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1 && [[ -d "$DATA_HOME/icons/hicolor" ]]; then
  gtk-update-icon-cache -f -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
fi

echo "Removed Vitrine application files. User prefixes and config were preserved."

if [[ "$PURGE_DATA" -eq 1 ]]; then
  TARGETS=(
    "$DATA_HOME/vitrine"
    "$CONFIG_HOME/vitrine"
    "$STATE_HOME/vitrine"
    "$CACHE_HOME/vitrine"
  )
  echo "The following user data directories will be permanently deleted:"
  for target in "${TARGETS[@]}"; do
    echo "  - $target"
  done

  if [[ "$ASSUME_YES" -ne 1 ]]; then
    if [[ ! -t 0 ]]; then
      echo "Refusing --purge-data in non-interactive mode without --yes." >&2
      exit 1
    fi
    read -r -p "Delete all listed Vitrine data and prefixes? [y/N] " reply
    case "$reply" in
      [yY]|[yY][eE][sS]) ;;
      *)
        echo "Aborted data purge."
        exit 0
        ;;
    esac
  fi

  for target in "${TARGETS[@]}"; do
    rm -rf "$target"
  done
  echo "Purged all Vitrine user data directories."
fi
