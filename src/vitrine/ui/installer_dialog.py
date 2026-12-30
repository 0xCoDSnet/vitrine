"""3-step Installer Wizard dialog for Windows .exe and .msi games."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from vitrine.core.config import (
    GameEntry,
    InvalidIdError,
    load_config,
    slugify_id,
    update_config,
    validate_id,
)
from vitrine.core.paths import AppPaths
from vitrine.core.prefix import resolve_managed_prefix
from vitrine.i18n import t
from vitrine.installer.pe_icon import extract_icon_from_pe
from vitrine.installer.wizard import InstallCandidate, InstallerSession, snapshot_prefix
from vitrine.runners.base import RunnerRegistry
from vitrine.runners.manager import RuntimeManager
from vitrine.ui import (
    build_file_filter,
    choose_file,
    esc,
    make_game_icon,
    select_combo_key,
    selected_combo_key,
    set_combo_options,
)


def _parent_window(widget: Gtk.Widget) -> Gtk.Window | None:
    root = widget.get_root()
    return root if isinstance(root, Gtk.Window) else None


class InstallerDialog(Adw.Dialog):
    """3-step NavigationView wizard: Setup -> Running -> Confirm."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        installer_file: Path | None = None,
        on_installed: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(
            title=t("installer.title"),
            content_width=640,
            content_height=580,
        )
        self.paths = paths
        self._on_installed = on_installed

        self._installer_path: Path | None = None
        self._prefix_edited_manually = False
        self._runner_keys: list[str] = []
        self._cancel_event = threading.Event()
        self._active_prefix: Path | None = None
        self._active_slug: str = "game"
        self._candidates: list[InstallCandidate] = []
        self._candidate_rows: list[Gtk.Widget] = []
        self._selected_candidate: InstallCandidate | None = None
        self._manual_exe: Path | None = None
        self._log_line_count = 0

        self._toast_overlay = Adw.ToastOverlay()
        self._nav_view = Adw.NavigationView()

        self._setup_page = self._build_setup_page()
        self._running_page = self._build_running_page()
        self._confirm_page = self._build_confirm_page()

        self._nav_view.add(self._setup_page)
        self._toast_overlay.set_child(self._nav_view)
        self.set_child(self._toast_overlay)
        self.connect("closed", lambda _d: self._cancel_event.set())

        if installer_file is not None:
            self.set_installer_file(Path(installer_file))

    # ------------------------------------------------------------------
    # Page 1: Setup
    # ------------------------------------------------------------------

    def _build_setup_page(self) -> Adw.NavigationPage:
        cfg = load_config(self.paths)
        toolbar = Adw.ToolbarView()

        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        header.set_title_widget(
            Adw.WindowTitle(
                title=t("installer.title"),
                subtitle=t("installer.step_counter", step=1, total=3),
            )
        )
        cancel_btn = Gtk.Button(label=t("common.cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)
        toolbar.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=580,
            margin_top=16,
            margin_bottom=20,
            margin_start=16,
            margin_end=16,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        group = Adw.PreferencesGroup()

        self._file_row = Adw.ActionRow(
            title=t("installer.file_row"),
            subtitle=t("installer.no_file"),
            use_markup=False,
        )
        browse_btn = Gtk.Button(label=t("common.browse"), valign=Gtk.Align.CENTER)
        browse_btn.connect("clicked", self._on_browse_installer)
        self._file_row.add_suffix(browse_btn)
        self._file_row.set_activatable_widget(browse_btn)
        group.add(self._file_row)

        self._name_entry = Adw.EntryRow(title=t("installer.game_name"), use_markup=False)
        self._name_entry.connect("changed", self._on_name_changed)
        group.add(self._name_entry)

        self._vd_switch = Adw.SwitchRow(
            title=t("installer.virtual_desktop"),
            subtitle=t("installer.virtual_desktop_sub"),
            use_markup=False,
        )
        self._vd_switch.set_active(cfg.settings.installer_virtual_desktop)
        group.add(self._vd_switch)

        box.append(group)

        adv_group = Adw.PreferencesGroup()
        adv_expander = Adw.ExpanderRow(
            title=t("installer.advanced_title"),
            subtitle=t("installer.advanced_sub"),
            expanded=False,
            use_markup=False,
        )

        self._prefix_entry = Adw.EntryRow(title=t("installer.prefix_id"), use_markup=False)
        self._prefix_entry.connect("changed", self._on_prefix_changed)
        adv_expander.add_row(self._prefix_entry)

        self._prefix_preview_row = Adw.ActionRow(
            title=t("installer.prefix_preview"),
            subtitle=str(self.paths.prefixes_dir / "game"),
            use_markup=False,
        )
        self._prefix_preview_row.set_subtitle_selectable(True)
        adv_expander.add_row(self._prefix_preview_row)

        self._runner_combo = Adw.ComboRow(title=t("field.runner"), use_markup=False)
        self._populate_runners()
        adv_expander.add_row(self._runner_combo)

        adv_group.add(adv_expander)
        box.append(adv_group)

        self._start_btn = Gtk.Button(
            label=t("installer.start_btn"),
            halign=Gtk.Align.CENTER,
        )
        self._start_btn.add_css_class("suggested-action")
        self._start_btn.add_css_class("pill")
        self._start_btn.connect("clicked", self._on_start_install)
        self._update_start_sensitivity()
        box.append(self._start_btn)

        clamp.set_child(box)
        scrolled.set_child(clamp)
        toolbar.set_content(scrolled)

        return Adw.NavigationPage(
            title=t("installer.title"),
            tag="setup",
            child=toolbar,
        )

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

    def _on_browse_installer(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(t("chooser.filter_installers"), (".exe", ".msi"))
        choose_file(
            _parent_window(self),
            t("chooser.select_installer"),
            self.set_installer_file,
            filters=[flt],
        )

    def set_installer_file(self, path: Path) -> None:
        """Prefill installer path and derive default game name + prefix ID."""
        self._installer_path = path
        self._file_row.set_subtitle(str(path))
        if not self._name_entry.get_text().strip():
            self._name_entry.set_text(path.stem)
        self._update_start_sensitivity()

    def _on_name_changed(self, _entry: Adw.EntryRow) -> None:
        if not self._prefix_edited_manually:
            slug = slugify_id(self._name_entry.get_text())
            self._prefix_entry.set_text(slug)
            self._prefix_edited_manually = False
            self._prefix_preview_row.set_subtitle(str(self.paths.prefixes_dir / slug))
        self._update_start_sensitivity()

    def _on_prefix_changed(self, _entry: Adw.EntryRow) -> None:
        self._prefix_edited_manually = True
        raw = self._prefix_entry.get_text().strip()
        slug = slugify_id(raw) if raw else "game"
        self._prefix_preview_row.set_subtitle(str(self.paths.prefixes_dir / slug))

    def _update_start_sensitivity(self) -> None:
        has_file = self._installer_path is not None
        has_runner = RunnerRegistry(self.paths).resolve("auto") is not None
        self._start_btn.set_sensitive(has_file and has_runner)

    # ------------------------------------------------------------------
    # Page 2: Running
    # ------------------------------------------------------------------

    def _build_running_page(self) -> Adw.NavigationPage:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_back_button(False)
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        header.set_title_widget(
            Adw.WindowTitle(
                title=t("installer.page_running"),
                subtitle=t("installer.step_counter", step=2, total=3),
            )
        )
        toolbar.add_top_bar(header)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            margin_top=24,
            margin_bottom=20,
            margin_start=20,
            margin_end=20,
        )

        self._spinner = Gtk.Spinner(width_request=40, height_request=40, halign=Gtk.Align.CENTER)
        box.append(self._spinner)

        self._step_label = Gtk.Label(
            label=t("installer.step_preparing"),
            halign=Gtk.Align.CENTER,
            wrap=True,
        )
        self._step_label.add_css_class("title-3")
        box.append(self._step_label)

        self._log_expander = Gtk.Expander(label=t("installer.log_expander"))
        self._log_expander.set_vexpand(True)
        log_scroll = Gtk.ScrolledWindow(min_content_height=200)
        log_scroll.set_vexpand(True)
        self._log_view = Gtk.TextView(
            editable=False,
            cursor_visible=False,
            monospace=True,
            wrap_mode=Gtk.WrapMode.WORD_CHAR,
            left_margin=8,
            right_margin=8,
            top_margin=6,
            bottom_margin=6,
        )
        self._log_view.add_css_class("mono-log")
        log_scroll.set_child(self._log_view)
        self._log_expander.set_child(log_scroll)
        box.append(self._log_expander)

        self._cancel_install_btn = Gtk.Button(
            label=t("common.cancel"),
            halign=Gtk.Align.CENTER,
        )
        self._cancel_install_btn.add_css_class("destructive-action")
        self._cancel_install_btn.add_css_class("pill")
        self._cancel_install_btn.connect("clicked", self._on_cancel_install)
        box.append(self._cancel_install_btn)

        toolbar.set_content(box)
        return Adw.NavigationPage(
            title=t("installer.page_running"),
            tag="running",
            child=toolbar,
        )

    def _append_log_line(self, line: str) -> None:
        def _ui() -> bool:
            buf = self._log_view.get_buffer()
            end_iter = buf.get_end_iter()
            buf.insert(end_iter, line + "\n")
            self._log_line_count += 1
            if self._log_line_count > 1000:
                start = buf.get_start_iter()
                cut = buf.get_iter_at_line(200)
                buf.delete(start, cut)
                self._log_line_count -= 200
            return False

        GLib.idle_add(_ui)

    def _set_step(self, text: str) -> None:
        GLib.idle_add(lambda: (self._step_label.set_text(text), False)[1])

    def _on_cancel_install(self, _btn: Gtk.Button) -> None:
        self._cancel_event.set()
        self._cancel_install_btn.set_sensitive(False)
        self._step_label.set_text(t("installer.cancelling"))

    def _on_start_install(self, _btn: Gtk.Button) -> None:
        if self._installer_path is None:
            return
        name = self._name_entry.get_text().strip() or self._installer_path.stem
        raw_slug = self._prefix_entry.get_text().strip()
        try:
            slug = validate_id(raw_slug) if raw_slug else slugify_id(name)
        except InvalidIdError:
            slug = slugify_id(raw_slug or name)

        cfg = load_config(self.paths)
        base_slug = slug
        idx = 2
        while slug in cfg.games:
            slug = slugify_id(f"{base_slug[:58]}-{idx}")
            idx += 1

        self._active_slug = slug
        self._active_prefix = resolve_managed_prefix(self.paths, slug)
        self._cancel_event.clear()
        self._log_line_count = 0
        self._log_view.get_buffer().set_text("")
        self._cancel_install_btn.set_sensitive(True)
        self._spinner.start()
        self._step_label.set_text(t("installer.step_preparing"))
        self._nav_view.push(self._running_page)

        runner_id = selected_combo_key(self._runner_combo, self._runner_keys, "auto")
        use_vd = self._vd_switch.get_active()
        inst_path = self._installer_path
        pfx = self._active_prefix

        def _worker() -> None:
            try:
                self.paths.ensure_dirs()
                registry = RunnerRegistry(self.paths)
                runner = registry.get_backend(runner_id)
                mgr = RuntimeManager(self.paths)

                if not (pfx / "drive_c").is_dir():
                    self._set_step(t("installer.step_preparing"))
                    runner.init_prefix(
                        pfx,
                        dxvk_dir=mgr.get_active_dxvk_dir(),
                        vkd3d_dir=mgr.get_active_vkd3d_dir(),
                        enable_dxvk=True,
                    )

                if self._cancel_event.is_set():
                    GLib.idle_add(self._on_install_cancelled)
                    return

                before = snapshot_prefix(pfx)
                session = InstallerSession(self.paths, runner)
                self._set_step(t("installer.step_running"))
                rc = session.run_installer(
                    inst_path,
                    pfx,
                    virtual_desktop=use_vd,
                    on_log=self._append_log_line,
                    cancel_event=self._cancel_event,
                )
                if self._cancel_event.is_set() or rc == -1:
                    GLib.idle_add(self._on_install_cancelled)
                    return

                self._set_step(t("installer.step_scanning"))
                candidates = session.detect_candidates(pfx, before, game_slug=slug)
                GLib.idle_add(lambda: (self._on_install_finished(name, pfx, candidates), False)[1])
            except Exception as exc:  # noqa: BLE001
                GLib.idle_add(lambda e=exc: (self._on_install_error(e), False)[1])

        threading.Thread(target=_worker, daemon=True).start()

    def _on_install_cancelled(self) -> bool:
        self._spinner.stop()
        self._nav_view.pop()
        self._toast_overlay.add_toast(Adw.Toast(title=esc(t("installer.cancelled"))))
        return False

    def _on_install_error(self, exc: Exception) -> None:
        self._spinner.stop()
        self._nav_view.pop()
        self._toast_overlay.add_toast(Adw.Toast(title=esc(t("installer.failed", error=str(exc)))))

    def _on_install_finished(
        self,
        game_name: str,
        prefix_path: Path,
        candidates: list[InstallCandidate],
    ) -> None:
        self._spinner.stop()
        self._confirm_name_entry.set_text(game_name)
        self._confirm_prefix_row.set_subtitle(str(prefix_path))
        self.populate_candidates(candidates, prefix_path)
        self._nav_view.push(self._confirm_page)

    # ------------------------------------------------------------------
    # Page 3: Confirm
    # ------------------------------------------------------------------

    def _build_confirm_page(self) -> Adw.NavigationPage:
        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_show_back_button(False)
        header.set_show_start_title_buttons(False)
        header.set_show_end_title_buttons(False)
        header.set_title_widget(
            Adw.WindowTitle(
                title=t("installer.page_confirm"),
                subtitle=t("installer.step_counter", step=3, total=3),
            )
        )
        cancel_btn = Gtk.Button(label=t("common.cancel"))
        cancel_btn.connect("clicked", lambda _b: self.close())
        header.pack_start(cancel_btn)
        toolbar.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=580,
            margin_top=16,
            margin_bottom=20,
            margin_start=16,
            margin_end=16,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        self._candidates_group = Adw.PreferencesGroup(title=esc(t("installer.candidates_group")))
        box.append(self._candidates_group)

        manual_btn = Gtk.Button(
            label=t("installer.choose_manual"),
            halign=Gtk.Align.START,
        )
        manual_btn.connect("clicked", self._on_choose_manual_exe)
        box.append(manual_btn)

        summary_group = Adw.PreferencesGroup(title=esc(t("installer.summary_group")))
        self._confirm_name_entry = Adw.EntryRow(title=t("installer.game_name"), use_markup=False)
        summary_group.add(self._confirm_name_entry)

        self._confirm_prefix_row = Adw.ActionRow(
            title=t("installer.prefix_preview"),
            subtitle="",
            use_markup=False,
        )
        self._confirm_prefix_row.set_subtitle_selectable(True)
        summary_group.add(self._confirm_prefix_row)
        box.append(summary_group)

        self._add_library_btn = Gtk.Button(
            label=t("installer.add_to_library"),
            halign=Gtk.Align.CENTER,
        )
        self._add_library_btn.add_css_class("suggested-action")
        self._add_library_btn.add_css_class("pill")
        self._add_library_btn.connect("clicked", self._on_add_to_library)
        box.append(self._add_library_btn)

        clamp.set_child(box)
        scrolled.set_child(clamp)
        toolbar.set_content(scrolled)

        return Adw.NavigationPage(
            title=t("installer.page_confirm"),
            tag="confirm",
            child=toolbar,
        )

    def populate_candidates(
        self,
        candidates: list[InstallCandidate],
        prefix_path: Path,
    ) -> None:
        """Render ranked InstallCandidate rows with icons, badges, and explicit .lnk args."""
        for old in self._candidate_rows:
            self._candidates_group.remove(old)
        self._candidate_rows.clear()
        self._candidates = list(candidates)
        self._active_prefix = prefix_path
        self._selected_candidate = None
        self._manual_exe = None

        if not self._candidates:
            empty_row = Adw.ActionRow(title=t("installer.candidates_empty"), use_markup=False)
            empty_row.set_sensitive(False)
            self._candidates_group.add(empty_row)
            self._candidate_rows.append(empty_row)
            return

        drive_c = Path(os.path.realpath(prefix_path / "drive_c"))
        first_radio: Gtk.CheckButton | None = None

        for idx, cand in enumerate(self._candidates):
            try:
                rel_path = str(Path(os.path.realpath(cand.exe_path)).relative_to(drive_c))
            except ValueError:
                rel_path = str(cand.exe_path)

            subtitle_parts = [rel_path]
            if cand.args:
                args_str = " ".join(cand.args)
                subtitle_parts.append(t("installer.args_label", args=args_str))

            row = Adw.ActionRow(
                title=cand.name,
                subtitle="\n".join(subtitle_parts),
                use_markup=False,
            )
            row.set_subtitle_lines(3)

            radio = Gtk.CheckButton(valign=Gtk.Align.CENTER)
            if first_radio is None:
                first_radio = radio
                radio.set_active(True)
                self._selected_candidate = cand
            else:
                radio.set_group(first_radio)
            radio.connect("toggled", self._on_candidate_toggled, cand)
            row.add_prefix(radio)
            row.set_activatable_widget(radio)

            icon_img = make_game_icon(str(cand.icon_path) if cand.icon_path else "", pixel_size=28)
            row.add_prefix(icon_img)

            badge_text = (
                t("installer.badge_lnk") if cand.source == "lnk" else t("installer.badge_exe")
            )
            badge = Gtk.Label(label=badge_text, valign=Gtk.Align.CENTER)
            badge.add_css_class("badge-accent" if cand.source == "lnk" else "badge-pill")
            row.add_suffix(badge)

            self._candidates_group.add(row)
            self._candidate_rows.append(row)

    def _on_candidate_toggled(self, btn: Gtk.CheckButton, cand: InstallCandidate) -> None:
        if btn.get_active():
            self._selected_candidate = cand
            self._manual_exe = None

    def _on_choose_manual_exe(self, _btn: Gtk.Button) -> None:
        flt = build_file_filter(t("chooser.filter_exe"), (".exe",))
        initial = (self._active_prefix / "drive_c") if self._active_prefix else None
        choose_file(
            _parent_window(self),
            t("chooser.select_exe"),
            self._set_manual_exe,
            filters=[flt],
            initial_folder=initial,
        )

    def _set_manual_exe(self, path: Path) -> None:
        self._manual_exe = path
        icon = extract_icon_from_pe(path, self.paths.icons_dir / f"{self._active_slug}.png")
        manual_cand = InstallCandidate(
            name=path.stem,
            exe_path=path,
            workdir=path.parent,
            args=[],
            icon_path=icon,
            source="exe",
            score=200,
        )
        prefix = self._active_prefix or resolve_managed_prefix(self.paths, self._active_slug)
        self.populate_candidates([manual_cand, *self._candidates], prefix)

    def _on_add_to_library(self, _btn: Gtk.Button) -> None:
        cand = self._selected_candidate
        if cand is None and self._manual_exe is None:
            self._toast_overlay.add_toast(Adw.Toast(title=esc(t("installer.no_exe_selected"))))
            return

        exe_path = cand.exe_path if cand is not None else self._manual_exe
        assert exe_path is not None
        workdir = cand.workdir if cand is not None else exe_path.parent
        args = list(cand.args) if cand is not None else []
        icon_path = str(cand.icon_path) if (cand is not None and cand.icon_path) else ""
        name = self._confirm_name_entry.get_text().strip() or (cand.name if cand else exe_path.stem)

        cfg = load_config(self.paths)
        runner_id = selected_combo_key(self._runner_combo, self._runner_keys, "auto")
        entry = GameEntry(
            id=self._active_slug,
            name=name,
            exe=str(exe_path),
            workdir=str(workdir),
            prefix=self._active_slug,
            icon=icon_path,
            runner=runner_id,
            window_mode=cfg.settings.default_window_mode,
            args=args,
        )
        update_config(self.paths, lambda c: c.games.__setitem__(entry.id, entry))
        self.close()
        if self._on_installed is not None:
            self._on_installed(entry.id)

    def show_page(self, tag: str) -> None:
        """Navigate directly to 'setup', 'running', or 'confirm' (useful for testing)."""
        if tag == "setup":
            self._nav_view.replace([self._setup_page])
        elif tag == "running":
            self._nav_view.replace([self._setup_page, self._running_page])
        elif tag == "confirm":
            self._nav_view.replace([self._setup_page, self._confirm_page])
