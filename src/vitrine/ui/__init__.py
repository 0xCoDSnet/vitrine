"""Vitrine GTK4 + Libadwaita UI package and shared helpers."""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from vitrine.core.config import GameEntry
from vitrine.core.paths import AppPaths
from vitrine.i18n import t

APP_ID = "io.github._0xcodsnet.Vitrine"
GITHUB_URL = "https://github.com/0xCoDSnet/vitrine"


def esc(text: str) -> str:
    """Escape plain text for Libadwaita widgets that parse Pango markup."""
    return GLib.markup_escape_text(text)

CSS = """
.status-dot-running {
    background-color: @success_color;
    border-radius: 99px;
    min-width: 10px;
    min-height: 10px;
}
.status-dot-stopped {
    background-color: alpha(currentColor, 0.25);
    border-radius: 99px;
    min-width: 10px;
    min-height: 10px;
}
.status-pill-running,
.status-pill-online {
    background-color: alpha(@success_color, 0.16);
    color: @success_color;
    border-radius: 99px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
.status-pill-stopped,
.status-pill-offline {
    background-color: alpha(currentColor, 0.10);
    color: alpha(currentColor, 0.72);
    border-radius: 99px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
.status-pill-warning {
    background-color: alpha(@warning_color, 0.18);
    color: @warning_color;
    border-radius: 99px;
    padding: 3px 10px;
    font-weight: 600;
    font-size: 12px;
}
.badge-pill {
    background-color: alpha(currentColor, 0.12);
    border-radius: 99px;
    padding: 2px 8px;
    font-weight: 600;
    font-size: 11px;
}
.badge-accent {
    background-color: alpha(@accent_bg_color, 0.18);
    color: @accent_color;
    border-radius: 99px;
    padding: 2px 8px;
    font-weight: 600;
    font-size: 11px;
}
.chip-pill {
    background-color: alpha(currentColor, 0.08);
    border-radius: 99px;
    padding: 2px 8px;
    font-size: 11px;
    font-weight: 600;
}
.hero-card {
    padding: 18px;
}
.hero-icon-well {
    border-radius: 16px;
    padding: 10px;
    background-color: alpha(@accent_bg_color, 0.10);
}
.lan-hero-card,
.runtime-summary-card {
    padding: 16px;
}
.game-card {
    background-color: @card_bg_color;
    border: 1px solid alpha(currentColor, 0.08);
    border-radius: 14px;
    transition: background-color 150ms ease, border-color 150ms ease;
}
.game-card:hover {
    background-color: mix(@card_bg_color, currentColor, 0.03);
    border-color: alpha(@accent_bg_color, 0.35);
}
.game-card-running {
    border-color: alpha(@success_color, 0.55);
}
.game-card-running:hover {
    border-color: alpha(@success_color, 0.80);
}
.game-card-icon-well {
    border-radius: 12px;
    background-color: alpha(@accent_bg_color, 0.09);
    min-height: 108px;
}
.game-card-play {
    border-radius: 99px;
    min-width: 32px;
    min-height: 32px;
    padding: 4px 12px;
    font-weight: 600;
}
.game-card-play:not(.destructive-action) {
    background-color: alpha(currentColor, 0.08);
    background-image: none;
}
.game-card-play:not(.destructive-action):hover {
    background-color: alpha(@accent_bg_color, 0.18);
    color: @accent_color;
}
.game-card-play:not(.destructive-action):active {
    background-color: alpha(@accent_bg_color, 0.28);
    color: @accent_color;
}
.notes-banner {
    background-color: alpha(currentColor, 0.05);
    border-radius: 10px;
    padding: 8px 12px;
    color: alpha(currentColor, 0.72);
    font-size: 12px;
}
.game-card-fav {
    border-radius: 99px;
    min-width: 28px;
    min-height: 28px;
    padding: 2px;
}
.favorite-active {
    color: #e5a50a;
}
.theme-selector {
    padding: 8px 12px;
}
.theme-btn {
    min-width: 34px;
    min-height: 34px;
    padding: 0;
    border-radius: 99px;
    border: 1px solid alpha(currentColor, 0.18);
}
.theme-btn:checked {
    outline: 2px solid @accent_bg_color;
    outline-offset: 2px;
}
.theme-system {
    background-image: linear-gradient(135deg, #ffffff 50%, #242424 50%);
}
.theme-light {
    background-color: #ffffff;
}
.theme-dark {
    background-color: #242424;
}
.mono-log {
    font-family: monospace;
    font-size: 12px;
}
"""


