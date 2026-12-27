"""Core library modules for Vitrine."""

from __future__ import annotations

from vitrine.core.config import (
    CURRENT_SCHEMA,
    DISPLAY_DRIVERS,
    DXVK_HUD_MODES,
    DXVK_VSYNC_MODES,
    ID_RE,
    RENDERERS,
    WINDOW_MODES,
    AppSettings,
    GameEntry,
    InvalidIdError,
    LibraryConfig,
    SchemaVersionError,
    load_config,
    save_config,
    slugify_id,
    update_config,
    validate_id,
)
from vitrine.core.display import (
    STANDARD_RESOLUTIONS,
    detect_resolutions,
    format_resolution,
    parse_resolution,
)
from vitrine.core.paths import AppPaths, resolve_paths

__all__ = [
    "CURRENT_SCHEMA",
    "DISPLAY_DRIVERS",
    "DXVK_HUD_MODES",
    "DXVK_VSYNC_MODES",
    "ID_RE",
    "RENDERERS",
    "STANDARD_RESOLUTIONS",
    "WINDOW_MODES",
    "AppPaths",
    "AppSettings",
    "GameEntry",
    "InvalidIdError",
    "LibraryConfig",
    "SchemaVersionError",
    "detect_resolutions",
    "format_resolution",
    "load_config",
    "parse_resolution",
    "resolve_paths",
    "save_config",
    "slugify_id",
    "update_config",
    "validate_id",
]
