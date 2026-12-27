"""Display resolution parsing, formatting, and monitor detection."""

from __future__ import annotations

import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

STANDARD_RESOLUTIONS: tuple[str, ...] = (
    "2560x1440",
    "1920x1080",
    "1600x900",
    "1366x768",
    "1280x720",
    "1024x768",
)

_RES_RE = re.compile(r"^\s*(\d+)\s*[xX×]\s*(\d+)\s*$")
_MIN_RES_W = 320
_MAX_RES_W = 16384
_MIN_RES_H = 200
_MAX_RES_H = 16384


def parse_resolution(res: str | tuple[int, int]) -> tuple[int, int]:
    """Parse and validate a 'WxH' resolution string or (width, height) tuple."""
    if isinstance(res, tuple):
        if len(res) != 2:
            raise ValueError(f"Resolution tuple must have 2 elements, got {res!r}")
        w, h = int(res[0]), int(res[1])
    elif isinstance(res, str):
        match = _RES_RE.match(res)
        if not match:
            raise ValueError(f"Invalid resolution format {res!r} (expected WxH)")
        w, h = int(match.group(1)), int(match.group(2))
    else:
        raise ValueError(f"Unsupported resolution type: {type(res).__name__}")  # noqa: TRY004

    if not (_MIN_RES_W <= w <= _MAX_RES_W and _MIN_RES_H <= h <= _MAX_RES_H):
        raise ValueError(
            f"Resolution {w}x{h} out of valid bounds "
            f"({_MIN_RES_W}..{_MAX_RES_W} x {_MIN_RES_H}..{_MAX_RES_H})"
        )
    return w, h


def format_resolution(res: str | tuple[int, int]) -> str:
    """Normalize a resolution string or tuple to canonical 'WxH' format."""
    w, h = parse_resolution(res)
    return f"{w}x{h}"


def _detect_gdk_resolutions() -> set[str]:
    """Query active GTK4/Gdk monitors if Gdk is already loaded and has a display."""
    found: set[str] = set()
    if "gi.repository.Gdk" not in sys.modules:
        try:
            import gi  # type: ignore[import-not-found]

            gi.require_version("Gdk", "4.0")
            from gi.repository import Gdk  # type: ignore[import-not-found]
        except Exception:  # noqa: BLE001
            return found
    else:
        Gdk = sys.modules["gi.repository.Gdk"]

    try:
        display = Gdk.Display.get_default()
        if display is None:
            return found
        monitors = display.get_monitors()
        if monitors is None:
            return found
        for idx in range(monitors.get_n_items()):
            mon = monitors.get_item(idx)
            if mon is None:
                continue
            geom = mon.get_geometry()
            try:
                found.add(format_resolution((geom.width, geom.height)))
            except ValueError:
                pass
            scale = getattr(mon, "get_scale_factor", lambda: 1)()
            if isinstance(scale, int) and scale > 1:
                try:
                    found.add(format_resolution((geom.width * scale, geom.height * scale)))
                except ValueError:
                    pass
    except Exception:  # noqa: BLE001
        return found
    return found


def detect_resolutions(monitors_xml: Path | None = None) -> list[str]:
    """
    Detect monitor resolutions from GTK4 Gdk (when available) and monitors.xml,
    merged with STANDARD_RESOLUTIONS and sorted descending by pixel area.
    """
    found: set[str] = set(STANDARD_RESOLUTIONS)
    found.update(_detect_gdk_resolutions())

    xml_path = monitors_xml if monitors_xml is not None else (Path.home() / ".config" / "monitors.xml")
    if xml_path.is_file():
        try:
            tree = ET.parse(xml_path)
            for mode in tree.getroot().findall(".//mode"):
                w_el = mode.find("width")
                h_el = mode.find("height")
                if w_el is not None and h_el is not None and w_el.text and h_el.text:
                    try:
                        found.add(format_resolution((int(w_el.text), int(h_el.text))))
                    except ValueError:
                        continue
        except (ET.ParseError, OSError):
            pass

    def _sort_key(res_str: str) -> tuple[int, int]:
        w, h = parse_resolution(res_str)
        return (w * h, w)

    return sorted(found, key=_sort_key, reverse=True)
