"""P2P Virtual LAN dialog powered by EasyTier (GTK4 + Libadwaita)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from vitrine.core.config import load_config, update_config
from vitrine.core.lan import (
    DEFAULT_LISTEN_PORT,
    LanCreateMode,
    LanManager,
    LanMode,
    LanRoomConfig,
    LanRoomStore,
    LanStatus,
    PeerInfo,
    ReachabilityReport,
    RelayRequiredError,
    RelayUnreachableError,
    SavedLanRoom,
    decode_invite,
    detect_privilege_method,
    encode_invite,
    generate_room_config,
    grant_cap_net_admin,
    host_endpoints_from_report,
    probe_reachability,
    resolve_auto_room_params,
    select_best_public_relays,
)
from vitrine.core.paths import AppPaths
from vitrine.i18n import t
from vitrine.runners.manager import RuntimeManager
from vitrine.ui import (
    build_file_filter,
    copy_text_to_clipboard,
    esc,
    format_bytes,
    run_in_thread,
    select_combo_key,
    selected_combo_key,
    set_combo_options,
)

logger = logging.getLogger(__name__)

_LAN_CREATE_MODES: tuple[LanCreateMode, ...] = (
    "auto",
    "friend_host",
    "custom_relay",
    "community_relay",
)


def _parent_window(widget: Gtk.Widget) -> Gtk.Window | None:
    root = widget.get_root()
    return root if isinstance(root, Gtk.Window) else None


def _split_uri_list(raw: str) -> list[str]:
    return [part for part in re.split(r"[\s,;]+", raw.strip()) if part]


def _default_toml_filename(cfg: LanRoomConfig) -> str:
    slug = re.sub(r"[^A-Za-z0-9_-]+", "-", cfg.room_name.strip()).strip("-")
    if slug:
        return f"vitrine-lan-{slug[:32]}.toml"
    return "vitrine-lan.toml"


class LanView(Gtk.Box):
    """Embeddable view for EasyTier P2P Virtual LAN rooms, invites, Windows TOML, and peers."""

    def __init__(
        self,
        paths: AppPaths,
        runtime_manager: RuntimeManager,
        lan_manager: LanManager,
        *,
        room_store: LanRoomStore | None = None,
        active_room_getter: Callable[[], LanRoomConfig | None] | None = None,
        active_room_setter: Callable[[LanRoomConfig | None], None] | None = None,
        on_status_changed: Callable[[bool], None] | None = None,
        on_open_runtimes: Callable[[], None] | None = None,
        on_toast: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=0,
            hexpand=True,
            vexpand=True,
        )
        self.paths = paths
        self.runtime_manager = runtime_manager
        self.lan_manager = lan_manager
        self._room_store = room_store if room_store is not None else LanRoomStore(paths)
        self._active_room_getter = active_room_getter
        self._active_room_setter = active_room_setter
        self._on_status_changed = on_status_changed
        self._on_open_runtimes = on_open_runtimes
        self._on_toast = on_toast
        self._local_room: LanRoomConfig | None = None
        self._active_network_name: str = ""
        self._default_relay: str = self._load_default_relay()

        self._closed = False
        self._probing = False
        self._busy_action = False
        self._grant_priv_busy = False
        self._poll_in_flight = False
        self._poll_source_id: int = 0
        self._reachability: ReachabilityReport | None = None
        self._peer_rows: list[Gtk.Widget] = []
        self._saved_rooms: list[SavedLanRoom] = []
        self._setup_room_rows: list[Gtk.Widget] = []
        self._active_room_rows: list[Gtk.Widget] = []
        self._room_action_btns: list[Gtk.Button] = []
        self._mode_keys: list[str] = list(_LAN_CREATE_MODES)

        # Inline live progress strip shown during auto-install / probe / connect / switch
        self._action_status_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=6,
            margin_top=10,
            margin_bottom=6,
            margin_start=18,
            margin_end=18,
        )
        self._action_progress_bar = Gtk.ProgressBar()
        self._action_status_lbl = Gtk.Label(xalign=0.0, wrap=True)
        self._action_status_lbl.add_css_class("dim-label")
        self._action_status_lbl.add_css_class("caption")
        self._action_status_box.append(self._action_progress_bar)
        self._action_status_box.append(self._action_status_lbl)
        self._action_status_box.set_visible(False)
        self.append(self._action_status_box)

        self._main_stack = Gtk.Stack()
        self._main_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._main_stack.set_vexpand(True)
        self._main_stack.add_named(self._build_setup_page(), "setup")
        self._main_stack.add_named(self._build_active_page(), "active")
        self.append(self._main_stack)

        self._initialize_view()

    def activate_view(self) -> None:
        """Refresh state and start/resume peer polling when the LAN tab becomes visible."""
        if self._closed:
            return
        self._refresh_engine_and_priv_hints()
        self._refresh_saved_rooms()
        if (
            self._get_active_room() is not None
            or self._main_stack.get_visible_child_name() == "active"
        ):
            self._start_polling()
            self._poll_once()
        else:
            self._check_existing_session_async()
            if self._reachability is None:
                self._start_reachability_probe()

    def deactivate_view(self) -> None:
        """Pause background peer polling when switching away from the LAN tab."""
        self._stop_polling()

    def dispose_view(self) -> None:
        """Mark the view disposed and cancel any active polling timer."""
        self._closed = True
        self._stop_polling()

    def refresh(self) -> None:
        """Refresh hints, saved rooms, and active session status."""
        if self._closed:
            return
        self._refresh_engine_and_priv_hints()
        self._refresh_saved_rooms()
        if (
            self._get_active_room() is not None
            or self._main_stack.get_visible_child_name() == "active"
        ):
            self._poll_once()

    # ------------------------------------------------------------------
    # State & UI Helpers
    # ------------------------------------------------------------------

    def _get_active_room(self) -> LanRoomConfig | None:
        if self._active_room_getter is not None:
            return self._active_room_getter()
        return self._local_room

    def _set_active_room(self, cfg: LanRoomConfig | None) -> None:
        self._local_room = cfg
        self._active_network_name = cfg.network_name if cfg is not None else ""
        if self._active_room_setter is not None:
            self._active_room_setter(cfg)

    def _notify_status(self, connected: bool) -> None:
        if self._on_status_changed is not None:
            self._on_status_changed(connected)

    def _show_toast(self, message: str) -> None:
        if self._closed:
            return
        if self._on_toast is not None:
            self._on_toast(message)

    def _copy_clipboard(self, text: str) -> None:
        if self.get_display() is not None:
            self.get_clipboard().set(text)
            return
        copy_text_to_clipboard(self, text)

    def _mode_label(self, mode: str) -> str:
        key = f"lan.mode.{mode}"
        translated = t(key)
        return translated if translated != key else (mode or "-")

    def _set_action_status(self, text: str, fraction: float | None = None) -> None:
        if self._closed:
            return
        self._action_status_box.set_visible(True)
        self._action_status_lbl.set_text(text)
        if fraction is None:
            self._action_progress_bar.pulse()
        else:
            self._action_progress_bar.set_fraction(max(0.0, min(1.0, fraction)))

    def _set_action_status_async(self, text: str, fraction: float | None = None) -> None:
        def _ui() -> bool:
            if self._closed:
                return False
            self._set_action_status(text, fraction)
            return False

        GLib.idle_add(_ui)

    def _set_busy(self, busy: bool) -> None:
        self._busy_action = busy
        self._create_btn.set_sensitive(not busy)
        self._join_btn.set_sensitive(not busy)
        self._disconnect_btn.set_sensitive(not busy)
        for btn in self._room_action_btns:
            btn.set_sensitive(not busy)
        if not busy:
            self._action_status_box.set_visible(False)

    def _ensure_easytier_installed(self) -> None:
        """Install EasyTier (fail-closed SHA-256) automatically if missing."""
        if self.runtime_manager.get_easytier_binaries() is not None:
            return

        self._set_action_status_async(t("runtimes.fetching"), None)
        releases = self.runtime_manager.fetch_releases("easytier", limit=10)
        if not releases:
            raise RuntimeError(t("runtimes.no_releases", kind="EASYTIER"))
        asset = releases[0]

        def _progress(downloaded: int, total: int) -> None:
            if total > 0:
                frac = min(1.0, downloaded / float(total))
                pct = int(frac * 100)
                self._set_action_status_async(
                    t("lan.step_installing_engine", percent=pct),
                    frac,
                )
            else:
                self._set_action_status_async(
                    t("lan.step_installing_engine_size", size=format_bytes(downloaded)),
                    None,
                )

        self._set_action_status_async(t("lan.step_installing_engine", percent=0), 0.0)
        self.runtime_manager.install_release(
            asset,
            set_current=True,
            progress_cb=_progress,
            require_sha256=True,
        )

    def _refresh_engine_and_priv_hints(self) -> None:
        if self._closed:
            return
        bins = self.runtime_manager.get_easytier_binaries()
        self._engine_hint_card.set_visible(bins is None)

        show_grant = False
        if bins is not None:
            core_bin, _cli_bin = bins
            show_grant = detect_privilege_method(core_bin) == "pkexec"
        self._priv_group.set_visible(show_grant)

    def _on_grant_cap_clicked(self, _btn: Gtk.Button) -> None:
        if self._grant_priv_busy or self._closed:
            return
        self._grant_priv_busy = True
        self._grant_cap_btn.set_sensitive(False)
        self._grant_cap_btn.set_label(t("runtimes.easytier_granting"))

        def _work() -> str:
            return grant_cap_net_admin(self.paths, self.runtime_manager)

        def _done(_method: str) -> None:
            if self._closed:
                return
            self._grant_priv_busy = False
            self._grant_cap_btn.set_sensitive(True)
            self._grant_cap_btn.set_label(t("lan.priv_grant_btn"))
            self._refresh_engine_and_priv_hints()
            self._show_toast(t("runtimes.easytier_granted_toast"))

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._grant_priv_busy = False
            self._grant_cap_btn.set_sensitive(True)
            self._grant_cap_btn.set_label(t("lan.priv_grant_btn"))
            self._show_toast(t("runtimes.easytier_grant_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    # ------------------------------------------------------------------
    # Page 1: Setup (Create Room / Join by Code / My Rooms)
    # ------------------------------------------------------------------

    def _build_setup_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=720,
            margin_top=14,
            margin_bottom=24,
            margin_start=16,
            margin_end=16,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Unobtrusive hint shown only when EasyTier is not yet downloaded
        self._engine_hint_card = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
        )
        self._engine_hint_card.add_css_class("card")
        hint_inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        hint_icon = Gtk.Image.new_from_icon_name("dialog-information-symbolic")
        hint_icon.set_valign(Gtk.Align.CENTER)
        hint_inner.append(hint_icon)

        self._engine_hint_label = Gtk.Label(
            label=t("lan.engine_auto_hint"),
            wrap=True,
            xalign=0.0,
        )
        self._engine_hint_label.add_css_class("caption")
        self._engine_hint_label.set_hexpand(True)
        hint_inner.append(self._engine_hint_label)
        self._engine_hint_card.append(hint_inner)
        self._engine_hint_card.set_visible(False)
        root.append(self._engine_hint_card)

        # 1-click CAP_NET_ADMIN prompt (only visible when pkexec is currently required)
        self._priv_group = Adw.PreferencesGroup()
        self._priv_row = Adw.ActionRow(
            title=t("runtimes.easytier_priv_title"),
            subtitle=t("lan.priv_grant_sub"),
            use_markup=False,
        )
        self._priv_row.add_prefix(Gtk.Image.new_from_icon_name("security-medium-symbolic"))
        self._grant_cap_btn = Gtk.Button(
            label=t("lan.priv_grant_btn"),
            valign=Gtk.Align.CENTER,
        )
        self._grant_cap_btn.connect("clicked", self._on_grant_cap_clicked)
        self._priv_row.add_suffix(self._grant_cap_btn)
        self._priv_group.add(self._priv_row)
        self._priv_group.set_visible(False)
        root.append(self._priv_group)

        self._setup_tabs = Adw.ViewStack()
        switcher = Adw.ViewSwitcher(
            stack=self._setup_tabs,
            policy=Adw.ViewSwitcherPolicy.WIDE,
            halign=Gtk.Align.CENTER,
        )
        root.append(switcher)

        self._setup_tabs.add_titled_with_icon(
            self._build_create_tab(),
            "create",
            t("lan.tab_create"),
            "list-add-symbolic",
        )
        self._setup_tabs.add_titled_with_icon(
            self._build_join_tab(),
            "join",
            t("lan.tab_join"),
            "network-transmit-receive-symbolic",
        )
        root.append(self._setup_tabs)

        # Saved rooms ("My Rooms") on setup page
        self._setup_rooms_group = Adw.PreferencesGroup(title=esc(t("lan.rooms_group")))
        root.append(self._setup_rooms_group)

        clamp.set_child(root)
        scrolled.set_child(clamp)
        return scrolled

    def _build_create_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        simple_group = Adw.PreferencesGroup(title=esc(t("lan.create_group")))
        self._room_name_entry = Adw.EntryRow(title=t("lan.room_name_field"), use_markup=False)
        simple_group.add(self._room_name_entry)
        box.append(simple_group)

        self._auto_mode_label = Gtk.Label(
            label=t("lan.auto_mode_hint"),
            wrap=True,
            xalign=0.0,
        )
        self._auto_mode_label.add_css_class("dim-label")
        self._auto_mode_label.add_css_class("caption")
        box.append(self._auto_mode_label)

        # Primary 1-click button
        btn_box = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=2)
        self._create_btn = Gtk.Button(label=t("lan.create_btn"))
        self._create_btn.add_css_class("suggested-action")
        self._create_btn.add_css_class("pill")
        self._create_btn.connect("clicked", self._on_create_clicked)
        btn_box.append(self._create_btn)
        box.append(btn_box)

        # Collapsed Advanced Settings (mode, relay/endpoint, port, reachability, CGNAT)
        adv_group = Adw.PreferencesGroup()
        self._advanced_expander = Adw.ExpanderRow(
            title=t("lan.advanced_title"),
            subtitle=t("lan.advanced_sub"),
            expanded=False,
            use_markup=False,
        )

        self._mode_combo = Adw.ComboRow(title=t("lan.mode_field"), use_markup=False)
        set_combo_options(
            self._mode_combo,
            [t(f"lan.mode.{m}") for m in self._mode_keys],
        )
        select_combo_key(self._mode_combo, self._mode_keys, "auto")
        self._mode_combo.connect("notify::selected", self._on_mode_changed)
        self._advanced_expander.add_row(self._mode_combo)

        self._relay_entry = Adw.EntryRow(title=t("lan.endpoint_field"), use_markup=False)
        if self._default_relay:
            self._relay_entry.set_text(self._default_relay)
        self._advanced_expander.add_row(self._relay_entry)

        self._port_spin = Adw.SpinRow.new_with_range(1, 65535, 1)
        self._port_spin.set_use_markup(False)
        self._port_spin.set_title(t("lan.port_field"))
        self._port_spin.set_value(float(DEFAULT_LISTEN_PORT))
        self._advanced_expander.add_row(self._port_spin)

        self._reachability_row = Adw.ActionRow(
            title=t("lan.reachability_title"),
            subtitle=t("lan.reachability_checking"),
            use_markup=False,
        )
        self._reachability_icon = Gtk.Image.new_from_icon_name("network-transmit-receive-symbolic")
        self._reachability_row.add_prefix(self._reachability_icon)
        self._recheck_btn = Gtk.Button(
            label=t("lan.reachability_recheck"),
            valign=Gtk.Align.CENTER,
        )
        self._recheck_btn.add_css_class("flat")
        self._recheck_btn.connect("clicked", lambda _b: self._start_reachability_probe())
        self._reachability_row.add_suffix(self._recheck_btn)
        self._advanced_expander.add_row(self._reachability_row)

        # CGNAT / NAT warning row (shown only when friend_host selected and !can_friend_host)
        self._cgnat_card = Gtk.ListBoxRow(activatable=False, selectable=False)
        cgnat_inner = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=10,
            margin_top=10,
            margin_bottom=10,
            margin_start=12,
            margin_end=12,
        )
        cgnat_icon = Gtk.Image.new_from_icon_name("dialog-warning-symbolic")
        cgnat_icon.set_valign(Gtk.Align.START)
        cgnat_icon.add_css_class("warning")
        cgnat_inner.append(cgnat_icon)

        self._cgnat_label = Gtk.Label(
            label=t("lan.cgnat_warning", port=DEFAULT_LISTEN_PORT),
            wrap=True,
            xalign=0.0,
        )
        self._cgnat_label.add_css_class("caption")
        self._cgnat_label.set_hexpand(True)
        cgnat_inner.append(self._cgnat_label)
        self._cgnat_card.set_child(cgnat_inner)
        self._cgnat_card.set_visible(False)
        self._advanced_expander.add_row(self._cgnat_card)

        adv_group.add(self._advanced_expander)
        box.append(adv_group)

        self._update_mode_fields()
        return box

    def _build_join_tab(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        join_group = Adw.PreferencesGroup(title=esc(t("lan.join_group")))
        self._invite_entry = Adw.EntryRow(title=t("lan.invite_field"), use_markup=False)
        join_group.add(self._invite_entry)
        box.append(join_group)

        btn_box = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=4)
        self._join_btn = Gtk.Button(label=t("lan.join_btn"))
        self._join_btn.add_css_class("suggested-action")
        self._join_btn.add_css_class("pill")
        self._join_btn.connect("clicked", self._on_join_clicked)
        btn_box.append(self._join_btn)
        box.append(btn_box)

        return box

    def _selected_mode(self) -> LanCreateMode:
        raw = selected_combo_key(self._mode_combo, self._mode_keys, "auto")
        if raw in _LAN_CREATE_MODES:
            return raw  # type: ignore[return-value]
        return "auto"

    def _on_mode_changed(self, _combo: Adw.ComboRow, _pspec: object) -> None:
        self._update_mode_fields()

    def _load_default_relay(self) -> str:
        try:
            return load_config(self.paths).settings.lan_default_relay
        except (OSError, ValueError):
            return ""

    def _save_default_relay(self, relay_uri: str) -> None:
        cleaned = relay_uri.strip()
        if not cleaned:
            return
        try:
            update_config(
                self.paths,
                lambda c: setattr(c.settings, "lan_default_relay", cleaned),
            )
            self._default_relay = cleaned
        except (OSError, ValueError):
            logger.warning("Failed to persist lan_default_relay %r", cleaned, exc_info=True)

    def _update_mode_fields(self) -> None:
        mode = self._selected_mode()
        if mode == "friend_host":
            self._relay_entry.set_title(t("lan.endpoint_field"))
            self._relay_entry.set_visible(True)
        elif mode in ("custom_relay", "community_relay"):
            self._relay_entry.set_title(t("lan.relay_field"))
            self._relay_entry.set_visible(True)
        else:
            self._relay_entry.set_visible(False)

        show_cgnat = (
            mode == "friend_host"
            and self._reachability is not None
            and not self._reachability.can_friend_host
        )
        self._cgnat_card.set_visible(show_cgnat)

        if mode == "auto":
            if self._reachability is None:
                self._auto_mode_label.set_text(t("lan.auto_mode_hint"))
            elif self._reachability.can_friend_host:
                self._auto_mode_label.set_text(t("lan.auto_mode_direct"))
            else:
                self._auto_mode_label.set_text(t("lan.auto_mode_relay"))
            self._auto_mode_label.set_visible(True)
        else:
            self._auto_mode_label.set_visible(False)

    def _start_reachability_probe(self) -> None:
        if self._probing or self._closed:
            return
        self._probing = True
        self._recheck_btn.set_sensitive(False)
        self._reachability_row.set_subtitle(t("lan.reachability_checking"))
        self._reachability_icon.set_from_icon_name("network-transmit-receive-symbolic")
        listen_port = int(self._port_spin.get_value())

        def _work() -> ReachabilityReport:
            return probe_reachability(listen_port=listen_port)

        def _done(report: ReachabilityReport) -> None:
            if self._closed:
                return
            self._probing = False
            self._recheck_btn.set_sensitive(True)
            self._apply_reachability(report)

        def _err(_exc: Exception) -> None:
            if self._closed:
                return
            self._probing = False
            self._recheck_btn.set_sensitive(True)

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _apply_reachability(self, report: ReachabilityReport) -> None:
        self._reachability = report
        parts: list[str] = []
        if report.has_ipv6 and report.ipv6_addr:
            parts.append(t("lan.reachability_ipv6", addr=report.ipv6_addr))
        else:
            parts.append(t("lan.reachability_no_ipv6"))

        if report.public_ipv4:
            parts.append(t("lan.reachability_ipv4", addr=report.public_ipv4))
        else:
            parts.append(t("lan.reachability_no_ipv4"))

        if report.upnp_available:
            parts.append(t("lan.reachability_upnp"))
        else:
            parts.append(t("lan.reachability_no_upnp"))

        details = " · ".join(parts)
        if report.can_friend_host:
            self._reachability_row.set_subtitle(t("lan.reachability_ok", details=details))
            self._reachability_icon.set_from_icon_name("object-select-symbolic")
        else:
            self._reachability_row.set_subtitle(t("lan.reachability_limited", details=details))
            self._reachability_icon.set_from_icon_name("dialog-warning-symbolic")

        self._update_mode_fields()

    def _build_host_endpoints(
        self,
        mode: LanMode,
        raw_field: str,
        listen_port: int,
    ) -> tuple[list[str], list[str]]:
        manual = _split_uri_list(raw_field)
        if mode in ("custom_relay", "community_relay"):
            return manual, []

        endpoints: list[str] = list(manual)
        endpoints.extend(host_endpoints_from_report(self._reachability, listen_port))
        return [], endpoints

    def _on_create_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy_action or self._closed:
            return
        mode = self._selected_mode()
        room_name = self._room_name_entry.get_text().strip()
        raw_relay = self._relay_entry.get_text().strip()
        listen_port = int(self._port_spin.get_value())

        if mode == "custom_relay" and not raw_relay:
            self._advanced_expander.set_expanded(True)
            self._relay_entry.grab_focus()
            self._show_toast(t("lan.error_relay_required"))
            return

        cached_report = self._reachability
        default_relay = self._default_relay
        self._set_busy(True)
        self._create_btn.set_label(t("lan.starting"))
        self._set_action_status(t("lan.step_connecting"), None)

        def _work() -> tuple[LanRoomConfig, LanStatus, ReachabilityReport | None, float | None]:
            self._ensure_easytier_installed()
            bins = self.runtime_manager.get_easytier_binaries()
            core_bin, cli_bin = bins if bins is not None else (None, None)
            resolved_report = cached_report
            should_verify_in_start = False
            auto_public_rtt_ms: float | None = None
            if mode == "auto":
                if resolved_report is None:
                    self._set_action_status_async(t("lan.step_probing"), None)
                    resolved_report = probe_reachability(listen_port=listen_port)
                if not resolved_report.can_friend_host:
                    if default_relay:
                        self._set_action_status_async(t("lan.step_verifying_relay"), None)
                    else:
                        self._set_action_status_async(t("lan.step_selecting_relay"), None)
                resolution = resolve_auto_room_params(
                    "auto",
                    report=resolved_report,
                    default_relay=default_relay,
                    verify_relays=True,
                    listen_port=listen_port,
                    allow_public_discovery=True,
                    easytier_core_bin=core_bin,
                    easytier_cli_bin=cli_bin,
                )
                resolved_report = resolution.reachability
                auto_public_rtt_ms = resolution.relay_rtt_ms
                cfg = generate_room_config(
                    mode=resolution.mode,
                    relays=resolution.relays,
                    room_name=room_name,
                    listen_port=listen_port,
                    host_endpoints=resolution.host_endpoints,
                    reachability=resolution.reachability,
                )
            elif mode == "community_relay" and not raw_relay:
                self._set_action_status_async(t("lan.step_selecting_relay"), None)
                best_relays = select_best_public_relays(
                    easytier_core_bin=core_bin,
                    easytier_cli_bin=cli_bin,
                )
                auto_public_rtt_ms = best_relays[0][1]
                cfg = generate_room_config(
                    mode="community_relay",
                    relays=[uri for uri, _ in best_relays],
                    room_name=room_name,
                    listen_port=listen_port,
                )
            else:
                relays, host_endpoints = self._build_host_endpoints(mode, raw_relay, listen_port)
                cfg = generate_room_config(
                    mode=mode,
                    relays=relays,
                    room_name=room_name,
                    listen_port=listen_port,
                    host_endpoints=host_endpoints,
                )
                if mode in ("custom_relay", "community_relay"):
                    self._set_action_status_async(t("lan.step_verifying_relay"), None)
                    should_verify_in_start = True

            self._set_action_status_async(t("lan.step_connecting"), None)
            status = self.lan_manager.start(
                cfg,
                is_host=True,
                auto_cleanup_on_exit=True,
                verify_relays=should_verify_in_start,
            )
            try:
                self._room_store.save_room(cfg, is_host=True)
            except (OSError, ValueError):
                logger.warning(
                    "Failed to persist LAN room %r after starting EasyTier",
                    cfg.room_name,
                    exc_info=True,
                )
            if cfg.mode == "custom_relay" and cfg.peers:
                self._save_default_relay(cfg.peers[0])
            return cfg, status, resolved_report, auto_public_rtt_ms

        def _done(
            result: tuple[LanRoomConfig, LanStatus, ReachabilityReport | None, float | None],
        ) -> None:
            if self._closed:
                return
            cfg, status, resolved_report, auto_public_rtt_ms = result
            self._set_busy(False)
            self._create_btn.set_label(t("lan.create_btn"))
            if cfg.mode == "custom_relay" and cfg.peers:
                self._default_relay = cfg.peers[0]
                self._relay_entry.set_text(cfg.peers[0])
            if resolved_report is not None:
                self._apply_reachability(resolved_report)
            self._refresh_engine_and_priv_hints()
            self._set_active_room(cfg)
            self._notify_status(True)
            self._enter_active_view(status)
            if auto_public_rtt_ms is not None:
                self._show_toast(
                    t("lan.auto_public_relay_toast", ms=max(1, round(auto_public_rtt_ms)))
                )

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._set_busy(False)
            self._create_btn.set_label(t("lan.create_btn"))
            self._refresh_engine_and_priv_hints()
            if isinstance(exc, RelayRequiredError):
                self._advanced_expander.set_expanded(True)
                select_combo_key(self._mode_combo, self._mode_keys, "custom_relay")
                self._update_mode_fields()
                self._relay_entry.grab_focus()
                self._show_toast(t("lan.relay_required_toast"))
            elif isinstance(exc, RelayUnreachableError):
                self._advanced_expander.set_expanded(True)
                select_combo_key(self._mode_combo, self._mode_keys, "custom_relay")
                self._update_mode_fields()
                self._relay_entry.grab_focus()
                self._show_toast(t("lan.relay_unreachable_toast", error=str(exc)))
            else:
                self._show_toast(t("lan.start_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_join_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy_action or self._closed:
            return
        invite_text = self._invite_entry.get_text().strip()
        if not invite_text:
            self._show_toast(t("lan.error_invite_empty"))
            return

        self._set_busy(True)
        self._join_btn.set_label(t("lan.joining"))
        self._set_action_status(t("lan.step_connecting"), None)

        def _work() -> tuple[LanRoomConfig, LanStatus]:
            cfg = decode_invite(invite_text)
            self._ensure_easytier_installed()
            self._set_action_status_async(t("lan.step_connecting"), None)
            status = self.lan_manager.start(cfg, is_host=False, auto_cleanup_on_exit=True)
            try:
                self._room_store.save_room(cfg, is_host=False)
            except (OSError, ValueError):
                logger.warning(
                    "Failed to persist LAN room %r after joining EasyTier",
                    cfg.room_name,
                    exc_info=True,
                )
            return cfg, status

        def _done(result: tuple[LanRoomConfig, LanStatus]) -> None:
            if self._closed:
                return
            cfg, status = result
            self._set_busy(False)
            self._join_btn.set_label(t("lan.join_btn"))
            self._refresh_engine_and_priv_hints()
            self._set_active_room(cfg)
            self._notify_status(True)
            self._enter_active_view(status)

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._set_busy(False)
            self._join_btn.set_label(t("lan.join_btn"))
            self._refresh_engine_and_priv_hints()
            self._show_toast(t("lan.join_failed", error=str(exc)))

        run_in_thread(_work, on_done=_done, on_error=_err)

    # ------------------------------------------------------------------
    # Saved Rooms ("My Rooms") Rendering & 1-Click Switching
    # ------------------------------------------------------------------

    def _refresh_saved_rooms(self) -> None:
        if self._closed:
            return
        try:
            rooms = self._room_store.list_rooms()
        except (OSError, ValueError) as exc:
            rooms = []
            self._show_toast(str(exc))

        self._saved_rooms = rooms
        self._room_action_btns.clear()

        active_cfg = self._get_active_room()
        active_net = (
            active_cfg.network_name
            if active_cfg is not None
            else self._active_network_name
        )
        has_active = bool(active_net)

        self._populate_rooms_group(
            self._setup_rooms_group,
            self._setup_room_rows,
            rooms,
            active_net=active_net,
            has_active=has_active,
        )
        self._populate_rooms_group(
            self._active_rooms_group,
            self._active_room_rows,
            rooms,
            active_net=active_net,
            has_active=has_active,
        )

    def _populate_rooms_group(
        self,
        group: Adw.PreferencesGroup,
        row_store: list[Gtk.Widget],
        rooms: list[SavedLanRoom],
        *,
        active_net: str,
        has_active: bool,
    ) -> None:
        for old in row_store:
            group.remove(old)
        row_store.clear()

        if not rooms:
            empty_row = Adw.ActionRow(title=t("lan.rooms_empty"), use_markup=False)
            empty_row.set_sensitive(False)
            group.add(empty_row)
            row_store.append(empty_row)
            return

        for room in rooms:
            title = room.name or room.config.room_name or t("lan.room_unnamed")
            role_lbl = t("lan.room_role_host") if room.is_host else t("lan.room_role_guest")
            mode_lbl = self._mode_label(room.config.mode)
            row = Adw.ActionRow(
                title=title,
                subtitle=f"{role_lbl} · {mode_lbl}",
                use_markup=False,
            )

            is_active = has_active and room.config.network_name == active_net
            if is_active:
                badge = Gtk.Label(
                    label=t("lan.room_active_badge"),
                    valign=Gtk.Align.CENTER,
                )
                badge.add_css_class("status-pill-running")
                row.add_suffix(badge)
            else:
                btn_lbl = t("lan.room_switch_btn") if has_active else t("lan.room_connect_btn")
                action_btn = Gtk.Button(label=btn_lbl, valign=Gtk.Align.CENTER)
                action_btn.add_css_class("suggested-action")
                action_btn.set_sensitive(not self._busy_action)
                action_btn.connect("clicked", lambda _b, r=room: self._on_connect_saved_room(r))
                row.add_suffix(action_btn)
                self._room_action_btns.append(action_btn)

            copy_btn = Gtk.Button(
                icon_name="edit-copy-symbolic",
                tooltip_text=t("lan.room_copy_invite_tip"),
                valign=Gtk.Align.CENTER,
            )
            copy_btn.add_css_class("flat")
            copy_btn.connect("clicked", lambda _b, cfg=room.config: self._copy_invite_for_config(cfg))
            row.add_suffix(copy_btn)

            toml_btn = Gtk.Button(
                icon_name="document-save-symbolic",
                tooltip_text=t("lan.room_export_toml_tip"),
                valign=Gtk.Align.CENTER,
            )
            toml_btn.add_css_class("flat")
            toml_btn.connect("clicked", lambda _b, cfg=room.config: self._export_toml_for_config(cfg))
            row.add_suffix(toml_btn)

            del_btn = Gtk.Button(
                icon_name="user-trash-symbolic",
                tooltip_text=t("lan.room_delete_tip"),
                valign=Gtk.Align.CENTER,
            )
            del_btn.add_css_class("flat")
            del_btn.connect("clicked", lambda _b, r=room: self._on_delete_saved_room(r))
            row.add_suffix(del_btn)

            group.add(row)
            row_store.append(row)

    def _on_connect_saved_room(self, room: SavedLanRoom) -> None:
        if self._busy_action or self._closed:
            return
        was_active = self._main_stack.get_visible_child_name() == "active"
        self._set_busy(True)
        self._stop_polling()
        self._set_action_status(t("lan.room_switching"), None)

        def _work() -> tuple[LanRoomConfig, LanStatus]:
            self._ensure_easytier_installed()
            self._set_action_status_async(t("lan.step_connecting"), None)
            status = self.lan_manager.switch_room(room, store=self._room_store)
            return room.config, status

        def _done(result: tuple[LanRoomConfig, LanStatus]) -> None:
            if self._closed:
                return
            cfg, status = result
            self._set_busy(False)
            self._refresh_engine_and_priv_hints()
            self._set_active_room(cfg)
            self._notify_status(True)
            self._enter_active_view(status)
            self._show_toast(
                t("lan.room_switched_toast", name=room.name or cfg.room_name or t("lan.room_unnamed"))
            )

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._set_busy(False)
            self._refresh_engine_and_priv_hints()
            self._show_toast(t("lan.start_failed", error=str(exc)))
            if was_active:
                self._start_polling()
                self._poll_once()

        run_in_thread(_work, on_done=_done, on_error=_err)

    def _on_delete_saved_room(self, room: SavedLanRoom) -> None:
        if self._closed:
            return
        try:
            self._room_store.delete_room(room.id)
        except (OSError, ValueError) as exc:
            self._show_toast(str(exc))
            return
        self._refresh_saved_rooms()
        self._show_toast(
            t("lan.room_deleted_toast", name=room.name or room.config.room_name or t("lan.room_unnamed"))
        )

    # ------------------------------------------------------------------
    # Page 2: Active Session (Invite, Windows TOML, Live Peers, My Rooms)
    # ------------------------------------------------------------------

    def _build_active_page(self) -> Gtk.Widget:
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp(
            maximum_size=720,
            margin_top=14,
            margin_bottom=24,
            margin_start=16,
            margin_end=16,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        # 0. Active LAN Hero Card
        hero_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        hero_card.add_css_class("card")
        hero_card.add_css_class("lan-hero-card")

        hero_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        hero_icon = Gtk.Image.new_from_icon_name("network-transmit-receive-symbolic")
        hero_icon.set_pixel_size(28)
        hero_icon.set_valign(Gtk.Align.CENTER)
        hero_top.append(hero_icon)

        hero_title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self._hero_room_label = Gtk.Label(
            label=t("lan.room_unnamed"),
            xalign=0.0,
            wrap=True,
        )
        self._hero_room_label.add_css_class("title-2")
        hero_title_box.append(self._hero_room_label)

        ip_line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._hero_ip_label = Gtk.Label(label=t("lan.ip_pending"), xalign=0.0, selectable=True)
        self._hero_ip_label.add_css_class("dim-label")
        self._hero_ip_label.add_css_class("caption")
        ip_line.append(self._hero_ip_label)

        self._hero_copy_ip_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=t("common.copy"),
            valign=Gtk.Align.CENTER,
        )
        self._hero_copy_ip_btn.add_css_class("flat")
        self._hero_copy_ip_btn.connect("clicked", self._on_copy_ip)
        ip_line.append(self._hero_copy_ip_btn)
        hero_title_box.append(ip_line)
        hero_top.append(hero_title_box)

        self._session_status_pill = Gtk.Label(
            label=t("lan.status_online"),
            valign=Gtk.Align.CENTER,
        )
        self._session_status_pill.add_css_class("status-pill-running")
        hero_top.append(self._session_status_pill)
        hero_card.append(hero_top)

        hero_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._hero_copy_invite_btn = Gtk.Button(label=t("lan.copy_invite_btn"))
        self._hero_copy_invite_btn.connect("clicked", self._on_copy_invite)
        hero_actions.append(self._hero_copy_invite_btn)

        self._hero_export_toml_btn = Gtk.Button(label=t("lan.export_toml_btn"))
        self._hero_export_toml_btn.connect("clicked", self._on_export_toml)
        hero_actions.append(self._hero_export_toml_btn)

        spacer = Gtk.Box(hexpand=True)
        hero_actions.append(spacer)

        self._disconnect_btn = Gtk.Button(label=t("lan.disconnect_btn"))
        self._disconnect_btn.add_css_class("destructive-action")
        self._disconnect_btn.add_css_class("pill")
        self._disconnect_btn.connect("clicked", self._on_disconnect_clicked)
        self._stop_btn = self._disconnect_btn
        hero_actions.append(self._disconnect_btn)
        hero_card.append(hero_actions)

        root.append(hero_card)

        # 1. Session Info Group
        session_group = Adw.PreferencesGroup(title=esc(t("lan.session_group")))

        self._session_status_row = Adw.ActionRow(title=t("lan.status_row"), use_markup=False)
        session_group.add(self._session_status_row)

        self._session_ip_row = Adw.ActionRow(
            title=t("lan.ip_row"),
            subtitle=t("lan.ip_pending"),
            use_markup=False,
        )
        self._session_ip_row.set_subtitle_selectable(True)
        self._copy_ip_btn = Gtk.Button(
            icon_name="edit-copy-symbolic",
            tooltip_text=t("common.copy"),
            valign=Gtk.Align.CENTER,
        )
        self._copy_ip_btn.add_css_class("flat")
        self._copy_ip_btn.connect("clicked", self._on_copy_ip)
        self._session_ip_row.add_suffix(self._copy_ip_btn)
        session_group.add(self._session_ip_row)

        self._session_mode_row = Adw.ActionRow(
            title=t("lan.mode_row"),
            subtitle="",
            use_markup=False,
        )
        session_group.add(self._session_mode_row)

        self._session_room_row = Adw.ActionRow(
            title=t("lan.room_row"),
            subtitle=t("lan.room_unnamed"),
            use_markup=False,
        )
        session_group.add(self._session_room_row)

        root.append(session_group)

        # 2. Invite & Windows Export Group
        share_group = Adw.PreferencesGroup(title=esc(t("lan.share_group")))

        self._copy_invite_row = Adw.ActionRow(
            title=t("lan.copy_invite_btn"),
            subtitle=t("lan.copy_invite_sub"),
            use_markup=False,
        )
        self._copy_invite_btn = Gtk.Button(label=t("common.copy"), valign=Gtk.Align.CENTER)
        self._copy_invite_btn.connect("clicked", self._on_copy_invite)
        self._copy_invite_row.add_suffix(self._copy_invite_btn)
        self._copy_invite_row.set_activatable_widget(self._copy_invite_btn)
        share_group.add(self._copy_invite_row)

        self._export_toml_row = Adw.ActionRow(
            title=t("lan.export_toml_btn"),
            subtitle=t("lan.export_toml_sub"),
            use_markup=False,
        )
        self._export_toml_btn = Gtk.Button(label=t("common.save"), valign=Gtk.Align.CENTER)
        self._export_toml_btn.connect("clicked", self._on_export_toml)
        self._export_toml_row.add_suffix(self._export_toml_btn)
        self._export_toml_row.set_activatable_widget(self._export_toml_btn)
        share_group.add(self._export_toml_row)

        hint_row = Adw.ActionRow(
            title=t("lan.windows_hint_title"),
            subtitle=t("lan.windows_hint_sub"),
            use_markup=False,
        )
        hint_row.add_prefix(Gtk.Image.new_from_icon_name("dialog-information-symbolic"))
        share_group.add(hint_row)

        root.append(share_group)

        # 3. Live Peers Group
        self._peers_group = Adw.PreferencesGroup(title=esc(t("lan.peers_group")))
        root.append(self._peers_group)

        # 4. Saved Rooms for 1-click switching
        self._active_rooms_group = Adw.PreferencesGroup(title=esc(t("lan.rooms_group")))
        root.append(self._active_rooms_group)

        clamp.set_child(root)
        scrolled.set_child(clamp)
        return scrolled

    def _render_active_status(self, status: LanStatus) -> None:
        cfg = self._get_active_room()
        if cfg is None and status.invite_uri:
            try:
                cfg = decode_invite(status.invite_uri)
                self._set_active_room(cfg)
            except ValueError:
                cfg = None

        if status.network_name:
            self._active_network_name = status.network_name
        elif cfg is not None:
            self._active_network_name = cfg.network_name

        # Status pill & error
        self._session_status_pill.remove_css_class("status-pill-running")
        self._session_status_pill.remove_css_class("status-pill-stopped")
        if status.error:
            self._session_status_pill.set_text(t("lan.status_error"))
            self._session_status_pill.add_css_class("status-pill-stopped")
            self._session_status_row.set_subtitle(status.error)
        else:
            self._session_status_pill.set_text(t("lan.status_online"))
            self._session_status_pill.add_css_class("status-pill-running")
            self._session_status_row.set_subtitle("")

        # Virtual IP
        ip_text = status.local_ip
        ip_display = ip_text if ip_text else t("lan.ip_pending")
        self._session_ip_row.set_subtitle(ip_display)
        self._copy_ip_btn.set_sensitive(bool(ip_text))
        self._hero_ip_label.set_text(ip_display)
        self._hero_copy_ip_btn.set_sensitive(bool(ip_text))

        # Mode & Room
        mode_val = status.mode or (cfg.mode if cfg is not None else "")
        self._session_mode_row.set_subtitle(self._mode_label(mode_val))

        room_val = status.room_name or (cfg.room_name if cfg is not None else "")
        room_display = room_val if room_val else t("lan.room_unnamed")
        self._session_room_row.set_subtitle(room_display)
        self._hero_room_label.set_text(room_display)

        # Invite & Windows export availability
        has_cfg = cfg is not None
        self._copy_invite_btn.set_sensitive(has_cfg)
        self._export_toml_btn.set_sensitive(has_cfg)
        self._hero_copy_invite_btn.set_sensitive(has_cfg)
        self._hero_export_toml_btn.set_sensitive(has_cfg)
        self._copy_invite_row.set_subtitle(
            t("lan.copy_invite_sub") if has_cfg else t("lan.invite_unavailable")
        )

        # Peers list & saved rooms
        self._render_peers(status.peers)
        self._refresh_saved_rooms()

    def _render_peers(self, peers: list[PeerInfo]) -> None:
        for old in self._peer_rows:
            self._peers_group.remove(old)
        self._peer_rows.clear()

        if not peers:
            empty_row = Adw.ActionRow(title=t("lan.peers_empty"), use_markup=False)
            empty_row.set_sensitive(False)
            self._peers_group.add(empty_row)
            self._peer_rows.append(empty_row)
            return

        for peer in peers:
            title = peer.hostname or peer.ipv4 or "-"
            row = Adw.ActionRow(
                title=title,
                subtitle=peer.ipv4 or "-",
                use_markup=False,
            )
            row.set_subtitle_selectable(True)

            badge = Gtk.Label(valign=Gtk.Align.CENTER)
            if peer.is_local:
                badge.set_text(t("lan.route_local"))
                badge.add_css_class("badge-pill")
            elif peer.is_p2p:
                badge.set_text(t("lan.route_p2p"))
                badge.add_css_class("status-pill-running")
            else:
                badge.set_text(t("lan.route_relay"))
                badge.add_css_class("badge-accent")
            row.add_suffix(badge)

            rtt_text = (
                t("lan.rtt_ms", ms=f"{peer.lat_ms:.1f}")
                if peer.lat_ms is not None
                else t("lan.rtt_unknown")
            )
            rtt_lbl = Gtk.Label(label=rtt_text, valign=Gtk.Align.CENTER)
            rtt_lbl.add_css_class("dim-label")
            rtt_lbl.add_css_class("caption")
            row.add_suffix(rtt_lbl)

            self._peers_group.add(row)
            self._peer_rows.append(row)

    def _on_copy_ip(self, _btn: Gtk.Button) -> None:
        ip_text = self._session_ip_row.get_subtitle() or ""
        if not ip_text or ip_text == t("lan.ip_pending"):
            return
        self._copy_clipboard(ip_text)
        self._show_toast(t("common.copied"))

    def _copy_invite_for_config(self, cfg: LanRoomConfig) -> None:
        try:
            invite = encode_invite(cfg)
        except ValueError as exc:
            self._show_toast(str(exc))
            return
        self._copy_clipboard(invite)
        self._show_toast(t("lan.invite_copied"))

    def _on_copy_invite(self, _btn: Gtk.Button) -> None:
        cfg = self._get_active_room()
        if cfg is None:
            self._show_toast(t("lan.invite_unavailable"))
            return
        self._copy_invite_for_config(cfg)

    def _export_toml_for_config(self, cfg: LanRoomConfig) -> None:
        dialog = Gtk.FileDialog(title=t("lan.export_toml_title"))
        dialog.set_initial_name(_default_toml_filename(cfg))
        flt = build_file_filter(t("lan.export_toml_filter"), (".toml",))
        store = Gio.ListStore.new(Gtk.FileFilter)
        store.append(flt)
        dialog.set_filters(store)
        dialog.set_default_filter(flt)

        def _on_save_done(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            try:
                gfile = dlg.save_finish(res)
            except GLib.Error:
                return
            if self._closed or gfile is None:
                return
            path_str = gfile.get_path()
            if not path_str:
                return
            out_path = Path(path_str)
            try:
                saved = self.lan_manager.export_windows_toml(cfg, out_path)
            except Exception as exc:  # noqa: BLE001
                self._show_toast(t("lan.export_toml_failed", error=str(exc)))
                return
            self._show_toast(t("lan.export_toml_saved", path=str(saved)))

        dialog.save(_parent_window(self), None, _on_save_done)

    def _on_export_toml(self, _btn: Gtk.Button) -> None:
        cfg = self._get_active_room()
        if cfg is None:
            self._show_toast(t("lan.invite_unavailable"))
            return
        self._export_toml_for_config(cfg)

    def _on_disconnect_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy_action or self._closed:
            return
        self._set_busy(True)
        self._disconnect_btn.set_label(t("lan.disconnecting"))
        self._stop_polling()

        def _work() -> bool:
            return self.lan_manager.stop()

        def _done(_stopped: bool) -> None:
            if self._closed:
                return
            self._set_busy(False)
            self._disconnect_btn.set_label(t("lan.disconnect_btn"))
            self._set_active_room(None)
            self._notify_status(False)
            self._refresh_saved_rooms()
            self._refresh_engine_and_priv_hints()
            self._main_stack.set_visible_child_name("setup")
            self._show_toast(t("lan.disconnected_toast"))
            if self._reachability is None:
                self._start_reachability_probe()

        def _err(exc: Exception) -> None:
            if self._closed:
                return
            self._set_busy(False)
            self._disconnect_btn.set_label(t("lan.disconnect_btn"))
            self._show_toast(t("lan.disconnect_failed", error=str(exc)))
            self._start_polling()
            self._poll_once()

        run_in_thread(_work, on_done=_done, on_error=_err)

    # ------------------------------------------------------------------
    # Initial Routing & Live Polling Lifecycle
    # ------------------------------------------------------------------

    def _initialize_view(self) -> None:
        if self._closed:
            return
        self._refresh_engine_and_priv_hints()

        cfg = self._get_active_room()
        if cfg is not None:
            preliminary = LanStatus(
                running=True,
                local_ip="",
                network_name=cfg.network_name,
                room_name=cfg.room_name,
                mode=cfg.mode,
                cidr=cfg.cidr,
            )
            self._enter_active_view(preliminary)
            self._poll_once()
            return

        self._refresh_saved_rooms()
        self._main_stack.set_visible_child_name("setup")
        self._start_reachability_probe()
        self._check_existing_session_async()

    def _check_existing_session_async(self) -> None:
        if self._closed:
            return

        def _work() -> LanStatus:
            return self.lan_manager.get_status()

        def _done(status: LanStatus) -> None:
            if self._closed:
                return
            if status.running:
                self._notify_status(True)
                self._enter_active_view(status)

        run_in_thread(_work, on_done=_done)

    def _enter_active_view(self, status: LanStatus) -> None:
        if self._closed:
            return
        self._render_active_status(status)
        self._main_stack.set_visible_child_name("active")
        self._start_polling()

    def _start_polling(self) -> None:
        if self._closed or self._poll_source_id:
            return
        self._poll_source_id = GLib.timeout_add_seconds(3, self._on_poll_timeout)

    def _stop_polling(self) -> None:
        if self._poll_source_id:
            GLib.source_remove(self._poll_source_id)
            self._poll_source_id = 0

    def _on_poll_timeout(self) -> bool:
        if self._closed:
            self._poll_source_id = 0
            return False
        self._poll_once()
        return True

    def _poll_once(self) -> None:
        if self._closed or self._poll_in_flight:
            return
        self._poll_in_flight = True

        def _work() -> LanStatus:
            return self.lan_manager.get_status()

        def _done(status: LanStatus) -> None:
            self._poll_in_flight = False
            if self._closed:
                return
            if not status.running:
                self._stop_polling()
                self._set_active_room(None)
                self._notify_status(False)
                self._refresh_saved_rooms()
                self._refresh_engine_and_priv_hints()
                self._main_stack.set_visible_child_name("setup")
                if self._reachability is None:
                    self._start_reachability_probe()
                return
            self._render_active_status(status)

        def _err(_exc: Exception) -> None:
            self._poll_in_flight = False

        run_in_thread(_work, on_done=_done, on_error=_err)


class LanDialog(Adw.Dialog):
    """Backwards-compatible Adw.Dialog wrapper around LanView."""

    def __init__(
        self,
        paths: AppPaths,
        runtime_manager: RuntimeManager,
        lan_manager: LanManager,
        *,
        room_store: LanRoomStore | None = None,
        active_room_getter: Callable[[], LanRoomConfig | None] | None = None,
        active_room_setter: Callable[[LanRoomConfig | None], None] | None = None,
        on_status_changed: Callable[[bool], None] | None = None,
        on_open_runtimes: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(
            title=t("lan.title"),
            content_width=620,
            content_height=660,
        )
        toast_overlay = Adw.ToastOverlay()
        toolbar_view = Adw.ToolbarView()
        toolbar_view.add_top_bar(Adw.HeaderBar())

        view = LanView(
            paths,
            runtime_manager,
            lan_manager,
            room_store=room_store,
            active_room_getter=active_room_getter,
            active_room_setter=active_room_setter,
            on_status_changed=on_status_changed,
            on_open_runtimes=on_open_runtimes,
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
        """Refresh hints, saved rooms, and active session status."""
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
