"""GTK4 Keyboard Shortcuts window builder."""

from __future__ import annotations

from xml.sax.saxutils import escape

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from vitrine.i18n import t

_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    (
        "shortcuts.group_navigation",
        (
            ("<Primary>1", "shortcuts.tab_library"),
            ("<Primary>2", "shortcuts.tab_lan"),
            ("<Primary>3", "shortcuts.tab_runtimes"),
        ),
    ),
    (
        "shortcuts.group_library",
        (
            ("<Primary>i", "shortcuts.install_game"),
            ("<Primary>n", "shortcuts.add_game"),
            ("<Primary>f", "shortcuts.search"),
        ),
    ),
    (
        "shortcuts.group_general",
        (
            ("<Primary>comma", "shortcuts.preferences"),
            ("<Primary>question F1", "shortcuts.help"),
            ("<Primary>q", "shortcuts.quit"),
        ),
    ),
)


def build_shortcuts_window(transient_for: Gtk.Window | None = None) -> Gtk.ShortcutsWindow:
    """Build a localized GTK4 Gtk.ShortcutsWindow via Gtk.Builder."""
    parts: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<interface>",
        '  <object class="GtkShortcutsWindow" id="shortcuts">',
        '    <property name="modal">1</property>',
        '    <property name="destroy-with-parent">1</property>',
        f'    <property name="title">{escape(t("shortcuts.title"))}</property>',
        "    <child>",
        '      <object class="GtkShortcutsSection">',
        '        <property name="section-name">shortcuts</property>',
        '        <property name="max-height">12</property>',
    ]
    for group_key, items in _GROUPS:
        parts.extend(
            [
                "        <child>",
                '          <object class="GtkShortcutsGroup">',
                f'            <property name="title">{escape(t(group_key))}</property>',
            ]
        )
        for accel, title_key in items:
            parts.extend(
                [
                    "            <child>",
                    '              <object class="GtkShortcutsShortcut">',
                    f'                <property name="title">{escape(t(title_key))}</property>',
                    f'                <property name="accelerator">{escape(accel)}</property>',
                    "              </object>",
                    "            </child>",
                ]
            )
        parts.extend(
            [
                "          </object>",
                "        </child>",
            ]
        )
    parts.extend(
        [
            "      </object>",
            "    </child>",
            "  </object>",
            "</interface>",
        ]
    )
    xml = "\n".join(parts)
    builder = Gtk.Builder.new_from_string(xml, -1)
    win = builder.get_object("shortcuts")
    assert isinstance(win, Gtk.ShortcutsWindow)
    if transient_for is not None:
        win.set_transient_for(transient_for)
    return win
