"""GTK4 + Libadwaita application entrypoint for Vitrine."""

from __future__ import annotations

from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from vitrine.core.config import load_config
from vitrine.core.paths import AppPaths, resolve_paths
from vitrine.i18n import set_language
from vitrine.ui import APP_ID, CSS, apply_color_scheme
from vitrine.ui.main_window import MainWindow


def _register_local_icon_theme(display: Gdk.Display) -> None:
    """Register local checkout data/icons path so custom app icon renders in dev/test."""
    candidates = [
        Path(__file__).resolve().parents[3] / "data" / "icons",
        Path(__file__).resolve().parents[2] / "data" / "icons",
    ]
    theme = Gtk.IconTheme.get_for_display(display)
    for cand in candidates:
        if cand.is_dir():
            theme.add_search_path(str(cand))
            break


def _install_css(display: Gdk.Display) -> None:
    provider = Gtk.CssProvider()
    provider.load_from_string(CSS)
    Gtk.StyleContext.add_provider_for_display(
        display,
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )


class VitrineApp(Adw.Application):
    """Main Adw.Application class for Vitrine."""

    def __init__(
        self,
        paths: AppPaths | None = None,
        *,
        installer_file: Path | None = None,
        open_dialog: str | None = None,
    ) -> None:
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.NON_UNIQUE | Gio.ApplicationFlags.HANDLES_OPEN,
        )
        self.paths: AppPaths = paths if paths is not None else resolve_paths()
        self._installer_file: Path | None = installer_file
        self._open_dialog: str | None = open_dialog
        self._css_loaded = False
        self.window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        quit_action = Gio.SimpleAction.new("quit", None)
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)

        accels: dict[str, list[str]] = {
            "win.install-game": ["<Primary>i"],
            "win.add-game": ["<Primary>n"],
            "win.toggle-search": ["<Primary>f"],
            "win.tab-library": ["<Primary>1"],
            "win.tab-lan": ["<Primary>2"],
            "win.tab-runtimes": ["<Primary>3"],
            "win.open-preferences": ["<Primary>comma"],
            "win.show-shortcuts": ["<Primary>question", "F1"],
            "app.quit": ["<Primary>q"],
        }
        for action_name, keys in accels.items():
            self.set_accels_for_action(action_name, keys)

    def _ensure_display_setup(self) -> None:
        if self._css_loaded:
            return
        display = Gdk.Display.get_default()
        if display is not None:
            _register_local_icon_theme(display)
            _install_css(display)
            self._css_loaded = True

    def _ensure_window(self) -> MainWindow:
        self._ensure_display_setup()
        cfg = load_config(self.paths)
        apply_color_scheme(cfg.settings.theme)
        set_language(cfg.settings.language)
        if self.window is None:
            self.window = MainWindow(self, self.paths)
        self.window.present()
        return self.window

    def do_activate(self) -> None:
        win = self._ensure_window()

        if self._installer_file is not None:
            inst = self._installer_file
            self._installer_file = None
            GLib.idle_add(lambda: (win.open_installer_dialog(installer_file=inst), False)[1])
        elif self._open_dialog == "installer":
            self._open_dialog = None
            GLib.idle_add(lambda: (win.open_installer_dialog(), False)[1])
        elif self._open_dialog == "runtimes":
            self._open_dialog = None
            GLib.idle_add(lambda: (win.open_runtime_dialog(), False)[1])
        elif self._open_dialog == "lan":
            self._open_dialog = None
            GLib.idle_add(lambda: (win.open_lan_dialog(), False)[1])

    def do_open(self, files: list[Gio.File], n_files: int, hint: str) -> None:
        win = self._ensure_window()
        for gfile in files:
            path_str = gfile.get_path()
            if path_str and path_str.lower().endswith((".exe", ".msi")):
                inst = Path(path_str)
                GLib.idle_add(lambda p=inst: (win.open_installer_dialog(installer_file=p), False)[1])
                break

    def do_shutdown(self) -> None:
        if self.window is not None:
            self.window.cleanup_lan()
        Adw.Application.do_shutdown(self)


def main(
    paths: AppPaths | None = None,
    installer_file: Path | None = None,
    check_ui: bool = False,
    open_dialog: str | None = None,
) -> int:
    """Launch Vitrine GTK4 + Libadwaita GUI."""
    if check_ui:
        return 0
    resolved_paths = paths if paths is not None else resolve_paths()
    app = VitrineApp(
        paths=resolved_paths,
        installer_file=installer_file,
        open_dialog=open_dialog,
    )
    return int(app.run([]) or 0)
