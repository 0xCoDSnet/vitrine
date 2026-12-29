"""Main window for Vitrine (Adw.NavigationSplitView, library sidebar, game detail view)."""

from __future__ import annotations

import contextlib
import os
import shlex
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from vitrine import __version__
from vitrine.core.config import (
    DISPLAY_DRIVERS,
    DXVK_HUD_MODES,
    DXVK_VSYNC_MODES,
    RENDERERS,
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
    build_file_filter,
    choose_file,
    choose_folder,
    copy_text_to_clipboard,
    esc,
    format_bytes,
    format_env_string,
    format_game_subtitle,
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
from vitrine.ui.lan_dialog import LanDialog
from vitrine.ui.runtime_dialog import RuntimeDialog

_KIND_DISPLAY: dict[str, str] = {
    "wine": "Wine",
    "dxvk": "DXVK",
    "vkd3d": "VKD3D-Proton",
    "easytier": "EasyTier",
}


class _GameSidebarRow(Gtk.ListBoxRow):
    """Sidebar row displaying game icon, bold title, concise subtitle, and live status dot."""

    def __init__(self, game: GameEntry, running: bool = False) -> None:
        super().__init__()
        self.game_id = game.id
        self._game = game

        outer = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=8,
            margin_bottom=8,
            margin_start=8,
            margin_end=8,
        )

        self._icon = make_game_icon(game.icon, pixel_size=32)
        outer.append(self._icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)

        self._title_lbl = Gtk.Label(
            label=game.name,
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._title_lbl.add_css_class("heading")
        text_box.append(self._title_lbl)

        self._sub_lbl = Gtk.Label(
            label=format_game_subtitle(game),
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._sub_lbl.add_css_class("dim-label")
        self._sub_lbl.add_css_class("caption")
        text_box.append(self._sub_lbl)

        outer.append(text_box)

        self._dot = Gtk.Box(valign=Gtk.Align.CENTER)
        self.set_running(running)
        outer.append(self._dot)

        self.set_child(outer)

    def update_game(self, game: GameEntry) -> None:
        self._game = game
        self._title_lbl.set_text(game.name)
        self._sub_lbl.set_text(format_game_subtitle(game))
        new_icon = make_game_icon(game.icon, pixel_size=32)
        parent = self._icon.get_parent()
        if isinstance(parent, Gtk.Box):
            parent.remove(self._icon)
            parent.prepend(new_icon)
            self._icon = new_icon

    def set_running(self, running: bool) -> None:
        self._dot.remove_css_class("status-dot-running")
        self._dot.remove_css_class("status-dot-stopped")
        self._dot.add_css_class("status-dot-running" if running else "status-dot-stopped")


class MainWindow(Adw.ApplicationWindow):
    """Primary Vitrine window with NavigationSplitView sidebar and game detail pane."""

    def __init__(
        self,
        application: Adw.Application,
        paths: AppPaths,
    ) -> None:
        super().__init__(
            application=application,
            title=t("app.name"),
            default_width=1020,
            default_height=700,
        )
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
        self._sidebar_rows: dict[str, _GameSidebarRow] = {}
        self._loading_game = False
        self._poll_in_flight = False
        self._poll_source_id: int = 0
        self._update_check_timer_id: int = 0
        self._save_debounce_id: int = 0
        self._auto_setup_busy: bool = False
        self._update_busy: bool = False
        self._pending_update_report: UpdateReport | None = None
        self._pending_app_update: AppUpdateInfo | None = None
        self._update_ready_restart: bool = False
        self._res_keys: list[str] = []
        self._runner_keys: list[str] = []

        self._setup_actions()
        self._build_ui()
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
    # Actions
    # ------------------------------------------------------------------

    def _setup_actions(self) -> None:
        actions = [
            ("install-game", lambda _a, _p: self.open_installer_dialog()),
            ("add-game", lambda _a, _p: self.open_add_game_dialog()),
            ("open-lan", lambda _a, _p: self.open_lan_dialog()),
            ("open-runtimes", lambda _a, _p: self.open_runtime_dialog()),
            ("check-updates", lambda _a, _p: self.check_for_updates(force=True)),
            ("open-preferences", lambda _a, _p: self.open_preferences_dialog()),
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

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self._toast_overlay = Adw.ToastOverlay()
        self._split_view = Adw.NavigationSplitView()
        self._split_view.set_min_sidebar_width(260)
        self._split_view.set_max_sidebar_width(340)

        self._split_view.set_sidebar(self._build_sidebar())
        self._split_view.set_content(self._build_content())

        self._toast_overlay.set_child(self._split_view)
        self.set_content(self._toast_overlay)

    def _build_sidebar(self) -> Adw.NavigationPage:
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=t("app.name")))

        # '+' MenuButton
        add_menu = Gio.Menu()
        add_menu.append(t("menu.install_game"), "win.install-game")
        add_menu.append(t("menu.add_existing"), "win.add-game")
        add_btn = Gtk.MenuButton(
            icon_name="list-add-symbolic",
            menu_model=add_menu,
            tooltip_text=t("menu.install_game"),
        )
        header.pack_start(add_btn)

        # Runtime Manager button
        rt_btn = Gtk.Button(
            icon_name="folder-download-symbolic",
            tooltip_text=t("menu.runtime_manager"),
        )
        rt_btn.connect("clicked", lambda _b: self.open_runtime_dialog())
        header.pack_end(rt_btn)

        # Search toggle button
        self._search_toggle = Gtk.ToggleButton(
            icon_name="system-search-symbolic",
            tooltip_text=t("sidebar.search_placeholder"),
        )
        header.pack_end(self._search_toggle)

        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._search_entry = Gtk.SearchEntry(
            placeholder_text=t("sidebar.search_placeholder"),
        )
        self._search_entry.connect("search-changed", self._on_search_changed)

        self._search_bar = Gtk.SearchBar()
        self._search_bar.set_child(self._search_entry)
        self._search_bar.connect_entry(self._search_entry)
        self._search_toggle.bind_property(
            "active",
            self._search_bar,
            "search-mode-enabled",
            Gio.SettingsBindFlags.DEFAULT | 2,  # BIDIRECTIONAL
        )
        box.append(self._search_bar)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        self._sidebar_list = Gtk.ListBox()
        self._sidebar_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._sidebar_list.add_css_class("navigation-sidebar")
        self._sidebar_list.set_filter_func(self._filter_sidebar_row)
        self._sidebar_list.connect("row-selected", self._on_sidebar_row_selected)
        scrolled.set_child(self._sidebar_list)
        box.append(scrolled)

        toolbar.set_content(box)
        return Adw.NavigationPage(
            title=t("sidebar.title"),
            tag="sidebar",
            child=toolbar,
        )

    def _build_content(self) -> Adw.NavigationPage:
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        app_menu = Gio.Menu()
        app_menu.append(t("menu.lan"), "win.open-lan")
        app_menu.append(t("menu.runtime_manager"), "win.open-runtimes")
        app_menu.append(t("menu.check_updates"), "win.check-updates")
        app_menu.append(t("menu.preferences"), "win.open-preferences")
        app_menu.append(t("menu.about"), "win.open-about")

        menu_btn = Gtk.MenuButton(
            icon_name="open-menu-symbolic",
            menu_model=app_menu,
        )
        header.pack_end(menu_btn)

        self._lan_btn = Gtk.Button(
            icon_name="network-workgroup-symbolic",
            tooltip_text=t("menu.lan_tooltip"),
        )
        self._lan_btn.connect("clicked", lambda _b: self.open_lan_dialog())
        header.pack_end(self._lan_btn)
        toolbar.add_top_bar(header)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        # Smart update banner (above missing-runner banner)
        self._update_banner = Adw.Banner(
            title="",
            button_label="",
            revealed=False,
        )
        self._update_banner.connect("button-clicked", self._on_update_banner_clicked)
        outer.append(self._update_banner)

        # Missing Wine runner 1-click auto-setup banner
        self._runner_banner = Adw.Banner(
            title=t("banner.no_runner"),
            button_label=t("banner.setup_auto_btn"),
            revealed=False,
        )
        self._runner_banner.connect("button-clicked", self._on_auto_setup_clicked)
        outer.append(self._runner_banner)

        self._content_stack = Gtk.Stack()
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content_stack.set_vexpand(True)
        self._content_stack.add_named(self._build_empty_state(), "empty")
        self._content_stack.add_named(self._build_detail_state(), "detail")
        outer.append(self._content_stack)

        toolbar.set_content(outer)
        return Adw.NavigationPage(
            title=t("app.name"),
            tag="content",
            child=toolbar,
        )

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

        status.set_child(btn_box)
        return status

    def _build_detail_state(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=760,
            margin_top=18,
            margin_bottom=28,
            margin_start=20,
            margin_end=20,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        # ---- Hero Card ----
        hero_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        hero_card.add_css_class("card")
        hero_card.add_css_class("hero-card")

        self._hero_icon_box = Gtk.Box(valign=Gtk.Align.CENTER)
        self._hero_icon = make_game_icon("", pixel_size=64)
        self._hero_icon_box.append(self._hero_icon)
        hero_card.append(self._hero_icon_box)

        title_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, valign=Gtk.Align.CENTER)
        title_col.set_hexpand(True)

        self._hero_title = Gtk.Label(
            label="",
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self._hero_title.add_css_class("title-1")
        title_col.append(self._hero_title)

        pill_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_pill = Gtk.Label(label=t("status.stopped"))
        self._status_pill.add_css_class("status-pill-stopped")
        pill_row.append(self._status_pill)
        title_col.append(pill_row)
        hero_card.append(title_col)

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, valign=Gtk.Align.CENTER)

        self._play_stop_btn = Gtk.Button(label=t("action.play"))
        self._play_stop_btn.add_css_class("suggested-action")
        self._play_stop_btn.add_css_class("pill")
        self._play_stop_btn.connect("clicked", self._on_play_stop_clicked)
        actions_box.append(self._play_stop_btn)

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

    def _refresh_runner_banner(self) -> None:
        has_runner = RunnerRegistry(self.paths).resolve("auto") is not None
        self._runner_banner.set_revealed(not has_runner)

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
                if rt_result.easytier_needs_cap_refresh:
                    self.show_toast(t("update.toast_runtimes_updated_cap", items=items))
                else:
                    self.show_toast(t("update.toast_runtimes_updated", items=items))

            if report.app is not None:
                self._pending_app_update = report.app
                if not self._update_ready_restart:
                    self._configure_app_update_banner(report.app)
                return

            self._pending_app_update = None
            pending_runtimes = [r for r in report.runtimes if r.is_update]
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
        target_id = select_id or self._selected_game_id

        while (child := self._sidebar_list.get_first_child()) is not None:
            self._sidebar_list.remove(child)
        self._sidebar_rows.clear()

        sorted_games = sorted(self._config.games.values(), key=lambda g: g.name.lower())
        for game in sorted_games:
            row = _GameSidebarRow(game, running=self._running_map.get(game.id, False))
            self._sidebar_rows[game.id] = row
            self._sidebar_list.append(row)

        if not sorted_games:
            self._selected_game_id = None
            self._content_stack.set_visible_child_name("empty")
            return

        chosen_id = target_id if (target_id and target_id in self._sidebar_rows) else sorted_games[0].id
        self._sidebar_list.select_row(self._sidebar_rows[chosen_id])

    def _filter_sidebar_row(self, row: Gtk.ListBoxRow) -> bool:
        query = self._search_entry.get_text().strip().lower()
        if not query:
            return True
        if isinstance(row, _GameSidebarRow):
            game = self._config.games.get(row.game_id)
            if game is not None:
                return query in game.name.lower() or query in game.id.lower()
        return True

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._sidebar_list.invalidate_filter()

    def _on_sidebar_row_selected(
        self,
        _listbox: Gtk.ListBox,
        row: Gtk.ListBoxRow | None,
    ) -> None:
        if not isinstance(row, _GameSidebarRow):
            self._selected_game_id = None
            self._content_stack.set_visible_child_name("empty")
            return
        self._load_game_detail(row.game_id)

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
            self._content_stack.set_visible_child_name("empty")
            return

        self._cancel_pending_save()
        self._loading_game = True
        try:
            self._selected_game_id = game_id
            self._content_stack.set_visible_child_name("detail")

            # Hero
            self._hero_title.set_text(game.name)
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
            self._args_entry.set_text(" ".join(shlex.quote(a) for a in game.args) if game.args else "")
            self._env_entry.set_text(format_env_string(game.env))
            self._icon_entry.set_text(game.icon)
        finally:
            self._loading_game = False

    def _set_hero_icon(self, icon_path: str) -> None:
        self._hero_icon_box.remove(self._hero_icon)
        self._hero_icon = make_game_icon(icon_path, pixel_size=64)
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
            notes=existing.notes,
        )

        self._config = update_config(self.paths, lambda c: c.games.__setitem__(gid, updated))
        row = self._sidebar_rows.get(gid)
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
            self._running_map = results
            for gid, is_run in results.items():
                row = self._sidebar_rows.get(gid)
                if row is not None:
                    row.set_running(is_run)
            if self._selected_game_id in results:
                self._apply_running_ui(results[self._selected_game_id])

        def _err(_exc: Exception) -> None:
            self._poll_in_flight = False

        run_in_thread(_work, on_done=_done, on_error=_err)
        return True

    # ------------------------------------------------------------------
    # Play / Stop & Tools
    # ------------------------------------------------------------------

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
        runner_choice = game.runner if game.runner != "auto" else self._config.settings.default_runner
        if registry.resolve(runner_choice) is None:
            self.show_toast(t("toast.no_runner"))
            return

        self._play_stop_btn.set_sensitive(False)
        self._play_stop_btn.set_label(t("action.starting"))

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
            self._play_stop_btn.set_sensitive(True)
            self._running_map[game.id] = True
            if self._selected_game_id == game.id:
                self._apply_running_ui(True)
            row = self._sidebar_rows.get(game.id)
            if row is not None:
                row.set_running(True)
            self.show_toast(t("toast.launched", name=game.name))

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._play_stop_btn.set_sensitive(True)
            if self._selected_game_id == game.id:
                self._apply_running_ui(False)
            self.show_toast(t("toast.launch_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _stop_game(self, game: GameEntry) -> None:
        self._play_stop_btn.set_sensitive(False)
        self._play_stop_btn.set_label(t("action.stopping"))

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
            self._play_stop_btn.set_sensitive(True)
            self._running_map[game.id] = not stopped
            if self._selected_game_id == game.id:
                self._apply_running_ui(not stopped)
            row = self._sidebar_rows.get(game.id)
            if row is not None:
                row.set_running(not stopped)
            self.show_toast(
                t("toast.stopped", name=game.name) if stopped else t("toast.stop_failed", name=game.name)
            )

        def _err(exc: Exception) -> None:
            if self._destroyed:
                return
            self._play_stop_btn.set_sensitive(True)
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
        runner_choice = game.runner if game.runner != "auto" else self._config.settings.default_runner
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
            new_exe = game.exe.replace(str(src_pfx), str(dst_pfx)) if str(src_pfx) in game.exe else game.exe
            new_wd = game.workdir.replace(str(src_pfx), str(dst_pfx)) if str(src_pfx) in game.workdir else game.workdir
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
        cur = Path(self._exe_entry.get_text().strip()).parent if self._exe_entry.get_text().strip() else None
        choose_file(
            self,
            t("chooser.select_exe"),
            lambda p: self._exe_entry.set_text(str(p)),
            filters=[flt],
            initial_folder=cur,
        )

    def _on_browse_game_workdir(self, _btn: Gtk.Button) -> None:
        cur = Path(self._workdir_entry.get_text().strip()) if self._workdir_entry.get_text().strip() else None
        choose_folder(
            self,
            t("chooser.select_folder"),
            lambda p: self._workdir_entry.set_text(str(p)),
            initial_folder=cur,
        )

    def _on_browse_game_icon(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(t("chooser.filter_images"), (".png", ".svg", ".ico", ".jpg", ".jpeg"))
        choose_file(
            self,
            t("chooser.select_icon"),
            lambda p: self._icon_entry.set_text(str(p)),
            filters=[flt],
        )

    # ------------------------------------------------------------------
    # Dialog Launchers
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

    def open_lan_dialog(self) -> LanDialog:
        def _get_room() -> LanRoomConfig | None:
            return self._active_lan_room

        def _set_room(cfg: LanRoomConfig | None) -> None:
            self._active_lan_room = cfg
            self._lan_started_by_app = cfg is not None

        dlg = LanDialog(
            self.paths,
            self.runtime_manager,
            self.lan_manager,
            room_store=self.lan_room_store,
            active_room_getter=_get_room,
            active_room_setter=_set_room,
            on_status_changed=self._apply_lan_ui,
            on_open_runtimes=self.open_runtime_dialog,
        )
        dlg.present(self)
        return dlg

    def _apply_lan_ui(self, connected: bool) -> None:
        if self._destroyed:
            return
        self._lan_connected = connected
        if connected:
            self._lan_btn.add_css_class("suggested-action")
            self._lan_btn.set_tooltip_text(t("menu.lan_active_tooltip"))
        else:
            self._lan_btn.remove_css_class("suggested-action")
            self._lan_btn.set_tooltip_text(t("menu.lan_tooltip"))

    def _refresh_lan_status_async(self) -> None:
        def _work() -> LanStatus:
            return self.lan_manager.get_status()

        def _done(status: LanStatus) -> None:
            if self._destroyed:
                return
            self._apply_lan_ui(status.running)

        run_in_thread(_work, on_done=_done)

    def open_runtime_dialog(self) -> RuntimeDialog:
        dlg = RuntimeDialog(
            self.paths,
            on_changed=self._refresh_runners,
            is_lan_active_cb=self.lan_manager.is_running,
        )
        dlg.present(self)
        return dlg

    def open_preferences_dialog(self) -> PreferencesDialog:
        def _on_lang_changed(_lang: str) -> None:
            self.show_toast(t("toast.language_changed"))

        dlg = PreferencesDialog(
            self.paths,
            on_language_changed=_on_lang_changed,
            on_check_updates=lambda: self.check_for_updates(force=True),
        )
        dlg.present(self)
        return dlg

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
        self._cancel_timers()
        self.cleanup_lan()
