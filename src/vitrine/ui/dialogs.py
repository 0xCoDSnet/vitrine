"""Auxiliary dialogs: AddGameDialog, DeleteGameDialog, LogViewerDialog, PreferencesDialog."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango

from vitrine import __version__
from vitrine.core.config import (
    THEMES,
    WINDOW_MODES,
    GameEntry,
    InvalidIdError,
    load_config,
    slugify_id,
    update_config,
    validate_id,
)
from vitrine.core.paths import AppPaths
from vitrine.core.prefix import (
    delete_prefix,
    prefix_disk_usage,
    resolve_managed_prefix,
)
from vitrine.core.updater import detect_install_mode
from vitrine.i18n import set_language, t
from vitrine.installer.pe_icon import extract_icon_from_pe
from vitrine.runners.base import RunnerRegistry
from vitrine.ui import (
    apply_color_scheme,
    build_file_filter,
    choose_file,
    choose_folder,
    copy_text_to_clipboard,
    esc,
    find_latest_log,
    format_bytes,
    open_path_xdg,
    run_in_thread,
    select_combo_key,
    selected_combo_key,
    set_combo_options,
    tail_text_lines,
)


def _parent_window(widget: Gtk.Widget) -> Gtk.Window | None:
    root = widget.get_root()
    return root if isinstance(root, Gtk.Window) else None


class AddGameDialog(Adw.Dialog):
    """Dialog for adding an already-installed Windows .exe to the library."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        on_added: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(
            title=t("add_game.title"),
            content_width=520,
            content_height=500,
        )
        self.paths = paths
        self._on_added = on_added
        self._exe_path: Path | None = None
        self._workdir_path: Path | None = None
        self._prefix_edited_manually = False
        self._runner_keys: list[str] = []

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(False)
        header.set_show_start_title_buttons(False)

        cancel_btn = Gtk.Button(label=t("common.cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)

        self._add_btn = Gtk.Button(label=t("add_game.add_btn"))
        self._add_btn.add_css_class("suggested-action")
        self._add_btn.connect("clicked", self._on_add_clicked)
        header.pack_end(self._add_btn)

        toolbar_view.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(maximum_size=500, margin_top=16, margin_bottom=20, margin_start=16, margin_end=16)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        group = Adw.PreferencesGroup(title=esc(t("add_game.details_group")))

        # Executable picker
        self._exe_row = Adw.ActionRow(
            title=t("add_game.exe_row"),
            subtitle=t("installer.no_file"),
            use_markup=False,
        )
        exe_btn = Gtk.Button(label=t("common.browse"), valign=Gtk.Align.CENTER)
        exe_btn.connect("clicked", self._on_browse_exe)
        self._exe_row.add_suffix(exe_btn)
        self._exe_row.set_activatable_widget(exe_btn)
        group.add(self._exe_row)

        # Game Name
        self._name_entry = Adw.EntryRow(title=t("installer.game_name"), use_markup=False)
        self._name_entry.connect("changed", self._on_name_changed)
        group.add(self._name_entry)

        box.append(group)

        adv_group = Adw.PreferencesGroup()
        adv_expander = Adw.ExpanderRow(
            title=t("installer.advanced_title"),
            subtitle=t("add_game.advanced_sub"),
            expanded=False,
            use_markup=False,
        )

        # Prefix ID
        self._prefix_entry = Adw.EntryRow(title=t("installer.prefix_id"), use_markup=False)
        self._prefix_entry.connect("changed", self._on_prefix_changed)
        adv_expander.add_row(self._prefix_entry)

        # Prefix Path preview
        self._prefix_preview_row = Adw.ActionRow(
            title=t("installer.prefix_preview"),
            subtitle=str(self.paths.prefixes_dir / "game"),
            use_markup=False,
        )
        self._prefix_preview_row.set_subtitle_selectable(True)
        adv_expander.add_row(self._prefix_preview_row)

        # Working Directory
        self._workdir_row = Adw.ActionRow(
            title=t("add_game.workdir_row"),
            subtitle=t("common.not_set"),
            use_markup=False,
        )
        wd_btn = Gtk.Button(label=t("common.browse"), valign=Gtk.Align.CENTER)
        wd_btn.connect("clicked", self._on_browse_workdir)
        self._workdir_row.add_suffix(wd_btn)
        self._workdir_row.set_activatable_widget(wd_btn)
        adv_expander.add_row(self._workdir_row)

        # Runner selector
        self._runner_combo = Adw.ComboRow(title=t("field.runner"), use_markup=False)
        self._populate_runners()
        adv_expander.add_row(self._runner_combo)

        adv_group.add(adv_expander)
        box.append(adv_group)
        clamp.set_child(box)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)
        self._toast_overlay.set_child(toolbar_view)
        self.set_child(self._toast_overlay)

    def _populate_runners(self) -> None:
        registry = RunnerRegistry(self.paths)
        resolved = registry.resolve("auto")
        auto_label = (
            t("runner.auto_label", resolved=resolved.name)
            if resolved is not None
            else t("runner.auto_none")
        )
        keys = ["auto"]
        labels = [auto_label]
        for info in registry.discover():
            keys.append(info.id)
            labels.append(t("runner.system") if info.id == "system" else info.name)
        self._runner_keys = keys
        set_combo_options(self._runner_combo, labels)
        select_combo_key(self._runner_combo, keys, "auto")

    def _on_browse_exe(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(t("chooser.filter_exe"), (".exe",))
        choose_file(
            _parent_window(self),
            t("chooser.select_exe"),
            self.set_exe_path,
            filters=[flt],
        )

    def set_exe_path(self, path: Path) -> None:
        """Set the executable path and auto-fill name, prefix, and workdir."""
        self._exe_path = path
        self._exe_row.set_subtitle(str(path))
        if not self._name_entry.get_text().strip():
            self._name_entry.set_text(path.stem)
        if self._workdir_path is None:
            self._workdir_path = path.parent
            self._workdir_row.set_subtitle(str(path.parent))

    def _on_browse_workdir(self, _btn: Gtk.Button) -> None:
        initial = self._workdir_path or (self._exe_path.parent if self._exe_path else None)
        choose_folder(
            _parent_window(self),
            t("chooser.select_folder"),
            self._set_workdir_path,
            initial_folder=initial,
        )

    def _set_workdir_path(self, path: Path) -> None:
        self._workdir_path = path
        self._workdir_row.set_subtitle(str(path))

    def _on_name_changed(self, _entry: Adw.EntryRow) -> None:
        if not self._prefix_edited_manually:
            slug = slugify_id(self._name_entry.get_text())
            self._prefix_entry.set_text(slug)
            self._prefix_edited_manually = False
            self._update_prefix_preview(slug)

    def _on_prefix_changed(self, _entry: Adw.EntryRow) -> None:
        self._prefix_edited_manually = True
        raw = self._prefix_entry.get_text().strip()
        slug = slugify_id(raw) if raw else "game"
        self._update_prefix_preview(slug)

    def _update_prefix_preview(self, slug: str) -> None:
        self._prefix_preview_row.set_subtitle(str(self.paths.prefixes_dir / slug))

    def _on_add_clicked(self, _btn: Gtk.Button) -> None:
        name = self._name_entry.get_text().strip()
        if self._exe_path is None or not name:
            self._toast_overlay.add_toast(Adw.Toast(title=esc(t("add_game.missing_fields"))))
            return

        raw_id = self._prefix_entry.get_text().strip()
        try:
            slug = validate_id(raw_id) if raw_id else slugify_id(name)
        except InvalidIdError:
            slug = slugify_id(raw_id or name)

        # Ensure unique game ID if already present
        cfg = load_config(self.paths)
        base_slug = slug
        idx = 2
        while slug in cfg.games:
            candidate = f"{base_slug[:58]}-{idx}"
            slug = slugify_id(candidate)
            idx += 1

        icon_str = ""
        if self._exe_path.is_file():
            extracted = extract_icon_from_pe(self._exe_path, self.paths.icons_dir / f"{slug}.png")
            if extracted is not None:
                icon_str = str(extracted)

        runner_id = selected_combo_key(self._runner_combo, self._runner_keys, "auto")
        workdir = str(self._workdir_path or self._exe_path.parent)
        entry = GameEntry(
            id=slug,
            name=name,
            exe=str(self._exe_path),
            workdir=workdir,
            prefix=slug,
            icon=icon_str,
            runner=runner_id,
            window_mode=cfg.settings.default_window_mode,
        )
        update_config(self.paths, lambda c: c.games.__setitem__(entry.id, entry))
        self.close()
        if self._on_added is not None:
            self._on_added(entry.id)


class DeleteGameDialog(Adw.Dialog):
    """Explicit confirmation dialog for removing a game or deleting its prefix."""

    def __init__(
        self,
        paths: AppPaths,
        game: GameEntry,
        *,
        on_deleted: Callable[[str, bool], None] | None = None,
    ) -> None:
        super().__init__(
            title=t("delete_game.title"),
            content_width=480,
        )
        self.paths = paths
        self.game = game
        self._on_deleted = on_deleted
        self._prefix_path = resolve_managed_prefix(paths, game.prefix)

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        toolbar_view.add_top_bar(header)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=14,
            margin_top=12,
            margin_bottom=18,
            margin_start=18,
            margin_end=18,
        )

        heading = Gtk.Label(
            label=t("delete_game.heading", name=game.name),
            xalign=0.0,
            wrap=True,
        )
        heading.add_css_class("title-2")
        box.append(heading)

        body = Gtk.Label(
            label=t("delete_game.body"),
            xalign=0.0,
            wrap=True,
        )
        body.add_css_class("dim-label")
        box.append(body)

        info_group = Adw.PreferencesGroup()
        self._prefix_row = Adw.ActionRow(
            title=t("delete_game.prefix_row"),
            subtitle=str(self._prefix_path),
            use_markup=False,
        )
        self._prefix_row.set_subtitle_selectable(True)
        info_group.add(self._prefix_row)

        self._size_row = Adw.ActionRow(
            title=t("delete_game.size_row"),
            subtitle=t("common.calculating"),
            use_markup=False,
        )
        info_group.add(self._size_row)
        box.append(info_group)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, halign=Gtk.Align.END)
        btn_box.set_margin_top(6)

        cancel_btn = Gtk.Button(label=t("common.cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        btn_box.append(cancel_btn)

        self._remove_btn = Gtk.Button(label=t("delete_game.remove_only"))
        self._remove_btn.connect("clicked", self._on_remove_only)
        btn_box.append(self._remove_btn)

        self._delete_btn = Gtk.Button(label=t("delete_game.delete_all"))
        self._delete_btn.add_css_class("destructive-action")
        self._delete_btn.connect("clicked", self._on_delete_all)
        btn_box.append(self._delete_btn)

        box.append(btn_box)
        toolbar_view.set_content(box)
        self._toast_overlay.set_child(toolbar_view)
        self.set_child(self._toast_overlay)

        run_in_thread(
            lambda: prefix_disk_usage(self._prefix_path),
            on_done=lambda sz: self._size_row.set_subtitle(format_bytes(sz)),
            on_error=lambda _e: self._size_row.set_subtitle(format_bytes(0)),
        )

    def _on_remove_only(self, _btn: Gtk.Button) -> None:
        update_config(self.paths, lambda c: c.games.pop(self.game.id, None))
        self.close()
        if self._on_deleted is not None:
            self._on_deleted(self.game.id, False)

    def _on_delete_all(self, _btn: Gtk.Button) -> None:
        self._remove_btn.set_sensitive(False)
        self._delete_btn.set_sensitive(False)

        def _work() -> None:
            delete_prefix(self.paths, self._prefix_path)
            update_config(self.paths, lambda c: c.games.pop(self.game.id, None))

        def _done(_res: object) -> None:
            self.close()
            if self._on_deleted is not None:
                self._on_deleted(self.game.id, True)

        def _err(exc: Exception) -> None:
            self._remove_btn.set_sensitive(True)
            self._delete_btn.set_sensitive(True)
            self._toast_overlay.add_toast(
                Adw.Toast(title=esc(t("delete_game.failed", error=str(exc))))
            )

        run_in_thread(_work, on_done=_done, on_error=_err)


class LogViewerDialog(Adw.Dialog):
    """Monospace viewer for the latest Wine log of a game prefix."""

    def __init__(
        self,
        paths: AppPaths,
        prefix_name: str,
        *,
        log_path: Path | None = None,
    ) -> None:
        super().__init__(
            title=t("log_viewer.title"),
            content_width=760,
            content_height=520,
        )
        self.paths = paths
        self._prefix_name = prefix_name
        self._log_path = log_path or find_latest_log(paths, prefix_name)

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        refresh_btn = Gtk.Button(
            icon_name="view-refresh-symbolic",
            tooltip_text=t("common.refresh"),
        )
        refresh_btn.connect("clicked", lambda _b: self.refresh())
        header.pack_start(refresh_btn)

        copy_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=t("common.copy"),
        )
        copy_btn.connect("clicked", self._on_copy)
        header.pack_end(copy_btn)

        self._open_btn = Gtk.Button(
            icon_name="folder-open-symbolic",
            tooltip_text=t("log_viewer.open_file"),
        )
        self._open_btn.connect("clicked", self._on_open_file)
        header.pack_end(self._open_btn)

        toolbar_view.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

        self._path_label = Gtk.Label(
            xalign=0.0,
            ellipsize=Pango.EllipsizeMode.MIDDLE,
            margin_top=6,
            margin_bottom=6,
            margin_start=12,
            margin_end=12,
        )
        self._path_label.add_css_class("dim-label")
        self._path_label.add_css_class("caption")
        box.append(self._path_label)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)

        self._text_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            left_margin=12,
            right_margin=12,
            top_margin=10,
            bottom_margin=10,
        )
        self._text_view.add_css_class("mono-log")
        scrolled.set_child(self._text_view)
        box.append(scrolled)

        toolbar_view.set_content(box)
        self._toast_overlay.set_child(toolbar_view)
        self.set_child(self._toast_overlay)

        self.refresh()

    def refresh(self) -> None:
        if self._log_path is None or not self._log_path.is_file():
            self._log_path = find_latest_log(self.paths, self._prefix_name)
        buf = self._text_view.get_buffer()
        if self._log_path is None or not self._log_path.is_file():
            self._path_label.set_text("")
            self._open_btn.set_sensitive(False)
            buf.set_text(t("log_viewer.no_log"))
            return
        self._path_label.set_text(str(self._log_path))
        self._open_btn.set_sensitive(True)
        buf.set_text(tail_text_lines(self._log_path))

    def _on_copy(self, _btn: Gtk.Button) -> None:
        buf = self._text_view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), False)
        copy_text_to_clipboard(self, text)
        self._toast_overlay.add_toast(Adw.Toast(title=esc(t("common.copied"))))

    def _on_open_file(self, _btn: Gtk.Button) -> None:
        if self._log_path is not None and self._log_path.is_file():
            open_path_xdg(
                self._log_path,
                on_error=lambda msg: self._toast_overlay.add_toast(Adw.Toast(title=esc(msg))),
            )