def apply_color_scheme(theme: str) -> None:
    """Apply Libadwaita color scheme ('system', 'light', or 'dark')."""
    try:
        mgr = Adw.StyleManager.get_default()
    except Exception:  # noqa: BLE001
        return
    if mgr is None:
        return
    norm = str(theme or "system").strip().lower()
    if norm == "dark":
        mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
    elif norm == "light":
        mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    else:
        mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)


def format_last_played(iso_str: str) -> str:
    """Format an ISO-8601 timestamp into concise local 'YYYY-MM-DD HH:MM' or date."""
    if not isinstance(iso_str, str):
        return ""
    raw = iso_str.strip()
    if not raw:
        return ""
    normalized = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return ""
    if dt.tzinfo is not None:
        dt = dt.astimezone()
    if "T" not in raw and "t" not in raw and " " not in raw:
        return dt.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%d %H:%M")


def run_in_thread(
    work_fn: Callable[[], Any],
    on_done: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> threading.Thread:
    """Execute `work_fn` in a daemon thread and dispatch callbacks via GLib.idle_add."""

    def _runner() -> None:
        try:
            result = work_fn()
        except Exception as exc:  # noqa: BLE001
            if on_error is not None:
                GLib.idle_add(lambda e=exc: (on_error(e), False)[1])
            return
        if on_done is not None:
            GLib.idle_add(lambda r=result: (on_done(r), False)[1])

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()
    return thread


def format_bytes(num_bytes: int) -> str:
    """Format byte counts in human-readable units."""
    val = float(max(0, int(num_bytes)))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if val < 1024.0 or unit == "TiB":
            if unit == "B":
                return f"{int(val)} B"
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{int(num_bytes)} B"


def format_game_subtitle(game: GameEntry) -> str:
    """Build concise sidebar subtitle like 'Windowed · 1920×1080 · DXVK'."""
    wm = t(f"window_mode.short.{game.window_mode}")
    res = game.resolution.replace("x", "×")
    ren = t(f"renderer.short.{game.renderer}")
    return f"{wm} · {res} · {ren}"


def set_combo_options(combo: Adw.ComboRow, labels: list[str]) -> None:
    """Populate an Adw.ComboRow with a Gtk.StringList of labels."""
    model = Gtk.StringList()
    for lbl in labels:
        model.append(lbl)
    combo.set_model(model)


def select_combo_key(
    combo: Adw.ComboRow,
    keys: list[str],
    target: str,
    default_idx: int = 0,
) -> None:
    """Select the index corresponding to `target` in `keys`."""
    if not keys:
        return
    try:
        idx = keys.index(target)
    except ValueError:
        idx = default_idx if 0 <= default_idx < len(keys) else 0
    combo.set_selected(idx)


def selected_combo_key(
    combo: Adw.ComboRow,
    keys: list[str],
    fallback: str = "",
) -> str:
    """Return the key corresponding to the currently selected ComboRow item."""
    idx = combo.get_selected()
    if 0 <= idx < len(keys):
        return keys[idx]
    return fallback


def parse_env_string(raw: str) -> dict[str, str]:
    """Parse 'KEY=VAL; KEY2=VAL2' into a dict."""
    env: dict[str, str] = {}
    for chunk in raw.replace("\n", ";").split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip()
        if key:
            env[key] = v.strip()
    return env


def format_env_string(env: dict[str, str]) -> str:
    """Format an environment dict as 'KEY=VAL; ...'."""
    return "; ".join(f"{k}={v}" for k, v in env.items())


def open_path_xdg(
    path: Path,
    on_error: Callable[[str], None] | None = None,
) -> None:
    """Open a file or directory with the desktop's default handler."""
    try:
        subprocess.Popen(
            ["xdg-open", str(path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        if on_error is not None:
            on_error(t("toast.open_failed", path=str(path), error=str(exc)))


def copy_text_to_clipboard(widget: Gtk.Widget, text: str) -> None:
    """Copy `text` to the default Gdk clipboard."""
    display = widget.get_display() or Gdk.Display.get_default()
    if display is not None:
        display.get_clipboard().set(text)


def tail_text_lines(path: Path, max_lines: int = 400) -> str:
    """Read the last `max_lines` of a UTF-8 log file."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"{path}: {exc}"
    lines = text.splitlines()
    if len(lines) > max_lines:
        lines = [f"… ({len(lines) - max_lines} earlier lines omitted) …", ""] + lines[-max_lines:]
    return "\n".join(lines) if lines else t("log_viewer.empty")


def make_game_icon(icon_path: str, pixel_size: int = 32) -> Gtk.Image:
    """Create a Gtk.Image from a game icon path with symbolic fallback."""
    img = Gtk.Image()
    img.set_pixel_size(pixel_size)
    if icon_path:
        p = Path(icon_path)
        if p.is_file():
            try:
                texture = Gdk.Texture.new_from_filename(str(p))
                img.set_from_paintable(texture)
                return img
            except Exception:  # noqa: BLE001, S110
                pass
    img.set_from_icon_name("applications-games-symbolic")
    return img


def find_latest_log(paths: AppPaths, prefix_name: str) -> Path | None:
    """Return the most recently modified log file for `prefix_name`, if any."""
    if not paths.logs_dir.is_dir():
        return None
    matches = sorted(
        paths.logs_dir.glob(f"{prefix_name}_*.log"),
        key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
        reverse=True,
    )
    return matches[0] if matches else None


def build_file_filter(name: str, suffixes: tuple[str, ...]) -> Gtk.FileFilter:
    """Build a case-insensitive Gtk.FileFilter for given suffixes (e.g. '.exe')."""
    flt = Gtk.FileFilter()
    flt.set_name(name)
    for suf in suffixes:
        clean = suf.lstrip(".")
        flt.add_pattern(f"*.{clean.lower()}")
        flt.add_pattern(f"*.{clean.upper()}")
    return flt


def choose_file(
    parent: Gtk.Window | None,
    title: str,
    on_selected: Callable[[Path], None],
    *,
    filters: list[Gtk.FileFilter] | None = None,
    initial_folder: Path | None = None,
) -> None:
    """Open an async Gtk.FileDialog to pick a single file."""
    dialog = Gtk.FileDialog(title=title)
    if filters:
        store = Gio.ListStore.new(Gtk.FileFilter)
        for flt in filters:
            store.append(flt)
        dialog.set_filters(store)
        dialog.set_default_filter(filters[0])
    if initial_folder is not None and initial_folder.is_dir():
        dialog.set_initial_folder(Gio.File.new_for_path(str(initial_folder)))

    def _on_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.open_finish(res)
        except GLib.Error:
            return
        if gfile is not None:
            path_str = gfile.get_path()
            if path_str:
                on_selected(Path(path_str))

    dialog.open(parent, None, _on_done)


def choose_folder(
    parent: Gtk.Window | None,
    title: str,
    on_selected: Callable[[Path], None],
    *,
    initial_folder: Path | None = None,
) -> None:
    """Open an async Gtk.FileDialog to pick a folder."""
    dialog = Gtk.FileDialog(title=title)
    if initial_folder is not None and initial_folder.is_dir():
        dialog.set_initial_folder(Gio.File.new_for_path(str(initial_folder)))

    def _on_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dlg.select_folder_finish(res)
        except GLib.Error:
            return
        if gfile is not None:
            path_str = gfile.get_path()
            if path_str:
                on_selected(Path(path_str))

    dialog.select_folder(parent, None, _on_done)
