"""Runtime Manager dialog for Wine, DXVK, VKD3D-Proton, and EasyTier."""

from __future__ import annotations

import shutil
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from vitrine.core.lan import (
    LanManager,
    detect_privilege_method,
    format_setcap_hint,
    grant_cap_net_admin,
)
from vitrine.core.paths import AppPaths
from vitrine.core.updater import RuntimeApplyResult, UpdateManager, UpdateReport
from vitrine.i18n import t
from vitrine.runners.manager import ReleaseAsset, RuntimeManager
from vitrine.ui import copy_text_to_clipboard, esc, format_bytes, run_in_thread

_KIND_DISPLAY: dict[str, str] = {
    "wine": "Wine",
    "dxvk": "DXVK",
    "vkd3d": "VKD3D-Proton",
    "easytier": "EasyTier",
}

_RUNTIME_SECTIONS: tuple[tuple[str, str, str], ...] = (
    ("wine", "runtimes.wine_group", "runtimes.wine_desc"),
    ("dxvk", "runtimes.dxvk_group", "runtimes.dxvk_desc"),
    ("vkd3d", "runtimes.vkd3d_group", "runtimes.vkd3d_desc"),
    ("easytier", "runtimes.easytier_group", "runtimes.easytier_desc"),
)


_SUMMARY_KINDS: tuple[str, ...] = ("wine", "dxvk", "vkd3d", "easytier")


