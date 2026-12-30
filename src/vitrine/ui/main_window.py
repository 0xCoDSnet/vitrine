"""Main window for Vitrine (Adw.ViewStack, Library Grid/List + Detail NavigationView, LAN, Runtimes)."""

from __future__ import annotations

import contextlib
import os
import shlex
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango

from vitrine import __version__
from vitrine.core.config import (
    DISPLAY_DRIVERS,
    DXVK_HUD_MODES,
    DXVK_VSYNC_MODES,
    LIBRARY_VIEWS,
    RENDERERS,
    THEMES,
    WINDOW_MODES,
    AppSettings,
    GameEntry,
    LibraryConfig,
    load_config,
    slugify_id,
    update_config,
)
from vitrine.core.display import detect_resolutions, format_resolution
from vitrine.core.lan import LanManager, LanRoomConfig, LanRoomStore, LanStatus
from vitrine.core.paths import AppPaths
from vitrine.core.prefix import (
    clone_prefix_cow,
    is_prefix_running,
    prefix_disk_usage,
    resolve_managed_prefix,
    stop_prefix,
)
from vitrine.core.updater import (
    AppUpdateInfo,
    RuntimeApplyResult,
    UpdateManager,
    UpdateReport,
    build_restart_argv,
)
from vitrine.i18n import t
from vitrine.runners.base import RunnerRegistry
from vitrine.runners.manager import ReleaseAsset, RuntimeManager
from vitrine.ui import (
    APP_ID,
    GITHUB_URL,
    apply_color_scheme,
    build_file_filter,
    choose_file,
    choose_folder,
    copy_text_to_clipboard,
    esc,
    format_bytes,
    format_env_string,
    format_game_subtitle,
    format_last_played,
    make_game_icon,
    open_path_xdg,
    parse_env_string,
    run_in_thread,
    select_combo_key,
    selected_combo_key,
    set_combo_options,
)
from vitrine.ui.dialogs import (
    AddGameDialog,
    DeleteGameDialog,
    LogViewerDialog,
    PreferencesDialog,
)
from vitrine.ui.installer_dialog import InstallerDialog
from vitrine.ui.lan_dialog import LanView
from vitrine.ui.runtime_dialog import RuntimeView
from vitrine.ui.shortcuts import build_shortcuts_window

_KIND_DISPLAY: dict[str, str] = {
    "wine": "Wine",
    "dxvk": "DXVK",
    "vkd3d": "VKD3D-Proton",
    "easytier": "EasyTier",
}

_SHORT_RES_LABELS: dict[str, str] = {
    "1280x720": "720p",
    "1920x1080": "1080p",
    "2560x1440": "1440p",
    "3840x2160": "4K",
}

_LIBRARY_FILTERS: tuple[str, ...] = ("all", "favorites", "running")
_LIBRARY_SORTS: tuple[str, ...] = ("name", "recent")


def _short_resolution_label(resolution: str) -> str:
    """Return a compact chip label such as '1080p' or '1600×900'."""
    norm = (resolution or "").strip().lower()
    if norm in _SHORT_RES_LABELS:
        return _SHORT_RES_LABELS[norm]
    return norm.replace("x", "×") if norm else "1080p"


def _apply_favorite_button_state(btn: Gtk.Button, is_fav: bool) -> None:
    btn.set_icon_name("starred-symbolic" if is_fav else "non-starred-symbolic")
    btn.set_tooltip_text(t("library.favorite_remove") if is_fav else t("library.favorite_add"))
    if is_fav:
        btn.add_css_class("favorite-active")
    else:
        btn.remove_css_class("favorite-active")


