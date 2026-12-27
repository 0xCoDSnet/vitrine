"""Runtime Manager dialog for Wine, DXVK, and VKD3D-Proton."""

from __future__ import annotations

import shutil
from collections.abc import Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from vitrine.core.paths import AppPaths
from vitrine.i18n import t
from vitrine.runners.manager import ReleaseAsset, RuntimeManager
from vitrine.ui import esc, format_bytes, run_in_thread


class RuntimeDialog(Adw.Dialog):
    """Manage Wine, DXVK, and VKD3D-Proton runtimes from GitHub Releases."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        on_changed: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=t("runtimes.title"),
            content_width=620,
            content_height=580,
        )
        self.paths = paths
        self.manager = RuntimeManager(paths)
        self._on_changed = on_changed
        self._busy_kinds: set[str] = set()

        self._groups: dict[str, Adw.PreferencesGroup] = {}
        self._group_rows: dict[str, list[Gtk.Widget]] = {"wine": [], "dxvk": [], "vkd3d": []}
        self._dl_buttons: dict[str, Gtk.Button] = {}
        self._progress_boxes: dict[str, Gtk.Box] = {}
        self._progress_bars: dict[str, Gtk.ProgressBar] = {}
        self._progress_labels: dict[str, Gtk.Label] = {}

        self._toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()

        header = Adw.HeaderBar()
        toolbar_view.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=600,
            margin_top=16,
            margin_bottom=24,
            margin_start=16,
            margin_end=16,
        )
        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=20)

        for kind, title_key, desc_key in (
            ("wine", "runtimes.wine_group", "runtimes.wine_desc"),
            ("dxvk", "runtimes.dxvk_group", "runtimes.dxvk_desc"),
            ("vkd3d", "runtimes.vkd3d_group", "runtimes.vkd3d_desc"),
        ):
            section = self._build_kind_section(kind, title_key, desc_key)
            root_box.append(section)

        # System Wine status section
        sys_group = Adw.PreferencesGroup(title=esc(t("runtimes.system_group")))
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
            "emblem-ok-symbolic" if sys_wine else "dialog-warning-symbolic"
        )
        sys_row.add_prefix(sys_icon)
        sys_group.add(sys_row)
        root_box.append(sys_group)

        clamp.set_child(root_box)
        scrolled.set_child(clamp)
        toolbar_view.set_content(scrolled)
        self._toast_overlay.set_child(toolbar_view)
        self.set_child(self._toast_overlay)

        self.refresh()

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
        """Reload installed runtimes from disk for wine, dxvk, and vkd3d."""
        for kind in ("wine", "dxvk", "vkd3d"):
            self._refresh_kind(kind)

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

    def _notify_changed(self) -> None:
        if self._on_changed is not None:
            self._on_changed()

    def _on_set_active(self, kind: str, tag: str) -> None:
        try:
            self.manager.set_current(kind, tag)
        except Exception as exc:  # noqa: BLE001
            self._toast_overlay.add_toast(Adw.Toast(title=esc(str(exc))))
            return
        self._refresh_kind(kind)
        self._notify_changed()
        self._toast_overlay.add_toast(
            Adw.Toast(title=esc(t("runtimes.active_updated", kind=kind.upper(), tag=tag)))
        )

    def _on_delete_version(self, kind: str, tag: str) -> None:
        def _work() -> None:
            self.manager.delete_runtime(kind, tag)

        def _done(_res: object) -> None:
            self._refresh_kind(kind)
            self._notify_changed()
            self._toast_overlay.add_toast(
                Adw.Toast(title=esc(t("runtimes.deleted_toast", kind=kind.upper(), tag=tag)))
            )

        def _err(exc: Exception) -> None:
            self._toast_overlay.add_toast(
                Adw.Toast(title=esc(t("runtimes.delete_failed", error=str(exc))))
            )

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

            GLib.idle_add(
                lambda: (
                    self._progress_labels[kind].set_text(
                        t("runtimes.downloading", name=asset.name, percent=0)
                    ),
                    False,
                )[1]
            )
            self.manager.install_release(asset, set_current=True, progress_cb=_progress)
            return asset

        def _done(asset: ReleaseAsset) -> None:
            self._busy_kinds.discard(kind)
            self._dl_buttons[kind].set_sensitive(True)
            self._progress_boxes[kind].set_visible(False)
            self._refresh_kind(kind)
            self._notify_changed()
            self._toast_overlay.add_toast(
                Adw.Toast(title=esc(t("runtimes.installed_toast", kind=kind.upper(), tag=asset.tag)))
            )

        def _err(exc: Exception) -> None:
            self._busy_kinds.discard(kind)
            self._dl_buttons[kind].set_sensitive(True)
            self._progress_boxes[kind].set_visible(False)
            self._toast_overlay.add_toast(
                Adw.Toast(title=esc(t("runtimes.install_failed", error=str(exc))))
            )

        run_in_thread(_work, on_done=_done, on_error=_err)