class RuntimeView(Gtk.Box):
    """Embeddable view for managing Wine, DXVK, VKD3D-Proton, and EasyTier runtimes."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        on_changed: Callable[[], None] | None = None,
        is_lan_active_cb: Callable[[], bool] | None = None,
        on_toast: Callable[[str], None] | None = None,
        on_status_summary_changed: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=0,
            hexpand=True,
            vexpand=True,
        )
        self.paths = paths
        self.manager = RuntimeManager(paths)
        self.update_manager = UpdateManager(paths, self.manager)
        self._on_changed = on_changed
        self._is_lan_active_cb: Callable[[], bool] = (
            is_lan_active_cb if is_lan_active_cb is not None else LanManager(paths).is_running
        )
        self._on_toast = on_toast
        self._on_status_summary_changed = on_status_summary_changed
        self._closed = False
        self._busy_kinds: set[str] = set()
        self._update_check_busy = False
        self._grant_priv_busy = False
        self._pending_update_report: UpdateReport | None = None
        self._easytier_grant_btn: Gtk.Button | None = None

        self._groups: dict[str, Adw.PreferencesGroup] = {}
        self._group_rows: dict[str, list[Gtk.Widget]] = {
            kind: [] for kind, _t, _d in _RUNTIME_SECTIONS
        }
        self._dl_buttons: dict[str, Gtk.Button] = {}
        self._progress_boxes: dict[str, Gtk.Box] = {}
        self._progress_bars: dict[str, Gtk.ProgressBar] = {}
        self._progress_labels: dict[str, Gtk.Label] = {}
        self._summary_chips: dict[str, Gtk.Label] = {}

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scrolled.set_vexpand(True)

        clamp = Adw.Clamp(
            maximum_size=720,
            margin_top=16,
            margin_bottom=24,
            margin_start=16,
            margin_end=16,
        )
        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        root_box.append(self._build_summary_card())

        for kind, title_key, desc_key in _RUNTIME_SECTIONS:
            section = self._build_kind_section(kind, title_key, desc_key)
            root_box.append(section)

        # System Wine status section
        sys_group = Adw.PreferencesGroup(title=esc(t("runtimes.system_group")))
        self._sys_group = sys_group
        sys_wine = shutil.which("wine")
        sys_row = Adw.ActionRow(
            title=t("runner.system"),
            subtitle=(
                t("runtimes.system_available", path=sys_wine)
                if sys_wine
                else t("runtimes.system_missing")
            ),
            use_markup=False,
        )
        sys_icon = Gtk.Image.new_from_icon_name(
            "object-select-symbolic" if sys_wine else "dialog-warning-symbolic"
        )
        sys_row.add_prefix(sys_icon)
        sys_group.add(sys_row)
        root_box.append(sys_group)

        clamp.set_child(root_box)
        scrolled.set_child(clamp)
        self.append(scrolled)

        self.refresh()

    def _build_summary_card(self) -> Gtk.Box:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        card.add_css_class("card")
        card.add_css_class("runtime-summary-card")

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._summary_icon = Gtk.Image(pixel_size=28, valign=Gtk.Align.CENTER)
        top_row.append(self._summary_icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        title_lbl = Gtk.Label(label=t("runtimes.summary_title"), xalign=0.0, wrap=True)
        title_lbl.add_css_class("title-4")
        text_box.append(title_lbl)

        self._summary_subtitle = Gtk.Label(xalign=0.0, wrap=True)
        self._summary_subtitle.add_css_class("dim-label")
        self._summary_subtitle.add_css_class("caption")
        text_box.append(self._summary_subtitle)
        top_row.append(text_box)

        self._check_updates_btn = Gtk.Button(
            label=t("runtimes.check_updates_btn"),
            valign=Gtk.Align.CENTER,
        )
        self._check_updates_btn.connect("clicked", self._on_check_or_update_all)
        top_row.append(self._check_updates_btn)
        card.append(top_row)

        chips_flow = Gtk.FlowBox(
            selection_mode=Gtk.SelectionMode.NONE,
            column_spacing=8,
            row_spacing=6,
            max_children_per_line=4,
            min_children_per_line=1,
            homogeneous=False,
        )
        for kind in _SUMMARY_KINDS:
            chip = Gtk.Label(xalign=0.0)
            chip.add_css_class("chip-pill")
            self._summary_chips[kind] = chip
            chips_flow.append(chip)
        card.append(chips_flow)

        return card

    def _refresh_summary(self) -> None:
        has_sys_wine = bool(shutil.which("wine"))
        has_managed_wine = bool(self.manager.list_installed("wine"))
        wine_ready = has_managed_wine or has_sys_wine
        self._sys_group.set_visible(has_sys_wine or not has_managed_wine)
        self._summary_icon.set_from_icon_name(
            "object-select-symbolic" if wine_ready else "dialog-warning-symbolic"
        )
        self._summary_icon.remove_css_class("success")
        self._summary_icon.remove_css_class("warning")
        self._summary_icon.add_css_class("success" if wine_ready else "warning")
        self._summary_subtitle.set_text(
            t("runtimes.summary_ready") if wine_ready else t("runtimes.summary_missing_wine")
        )

        for kind in _SUMMARY_KINDS:
            chip = self._summary_chips[kind]
            installed = bool(self.manager.list_installed(kind))
            name = _KIND_DISPLAY.get(kind, kind.upper())
            status_txt = (
                t("runtimes.status_installed")
                if installed
                else t("runtimes.status_not_installed")
            )
            chip.set_text(f"{name}: {status_txt}")
            chip.remove_css_class("status-pill-running")
            chip.remove_css_class("chip-pill")
            chip.add_css_class("status-pill-running" if installed else "chip-pill")

        if self._on_status_summary_changed is not None:
            self._on_status_summary_changed(wine_ready)

    def trigger_check_or_update(self) -> None:
        """Trigger update check or apply pending runtime updates."""
        self._on_check_or_update_all(self._check_updates_btn)

    def dispose_view(self) -> None:
        """Mark the view disposed so background callbacks become no-ops."""
        self._closed = True

    def _show_toast(self, message: str) -> None:
        if self._closed:
            return
        if self._on_toast is not None:
            self._on_toast(message)

    def _build_kind_section(self, kind: str, title_key: str, desc_key: str) -> Gtk.Box:
        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

        group = Adw.PreferencesGroup(
            title=esc(t(title_key)),
            description=esc(t(desc_key)),
        )

        dl_btn = Gtk.Button(label=t("runtimes.download_latest"), valign=Gtk.Align.CENTER)
        dl_btn.connect("clicked", lambda _b, k=kind: self._on_download_latest(k))
        group.set_header_suffix(dl_btn)

        self._groups[kind] = group
        self._dl_buttons[kind] = dl_btn
        container.append(group)

        prog_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        prog_box.set_visible(False)
        prog_bar = Gtk.ProgressBar()
        prog_lbl = Gtk.Label(xalign=0.0)
        prog_lbl.add_css_class("dim-label")
        prog_lbl.add_css_class("caption")
        prog_box.append(prog_bar)
        prog_box.append(prog_lbl)

        self._progress_boxes[kind] = prog_box
        self._progress_bars[kind] = prog_bar
        self._progress_labels[kind] = prog_lbl
        container.append(prog_box)

        return container

    def refresh(self) -> None:
        """Reload installed runtimes from disk for Wine, DXVK, VKD3D, and EasyTier."""
        for kind, _t, _d in _RUNTIME_SECTIONS:
            self._refresh_kind(kind)
        self._refresh_summary()

    def _refresh_kind(self, kind: str) -> None:
        group = self._groups[kind]
        for old_row in self._group_rows[kind]:
            group.remove(old_row)
        self._group_rows[kind].clear()

        installed = self.manager.list_installed(kind)
        active_dir = self.manager.get_active_dir(kind)
        active_name = active_dir.name if active_dir is not None else None

        dl_btn = self._dl_buttons[kind]
        if not installed:
            dl_btn.add_css_class("suggested-action")
            empty_row = Adw.ActionRow(title=t("runtimes.none_installed"), use_markup=False)
            empty_row.set_sensitive(False)
            group.add(empty_row)
            self._group_rows[kind].append(empty_row)
            return

        dl_btn.remove_css_class("suggested-action")
        for tag in installed:
            row = Adw.ActionRow(title=tag, use_markup=False)
            is_active = tag == active_name

            if is_active:
                pill = Gtk.Label(label=t("runtimes.active"), valign=Gtk.Align.CENTER)
                pill.add_css_class("status-pill-running")
                row.add_suffix(pill)
            else:
                set_btn = Gtk.Button(label=t("runtimes.set_active"), valign=Gtk.Align.CENTER)
                set_btn.add_css_class("flat")
                set_btn.connect("clicked", lambda _b, k=kind, tg=tag: self._on_set_active(k, tg))
                row.add_suffix(set_btn)

            del_btn = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text=t("common.delete"),
                valign=Gtk.Align.CENTER,
            )
            del_btn.add_css_class("flat")
            del_btn.connect("clicked", lambda _b, k=kind, tg=tag: self._on_delete_version(k, tg))
            row.add_suffix(del_btn)

            group.add(row)
            self._group_rows[kind].append(row)

        if kind == "easytier":
            self._easytier_grant_btn = None
            bins = self.manager.get_easytier_binaries()
            if bins is not None:
                core_bin, _cli_bin = bins
                method = detect_privilege_method(core_bin)
                setcap_cmd = format_setcap_hint(core_bin)
                if method == "cap_net_admin":
                    priv_sub = t("runtimes.easytier_priv_cap")
                    priv_icon_name = "object-select-symbolic"
                    show_copy = False
                    show_grant = False
                elif method == "root":
                    priv_sub = t("runtimes.easytier_priv_root")
                    priv_icon_name = "object-select-symbolic"
                    show_copy = False
                    show_grant = False
                elif method == "pkexec":
                    priv_sub = t("runtimes.easytier_priv_pkexec", cmd=setcap_cmd)
                    priv_icon_name = "dialog-information-symbolic"
                    show_copy = True
                    show_grant = True
                else:
                    priv_sub = t("runtimes.easytier_priv_none", cmd=setcap_cmd)
                    priv_icon_name = "dialog-warning-symbolic"
                    show_copy = True
                    show_grant = False

                priv_row = Adw.ActionRow(
                    title=t("runtimes.easytier_priv_title"),
                    subtitle=priv_sub,
                    use_markup=False,
                )
                priv_row.set_subtitle_selectable(True)
                priv_row.add_prefix(Gtk.Image.new_from_icon_name(priv_icon_name))
                if show_grant:
                    grant_btn = Gtk.Button(
                        label=t("runtimes.easytier_grant_btn"),
                        valign=Gtk.Align.CENTER,
                    )
                    grant_btn.add_css_class("suggested-action")
                    grant_btn.set_sensitive(not self._grant_priv_busy)
                    grant_btn.connect(
                        "clicked",
                        lambda _b, cmd=setcap_cmd: self._on_grant_easytier_priv(cmd),
                    )
                    priv_row.add_suffix(grant_btn)
                    self._easytier_grant_btn = grant_btn
                if show_copy:
                    copy_btn = Gtk.Button(
                        icon_name="edit-copy-symbolic",
                        tooltip_text=t("runtimes.easytier_copy_setcap"),
                        valign=Gtk.Align.CENTER,
                    )
                    copy_btn.add_css_class("flat")
                    copy_btn.connect(
                        "clicked",
                        lambda _b, cmd=setcap_cmd: self._copy_setcap_cmd(cmd),
                    )
                    priv_row.add_suffix(copy_btn)
                group.add(priv_row)
                self._group_rows[kind].append(priv_row)

    def _copy_setcap_cmd(self, cmd: str) -> None:
        copy_text_to_clipboard(self, cmd)
        self._show_toast(t("common.copied"))

    def _on_grant_easytier_priv(self, fallback_cmd: str) -> None:
        if self._grant_priv_busy or self._closed:
            return
        self._grant_priv_busy = True
        if self._easytier_grant_btn is not None:
            self._easytier_grant_btn.set_sensitive(False)
            self._easytier_grant_btn.set_label(t("runtimes.easytier_granting"))

        def _work() -> str:
            return grant_cap_net_admin(self.paths, self.manager)

        def _done(_method: str) -> None:
            if self._closed:
                return
            self._grant_priv_busy = False
            self._refresh_kind("easytier")
            self._notify_changed()
            self._show_toast(t("runtimes.easytier_granted_toast"))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._grant_priv_busy = False
            if self._easytier_grant_btn is not None:
                self._easytier_grant_btn.set_sensitive(True)
                self._easytier_grant_btn.set_label(t("runtimes.easytier_grant_btn"))
            if isinstance(exc, FileNotFoundError):
                copy_text_to_clipboard(self, fallback_cmd)
            self._show_toast(t("runtimes.easytier_grant_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_check_or_update_all(self, _btn: Gtk.Button) -> None:
        if self._update_check_busy or self._closed:
            return
        if self._pending_update_report is not None and any(
            item.is_update for item in self._pending_update_report.runtimes
        ):
            self._apply_all_runtime_updates(self._pending_update_report)
            return

        self._update_check_busy = True
        self._check_updates_btn.set_sensitive(False)
        self._check_updates_btn.set_label(t("runtimes.checking_updates"))

        def _work() -> UpdateReport:
            return self.update_manager.check_updates(force=True, include_runtimes=True)

        def _done(report: UpdateReport) -> None:
            if self._closed:
                return
            self._update_check_busy = False
            self._check_updates_btn.set_sensitive(True)
            available = [r for r in report.runtimes if r.is_update]
            if available:
                self._pending_update_report = report
                self._check_updates_btn.set_label(t("runtimes.update_all_btn"))
                self._check_updates_btn.add_css_class("suggested-action")
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(r.kind, r.kind.upper())} {r.latest_asset.tag}"
                    for r in available
                )
                self._show_toast(t("runtimes.updates_found", items=items))
            else:
                self._pending_update_report = None
                self._check_updates_btn.set_label(t("runtimes.check_updates_btn"))
                self._check_updates_btn.remove_css_class("suggested-action")
                if report.error:
                    self._show_toast(t("update.toast_check_failed", error=report.error))
                else:
                    self._show_toast(t("runtimes.no_updates"))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._update_check_busy = False
            self._check_updates_btn.set_sensitive(True)
            self._check_updates_btn.set_label(t("runtimes.check_updates_btn"))
            self._show_toast(t("update.toast_check_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _apply_all_runtime_updates(self, report: UpdateReport) -> None:
        if self._update_check_busy or self._closed:
            return
        self._update_check_busy = True
        self._check_updates_btn.set_sensitive(False)
        self._check_updates_btn.set_label(t("runtimes.updating_all"))

        def _progress(kind: str, downloaded: int, total: int) -> None:
            def _ui() -> bool:
                if self._closed or kind not in self._progress_boxes:
                    return False
                self._progress_boxes[kind].set_visible(True)
                if total > 0:
                    frac = min(1.0, downloaded / float(total))
                    pct = int(frac * 100)
                    self._progress_bars[kind].set_fraction(frac)
                    self._progress_labels[kind].set_text(
                        t("runtimes.downloading", name=_KIND_DISPLAY.get(kind, kind.upper()), percent=pct)
                    )
                else:
                    self._progress_bars[kind].pulse()
                    self._progress_labels[kind].set_text(
                        t(
                            "runtimes.downloading_unknown",
                            name=_KIND_DISPLAY.get(kind, kind.upper()),
                            size=format_bytes(downloaded),
                        )
                    )
                return False

            GLib.idle_add(_ui)

        def _work() -> RuntimeApplyResult:
            return self.update_manager.apply_runtime_updates(
                report,
                progress_cb=_progress,
                is_lan_active_cb=self._is_lan_active_cb,
            )

        def _done(result: RuntimeApplyResult) -> None:
            if self._closed:
                return
            self._update_check_busy = False
            self._pending_update_report = None
            self._check_updates_btn.set_sensitive(True)
            self._check_updates_btn.set_label(t("runtimes.check_updates_btn"))
            self._check_updates_btn.remove_css_class("suggested-action")
            for kind, _t, _d in _RUNTIME_SECTIONS:
                if kind not in self._busy_kinds:
                    self._progress_boxes[kind].set_visible(False)
            self.refresh()
            self._notify_changed()

            if result.updated:
                tag_by_kind = {r.kind: r.latest_asset.tag for r in report.runtimes}
                items = ", ".join(
                    f"{_KIND_DISPLAY.get(k, k.upper())} {tag_by_kind.get(k, '')}".strip()
                    for k in result.updated
                )
                if result.easytier_needs_cap_refresh:
                    self._show_toast(t("update.toast_runtimes_updated_cap", items=items))
                else:
                    self._show_toast(t("update.toast_runtimes_updated", items=items))
            elif result.deferred:
                items = ", ".join(_KIND_DISPLAY.get(k, k.upper()) for k in result.deferred)
                self._show_toast(t("update.toast_runtimes_deferred", items=items))
            elif result.failed:
                first_err = next(iter(result.failed.values()))
                self._show_toast(t("runtimes.install_failed", error=first_err))
            else:
                self._show_toast(t("runtimes.no_updates"))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._update_check_busy = False
            self._check_updates_btn.set_sensitive(True)
            self._check_updates_btn.set_label(t("runtimes.check_updates_btn"))
            self._check_updates_btn.remove_css_class("suggested-action")
            for kind, _t, _d in _RUNTIME_SECTIONS:
                if kind not in self._busy_kinds:
                    self._progress_boxes[kind].set_visible(False)
            self._show_toast(t("runtimes.install_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _on_set_active(self, kind: str, tag: str) -> None:
        try:
            self.manager.set_current(kind, tag)
        except Exception as exc:  # noqa: BLE001
            self._show_toast(str(exc))
            return
        self._refresh_kind(kind)
        self._refresh_summary()
        self._notify_changed()
        self._show_toast(t("runtimes.active_updated", kind=kind.upper(), tag=tag))

    def _on_delete_version(self, kind: str, tag: str) -> None:
        def _work() -> None:
            self.manager.delete_runtime(kind, tag)

        def _done(_res: object) -> None:
            if self._closed:
                return
            self._refresh_kind(kind)
            self._refresh_summary()
            self._notify_changed()
            self._show_toast(t("runtimes.deleted_toast", kind=kind.upper(), tag=tag))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._show_toast(t("runtimes.delete_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_download_latest(self, kind: str) -> None:
        if kind in self._busy_kinds:
            return
        self._busy_kinds.add(kind)
        self._dl_buttons[kind].set_sensitive(False)
        self._progress_boxes[kind].set_visible(True)
        self._progress_bars[kind].set_fraction(0.0)
        self._progress_labels[kind].set_text(t("runtimes.fetching"))

        def _work() -> ReleaseAsset:
            releases = self.manager.fetch_releases(kind, limit=10)
            if not releases:
                raise RuntimeError(t("runtimes.no_releases", kind=kind.upper()))
            asset = releases[0]

            def _progress(downloaded: int, total: int) -> None:
                def _ui() -> bool:
                    if self._closed:
                        return False
                    if total > 0:
                        frac = min(1.0, downloaded / float(total))
                        pct = int(frac * 100)
                        self._progress_bars[kind].set_fraction(frac)
                        self._progress_labels[kind].set_text(
                            t("runtimes.downloading", name=asset.name, percent=pct)
                        )
                    else:
                        self._progress_bars[kind].pulse()
                        self._progress_labels[kind].set_text(
                            t("runtimes.downloading_unknown", name=asset.name, size=format_bytes(downloaded))
                        )
                    return False

                GLib.idle_add(_ui)

            def _set_start() -> bool:
                if not self._closed:
                    self._progress_labels[kind].set_text(
                        t("runtimes.downloading", name=asset.name, percent=0)
                    )
                return False

            GLib.idle_add(_set_start)
            self.manager.install_release(asset, set_current=True, progress_cb=_progress)
            return asset

        def _done(asset: ReleaseAsset) -> None:
            if self._closed:
                return
            self._busy_kinds.discard(kind)
            self._dl_buttons[kind].set_sensitive(True)
            self._progress_boxes[kind].set_visible(False)
            self._refresh_kind(kind)
            self._refresh_summary()
            self._notify_changed()
            self._show_toast(t("runtimes.installed_toast", kind=kind.upper(), tag=asset.tag))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._busy_kinds.discard(kind)
            self._dl_buttons[kind].set_sensitive(True)
            self._progress_boxes[kind].set_visible(False)
            self._show_toast(t("runtimes.install_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)


class RuntimeDialog(Adw.Dialog):
    """Backwards-compatible Adw.Dialog wrapper around RuntimeView."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        on_changed: Callable[[], None] | None = None,
        is_lan_active_cb: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(
            title=t("runtimes.title"),
            content_width=620,
            content_height=580,
        )
        toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())

        view = RuntimeView(
            paths,
            on_changed=on_changed,
            is_lan_active_cb=is_lan_active_cb,
            on_toast=lambda msg: self._show_toast(msg),
        )
        object.__setattr__(self, "_toast_overlay", toast_overlay)
        object.__setattr__(self, "_view", view)

        toolbar_view.set_content(view)
        toast_overlay.set_child(toolbar_view)
        self.set_child(toast_overlay)
        self.connect("closed", self._on_closed)

    def _on_closed(self, _dialog: Adw.Dialog) -> None:
        self._view.dispose_view()

    def _show_toast(self, message: str) -> None:
        if self._view._closed:
            return
        self._toast_overlay.add_toast(Adw.Toast(title=esc(message)))

    def refresh(self) -> None:
        """Reload installed runtimes from disk."""
        self._view.refresh()

    def __getattr__(self, name: str) -> object:
        return getattr(self._view, name)

    def __setattr__(self, name: str, value: object) -> None:
        if name in {"_toast_overlay", "_view"} or "_view" not in self.__dict__:
            super().__setattr__(name, value)
            return
        if name in type(self).__dict__ or hasattr(Adw.Dialog, name):
            super().__setattr__(name, value)
            return
        if hasattr(self._view, name):
            setattr(self._view, name, value)
            return
        super().__setattr__(name, value)