class _GameCard(Gtk.FlowBoxChild):
    """Library grid card with icon well, favorite star, metadata chips, and direct Play/Stop."""

    def __init__(
        self,
        game: GameEntry,
        *,
        running: bool = False,
        on_open: Callable[[str], None],
        on_play_stop: Callable[[str], None],
        on_toggle_favorite: Callable[[str], None],
    ) -> None:
        super().__init__()
        self.game_id = game.id
        self._game = game
        self._on_open = on_open
        self._on_play_stop = on_play_stop
        self._on_toggle_favorite = on_toggle_favorite

        self._card = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
        )
        self._card.add_css_class("card")
        self._card.add_css_class("game-card")

        inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=10,
            margin_top=10,
            margin_bottom=10,
            margin_start=10,
            margin_end=10,
        )

        # Top icon well with running pill (top-left) and favorite star (top-right)
        overlay = Gtk.Overlay()
        self._icon_well = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            halign=Gtk.Align.FILL,
            valign=Gtk.Align.FILL,
        )
        self._icon_well.add_css_class("game-card-icon-well")
        self._icon = make_game_icon(game.icon, pixel_size=64)
        self._icon.set_halign(Gtk.Align.CENTER)
        self._icon.set_valign(Gtk.Align.CENTER)
        self._icon.set_vexpand(True)
        self._icon_well.append(self._icon)
        overlay.set_child(self._icon_well)

        icon_click = Gtk.GestureClick()
        icon_click.connect("released", lambda *_a: self._on_open(self.game_id))
        self._icon_well.add_controller(icon_click)

        self._running_pill = Gtk.Label(
            label=t("status.running"),
            halign=Gtk.Align.START,
            valign=Gtk.Align.START,
            margin_top=8,
            margin_start=8,
        )
        self._running_pill.add_css_class("status-pill-running")
        overlay.add_overlay(self._running_pill)

        self._fav_btn = Gtk.Button(
            halign=Gtk.Align.END,
            valign=Gtk.Align.START,
            margin_top=6,
            margin_end=6,
        )
        self._fav_btn.add_css_class("flat")
        self._fav_btn.add_css_class("circular")
        self._fav_btn.add_css_class("game-card-fav")
        self._fav_btn.connect("clicked", lambda _b: self._on_toggle_favorite(self.game_id))
        _apply_favorite_button_state(self._fav_btn, game.favorite)
        overlay.add_overlay(self._fav_btn)

        inner.append(overlay)

        # Middle: title + metadata chips (clicking opens detail)
        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        info_click = Gtk.GestureClick()
        info_click.connect("released", lambda *_a: self._on_open(self.game_id))
        info_box.add_controller(info_click)

        self._title_lbl = Gtk.Label(
            label=game.name,
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._title_lbl.add_css_class("heading")
        info_box.append(self._title_lbl)

        chips_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._renderer_chip = Gtk.Label(label=t(f"renderer.short.{game.renderer}"))
        self._renderer_chip.add_css_class("chip-pill")
        chips_row.append(self._renderer_chip)

        self._res_chip = Gtk.Label(label=_short_resolution_label(game.resolution))
        self._res_chip.add_css_class("chip-pill")
        chips_row.append(self._res_chip)
        info_box.append(chips_row)

        inner.append(info_box)

        # Bottom: direct Play / Stop button
        self._play_btn = Gtk.Button(hexpand=True)
        self._play_btn.add_css_class("game-card-play")
        self._play_btn.connect("clicked", lambda _b: self._on_play_stop(self.game_id))
        inner.append(self._play_btn)

        self._card.append(inner)
        self.set_child(self._card)
        self.set_running(running)

    def update_game(self, game: GameEntry) -> None:
        self._game = game
        self._title_lbl.set_text(game.name)
        self._renderer_chip.set_text(t(f"renderer.short.{game.renderer}"))
        self._res_chip.set_text(_short_resolution_label(game.resolution))
        _apply_favorite_button_state(self._fav_btn, game.favorite)

        new_icon = make_game_icon(game.icon, pixel_size=64)
        new_icon.set_halign(Gtk.Align.CENTER)
        new_icon.set_valign(Gtk.Align.CENTER)
        new_icon.set_vexpand(True)
        self._icon_well.remove(self._icon)
        self._icon_well.append(new_icon)
        self._icon = new_icon

    def set_running(self, running: bool) -> None:
        self._running_pill.set_visible(running)
        self._card.remove_css_class("game-card-running")
        self._play_btn.remove_css_class("suggested-action")
        self._play_btn.remove_css_class("destructive-action")
        if running:
            self._card.add_css_class("game-card-running")
            self._play_btn.set_label(t("action.stop"))
            self._play_btn.add_css_class("destructive-action")
        else:
            self._play_btn.set_label(t("action.play"))
            self._play_btn.add_css_class("suggested-action")

    def set_play_busy(self, label: str | None) -> None:
        if label is None:
            self._play_btn.set_sensitive(True)
        else:
            self._play_btn.set_sensitive(False)
            self._play_btn.set_label(label)


class _GameListRow(Gtk.ListBoxRow):
    """Library list row with 40px icon, subtitle, status pill, star, Play/Stop, and chevron."""

    def __init__(
        self,
        game: GameEntry,
        *,
        running: bool = False,
        on_play_stop: Callable[[str], None],
        on_toggle_favorite: Callable[[str], None],
    ) -> None:
        super().__init__(activatable=True)
        self.game_id = game.id
        self._game = game

        outer = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )

        self._icon_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self._icon = make_game_icon(game.icon, pixel_size=40)
        self._icon_box.append(self._icon)
        outer.append(self._icon_box)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        text_box.set_hexpand(True)

        self._title_lbl = Gtk.Label(
            label=game.name,
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._title_lbl.add_css_class("heading")
        text_box.append(self._title_lbl)

        self._sub_lbl = Gtk.Label(
            label=self._build_subtitle(game),
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._sub_lbl.add_css_class("dim-label")
        self._sub_lbl.add_css_class("caption")
        text_box.append(self._sub_lbl)
        outer.append(text_box)

        self._status_pill = Gtk.Label(label=t("status.running"), valign=Gtk.Align.CENTER)
        self._status_pill.add_css_class("status-pill-running")
        outer.append(self._status_pill)

        self._fav_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self._fav_btn.add_css_class("flat")
        self._fav_btn.add_css_class("circular")
        self._fav_btn.connect("clicked", lambda _b: on_toggle_favorite(self.game_id))
        _apply_favorite_button_state(self._fav_btn, game.favorite)
        outer.append(self._fav_btn)

        self._play_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self._play_btn.add_css_class("game-card-play")
        self._play_btn.connect("clicked", lambda _b: on_play_stop(self.game_id))
        outer.append(self._play_btn)

        chevron = Gtk.Image.new_from_icon_name("go-next-symbolic")
        chevron.add_css_class("dim-label")
        chevron.set_valign(Gtk.Align.CENTER)
        outer.append(chevron)

        self.set_child(outer)
        self.set_running(running)

    @staticmethod
    def _build_subtitle(game: GameEntry) -> str:
        base = format_game_subtitle(game)
        formatted = format_last_played(game.last_played)
        if formatted:
            return f"{base} · {t('library.last_played', date=formatted)}"
        return base

    def update_game(self, game: GameEntry) -> None:
        self._game = game
        self._title_lbl.set_text(game.name)
        self._sub_lbl.set_text(self._build_subtitle(game))
        _apply_favorite_button_state(self._fav_btn, game.favorite)
        self._icon_box.remove(self._icon)
        self._icon = make_game_icon(game.icon, pixel_size=40)
        self._icon_box.append(self._icon)

    def set_running(self, running: bool) -> None:
        self._status_pill.set_visible(running)
        self._play_btn.remove_css_class("suggested-action")
        self._play_btn.remove_css_class("destructive-action")
        if running:
            self._play_btn.set_label(t("action.stop"))
            self._play_btn.add_css_class("destructive-action")
        else:
            self._play_btn.set_label(t("action.play"))
            self._play_btn.add_css_class("suggested-action")

    def set_play_busy(self, label: str | None) -> None:
        if label is None:
            self._play_btn.set_sensitive(True)
        else:
            self._play_btn.set_sensitive(False)
            self._play_btn.set_label(label)


class MainWindow(Adw.ApplicationWindow):
    """Primary Vitrine window with Adw.ViewStack (Library, Virtual LAN, Runtimes)."""

    def __init__(
        self,
        application: Adw.Application,
        paths: AppPaths,
    ) -> None:
        super().__init__(
            application=application,
            title=t("app.name"),
            default_width=1060,
            default_height=720,
        )
        self.set_size_request(360, 360)

        self.paths = paths
        self.runtime_manager = RuntimeManager(paths)
        self.update_manager = UpdateManager(paths, self.runtime_manager)
        self.lan_manager = LanManager(paths, self.runtime_manager)
        self.lan_room_store = LanRoomStore(paths)
        self._active_lan_room: LanRoomConfig | None = None
        self._lan_connected: bool = False
        self._lan_started_by_app: bool = False
        self._destroyed: bool = False
        self._config: LibraryConfig = load_config(paths)
        self._selected_game_id: str | None = None
        self._running_map: dict[str, bool] = {}
        self._game_cards: dict[str, _GameCard] = {}
        self._game_list_rows: dict[str, _GameListRow] = {}
        self._loading_game = False
        self._syncing_theme = False
        self._syncing_filter = False
        self._poll_in_flight = False
        self._poll_source_id: int = 0
        self._update_check_timer_id: int = 0
        self._save_debounce_id: int = 0
        self._auto_setup_busy: bool = False
        self._update_busy: bool = False
        self._pending_update_report: UpdateReport | None = None
        self._pending_app_update: AppUpdateInfo | None = None
        self._update_ready_restart: bool = False
        self._wine_ready: bool = True
        self._has_pending_runtime_updates: bool = False
        self._current_tab: str = "library"
        self._library_view: str = self._config.settings.library_view
        self._library_filter: str = "all"
        self._library_sort: str = "name"
        self._res_keys: list[str] = []
        self._runner_keys: list[str] = []
        self._theme_buttons: dict[str, Gtk.ToggleButton] = {}
        self._quick_filter_btns: dict[str, Gtk.ToggleButton] = {}
        self._popover_filter_btns: dict[str, Gtk.CheckButton] = {}
        self._popover_sort_btns: dict[str, Gtk.CheckButton] = {}

        self._setup_actions()
        self._build_ui()
        self._setup_key_controller()
        self._setup_drop_target()
        self._refresh_runner_banner()
        self._reload_library()
        self._refresh_lan_status_async()

        self._poll_source_id = GLib.timeout_add_seconds(2, self._on_poll_timeout)
        if (
            self.settings.auto_check_updates
            and os.environ.get("VITRINE_NO_AUTO_UPDATE") != "1"
        ):
            self._update_check_timer_id = GLib.timeout_add_seconds(
                3, self._on_startup_update_check
            )
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

    @property
    def settings(self) -> AppSettings:
        return self._config.settings

    # ------------------------------------------------------------------
    # Actions & Keyboard Handling
    # ------------------------------------------------------------------

    def _setup_actions(self) -> None:
        actions = [
            ("install-game", lambda _a, _p: self.open_installer_dialog()),
            ("add-game", lambda _a, _p: self.open_add_game_dialog()),
            ("toggle-search", lambda _a, _p: self._on_toggle_search()),
            ("tab-library", lambda _a, _p: self.show_tab("library")),
            ("tab-lan", lambda _a, _p: self.show_tab("lan")),
            ("tab-runtimes", lambda _a, _p: self.show_tab("runtimes")),
            ("open-lan", lambda _a, _p: self.open_lan_dialog()),
            ("open-runtimes", lambda _a, _p: self.open_runtime_dialog()),
            ("check-updates", lambda _a, _p: self.check_for_updates(force=True)),
            ("open-preferences", lambda _a, _p: self.open_preferences_dialog()),
            ("show-shortcuts", lambda _a, _p: self.open_shortcuts_window()),
            ("open-about", lambda _a, _p: self.open_about_dialog()),
            ("hero-open-prefix", lambda _a, _p: self._on_open_prefix_folder()),
            ("hero-run-exe", lambda _a, _p: self._on_run_exe_in_prefix()),
            ("hero-view-log", lambda _a, _p: self._on_view_log()),
            ("hero-delete-game", lambda _a, _p: self._on_delete_game()),
        ]
        for name, cb in actions:
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)

    def _setup_key_controller(self) -> None:
        controller = Gtk.EventControllerKey()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape and self._view_stack.get_visible_child_name() == "library":
            if self._library_nav.get_visible_page() is self._detail_nav_page:
                self._on_back_to_library()
                return True
            if self._search_bar.get_search_mode():
                self._search_bar.set_search_mode(False)
                return True
        return False

    def _on_toggle_search(self) -> None:
        if self._view_stack.get_visible_child_name() != "library":
            self.show_tab("library")
        if self._library_nav.get_visible_page() is self._detail_nav_page:
            self._on_back_to_library()
        new_mode = not self._search_bar.get_search_mode()
        self._search_bar.set_search_mode(new_mode)
        if new_mode:
            self._search_entry.grab_focus()

    # ------------------------------------------------------------------
    # Top-Level UI Shell
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self._toolbar_view = Adw.ToolbarView()

        # Central ViewStack (created first so header switcher and bottom bar can bind to it)
        self._view_stack = Adw.ViewStack()
        self._view_stack.set_vexpand(True)

        # 1. Library tab (Adw.NavigationView: Overview -> Game Detail)
        self._library_nav = Adw.NavigationView()
        self._overview_nav_page = Adw.NavigationPage(
            title=t("nav.library"),
            tag="overview",
            child=self._build_library_overview(),
        )
        self._detail_nav_page = Adw.NavigationPage(
            title=t("nav.library"),
            tag="detail",
            child=self._build_detail_state(),
        )
        self._library_nav.add(self._overview_nav_page)
        self._library_nav.connect("notify::visible-page", self._on_library_nav_changed)

        self._library_page = self._view_stack.add_titled_with_icon(
            self._library_nav,
            "library",
            t("nav.library"),
            "applications-games-symbolic",
        )

        # 2. Virtual LAN tab (embedded LanView)
        def _get_lan_room() -> LanRoomConfig | None:
            return self._active_lan_room

        def _set_lan_room(cfg: LanRoomConfig | None) -> None:
            self._active_lan_room = cfg
            self._lan_started_by_app = cfg is not None

        self._lan_view = LanView(
            self.paths,
            self.runtime_manager,
            self.lan_manager,
            room_store=self.lan_room_store,
            active_room_getter=_get_lan_room,
            active_room_setter=_set_lan_room,
            on_status_changed=self._apply_lan_ui,
            on_open_runtimes=lambda: self.show_tab("runtimes"),
            on_toast=self.show_toast,
        )
        self._lan_page = self._view_stack.add_titled_with_icon(
            self._lan_view,
            "lan",
            t("nav.lan"),
            "network-workgroup-symbolic",
        )

        # 3. Runtimes tab (embedded RuntimeView)
        self._runtime_view = RuntimeView(
            self.paths,
            on_changed=self._refresh_runners,
            is_lan_active_cb=self.lan_manager.is_running,
            on_toast=self.show_toast,
            on_status_summary_changed=self._on_runtime_summary_changed,
        )
        self._runtimes_page = self._view_stack.add_titled_with_icon(
            self._runtime_view,
            "runtimes",
            t("nav.runtimes"),
            "folder-download-symbolic",
        )

        self._view_stack.connect("notify::visible-child-name", self._on_tab_changed)

        # Single top HeaderBar
        self._header_bar = Adw.HeaderBar()
        self._view_switcher = Adw.ViewSwitcher(
            stack=self._view_stack,
            policy=Adw.ViewSwitcherPolicy.WIDE,
        )
        self._header_bar.set_title_widget(self._view_switcher)

        self._header_left_stack = self._build_header_left_stack()
        self._header_bar.pack_start(self._header_left_stack)
        self._header_bar.pack_end(self._build_primary_menu_button())
        self._toolbar_view.add_top_bar(self._header_bar)

        # Bottom ViewSwitcherBar for narrow widths
        self._switcher_bar = Adw.ViewSwitcherBar(
            stack=self._view_stack,
            reveal=False,
        )
        self._toolbar_view.add_bottom_bar(self._switcher_bar)

        # Responsive narrow breakpoint (<= 680sp)
        self._narrow_title = Adw.WindowTitle(title=t("app.name"))
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 680sp"))
        bp.add_setter(self._header_bar, "title-widget", self._narrow_title)
        bp.add_setter(self._switcher_bar, "reveal", True)
        self.add_breakpoint(bp)

        # Banners + ViewStack content
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._update_banner = Adw.Banner(
            title="",
            button_label="",
            revealed=False,
        )
        self._update_banner.connect("button-clicked", self._on_update_banner_clicked)
        outer.append(self._update_banner)

        self._runner_banner = Adw.Banner(
            title=t("banner.no_runner"),
            button_label=t("banner.setup_auto_btn"),
            revealed=False,
        )
        self._runner_banner.connect("button-clicked", self._on_auto_setup_clicked)
        outer.append(self._runner_banner)

        outer.append(self._view_stack)
        self._toolbar_view.set_content(outer)

        self._toast_overlay.set_child(self._toolbar_view)
        self.set_content(self._toast_overlay)

        # Sync initial view mode button & search binding
        self._search_toggle.bind_property(
            "active",
            self._search_bar,
            "search-mode-enabled",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )
        self._apply_library_view_mode(self._library_view, persist=False)

    def _build_header_left_stack(self) -> Gtk.Stack:
        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_hhomogeneous(False)
        stack.set_vhomogeneous(False)

        # Page 1: "library"
        lib_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        add_menu = Gio.Menu()
        add_menu.append(t("menu.install_game"), "win.install-game")
        add_menu.append(t("menu.add_existing"), "win.add-game")
        add_btn = Gtk.MenuButton(
            icon_name="list-add-symbolic",
            menu_model=add_menu,
            tooltip_text=t("menu.install_game"),
        )
        lib_box.append(add_btn)

        self._search_toggle = Gtk.ToggleButton(
            icon_name="system-search-symbolic",
            tooltip_text=t("sidebar.search_placeholder"),
        )
        lib_box.append(self._search_toggle)

        self._view_mode_btn = Gtk.Button(
            icon_name="view-list-symbolic",
            tooltip_text=t("library.view_list"),
        )
        self._view_mode_btn.connect("clicked", self._on_toggle_view_mode)
        lib_box.append(self._view_mode_btn)

        self._filter_btn = Gtk.MenuButton(
            icon_name="view-sort-descending-symbolic",
            tooltip_text=t("library.filter_tooltip"),
        )
        self._filter_btn.set_popover(self._build_filter_popover())
        lib_box.append(self._filter_btn)

        stack.add_named(lib_box, "library")

        # Page 2: "detail"
        self._back_btn = Gtk.Button()
        self._back_btn.set_child(
            Adw.ButtonContent(
                icon_name="go-previous-symbolic",
                label=t("nav.back_to_library"),
            )
        )
        self._back_btn.connect("clicked", lambda _b: self._on_back_to_library())
        stack.add_named(self._back_btn, "detail")

        # Page 3: "lan"
        self._lan_header_pill = Gtk.Label(
            label=t("lan.status_offline_short"),
            halign=Gtk.Align.START,
            valign=Gtk.Align.CENTER,
        )
        self._lan_header_pill.add_css_class("status-pill-stopped")
        stack.add_named(self._lan_header_pill, "lan")

        # Page 4: "runtimes"
        self._rt_header_refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text=t("common.refresh"),
            valign=Gtk.Align.CENTER,
            halign=Gtk.Align.START,
        )
        self._rt_header_refresh_btn.connect(
            "clicked",
            lambda _b: self._runtime_view.refresh(),
        )
        stack.add_named(self._rt_header_refresh_btn, "runtimes")

        stack.set_visible_child_name("library")
        return stack

    def _build_filter_popover(self) -> Gtk.Popover:
        pop = Gtk.Popover()
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=8,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )

        flt_heading = Gtk.Label(label=t("library.filter_tooltip"), xalign=0.0)
        flt_heading.add_css_class("dim-label")
        flt_heading.add_css_class("caption-heading")
        box.append(flt_heading)

        first_flt: Gtk.CheckButton | None = None
        for key in _LIBRARY_FILTERS:
            btn = Gtk.CheckButton(label=t(f"library.filter_{key}"))
            if first_flt is None:
                first_flt = btn
            else:
                btn.set_group(first_flt)
            if key == self._library_filter:
                btn.set_active(True)
            btn.connect("toggled", self._on_popover_filter_toggled, key)
            self._popover_filter_btns[key] = btn
            box.append(btn)

        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        box.append(sep)

        sort_heading = Gtk.Label(label=t("library.sort_tooltip"), xalign=0.0)
        sort_heading.add_css_class("dim-label")
        sort_heading.add_css_class("caption-heading")
        box.append(sort_heading)

        first_sort: Gtk.CheckButton | None = None
        for key in _LIBRARY_SORTS:
            btn = Gtk.CheckButton(label=t(f"library.sort_{key}"))
            if first_sort is None:
                first_sort = btn
            else:
                btn.set_group(first_sort)
            if key == self._library_sort:
                btn.set_active(True)
            btn.connect("toggled", self._on_popover_sort_toggled, key)
            self._popover_sort_btns[key] = btn
            box.append(btn)

        pop.set_child(box)
        return pop

    def _build_primary_menu_button(self) -> Gtk.MenuButton:
        app_menu = Gio.Menu()

        theme_section = Gio.Menu()
        theme_item = Gio.MenuItem.new(None, None)
        theme_item.set_attribute_value("custom", GLib.Variant.new_string("theme"))
        theme_section.append_item(theme_item)
        app_menu.append_section(None, theme_section)

        prefs_section = Gio.Menu()
        prefs_section.append(t("menu.preferences"), "win.open-preferences")
        prefs_section.append(t("menu.shortcuts"), "win.show-shortcuts")
        app_menu.append_section(None, prefs_section)

        about_section = Gio.Menu()
        about_section.append(t("menu.check_updates"), "win.check-updates")
        about_section.append(t("menu.about"), "win.open-about")
        app_menu.append_section(None, about_section)

        popover = Gtk.PopoverMenu.new_from_model(app_menu)
        popover.add_child(self._build_theme_selector(), "theme")

        menu_btn = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            popover=popover,
        )
        return menu_btn

    def _build_theme_selector(self) -> Gtk.Widget:
        box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )
        box.add_css_class("theme-selector")

        first_btn: Gtk.ToggleButton | None = None
        current_theme = self.settings.theme
        for theme_key in THEMES:
            btn = Gtk.ToggleButton(
                tooltip_text=t(f"theme.{theme_key}"),
            )
            btn.add_css_class("theme-btn")
            btn.add_css_class(f"theme-{theme_key}")
            if first_btn is None:
                first_btn = btn
            else:
                btn.set_group(first_btn)
            if theme_key == current_theme:
                btn.set_active(True)
            btn.connect("toggled", self._on_theme_button_toggled, theme_key)
            self._theme_buttons[theme_key] = btn
            box.append(btn)

        return box

    def _on_theme_button_toggled(self, btn: Gtk.ToggleButton, theme_key: str) -> None:
        if self._syncing_theme or not btn.get_active():
            return
        self.set_theme(theme_key)

    def set_theme(self, theme: str) -> None:
        """Apply and persist color scheme ('system', 'light', or 'dark')."""
        norm = theme if theme in THEMES else "system"
        apply_color_scheme(norm)
        self._config = update_config(
            self.paths,
            lambda c: setattr(c.settings, "theme", norm),
        )
        self._sync_theme_selector(norm)

    def _sync_theme_selector(self, theme: str) -> None:
        norm = theme if theme in THEMES else "system"
        self._config.settings.theme = norm
        btn = self._theme_buttons.get(norm)
        if btn is None:
            return
        self._syncing_theme = True
        try:
            if not btn.get_active():
                btn.set_active(True)
        finally:
            self._syncing_theme = False

    # ------------------------------------------------------------------
    # Tab & Navigation Management
    # ------------------------------------------------------------------

    def show_tab(self, tab_name: str) -> None:
        """Switch top-level Adw.ViewStack to 'library', 'lan', or 'runtimes'."""
        if tab_name not in ("library", "lan", "runtimes"):
            return
        self._view_stack.set_visible_child_name(tab_name)
        self._sync_header_left()

    def _sync_header_left(self) -> None:
        tab = self._view_stack.get_visible_child_name() or "library"
        if tab == "library":
            in_detail = self._library_nav.get_visible_page() is self._detail_nav_page
            self._header_left_stack.set_visible_child_name("detail" if in_detail else "library")
        else:
            self._header_left_stack.set_visible_child_name(tab)

    def _on_tab_changed(self, _stack: Adw.ViewStack, _pspec: object) -> None:
        if self._destroyed:
            return
        new_tab = self._view_stack.get_visible_child_name() or "library"
        prev_tab = self._current_tab
        self._current_tab = new_tab

        if prev_tab == "lan" and new_tab != "lan":
            self._lan_view.deactivate_view()
        if new_tab == "lan":
            self._lan_view.activate_view()
        elif new_tab == "runtimes":
            self._runtime_view.refresh()

        self._sync_header_left()

    def _on_library_nav_changed(self, _nav: Adw.NavigationView, _pspec: object) -> None:
        if self._destroyed:
            return
        if self._library_nav.get_visible_page() is self._overview_nav_page and self._save_debounce_id:
            self._cancel_pending_save()
            self._save_current_game()
        self._sync_header_left()

    def _on_back_to_library(self) -> None:
        if self._save_debounce_id:
            self._cancel_pending_save()
            self._save_current_game()
        if self._library_nav.get_visible_page() is self._detail_nav_page:
            self._library_nav.pop()
        self._sync_header_left()

    def open_game_detail(self, game_id: str) -> None:
        """Load `game_id` into the detail page and push it onto the Library NavigationView."""
        if game_id not in self._config.games:
            return
        if self._view_stack.get_visible_child_name() != "library":
            self.show_tab("library")
        self._load_game_detail(game_id)
        if self._library_nav.get_visible_page() is not self._detail_nav_page:
            self._library_nav.push(self._detail_nav_page)
        self._sync_header_left()

    # ------------------------------------------------------------------
    # Library Overview (Empty / No Matches / Grid & List)
    # ------------------------------------------------------------------

    def _build_library_overview(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._search_entry = Gtk.SearchEntry(
            placeholder_text=t("sidebar.search_placeholder"),
        )
        self._search_entry.connect("search-changed", self._on_search_changed)

        self._search_bar = Gtk.SearchBar()
        self._search_bar.set_child(self._search_entry)
        self._search_bar.connect_entry(self._search_entry)
        box.append(self._search_bar)

        self._library_stack = Gtk.Stack()
        self._library_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._library_stack.set_vexpand(True)
        self._library_stack.add_named(self._build_empty_state(), "empty")
        self._library_stack.add_named(self._build_no_matches_state(), "no_matches")
        self._library_stack.add_named(self._build_games_view(), "games")
        box.append(self._library_stack)

        return box

    def _build_empty_state(self) -> Gtk.Widget:
        icon_name = "applications-games-symbolic"
        display = Gdk.Display.get_default()
        if display is not None:
            theme = Gtk.IconTheme.get_for_display(display)
            if theme.has_icon(APP_ID):
                icon_name = APP_ID

        status = Adw.StatusPage(
            icon_name=icon_name,
            title=t("empty.title"),
            description=t("empty.description"),
        )

        outer = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            halign=Gtk.Align.CENTER,
        )

        btn_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            halign=Gtk.Align.CENTER,
        )
        install_btn = Gtk.Button(label=t("empty.install_btn"))
        install_btn.add_css_class("suggested-action")
        install_btn.add_css_class("pill")
        install_btn.connect("clicked", lambda _b: self.open_installer_dialog())
        btn_box.append(install_btn)

        add_btn = Gtk.Button(label=t("empty.add_btn"))
        add_btn.add_css_class("pill")
        add_btn.connect("clicked", lambda _b: self.open_add_game_dialog())
        btn_box.append(add_btn)
        outer.append(btn_box)

        dnd_hint = Gtk.Label(
            label=t("library.empty_dnd_hint"),
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        dnd_hint.add_css_class("dim-label")
        dnd_hint.add_css_class("caption")
        outer.append(dnd_hint)

        status.set_child(outer)
        return status

    def _build_no_matches_state(self) -> Gtk.Widget:
        return Adw.StatusPage(
            icon_name="system-search-symbolic",
            title=t("library.no_matches_title"),
            description=t("library.no_matches_desc"),
        )

    def _build_games_view(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        clamp = Adw.Clamp(
            maximum_size=1100,
            margin_top=18,
            margin_bottom=24,
            margin_start=18,
            margin_end=18,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        # Header row: 1-click filter pills + game count
        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

        pills_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        first_pill: Gtk.ToggleButton | None = None
        for key in _LIBRARY_FILTERS:
            btn = Gtk.ToggleButton(label=t(f"library.filter_{key}"))
            btn.add_css_class("flat")
            if first_pill is None:
                first_pill = btn
            else:
                btn.set_group(first_pill)
            if key == self._library_filter:
                btn.set_active(True)
            btn.connect("toggled", self._on_quick_filter_toggled, key)
            self._quick_filter_btns[key] = btn
            pills_box.append(btn)
        top_row.append(pills_box)

        self._library_count_lbl = Gtk.Label(
            label=t("library.count", count=0),
            xalign=1.0,
            hexpand=True,
            valign=Gtk.Align.CENTER,
        )
        self._library_count_lbl.add_css_class("dim-label")
        self._library_count_lbl.add_css_class("caption")
        top_row.append(self._library_count_lbl)

        root.append(top_row)

        # Grid / List view stack
        self._view_mode_stack = Gtk.Stack()
        self._view_mode_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._view_mode_stack.set_vexpand(True)

        self._game_grid = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            homogeneous=True,
            row_spacing=14,
            column_spacing=14,
            min_children_per_line=2,
            max_children_per_line=5,
            valign=Gtk.Align.START,
        )
        self._view_mode_stack.add_named(self._game_grid, "grid")

        self._game_list = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE,
            valign=Gtk.Align.START,
        )
        self._game_list.add_css_class("boxed-list")
        self._game_list.connect("row-activated", self._on_list_row_activated)
        self._view_mode_stack.add_named(self._game_list, "list")

        root.append(self._view_mode_stack)
        clamp.set_child(root)
        scrolled.set_child(clamp)
        return scrolled

    # ------------------------------------------------------------------
    # Library View Mode, Filter, Sort & Favorites
    # ------------------------------------------------------------------

    def _on_toggle_view_mode(self, _btn: Gtk.Button) -> None:
        next_mode = "list" if self._library_view == "grid" else "grid"
        self._apply_library_view_mode(next_mode, persist=True)

    def set_library_view(self, mode: str) -> None:
        """Switch between 'grid' and 'list' library views and persist the choice."""
        self._apply_library_view_mode(mode, persist=True)

    def _apply_library_view_mode(self, mode: str, *, persist: bool) -> None:
        norm = mode if mode in LIBRARY_VIEWS else "grid"
        self._library_view = norm
        self._view_mode_stack.set_visible_child_name(norm)
        if norm == "grid":
            self._view_mode_btn.set_icon_name("view-list-symbolic")
            self._view_mode_btn.set_tooltip_text(t("library.view_list"))
        else:
            self._view_mode_btn.set_icon_name("view-grid-symbolic")
            self._view_mode_btn.set_tooltip_text(t("library.view_grid"))
        if persist:
            self._config = update_config(
                self.paths,
                lambda c: setattr(c.settings, "library_view", norm),
            )

    def _on_quick_filter_toggled(self, btn: Gtk.ToggleButton, key: str) -> None:
        if self._syncing_filter or not btn.get_active():
            return
        self.set_library_filter(key)

    def _on_popover_filter_toggled(self, btn: Gtk.CheckButton, key: str) -> None:
        if self._syncing_filter or not btn.get_active():
            return
        self.set_library_filter(key)

    def _on_popover_sort_toggled(self, btn: Gtk.CheckButton, key: str) -> None:
        if self._syncing_filter or not btn.get_active():
            return
        self.set_library_sort(key)

    def set_library_filter(self, filter_mode: str) -> None:
        """Set active library filter ('all', 'favorites', 'running') and refresh view."""
        norm = filter_mode if filter_mode in _LIBRARY_FILTERS else "all"
        self._library_filter = norm
        self._syncing_filter = True
        try:
            qbtn = self._quick_filter_btns.get(norm)
            if qbtn is not None and not qbtn.get_active():
                qbtn.set_active(True)
            pbtn = self._popover_filter_btns.get(norm)
            if pbtn is not None and not pbtn.get_active():
                pbtn.set_active(True)
        finally:
            self._syncing_filter = False
        self._rebuild_library_views()

    def set_library_sort(self, sort_mode: str) -> None:
        """Set active library sort ('name', 'recent') and refresh view."""
        norm = sort_mode if sort_mode in _LIBRARY_SORTS else "name"
        self._library_sort = norm
        self._syncing_filter = True
        try:
            pbtn = self._popover_sort_btns.get(norm)
            if pbtn is not None and not pbtn.get_active():
                pbtn.set_active(True)
        finally:
            self._syncing_filter = False
        self._rebuild_library_views()

    def toggle_favorite(self, game_id: str) -> None:
        """Toggle favorite status for `game_id`, persist, and refresh UI."""
        game = self._config.games.get(game_id)
        if game is None:
            return
        new_fav = not game.favorite

        def _mutate(cfg: LibraryConfig) -> None:
            if game_id in cfg.games:
                cfg.games[game_id].favorite = new_fav

        self._config = update_config(self.paths, _mutate)
        updated = self._config.games.get(game_id)
        if updated is None:
            return
        if self._selected_game_id == game_id:
            _apply_favorite_button_state(self._hero_fav_btn, updated.favorite)
        if self._library_filter == "favorites":
            self._rebuild_library_views()
        else:
            card = self._game_cards.get(game_id)
            if card is not None:
                card.update_game(updated)
            row = self._game_list_rows.get(game_id)
            if row is not None:
                row.update_game(updated)

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._rebuild_library_views()

    def _on_list_row_activated(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
        if isinstance(row, _GameListRow):
            self.open_game_detail(row.game_id)

    def _filtered_sorted_games(self) -> list[GameEntry]:
        query = self._search_entry.get_text().strip().lower()
        games: list[GameEntry] = []
        for game in self._config.games.values():
            if self._library_filter == "favorites" and not game.favorite:
                continue
            if self._library_filter == "running" and not self._running_map.get(game.id, False):
                continue
            if query and not (
                query in game.name.lower()
                or query in game.id.lower()
                or query in game.notes.lower()
            ):
                continue
            games.append(game)

        if self._library_sort == "recent":
            games.sort(key=lambda g: g.name.lower())
            games.sort(key=lambda g: g.last_played or "", reverse=True)
        else:
            games.sort(key=lambda g: g.name.lower())
        return games

    def _rebuild_library_views(self) -> None:
        while (child := self._game_grid.get_first_child()) is not None:
            self._game_grid.remove(child)
        while (child := self._game_list.get_first_child()) is not None:
            self._game_list.remove(child)
        self._game_cards.clear()
        self._game_list_rows.clear()

        if not self._config.games:
            self._library_count_lbl.set_text(t("library.count", count=0))
            self._library_stack.set_visible_child_name("empty")
            return

        filtered = self._filtered_sorted_games()
        self._library_count_lbl.set_text(t("library.count", count=len(filtered)))
        if not filtered:
            self._library_stack.set_visible_child_name("no_matches")
            return

        for game in filtered:
            running = self._running_map.get(game.id, False)
            card = _GameCard(
                game,
                running=running,
                on_open=self.open_game_detail,
                on_play_stop=self._on_game_play_stop_requested,
                on_toggle_favorite=self.toggle_favorite,
            )
            self._game_cards[game.id] = card
            self._game_grid.append(card)

            row = _GameListRow(
                game,
                running=running,
                on_play_stop=self._on_game_play_stop_requested,
                on_toggle_favorite=self.toggle_favorite,
            )
            self._game_list_rows[game.id] = row
            self._game_list.append(row)

        self._library_stack.set_visible_child_name("games")

    # ------------------------------------------------------------------
    # Game Detail Page
    # ------------------------------------------------------------------

    def _build_detail_state(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=780,
            margin_top=18,
            margin_bottom=28,
            margin_start=20,
            margin_end=20,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # ---- Rich Hero Card ----
        hero_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        hero_card.add_css_class("card")
        hero_card.add_css_class("hero-card")

        self._hero_icon_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self._hero_icon_box.add_css_class("hero-icon-well")
        self._hero_icon = make_game_icon("", pixel_size=72)
        self._hero_icon_box.append(self._hero_icon)
        hero_card.append(self._hero_icon_box)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER)
        title_col.set_hexpand(True)

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._hero_title = Gtk.Label(
            label="",
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._hero_title.add_css_class("title-1")
        title_row.append(self._hero_title)

        self._hero_fav_btn = Gtk.Button(valign=Gtk.Align.CENTER)
        self._hero_fav_btn.add_css_class("flat")
        self._hero_fav_btn.add_css_class("circular")
        self._hero_fav_btn.connect(
            "clicked",
            lambda _b: self.toggle_favorite(self._selected_game_id)
            if self._selected_game_id
            else None,
        )
        _apply_favorite_button_state(self._hero_fav_btn, False)
        title_row.append(self._hero_fav_btn)
        title_col.append(title_row)

        meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_pill = Gtk.Label(label=t("status.stopped"))
        self._status_pill.add_css_class("status-pill-stopped")
        meta_row.append(self._status_pill)

        self._hero_meta_chip = Gtk.Label(label="")
        self._hero_meta_chip.add_css_class("chip-pill")
        meta_row.append(self._hero_meta_chip)
        title_col.append(meta_row)

        self._hero_last_played_lbl = Gtk.Label(
            label="",
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._hero_last_played_lbl.add_css_class("dim-label")
        self._hero_last_played_lbl.add_css_class("caption")
        self._hero_last_played_lbl.set_visible(False)
        title_col.append(self._hero_last_played_lbl)

        hero_card.append(title_col)

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)

        self._play_stop_btn = Gtk.Button(label=t("action.play"))
        self._play_stop_btn.add_css_class("suggested-action")
        self._play_stop_btn.add_css_class("pill")
        self._play_stop_btn.connect("clicked", self._on_play_stop_clicked)
        actions_box.append(self._play_stop_btn)

        quick_prefix_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=t("detail.quick_prefix"),
        )
        quick_prefix_btn.add_css_class("flat")
        quick_prefix_btn.add_css_class("circular")
        quick_prefix_btn.connect("clicked", lambda _b: self._on_open_prefix_folder())
        actions_box.append(quick_prefix_btn)

        quick_log_btn = Gtk.Button(
            icon_name="text-x-generic-symbolic",
            tooltip_text=t("detail.quick_log"),
        )
        quick_log_btn.add_css_class("flat")
        quick_log_btn.add_css_class("circular")
        quick_log_btn.connect("clicked", lambda _b: self._on_view_log())
        actions_box.append(quick_log_btn)

        hero_menu = Gio.Menu()
        hero_menu.append(t("menu.open_prefix"), "win.hero-open-prefix")
        hero_menu.append(t("menu.run_exe_in_prefix"), "win.hero-run-exe")
        hero_menu.append(t("menu.view_log"), "win.hero-view-log")
        hero_menu.append(t("menu.delete_game"), "win.hero-delete-game")
        hero_more_btn = Gtk.MenuButton(
            icon_name="view-more-symbolic",
            menu_model=hero_menu,
        )
        hero_more_btn.add_css_class("circular")
        actions_box.append(hero_more_btn)

        hero_card.append(actions_box)
        root.append(hero_card)

        # ---- Primary Group: Display & Engine ----
        primary_group = Adw.PreferencesGroup(title=esc(t("group.display_engine")))

        self._wm_keys = list(WINDOW_MODES)
        self._wm_combo = Adw.ComboRow(title=t("field.window_mode"), use_markup=False)
        set_combo_options(self._wm_combo, [t(f"window_mode.{k}") for k in self._wm_keys])
        self._wm_combo.connect("notify::selected", self._on_setting_changed)
        primary_group.add(self._wm_combo)

        self._res_combo = Adw.ComboRow(title=t("field.resolution"), use_markup=False)
        self._populate_resolutions()
        self._res_combo.connect("notify::selected", self._on_resolution_combo_changed)
        primary_group.add(self._res_combo)

        self._custom_res_entry = Adw.EntryRow(title=t("field.custom_resolution"), use_markup=False)
        self._custom_res_entry.set_visible(False)
        self._custom_res_entry.connect("changed", self._on_text_setting_changed)
        primary_group.add(self._custom_res_entry)

        self._runner_combo = Adw.ComboRow(title=t("field.runner"), use_markup=False)
        self._populate_runner_combo()
        self._runner_combo.connect("notify::selected", self._on_setting_changed)
        primary_group.add(self._runner_combo)

        self._renderer_keys = list(RENDERERS)
        self._renderer_combo = Adw.ComboRow(title=t("field.graphics"), use_markup=False)
        set_combo_options(self._renderer_combo, [t(f"renderer.{k}") for k in self._renderer_keys])
        self._renderer_combo.connect("notify::selected", self._on_setting_changed)
        primary_group.add(self._renderer_combo)

        root.append(primary_group)

        # ---- Collapsible Advanced Groups ----
        adv_group = Adw.PreferencesGroup()

        # 1. Graphics & Performance
        self._gfx_expander = Adw.ExpanderRow(
            title=t("group.graphics_perf"),
            subtitle=t("group.graphics_perf_sub"),
            expanded=False,
            use_markup=False,
        )

        self._vsync_keys = list(DXVK_VSYNC_MODES)
        self._vsync_combo = Adw.ComboRow(title=t("field.dxvk_vsync"), use_markup=False)
        set_combo_options(self._vsync_combo, [t(f"vsync.{k}") for k in self._vsync_keys])
        self._vsync_combo.connect("notify::selected", self._on_setting_changed)
        self._gfx_expander.add_row(self._vsync_combo)

        self._fps_spin = Adw.SpinRow.new_with_range(0, 1000, 10)
        self._fps_spin.set_use_markup(False)
        self._fps_spin.set_title(t("field.fps_limit"))
        self._fps_spin.set_subtitle(t("field.fps_limit_sub"))
        self._fps_spin.connect("notify::value", self._on_setting_changed)
        self._gfx_expander.add_row(self._fps_spin)

        self._hud_keys = list(DXVK_HUD_MODES)
        self._hud_combo = Adw.ComboRow(title=t("field.dxvk_hud"), use_markup=False)
        set_combo_options(self._hud_combo, [t(f"hud.{k}") for k in self._hud_keys])
        self._hud_combo.connect("notify::selected", self._on_setting_changed)
        self._gfx_expander.add_row(self._hud_combo)

        self._driver_keys = list(DISPLAY_DRIVERS)
        self._driver_combo = Adw.ComboRow(title=t("field.display_driver"), use_markup=False)
        set_combo_options(self._driver_combo, [t(f"driver.{k}") for k in self._driver_keys])
        self._driver_combo.connect("notify::selected", self._on_setting_changed)
        self._gfx_expander.add_row(self._driver_combo)

        self._vkd3d_switch = Adw.SwitchRow(
            title=t("field.vkd3d"),
            subtitle=t("field.vkd3d_sub"),
            use_markup=False,
        )
        self._vkd3d_switch.connect("notify::active", self._on_setting_changed)
        self._gfx_expander.add_row(self._vkd3d_switch)

        adv_group.add(self._gfx_expander)

        # 2. Prefix & Tools
        self._prefix_expander = Adw.ExpanderRow(
            title=t("group.prefix_tools"),
            subtitle=t("group.prefix_tools_sub"),
            expanded=False,
            use_markup=False,
        )

        self._prefix_path_row = Adw.ActionRow(
            title=t("field.prefix_path"),
            subtitle="",
            use_markup=False,
        )
        self._prefix_path_row.set_subtitle_selectable(True)

        self._prefix_size_badge = Gtk.Label(label="", valign=Gtk.Align.CENTER)
        self._prefix_size_badge.add_css_class("badge-pill")
        self._prefix_path_row.add_suffix(self._prefix_size_badge)

        copy_pfx_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=t("common.copy_path"),
            valign=Gtk.Align.CENTER,
        )
        copy_pfx_btn.add_css_class("flat")
        copy_pfx_btn.connect("clicked", self._on_copy_prefix_path)
        self._prefix_path_row.add_suffix(copy_pfx_btn)

        open_pfx_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=t("common.open_folder"),
            valign=Gtk.Align.CENTER,
        )
        open_pfx_btn.add_css_class("flat")
        open_pfx_btn.connect("clicked", lambda _b: self._on_open_prefix_folder())
        self._prefix_path_row.add_suffix(open_pfx_btn)
        self._prefix_expander.add_row(self._prefix_path_row)

        winecfg_row = Adw.ActionRow(
            title=t("tool.winecfg"),
            subtitle=t("tool.winecfg_sub"),
            use_markup=False,
        )
        winecfg_btn = Gtk.Button(label=t("common.run"), valign=Gtk.Align.CENTER)
        winecfg_btn.connect("clicked", lambda _b: self._on_run_winecfg())
        winecfg_row.add_suffix(winecfg_btn)
        self._prefix_expander.add_row(winecfg_row)

        run_exe_row = Adw.ActionRow(
            title=t("tool.run_exe"),
            subtitle=t("tool.run_exe_sub"),
            use_markup=False,
        )
        run_exe_btn = Gtk.Button(label=t("common.browse"), valign=Gtk.Align.CENTER)
        run_exe_btn.connect("clicked", lambda _b: self._on_run_exe_in_prefix())
        run_exe_row.add_suffix(run_exe_btn)
        self._prefix_expander.add_row(run_exe_row)

        clone_row = Adw.ActionRow(
            title=t("tool.clone_prefix"),
            subtitle=t("tool.clone_prefix_sub"),
            use_markup=False,
        )
        self._clone_btn = Gtk.Button(label=t("tool.clone_btn"), valign=Gtk.Align.CENTER)
        self._clone_btn.connect("clicked", lambda _b: self._on_clone_prefix())
        clone_row.add_suffix(self._clone_btn)
        self._prefix_expander.add_row(clone_row)

        log_row = Adw.ActionRow(
            title=t("tool.view_log"),
            subtitle=t("tool.view_log_sub"),
            use_markup=False,
        )
        log_btn = Gtk.Button(label=t("common.open"), valign=Gtk.Align.CENTER)
        log_btn.connect("clicked", lambda _b: self._on_view_log())
        log_row.add_suffix(log_btn)
        self._prefix_expander.add_row(log_row)

        del_row = Adw.ActionRow(
            title=t("tool.delete_game"),
            subtitle=t("tool.delete_game_sub"),
            use_markup=False,
        )
        del_btn = Gtk.Button(label=t("tool.delete_btn"), valign=Gtk.Align.CENTER)
        del_btn.add_css_class("destructive-action")
        del_btn.connect("clicked", lambda _b: self._on_delete_game())
        del_row.add_suffix(del_btn)
        self._prefix_expander.add_row(del_row)

        adv_group.add(self._prefix_expander)

        # 3. Launch Options
        self._launch_expander = Adw.ExpanderRow(
            title=t("group.launch_options"),
            subtitle=t("group.launch_options_sub"),
            expanded=False,
            use_markup=False,
        )

        self._exe_entry = Adw.EntryRow(title=t("field.executable"), use_markup=False)
        self._exe_entry.connect("changed", self._on_text_setting_changed)
        exe_browse = Gtk.Button(
            icon_name="document-open-symbolic",
            tooltip_text=t("common.browse"),
            valign=Gtk.Align.CENTER,
        )
        exe_browse.add_css_class("flat")
        exe_browse.connect("clicked", self._on_browse_game_exe)
        self._exe_entry.add_suffix(exe_browse)
        self._launch_expander.add_row(self._exe_entry)

        self._workdir_entry = Adw.EntryRow(title=t("field.workdir"), use_markup=False)
        self._workdir_entry.connect("changed", self._on_text_setting_changed)
        wd_browse = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=t("common.browse"),
            valign=Gtk.Align.CENTER,
        )
        wd_browse.add_css_class("flat")
        wd_browse.connect("clicked", self._on_browse_game_workdir)
        self._workdir_entry.add_suffix(wd_browse)
        self._launch_expander.add_row(self._workdir_entry)

        self._args_entry = Adw.EntryRow(title=t("field.args"), use_markup=False)
        self._args_entry.connect("changed", self._on_text_setting_changed)
        self._launch_expander.add_row(self._args_entry)

        self._env_entry = Adw.EntryRow(title=t("field.env"), use_markup=False)
        self._env_entry.connect("changed", self._on_text_setting_changed)
        self._launch_expander.add_row(self._env_entry)

        self._icon_entry = Adw.EntryRow(title=t("field.icon"), use_markup=False)
        self._icon_entry.connect("changed", self._on_text_setting_changed)
        icon_browse = Gtk.Button(
            icon_name="image-x-generic-symbolic",
            tooltip_text=t("common.browse"),
            valign=Gtk.Align.CENTER,
        )
        icon_browse.add_css_class("flat")
        icon_browse.connect("clicked", self._on_browse_game_icon)
        self._icon_entry.add_suffix(icon_browse)
        self._launch_expander.add_row(self._icon_entry)

        self._notes_entry = Adw.EntryRow(title=t("field.notes"), use_markup=False)
        self._notes_entry.connect("changed", self._on_text_setting_changed)
        self._launch_expander.add_row(self._notes_entry)

        adv_group.add(self._launch_expander)

        root.append(adv_group)
        clamp.set_child(root)
        scrolled.set_child(clamp)
        return scrolled

    # ------------------------------------------------------------------
    # Drag-and-Drop (.exe / .msi -> InstallerDialog)
    # ------------------------------------------------------------------

    def _setup_drop_target(self) -> None:
        drop = Gtk.DropTarget.new(Gdk.FileList.__gtype__, Gdk.DragAction.COPY)
        drop.connect("drop", self._on_file_drop)
        self.add_controller(drop)

        drop_single = Gtk.DropTarget.new(Gio.File.__gtype__, Gdk.DragAction.COPY)
        drop_single.connect("drop", self._on_file_drop)
        self.add_controller(drop_single)

    def _on_file_drop(self, _target: Gtk.DropTarget, value: object, _x: float, _y: float) -> bool:
        files: list[Gio.File] = []
        if isinstance(value, Gdk.FileList):
            files = list(value.get_files())
        elif isinstance(value, Gio.File):
            files = [value]
        for gfile in files:
            path_str = gfile.get_path()
            if path_str and path_str.lower().endswith((".exe", ".msi")):
                self.open_installer_dialog(installer_file=Path(path_str))
                return True
        if files:
            self.show_toast(t("toast.drop_unsupported"))
        return False

    # ------------------------------------------------------------------
    # Combo Population & Library Refresh
    # ------------------------------------------------------------------

    def _populate_resolutions(self) -> None:
        presets = detect_resolutions()
        self._res_keys = [*presets, "custom"]
        labels = [r.replace("x", "×") for r in presets] + [t("common.custom")]
        set_combo_options(self._res_combo, labels)

    def _populate_runner_combo(self) -> None:
        registry = RunnerRegistry(self.paths)
        resolved = registry.resolve("auto")
        auto_lbl = (
            t("runner.auto_label", resolved=resolved.name)
            if resolved is not None
            else t("runner.auto_none")
        )
        keys = ["auto"]
        labels = [auto_lbl]
        for info in registry.discover():
            keys.append(info.id)
            labels.append(t("runner.system") if info.id == "system" else info.name)
        self._runner_keys = keys
        set_combo_options(self._runner_combo, labels)

    def _update_runtimes_attention(self) -> None:
        if self._destroyed:
            return
        page = getattr(self, "_runtimes_page", None)
        if page is not None:
            page.set_needs_attention(
                (not self._wine_ready) or self._has_pending_runtime_updates
            )

    def _on_runtime_summary_changed(self, wine_ready: bool) -> None:
        self._wine_ready = bool(wine_ready)
        self._update_runtimes_attention()

    def _refresh_runner_banner(self) -> None:
        has_runner = RunnerRegistry(self.paths).resolve("auto") is not None
        self._wine_ready = has_runner
        self._runner_banner.set_revealed(not has_runner)
        self._update_runtimes_attention()

    def _refresh_runners(self) -> None:
        self._refresh_runner_banner()
        self._populate_runner_combo()
        if self._selected_game_id:
            game = self._config.games.get(self._selected_game_id)
            if game is not None:
                self._loading_game = True
                select_combo_key(self._runner_combo, self._runner_keys, game.runner)
                self._loading_game = False

    # ------------------------------------------------------------------
    # 1-Click Auto-Setup & Automatic Updates
    # ------------------------------------------------------------------

    def _on_auto_setup_clicked(self, _banner: Adw.Banner) -> None:
        if self._auto_setup_busy or self._destroyed:
            return
        self._auto_setup_busy = True
        self._runner_banner.set_sensitive(False)
        self._runner_banner.set_title(t("banner.setup_starting"))

        def _progress(
            step: int,
            total_steps: int,
            kind: str,
            downloaded: int,
            total: int,
        ) -> None:
            def _ui() -> bool:
                if self._destroyed:
                    return False
                kind_name = _KIND_DISPLAY.get(kind, kind.upper())
                if total > 0:
                    pct = min(100, int((downloaded / float(total)) * 100))
                    self._runner_banner.set_title(
                        t(
                            "banner.setup_progress",
                            kind=kind_name,
                            step=step,
                            total=total_steps,
                            percent=pct,
                        )
                    )
                else:
                    self._runner_banner.set_title(
                        t(
                            "banner.setup_progress_size",
                            kind=kind_name,
                            step=step,
                            total=total_steps,
                            size=format_bytes(downloaded),
                        )
                    )
                return False

            GLib.idle_add(_ui)

        def _work() -> list[ReleaseAsset]:
            return self.update_manager.auto_setup_gaming_runtimes(progress_cb=_progress)

        def _done(assets: list[ReleaseAsset]) -> None:
            if self._destroyed:
                return
            self._auto_setup_busy = False
            self._runner_banner.set_sensitive(True)
            self._runner_banner.set_title(t("banner.no_runner"))
            self._runner_banner.set_button_label(t("banner.setup_auto_btn"))
            self._refresh_runners()
            self._runtime_view.refresh()
            if assets:
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(a.kind, a.kind.upper())} {a.tag}" for a in assets
                )
                self.show_toast(t("toast.setup_complete", items=items))
            else:
                self.show_toast(t("toast.setup_already_ready"))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._auto_setup_busy = False
            self._runner_banner.set_sensitive(True)
            self._runner_banner.set_title(t("banner.no_runner"))
            self._runner_banner.set_button_label(t("banner.setup_auto_btn"))
            self.show_toast(t("toast.setup_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_startup_update_check(self) -> bool:
        self._update_check_timer_id = 0
        if self._destroyed:
            return False
        self._start_update_check(force=False, manual=False)
        return False

    def check_for_updates(self, *, force: bool = True) -> None:
        """Manually trigger an update check for Vitrine and installed runtimes."""
        self._start_update_check(force=force, manual=True)

    def _start_update_check(self, *, force: bool = False, manual: bool = False) -> None:
        if self._destroyed or self._update_busy:
            return
        self._config = load_config(self.paths)
        auto_update_runtimes = self.settings.auto_update_runtimes
        self._update_busy = True
        if manual:
            self.show_toast(t("update.toast_checking"))

        def _work() -> tuple[UpdateReport, RuntimeApplyResult | None]:
            report = self.update_manager.check_updates(force=force, include_runtimes=True)
            rt_result: RuntimeApplyResult | None = None
            has_rt_updates = any(item.is_update for item in report.runtimes)
            if auto_update_runtimes and has_rt_updates:
                rt_result = self.update_manager.apply_runtime_updates(
                    report,
                    is_busy_cb=lambda: any(dict(self._running_map).values()),
                    is_lan_active_cb=self.lan_manager.is_running,
                )
            return report, rt_result

        def _done(result: tuple[UpdateReport, RuntimeApplyResult | None]) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            report, rt_result = result
            self._pending_update_report = report

            if rt_result is not None and rt_result.updated:
                tag_by_kind = {r.kind: r.latest_asset.tag for r in report.runtimes}
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(k, k.upper())} {tag_by_kind.get(k, '')}".strip()
                    for k in rt_result.updated
                )
                self._refresh_runners()
                self._runtime_view.refresh()
                if rt_result.easytier_needs_cap_refresh:
                    self.show_toast(t("update.toast_runtimes_updated_cap", items=items))
                else:
                    self.show_toast(t("update.toast_runtimes_updated", items=items))

            pending_runtimes = [r for r in report.runtimes if r.is_update]
            self._has_pending_runtime_updates = bool(
                pending_runtimes and not (rt_result is not None and rt_result.updated)
            )
            self._update_runtimes_attention()

            if report.app is not None:
                self._pending_app_update = report.app
                if not self._update_ready_restart:
                    self._configure_app_update_banner(report.app)
                return

            self._pending_app_update = None
            if not self._update_ready_restart and not auto_update_runtimes and pending_runtimes:
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(r.kind, r.kind.upper())} {r.latest_asset.tag}"
                    for r in pending_runtimes
                )
                self._update_banner.set_title(t("update.banner_runtimes_available", items=items))
                self._update_banner.set_button_label(t("update.btn_update_runtimes"))
                self._update_banner.set_revealed(True)
                return

            if not self._update_ready_restart:
                self._update_banner.set_revealed(False)
            if manual:
                if report.error and not (rt_result and rt_result.updated):
                    self.show_toast(t("update.toast_check_failed", error=report.error))
                elif not (rt_result and rt_result.updated):
                    self.show_toast(t("update.toast_up_to_date"))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            if manual:
                self.show_toast(t("update.toast_check_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _configure_app_update_banner(self, info: AppUpdateInfo) -> None:
        self._update_banner.set_title(t("update.banner_available", version=info.latest_version))
        if info.install_mode == "user_install":
            self._update_banner.set_button_label(t("update.btn_update_now"))
        elif info.install_mode == "system_package" and info.package_download_url:
            self._update_banner.set_button_label(t("update.btn_download_pkg"))
        else:
            self._update_banner.set_button_label(t("update.btn_open_release"))
        self._update_banner.set_sensitive(True)
        self._update_banner.set_revealed(True)

    def _on_update_banner_clicked(self, _banner: Adw.Banner) -> None:
        if self._destroyed:
            return
        if self._update_ready_restart:
            self._restart_application()
            return
        if self._update_busy:
            return

        if self._pending_app_update is not None:
            info = self._pending_app_update
            if info.install_mode == "user_install":
                self._apply_app_update_async(info)
            elif info.install_mode == "system_package" and info.package_download_url:
                self._download_system_package_async(info)
            else:
                try:
                    Gio.AppInfo.launch_default_for_uri(info.release_url, None)
                except GLib.Error as exc:
                    self.show_toast(t("toast.open_failed", path=info.release_url, error=str(exc)))
            return

        if self._pending_update_report is not None and any(
            r.is_update for r in self._pending_update_report.runtimes
        ):
            self._apply_runtime_updates_async(self._pending_update_report)

    def _apply_app_update_async(self, info: AppUpdateInfo) -> None:
        if self._update_busy or self._destroyed:
            return
        self._update_busy = True
        self._update_banner.set_sensitive(False)
        self._update_banner.set_title(t("update.banner_installing", version=info.latest_version))

        def _progress(downloaded: int, total: int) -> None:
            def _ui() -> bool:
                if self._destroyed:
                    return False
                if total > 0:
                    pct = min(100, int((downloaded / float(total)) * 100))
                    self._update_banner.set_title(
                        t(
                            "update.banner_downloading",
                            version=info.latest_version,
                            percent=pct,
                        )
                    )
                else:
                    self._update_banner.set_title(
                        t(
                            "update.banner_downloading_size",
                            version=info.latest_version,
                            size=format_bytes(downloaded),
                        )
                    )
                return False

            GLib.idle_add(_ui)

        def _work() -> Path:
            return self.update_manager.apply_app_update(info, progress_cb=_progress)

        def _done(_installed_path: Path) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            self._update_ready_restart = True
            self._update_banner.set_sensitive(True)
            self._update_banner.set_title(
                t("update.banner_ready_restart", version=info.latest_version)
            )
            self._update_banner.set_button_label(t("update.btn_restart"))
            self._update_banner.set_revealed(True)

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            self._configure_app_update_banner(info)
            self.show_toast(t("update.toast_apply_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _download_system_package_async(self, info: AppUpdateInfo) -> None:
        if self._update_busy or self._destroyed:
            return
        self._update_busy = True
        self._update_banner.set_sensitive(False)
        self._update_banner.set_title(
            t("update.banner_downloading", version=info.latest_version, percent=0)
        )

        def _progress(downloaded: int, total: int) -> None:
            def _ui() -> bool:
                if self._destroyed:
                    return False
                if total > 0:
                    pct = min(100, int((downloaded / float(total)) * 100))
                    self._update_banner.set_title(
                        t(
                            "update.banner_downloading",
                            version=info.latest_version,
                            percent=pct,
                        )
                    )
                else:
                    self._update_banner.set_title(
                        t(
                            "update.banner_downloading_size",
                            version=info.latest_version,
                            size=format_bytes(downloaded),
                        )
                    )
                return False

            GLib.idle_add(_ui)

        def _work() -> tuple[Path, str]:
            return self.update_manager.download_system_package(info, progress_cb=_progress)

        def _done(result: tuple[Path, str]) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            pkg_path, install_cmd = result
            copy_text_to_clipboard(self, install_cmd)
            self._configure_app_update_banner(info)
            self.show_toast(
                t("update.toast_pkg_downloaded", path=str(pkg_path), cmd=install_cmd)
            )

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            self._configure_app_update_banner(info)
            self.show_toast(t("update.toast_apply_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _apply_runtime_updates_async(self, report: UpdateReport) -> None:
        if self._update_busy or self._destroyed:
            return
        self._update_busy = True
        self._update_banner.set_sensitive(False)

        def _progress(kind: str, downloaded: int, total: int) -> None:
            def _ui() -> bool:
                if self._destroyed:
                    return False
                kind_name = _KIND_DISPLAY.get(kind, kind.upper())
                if total > 0:
                    pct = min(100, int((downloaded / float(total)) * 100))
                    self._update_banner.set_title(
                        t("update.banner_updating_runtimes", kind=kind_name, percent=pct)
                    )
                else:
                    self._update_banner.set_title(
                        t(
                            "update.banner_updating_runtimes_size",
                            kind=kind_name,
                            size=format_bytes(downloaded),
                        )
                    )
                return False

            GLib.idle_add(_ui)

        def _work() -> RuntimeApplyResult:
            return self.update_manager.apply_runtime_updates(
                report,
                is_busy_cb=lambda: any(dict(self._running_map).values()),
                is_lan_active_cb=self.lan_manager.is_running,
                progress_cb=_progress,
            )

        def _done(result: RuntimeApplyResult) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            self._update_banner.set_sensitive(True)
            self._refresh_runners()
            self._runtime_view.refresh()
            self._has_pending_runtime_updates = bool(result.deferred or result.failed)
            self._update_runtimes_attention()
            if self._pending_app_update is None:
                self._update_banner.set_revealed(False)
            else:
                self._configure_app_update_banner(self._pending_app_update)

            if result.updated:
                tag_by_kind = {r.kind: r.latest_asset.tag for r in report.runtimes}
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(k, k.upper())} {tag_by_kind.get(k, '')}".strip()
                    for k in result.updated
                )
                if result.easytier_needs_cap_refresh:
                    self.show_toast(t("update.toast_runtimes_updated_cap", items=items))
                else:
                    self.show_toast(t("update.toast_runtimes_updated", items=items))
            elif result.deferred:
                items = ", ".join(_KIND_DISPLAY.get(k, k.upper()) for k in result.deferred)
                self.show_toast(t("update.toast_runtimes_deferred", items=items))
            elif result.failed:
                first_err = next(iter(result.failed.values()))
                self.show_toast(t("update.toast_apply_failed", error=first_err))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._update_busy = False
            self._update_banner.set_sensitive(True)
            self.show_toast(t("update.toast_apply_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _restart_application(self) -> None:
        if self._save_debounce_id:
            self._cancel_pending_save()
            self._save_current_game()

        try:
            self.cleanup_lan(raise_on_error=True, stop_if_running=True)
        except Exception as exc:  # noqa: BLE001
            self.show_toast(t("update.toast_restart_lan_blocked", error=str(exc)))
            return

        self._cancel_timers()
        exe, argv = build_restart_argv(self.paths)
        try:
            os.execv(exe, argv)
        except OSError as exc:
            self._poll_source_id = GLib.timeout_add_seconds(2, self._on_poll_timeout)
            self.show_toast(t("update.toast_restart_failed", error=str(exc)))

    def _reload_library(self, select_id: str | None = None) -> None:
        self._config = load_config(self.paths)
        self._rebuild_library_views()

        if not self._config.games:
            self._selected_game_id = None
            if self._library_nav.get_visible_page() is self._detail_nav_page:
                self._library_nav.pop()
            self._sync_header_left()
            return

        if select_id and select_id in self._config.games:
            self.open_game_detail(select_id)
        elif self._selected_game_id and self._selected_game_id not in self._config.games:
            self._selected_game_id = None
            if self._library_nav.get_visible_page() is self._detail_nav_page:
                self._library_nav.pop()
            self._sync_header_left()

    # ------------------------------------------------------------------
    # Game Detail Binding & Auto-Save
    # ------------------------------------------------------------------

    def _current_game(self) -> GameEntry | None:
        if self._selected_game_id is None:
            return None
        return self._config.games.get(self._selected_game_id)

    def _load_game_detail(self, game_id: str) -> None:
        game = self._config.games.get(game_id)
        if game is None:
            return

        self._cancel_pending_save()
        self._loading_game = True
        try:
            self._selected_game_id = game_id
            self._detail_nav_page.set_title(game.name)

            # Hero
            self._hero_title.set_text(game.name)
            _apply_favorite_button_state(self._hero_fav_btn, game.favorite)
            self._hero_meta_chip.set_text(format_game_subtitle(game))
            self._apply_last_played_ui(game.last_played)
            self._set_hero_icon(game.icon)
            self._apply_running_ui(self._running_map.get(game.id, False))

            # Display & Engine
            select_combo_key(self._wm_combo, self._wm_keys, game.window_mode)

            if game.resolution in self._res_keys:
                select_combo_key(self._res_combo, self._res_keys, game.resolution)
                self._custom_res_entry.set_visible(False)
                self._custom_res_entry.set_text(game.resolution)
            else:
                select_combo_key(self._res_combo, self._res_keys, "custom")
                self._custom_res_entry.set_visible(True)
                self._custom_res_entry.set_text(game.resolution)

            self._populate_runner_combo()
            select_combo_key(self._runner_combo, self._runner_keys, game.runner)
            select_combo_key(self._renderer_combo, self._renderer_keys, game.renderer)

            # Graphics & Performance
            select_combo_key(self._vsync_combo, self._vsync_keys, game.dxvk_vsync)
            self._fps_spin.set_value(float(game.fps_limit))
            select_combo_key(self._hud_combo, self._hud_keys, game.dxvk_hud)
            select_combo_key(self._driver_combo, self._driver_keys, game.display_driver)
            self._vkd3d_switch.set_active(game.vkd3d)

            # Prefix & Tools
            pfx = resolve_managed_prefix(self.paths, game.prefix)
            self._prefix_path_row.set_subtitle(str(pfx))
            self._prefix_size_badge.set_text(t("common.calculating"))
            self._fetch_prefix_size_async(game.id, pfx)

            # Launch Options
            self._exe_entry.set_text(game.exe)
            self._workdir_entry.set_text(game.workdir)
            self._args_entry.set_text(
                " ".join(shlex.quote(a) for a in game.args) if game.args else ""
            )
            self._env_entry.set_text(format_env_string(game.env))
            self._icon_entry.set_text(game.icon)
            self._notes_entry.set_text(game.notes)
        finally:
            self._loading_game = False

    def _apply_last_played_ui(self, iso_str: str) -> None:
        formatted = format_last_played(iso_str)
        if formatted:
            self._hero_last_played_lbl.set_text(t("library.last_played", date=formatted))
            self._hero_last_played_lbl.set_visible(True)
        else:
            self._hero_last_played_lbl.set_text("")
            self._hero_last_played_lbl.set_visible(False)

    def _set_hero_icon(self, icon_path: str) -> None:
        self._hero_icon_box.remove(self._hero_icon)
        self._hero_icon = make_game_icon(icon_path, pixel_size=72)
        self._hero_icon_box.append(self._hero_icon)

    def _fetch_prefix_size_async(self, game_id: str, prefix_path: Path) -> None:
        def _done(sz: int) -> None:
            if self._destroyed:
                return
            if self._selected_game_id == game_id:
                self._prefix_size_badge.set_text(format_bytes(sz))

        run_in_thread(
            lambda: prefix_disk_usage(prefix_path),
            on_done=_done,
            on_error=lambda _e: _done(0),
        )

    def _apply_running_ui(self, running: bool) -> None:
        self._status_pill.remove_css_class("status-pill-running")
        self._status_pill.remove_css_class("status-pill-stopped")
        self._play_stop_btn.remove_css_class("suggested-action")
        self._play_stop_btn.remove_css_class("destructive-action")

        if running:
            self._status_pill.set_text(t("status.running"))
            self._status_pill.add_css_class("status-pill-running")
            self._play_stop_btn.set_label(t("action.stop"))
            self._play_stop_btn.add_css_class("destructive-action")
        else:
            self._status_pill.set_text(t("status.stopped"))
            self._status_pill.add_css_class("status-pill-stopped")
            self._play_stop_btn.set_label(t("action.play"))
            self._play_stop_btn.add_css_class("suggested-action")

    def _sync_game_running_widgets(self, game_id: str, running: bool) -> None:
        card = self._game_cards.get(game_id)
        if card is not None:
            card.set_running(running)
        row = self._game_list_rows.get(game_id)
        if row is not None:
            row.set_running(running)
        if self._selected_game_id == game_id:
            self._apply_running_ui(running)

    def _set_game_play_busy(self, game_id: str, label: str | None) -> None:
        card = self._game_cards.get(game_id)
        if card is not None:
            card.set_play_busy(label)
        row = self._game_list_rows.get(game_id)
        if row is not None:
            row.set_play_busy(label)
        if self._selected_game_id == game_id:
            if label is None:
                self._play_stop_btn.set_sensitive(True)
            else:
                self._play_stop_btn.set_sensitive(False)
                self._play_stop_btn.set_label(label)

    def _on_resolution_combo_changed(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        if self._loading_game:
            return
        sel = selected_combo_key(self._res_combo, self._res_keys, "1920x1080")
        is_custom = sel == "custom"
        self._custom_res_entry.set_visible(is_custom)
        if not is_custom:
            self._save_current_game()

    def _on_setting_changed(self, *_args: object) -> None:
        if self._loading_game:
            return
        self._save_current_game()

    def _on_text_setting_changed(self, *_args: object) -> None:
        if self._loading_game:
            return
        self._cancel_pending_save()
        self._save_debounce_id = GLib.timeout_add(350, self._flush_debounced_save)

    def _cancel_pending_save(self) -> None:
        if self._save_debounce_id:
            GLib.source_remove(self._save_debounce_id)
            self._save_debounce_id = 0

    def _flush_debounced_save(self) -> bool:
        self._save_debounce_id = 0
        if self._destroyed:
            return False
        self._save_current_game()
        return False

    def _save_current_game(self) -> None:
        gid = self._selected_game_id
        if gid is None or gid not in self._config.games:
            return
        existing = self._config.games[gid]

        res_key = selected_combo_key(self._res_combo, self._res_keys, existing.resolution)
        if res_key == "custom":
            raw_res = self._custom_res_entry.get_text().strip()
            try:
                resolution = format_resolution(raw_res)
            except ValueError:
                return
        else:
            resolution = res_key

        args_raw = self._args_entry.get_text().strip()
        try:
            args = shlex.split(args_raw) if args_raw else []
        except ValueError:
            args = args_raw.split()

        updated = GameEntry(
            id=existing.id,
            name=existing.name,
            exe=self._exe_entry.get_text().strip() or existing.exe,
            workdir=self._workdir_entry.get_text().strip(),
            prefix=existing.prefix,
            icon=self._icon_entry.get_text().strip(),
            runner=selected_combo_key(self._runner_combo, self._runner_keys, "auto"),
            window_mode=selected_combo_key(self._wm_combo, self._wm_keys, "windowed"),
            resolution=resolution,
            renderer=selected_combo_key(self._renderer_combo, self._renderer_keys, "dxvk"),
            vkd3d=self._vkd3d_switch.get_active(),
            display_driver=selected_combo_key(self._driver_combo, self._driver_keys, "xwayland"),
            dxvk_vsync=selected_combo_key(self._vsync_combo, self._vsync_keys, "off"),
            fps_limit=int(self._fps_spin.get_value()),
            dxvk_hud=selected_combo_key(self._hud_combo, self._hud_keys, "none"),
            args=args,
            env=parse_env_string(self._env_entry.get_text()),
            notes=self._notes_entry.get_text(),
            favorite=existing.favorite,
            last_played=existing.last_played,
        )

        self._config = update_config(self.paths, lambda c: c.games.__setitem__(gid, updated))
        self._hero_meta_chip.set_text(format_game_subtitle(updated))
        card = self._game_cards.get(gid)
        if card is not None:
            card.update_game(updated)
        row = self._game_list_rows.get(gid)
        if row is not None:
            row.update_game(updated)
        if updated.icon != existing.icon:
            self._set_hero_icon(updated.icon)

    # ------------------------------------------------------------------
    # Live Running Status Polling (background thread)
    # ------------------------------------------------------------------

    def _on_poll_timeout(self) -> bool:
        if self._destroyed:
            self._poll_source_id = 0
            return False
        if self._poll_in_flight:
            return True
        games_snapshot = [
            (gid, resolve_managed_prefix(self.paths, g.prefix))
            for gid, g in self._config.games.items()
        ]
        if not games_snapshot:
            return True

        self._poll_in_flight = True

        def _work() -> dict[str, bool]:
            return {
                gid: is_prefix_running(pfx, runtimes_dir=self.paths.runtimes_dir)
                for gid, pfx in games_snapshot
            }

        def _done(results: dict[str, bool]) -> None:
            self._poll_in_flight = False
            if self._destroyed:
                return
            changed = results != self._running_map
            self._running_map = results
            if self._library_filter == "running" and changed:
                self._rebuild_library_views()
                if self._selected_game_id is not None:
                    self._apply_running_ui(results.get(self._selected_game_id, False))
            else:
                for gid, is_run in results.items():
                    self._sync_game_running_widgets(gid, is_run)

        def _err(_exc: Exception) -> None:
            self._poll_in_flight = False

        run_in_thread(_work, on_done=_done, on_error=_err)
        return True

    # ------------------------------------------------------------------
    # Play / Stop & Tools
    # ------------------------------------------------------------------

    def _on_game_play_stop_requested(self, game_id: str) -> None:
        game = self._config.games.get(game_id)
        if game is None:
            return
        if self._running_map.get(game.id, False):
            self._stop_game(game)
        else:
            self._launch_game(game)

    def _on_play_stop_clicked(self, _btn: Gtk.Button) -> None:
        game = self._current_game()
        if game is None:
            return
        if self._running_map.get(game.id, False):
            self._stop_game(game)
        else:
            self._launch_game(game)

    def _launch_game(self, game: GameEntry) -> None:
        if not game.exe or not Path(game.exe).is_file():
            self.show_toast(t("toast.missing_exe", path=game.exe or t("common.not_set")))
            return

        registry = RunnerRegistry(self.paths)
        runner_choice = (
            game.runner if game.runner != "auto" else self._config.settings.default_runner
        )
        if registry.resolve(runner_choice) is None:
            self.show_toast(t("toast.no_runner"))
            return

        self._set_game_play_busy(game.id, t("action.starting"))

        def _work() -> None:
            runner = registry.get_backend(runner_choice)
            mgr = RuntimeManager(self.paths)
            pfx = resolve_managed_prefix(self.paths, game.prefix)
            if not (pfx / "drive_c").is_dir():
                runner.init_prefix(
                    pfx,
                    dxvk_dir=mgr.get_active_dxvk_dir(),
                    vkd3d_dir=mgr.get_active_vkd3d_dir(),
                    enable_dxvk=(game.renderer == "dxvk"),
                    enable_vkd3d=game.vkd3d,
                )
            spec = runner.build_launch_spec(
                game,
                self.paths,
                dxvk_dir=mgr.get_active_dxvk_dir(),
                vkd3d_dir=mgr.get_active_vkd3d_dir(),
                apply_overlays=True,
            )
            runner.launch_async(spec)

        def _done(_res: object) -> None:
            if self._destroyed:
                return
            ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

            def _record_last_played(cfg: LibraryConfig) -> None:
                if game.id in cfg.games:
                    cfg.games[game.id].last_played = ts

            self._config = update_config(self.paths, _record_last_played)
            updated = self._config.games.get(game.id)
            self._set_game_play_busy(game.id, None)
            self._running_map[game.id] = True
            if self._library_filter == "running" or self._library_sort == "recent":
                self._rebuild_library_views()
            else:
                if updated is not None:
                    card = self._game_cards.get(game.id)
                    if card is not None:
                        card.update_game(updated)
                    row = self._game_list_rows.get(game.id)
                    if row is not None:
                        row.update_game(updated)
                self._sync_game_running_widgets(game.id, True)
            if self._selected_game_id == game.id:
                self._apply_running_ui(True)
                if updated is not None:
                    self._apply_last_played_ui(updated.last_played)
            self.show_toast(t("toast.launched", name=game.name))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._set_game_play_busy(game.id, None)
            self._sync_game_running_widgets(game.id, False)
            self.show_toast(t("toast.launch_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _stop_game(self, game: GameEntry) -> None:
        self._set_game_play_busy(game.id, t("action.stopping"))

        def _work() -> bool:
            pfx = resolve_managed_prefix(self.paths, game.prefix)
            info = RunnerRegistry(self.paths).resolve(game.runner)
            return stop_prefix(
                pfx,
                wineserver_bin=info.wineserver_bin if info else None,
                wineboot_bin=info.wineboot_bin if info else None,
                runtimes_dir=self.paths.runtimes_dir,
            )

        def _done(stopped: bool) -> None:
            if self._destroyed:
                return
            self._set_game_play_busy(game.id, None)
            self._running_map[game.id] = not stopped
            if self._library_filter == "running":
                self._rebuild_library_views()
                if self._selected_game_id == game.id:
                    self._apply_running_ui(not stopped)
            else:
                self._sync_game_running_widgets(game.id, not stopped)
            self.show_toast(
                t("toast.stopped", name=game.name)
                if stopped
                else t("toast.stop_failed", name=game.name)
            )

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._set_game_play_busy(game.id, None)
            self._sync_game_running_widgets(game.id, self._running_map.get(game.id, False))
            self.show_toast(t("toast.stop_failed", name=f"{game.name}: {exc}"))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_copy_prefix_path(self, _btn: Gtk.Button) -> None:
        game = self._current_game()
        if game is None:
            return
        pfx = resolve_managed_prefix(self.paths, game.prefix)
        copy_text_to_clipboard(self, str(pfx))
        self.show_toast(t("common.copied"))

    def _on_open_prefix_folder(self) -> None:
        game = self._current_game()
        if game is None:
            return
        pfx = resolve_managed_prefix(self.paths, game.prefix)
        pfx.mkdir(parents=True, exist_ok=True)
        open_path_xdg(pfx, on_error=self.show_toast)

    def _on_run_winecfg(self) -> None:
        game = self._current_game()
        if game is None:
            return
        self._run_tool_in_prefix(game, "winecfg")

    def _on_run_exe_in_prefix(self) -> None:
        game = self._current_game()
        if game is None:
            return
        flt = build_file_filter(t("chooser.filter_exe"), (".exe",))
        pfx = resolve_managed_prefix(self.paths, game.prefix)
        initial = (pfx / "drive_c") if (pfx / "drive_c").is_dir() else pfx
        choose_file(
            self,
            t("chooser.select_exe"),
            lambda p: self._run_tool_in_prefix(game, p),
            filters=[flt],
            initial_folder=initial,
        )

    def _run_tool_in_prefix(self, game: GameEntry, tool: str | Path) -> None:
        registry = RunnerRegistry(self.paths)
        runner_choice = (
            game.runner if game.runner != "auto" else self._config.settings.default_runner
        )
        if registry.resolve(runner_choice) is None:
            self.show_toast(t("toast.no_runner"))
            return

        def _work() -> None:
            runner = registry.get_backend(runner_choice)
            pfx = resolve_managed_prefix(self.paths, game.prefix)
            spec = runner.build_tool_spec(pfx, tool)
            runner.launch_async(spec)

        run_in_thread(
            _work,
            on_done=lambda _r: self.show_toast(t("toast.tool_started", tool=Path(str(tool)).name)),
            on_error=lambda e: self.show_toast(t("toast.tool_failed", error=str(e))),
        )

    def _on_clone_prefix(self) -> None:
        game = self._current_game()
        if game is None:
            return
        if self._running_map.get(game.id, False):
            self.show_toast(t("toast.clone_running"))
            return

        self._clone_btn.set_sensitive(False)

        def _work() -> GameEntry:
            cfg = load_config(self.paths)
            idx = 2
            new_slug = slugify_id(f"{game.id[:56]}-copy")
            while new_slug in cfg.games or (self.paths.prefixes_dir / new_slug).exists():
                new_slug = slugify_id(f"{game.id[:52]}-copy-{idx}")
                idx += 1

            src_pfx = resolve_managed_prefix(self.paths, game.prefix)
            dst_pfx = clone_prefix_cow(self.paths, src_pfx, new_slug)

            # Remap exe/workdir if they lived inside the old prefix
            new_exe = (
                game.exe.replace(str(src_pfx), str(dst_pfx))
                if str(src_pfx) in game.exe
                else game.exe
            )
            new_wd = (
                game.workdir.replace(str(src_pfx), str(dst_pfx))
                if str(src_pfx) in game.workdir
                else game.workdir
            )
            cloned = GameEntry(
                id=new_slug,
                name=f"{game.name} (Copy)",
                exe=new_exe,
                workdir=new_wd,
                prefix=new_slug,
                icon=game.icon,
                runner=game.runner,
                window_mode=game.window_mode,
                resolution=game.resolution,
                renderer=game.renderer,
                vkd3d=game.vkd3d,
                display_driver=game.display_driver,
                dxvk_vsync=game.dxvk_vsync,
                fps_limit=game.fps_limit,
                dxvk_hud=game.dxvk_hud,
                args=list(game.args),
                env=dict(game.env),
                notes=game.notes,
            )
            update_config(self.paths, lambda c: c.games.__setitem__(cloned.id, cloned))
            return cloned

        def _done(cloned: GameEntry) -> None:
            if self._destroyed:
                return
            self._clone_btn.set_sensitive(True)
            self._reload_library(select_id=cloned.id)
            self.show_toast(t("toast.cloned", name=cloned.name))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._clone_btn.set_sensitive(True)
            self.show_toast(t("toast.clone_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_view_log(self) -> None:
        game = self._current_game()
        if game is None:
            return
        dlg = LogViewerDialog(self.paths, game.prefix)
        dlg.present(self)

    def _on_delete_game(self) -> None:
        game = self._current_game()
        if game is None:
            return

        def _after_delete(_gid: str, deleted_prefix: bool) -> None:
            if self._library_nav.get_visible_page() is self._detail_nav_page:
                self._library_nav.pop()
            self._reload_library()
            msg = (
                t("toast.game_deleted", name=game.name)
                if deleted_prefix
                else t("toast.game_removed", name=game.name)
            )
            self.show_toast(msg)

        dlg = DeleteGameDialog(self.paths, game, on_deleted=_after_delete)
        dlg.present(self)

    # ------------------------------------------------------------------
    # Launch Options File Choosers
    # ------------------------------------------------------------------

    def _on_browse_game_exe(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(t("chooser.filter_exe"), (".exe",))
        cur = (
            Path(self._exe_entry.get_text().strip()).parent
            if self._exe_entry.get_text().strip()
            else None
        )
        choose_file(
            self,
            t("chooser.select_exe"),
            lambda p: self._exe_entry.set_text(str(p)),
            filters=[flt],
            initial_folder=cur,
        )

    def _on_browse_game_workdir(self, _btn: Gtk.Button) -> None:
        cur = (
            Path(self._workdir_entry.get_text().strip())
            if self._workdir_entry.get_text().strip()
            else None
        )
        choose_folder(
            self,
            t("chooser.select_folder"),
            lambda p: self._workdir_entry.set_text(str(p)),
            initial_folder=cur,
        )

    def _on_browse_game_icon(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(
            t("chooser.filter_images"), (".png", ".svg", ".ico", ".jpg", ".jpeg")
        )
        choose_file(
            self,
            t("chooser.select_icon"),
            lambda p: self._icon_entry.set_text(str(p)),
            filters=[flt],
        )

    # ------------------------------------------------------------------
    # Dialog & Tab Launchers
    # ------------------------------------------------------------------

    def open_installer_dialog(self, installer_file: Path | None = None) -> InstallerDialog:
        def _on_installed(game_id: str) -> None:
            self._reload_library(select_id=game_id)
            game = self._config.games.get(game_id)
            if game is not None:
                self.show_toast(t("toast.game_added", name=game.name))

        dlg = InstallerDialog(
            self.paths,
            installer_file=installer_file,
            on_installed=_on_installed,
        )
        dlg.present(self)
        return dlg

    def open_add_game_dialog(self) -> AddGameDialog:
        def _on_added(game_id: str) -> None:
            self._reload_library(select_id=game_id)
            game = self._config.games.get(game_id)
            if game is not None:
                self.show_toast(t("toast.game_added", name=game.name))

        dlg = AddGameDialog(self.paths, on_added=_on_added)
        dlg.present(self)
        return dlg

    def open_lan_dialog(self) -> LanView:
        """Switch to the embedded Virtual LAN tab, activate it, and return LanView."""
        self.show_tab("lan")
        self._lan_view.activate_view()
        return self._lan_view

    def _apply_lan_ui(self, connected: bool) -> None:
        if self._destroyed:
            return
        self._lan_connected = connected
        lan_page = getattr(self, "_lan_page", None)
        if lan_page is not None:
            lan_page.set_needs_attention(connected)
        pill = getattr(self, "_lan_header_pill", None)
        if pill is None:
            return
        pill.remove_css_class("status-pill-running")
        pill.remove_css_class("status-pill-stopped")
        if connected:
            pill.set_text(t("lan.status_online_short"))
            pill.add_css_class("status-pill-running")
        else:
            pill.set_text(t("lan.status_offline_short"))
            pill.add_css_class("status-pill-stopped")

    def _refresh_lan_status_async(self) -> None:
        def _work() -> LanStatus:
            return self.lan_manager.get_status()

        def _done(status: LanStatus) -> None:
            if self._destroyed:
                return
            self._apply_lan_ui(status.running)

        run_in_thread(_work, on_done=_done)

    def open_runtime_dialog(self) -> RuntimeView:
        """Switch to the embedded Runtimes tab, refresh it, and return RuntimeView."""
        self.show_tab("runtimes")
        self._runtime_view.refresh()
        return self._runtime_view

    def open_preferences_dialog(self) -> PreferencesDialog:
        def _on_lang_changed(_lang: str) -> None:
            self.show_toast(t("toast.language_changed"))

        dlg = PreferencesDialog(
            self.paths,
            on_language_changed=_on_lang_changed,
            on_check_updates=lambda: self.check_for_updates(force=True),
            on_theme_changed=self._sync_theme_selector,
        )
        dlg.present(self)
        return dlg

    def open_shortcuts_window(self) -> Gtk.ShortcutsWindow:
        win = build_shortcuts_window(self)
        win.present()
        return win

    def open_about_dialog(self) -> Adw.AboutDialog:
        about = Adw.AboutDialog(
            application_name=t("app.name"),
            application_icon=APP_ID,
            version=__version__,
            comments=t("about.comments"),
            website=GITHUB_URL,
            issue_url=f"{GITHUB_URL}/issues",
            license_type=Gtk.License.GPL_3_0,
            developer_name="Vitrine Contributors",
        )
        about.present(self)
        return about

    # ------------------------------------------------------------------
    # Utilities & Teardown
    # ------------------------------------------------------------------

    def show_toast(self, message: str) -> None:
        if self._destroyed:
            return
        self._toast_overlay.add_toast(Adw.Toast(title=esc(message)))

    def cleanup_lan(
        self,
        *,
        raise_on_error: bool = False,
        stop_if_running: bool = False,
    ) -> None:
        should_stop = (
            self._lan_started_by_app
            or self.lan_manager._proc is not None
            or (stop_if_running and self.lan_manager.is_running())
        )
        if not should_stop:
            return
        if raise_on_error:
            self.lan_manager.stop()
            self._lan_started_by_app = False
            self._active_lan_room = None
            return
        self._lan_started_by_app = False
        self._active_lan_room = None
        with contextlib.suppress(Exception):
            self.lan_manager.stop()

    def _cancel_timers(self) -> None:
        self._cancel_pending_save()
        if self._poll_source_id:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = 0
        if self._update_check_timer_id:
            GLib.source_remove(self._update_check_timer_id)
            self._update_check_timer_id = 0

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self._on_destroy(self)
        return False

    def _on_destroy(self, _widget: Gtk.Widget) -> None:
        self._destroyed = True
        self._lan_view.dispose_view()
        self._runtime_view.dispose_view()
        self._cancel_timers()
        self.cleanup_lan()