class PreferencesDialog(Adw.PreferencesDialog):
    """Application preferences: appearance, defaults, updates, and directory paths."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        on_language_changed: Callable[[str], None] | None = None,
        on_check_updates: Callable[[], None] | None = None,
        on_theme_changed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(title=t("prefs.title"))
        self.paths = paths
        self._on_language_changed = on_language_changed
        self._on_check_updates = on_check_updates
        self._on_theme_changed = on_theme_changed
        self._loading = True

        cfg = load_config(paths)
        general_page = Adw.PreferencesPage(
            title=t("prefs.page_general"),
            icon_name="preferences-system-symbolic",
        )

        # Appearance group
        appearance_group = Adw.PreferencesGroup(title=esc(t("prefs.appearance_group")))
        self._theme_keys = list(THEMES)
        self._theme_combo = Adw.ComboRow(title=t("prefs.theme"), use_markup=False)
        set_combo_options(
            self._theme_combo,
            [t(f"theme.{k}") for k in self._theme_keys],
        )
        select_combo_key(self._theme_combo, self._theme_keys, cfg.settings.theme)
        self._theme_combo.connect("notify::selected", self._on_theme_selected)
        appearance_group.add(self._theme_combo)
        general_page.add(appearance_group)

        # General group
        general = Adw.PreferencesGroup(title=esc(t("prefs.general_group")))

        self._lang_keys = ["auto", "en", "ru"]
        self._lang_combo = Adw.ComboRow(title=t("prefs.language"), use_markup=False)
        set_combo_options(
            self._lang_combo,
            [t("prefs.lang_auto"), t("prefs.lang_en"), t("prefs.lang_ru")],
        )
        select_combo_key(self._lang_combo, self._lang_keys, cfg.settings.language)
        self._lang_combo.connect("notify::selected", self._on_lang_selected)
        general.add(self._lang_combo)

        self._wm_keys = list(WINDOW_MODES)
        self._wm_combo = Adw.ComboRow(title=t("prefs.default_window_mode"), use_markup=False)
        set_combo_options(
            self._wm_combo,
            [t(f"window_mode.{k}") for k in self._wm_keys],
        )
        select_combo_key(self._wm_combo, self._wm_keys, cfg.settings.default_window_mode)
        self._wm_combo.connect("notify::selected", self._on_wm_selected)
        general.add(self._wm_combo)

        self._vd_switch = Adw.SwitchRow(
            title=t("prefs.installer_vd"),
            subtitle=t("prefs.installer_vd_sub"),
            use_markup=False,
        )
        self._vd_switch.set_active(cfg.settings.installer_virtual_desktop)
        self._vd_switch.connect("notify::active", self._on_vd_toggled)
        general.add(self._vd_switch)

        general_page.add(general)

        # Updates group
        updates_group = Adw.PreferencesGroup(title=esc(t("prefs.updates_group")))

        self._auto_check_switch = Adw.SwitchRow(
            title=t("prefs.auto_check_updates"),
            subtitle=t("prefs.auto_check_updates_sub"),
            use_markup=False,
        )
        self._auto_check_switch.set_active(cfg.settings.auto_check_updates)
        self._auto_check_switch.connect("notify::active", self._on_auto_check_toggled)
        updates_group.add(self._auto_check_switch)

        self._auto_rt_switch = Adw.SwitchRow(
            title=t("prefs.auto_update_runtimes"),
            subtitle=t("prefs.auto_update_runtimes_sub"),
            use_markup=False,
        )
        self._auto_rt_switch.set_active(cfg.settings.auto_update_runtimes)
        self._auto_rt_switch.connect("notify::active", self._on_auto_rt_toggled)
        updates_group.add(self._auto_rt_switch)

        install_mode = detect_install_mode()
        mode_lbl = t(f"prefs.install_mode.{install_mode}")
        self._version_row = Adw.ActionRow(
            title=t("prefs.version_row"),
            subtitle=t("prefs.version_sub", version=__version__, mode=mode_lbl),
            use_markup=False,
        )
        self._check_updates_btn = Gtk.Button(
            label=t("prefs.check_now_btn"),
            valign=Gtk.Align.CENTER,
        )
        self._check_updates_btn.set_sensitive(on_check_updates is not None)
        self._check_updates_btn.connect("clicked", self._on_check_now_clicked)
        self._version_row.add_suffix(self._check_updates_btn)
        updates_group.add(self._version_row)

        general_page.add(updates_group)

        # Directories group
        dirs_group = Adw.PreferencesGroup(title=esc(t("prefs.dirs_group")))
        for title_key, directory in (
            ("prefs.config_dir", paths.config_dir),
            ("prefs.data_dir", paths.data_dir),
            ("prefs.prefixes_dir", paths.prefixes_dir),
            ("prefs.logs_dir", paths.logs_dir),
        ):
            row = Adw.ActionRow(
                title=t(title_key),
                subtitle=str(directory),
                use_markup=False,
            )
            row.set_subtitle_selectable(True)
            copy_btn = Gtk.Button(
                icon_name="edit-copy-symbolic",
                tooltip_text=t("common.copy_path"),
                valign=Gtk.Align.CENTER,
            )
            copy_btn.add_css_class("flat")
            copy_btn.connect("clicked", lambda _b, d=directory: self._copy_dir(d))
            row.add_suffix(copy_btn)

            open_btn = Gtk.Button(
                icon_name="folder-open-symbolic",
                tooltip_text=t("common.open_folder"),
                valign=Gtk.Align.CENTER,
            )
            open_btn.add_css_class("flat")
            open_btn.connect("clicked", lambda _b, d=directory: self._open_dir(d))
            row.add_suffix(open_btn)
            dirs_group.add(row)

        general_page.add(dirs_group)
        self.add(general_page)
        self._loading = False

    def _copy_dir(self, directory: Path) -> None:
        copy_text_to_clipboard(self, str(directory))
        self.add_toast(Adw.Toast(title=esc(t("common.copied"))))

    def _on_theme_selected(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        if self._loading:
            return
        theme = selected_combo_key(self._theme_combo, self._theme_keys, "system")
        update_config(self.paths, lambda c: setattr(c.settings, "theme", theme))
        apply_color_scheme(theme)
        if self._on_theme_changed is not None:
            self._on_theme_changed(theme)

    def _open_dir(self, directory: Path) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        open_path_xdg(
            directory,
            on_error=lambda msg: self.add_toast(Adw.Toast(title=esc(msg))),
        )

    def _on_lang_selected(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        if self._loading:
            return
        lang = selected_combo_key(self._lang_combo, self._lang_keys, "auto")
        set_language(lang)
        update_config(self.paths, lambda c: setattr(c.settings, "language", lang))
        if self._on_language_changed is not None:
            self._on_language_changed(lang)

    def _on_wm_selected(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        if self._loading:
            return
        wm = selected_combo_key(self._wm_combo, self._wm_keys, "windowed")
        update_config(self.paths, lambda c: setattr(c.settings, "default_window_mode", wm))

    def _on_vd_toggled(self, _sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._loading:
            return
        val = self._vd_switch.get_active()
        update_config(
            self.paths,
            lambda c: setattr(c.settings, "installer_virtual_desktop", val),
        )

    def _on_auto_check_toggled(self, _sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._loading:
            return
        val = self._auto_check_switch.get_active()
        update_config(
            self.paths,
            lambda c: setattr(c.settings, "auto_check_updates", val),
        )

    def _on_auto_rt_toggled(self, _sw: Adw.SwitchRow, _pspec: object) -> None:
        if self._loading:
            return
        val = self._auto_rt_switch.get_active()
        update_config(
            self.paths,
            lambda c: setattr(c.settings, "auto_update_runtimes", val),
        )

    def _on_check_now_clicked(self, _btn: Gtk.Button) -> None:
        if self._on_check_updates is not None:
            cb = self._on_check_updates
            self.close()
            cb()
