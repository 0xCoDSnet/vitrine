"""Configuration schema, validation, file locking, and atomic persistence."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from vitrine.core.display import format_resolution
from vitrine.core.paths import AppPaths

CURRENT_SCHEMA = 1
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

WINDOW_MODES: tuple[str, ...] = ("windowed", "virtual_desktop", "fullscreen")
RENDERERS: tuple[str, ...] = ("dxvk", "opengl", "wined3d")
DISPLAY_DRIVERS: tuple[str, ...] = ("xwayland", "wayland")
DXVK_VSYNC_MODES: tuple[str, ...] = ("off", "on", "app")
DXVK_HUD_MODES: tuple[str, ...] = ("none", "fps", "full")
THEMES: tuple[str, ...] = ("system", "light", "dark")
LIBRARY_VIEWS: tuple[str, ...] = ("grid", "list")


class SchemaVersionError(RuntimeError):
    """Raised when games.json has a newer schema version than supported."""


class InvalidIdError(ValueError):
    """Raised when a game or prefix identifier violates ID_RE."""


def validate_id(value: str) -> str:
    """Validate that `value` matches ID_RE, raising InvalidIdError otherwise."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise InvalidIdError(
            f"Invalid identifier {value!r}: must match {ID_RE.pattern}"
        )
    return value


def slugify_id(name: str) -> str:
    """Convert an arbitrary string into a valid ID_RE identifier."""
    raw = str(name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw)
    slug = re.sub(r"-{2,}", "-", slug).strip("-_")
    if not slug or not slug[0].isalnum():
        slug = "game"
    slug = slug[:64].rstrip("-_")
    if not slug or not slug[0].isalnum():
        slug = "game"
    return validate_id(slug)


def _clamp_choice(val: Any, allowed: tuple[str, ...], default: str) -> str:
    s = str(val).strip().lower() if val is not None else default
    return s if s in allowed else default


@dataclass
class AppSettings:
    """Global application settings stored in games.json."""

    language: str = "auto"
    default_runner: str = "auto"
    default_window_mode: str = "windowed"
    default_resolution: str = ""
    installer_virtual_desktop: bool = True
    auto_check_updates: bool = True
    auto_update_runtimes: bool = True
    lan_default_relay: str = ""
    theme: str = "system"
    library_view: str = "grid"

    def __post_init__(self) -> None:
        self.language = str(self.language or "auto").strip() or "auto"
        self.default_runner = str(self.default_runner or "auto").strip() or "auto"
        self.default_window_mode = _clamp_choice(
            self.default_window_mode, WINDOW_MODES, "windowed"
        )
        raw_res = str(self.default_resolution or "").strip()
        if raw_res:
            try:
                self.default_resolution = format_resolution(raw_res)
            except ValueError:
                self.default_resolution = ""
        else:
            self.default_resolution = ""
        self.installer_virtual_desktop = bool(self.installer_virtual_desktop)
        self.auto_check_updates = bool(self.auto_check_updates)
        self.auto_update_runtimes = bool(self.auto_update_runtimes)
        raw_relay = (
            self.lan_default_relay.strip()
            if isinstance(self.lan_default_relay, str)
            else ""
        )
        if raw_relay and (
            len(raw_relay) > 256
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in raw_relay)
        ):
            self.lan_default_relay = ""
        else:
            self.lan_default_relay = raw_relay
        self.theme = _clamp_choice(self.theme, THEMES, "system")
        self.library_view = _clamp_choice(self.library_view, LIBRARY_VIEWS, "grid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "default_runner": self.default_runner,
            "default_window_mode": self.default_window_mode,
            "default_resolution": self.default_resolution,
            "installer_virtual_desktop": self.installer_virtual_desktop,
            "auto_check_updates": self.auto_check_updates,
            "auto_update_runtimes": self.auto_update_runtimes,
            "lan_default_relay": self.lan_default_relay,
            "theme": self.theme,
            "library_view": self.library_view,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AppSettings:
        if not isinstance(raw, Mapping):
            return cls()
        raw_auto_check = raw.get("auto_check_updates")
        raw_auto_runtimes = raw.get("auto_update_runtimes")
        raw_relay = raw.get("lan_default_relay")
        return cls(
            language=str(raw.get("language") or "auto"),
            default_runner=str(raw.get("default_runner") or "auto"),
            default_window_mode=str(raw.get("default_window_mode") or "windowed"),
            default_resolution=str(raw.get("default_resolution") or ""),
            installer_virtual_desktop=bool(raw.get("installer_virtual_desktop", True)),
            auto_check_updates=(True if raw_auto_check is None else bool(raw_auto_check)),
            auto_update_runtimes=(True if raw_auto_runtimes is None else bool(raw_auto_runtimes)),
            lan_default_relay=(raw_relay if isinstance(raw_relay, str) else ""),
            theme=str(raw.get("theme") or "system"),
            library_view=str(raw.get("library_view") or "grid"),
        )


@dataclass
class GameEntry:
    """Configuration for a single game in the library."""

    id: str
    name: str
    exe: str
    workdir: str
    prefix: str
    icon: str = ""
    runner: str = "auto"
    window_mode: str = "windowed"
    resolution: str = "1920x1080"
    renderer: str = "dxvk"
    vkd3d: bool = False
    display_driver: str = "xwayland"
    dxvk_vsync: str = "off"
    fps_limit: int = 0
    dxvk_hud: str = "none"
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    notes: str = ""
    favorite: bool = False
    last_played: str = ""

    def __post_init__(self) -> None:
        self.id = validate_id(self.id)
        self.prefix = validate_id(self.prefix or self.id)
        self.name = str(self.name or self.id).strip() or self.id
        self.exe = str(self.exe or "")
        self.workdir = str(self.workdir or (str(Path(self.exe).parent) if self.exe else ""))
        self.icon = str(self.icon or "")
        self.runner = str(self.runner or "auto").strip() or "auto"
        self.window_mode = _clamp_choice(self.window_mode, WINDOW_MODES, "windowed")
        try:
            self.resolution = format_resolution(str(self.resolution or "1920x1080"))
        except ValueError:
            self.resolution = "1920x1080"
        self.renderer = _clamp_choice(self.renderer, RENDERERS, "dxvk")
        self.vkd3d = bool(self.vkd3d)
        self.display_driver = _clamp_choice(
            self.display_driver, DISPLAY_DRIVERS, "xwayland"
        )
        self.dxvk_vsync = _clamp_choice(self.dxvk_vsync, DXVK_VSYNC_MODES, "off")
        try:
            self.fps_limit = max(0, int(self.fps_limit))
        except (TypeError, ValueError):
            self.fps_limit = 0
        self.dxvk_hud = _clamp_choice(self.dxvk_hud, DXVK_HUD_MODES, "none")
        self.args = [str(a) for a in self.args] if isinstance(self.args, list) else []
        self.env = (
            {str(k): str(v) for k, v in self.env.items()}
            if isinstance(self.env, Mapping)
            else {}
        )
        self.notes = str(self.notes or "")
        self.favorite = bool(self.favorite)
        raw_last_played = (
            self.last_played.strip()
            if isinstance(self.last_played, str)
            else ""
        )
        if raw_last_played and (
            len(raw_last_played) > 64
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_last_played)
        ):
            self.last_played = ""
        else:
            self.last_played = raw_last_played

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "exe": self.exe,
            "workdir": self.workdir,
            "prefix": self.prefix,
            "icon": self.icon,
            "runner": self.runner,
            "window_mode": self.window_mode,
            "resolution": self.resolution,
            "renderer": self.renderer,
            "vkd3d": self.vkd3d,
            "display_driver": self.display_driver,
            "dxvk_vsync": self.dxvk_vsync,
            "fps_limit": self.fps_limit,
            "dxvk_hud": self.dxvk_hud,
            "args": list(self.args),
            "env": dict(self.env),
            "notes": self.notes,
            "favorite": self.favorite,
            "last_played": self.last_played,
        }

    @classmethod
    def from_dict(cls, gid: str, raw: Mapping[str, Any]) -> GameEntry:
        validated_gid = validate_id(gid)
        raw_id = raw.get("id")
        entry_id = validate_id(str(raw_id)) if raw_id is not None else validated_gid
        if entry_id != validated_gid:
            raise InvalidIdError(
                f"Mismatched game id: key {validated_gid!r} != entry id {entry_id!r}"
            )
        raw_prefix = raw.get("prefix")
        prefix = validate_id(str(raw_prefix)) if raw_prefix else validated_gid
        exe = str(raw.get("exe") or "")
        workdir = str(raw.get("workdir") or (str(Path(exe).parent) if exe else ""))
        raw_last_played = raw.get("last_played")
        return cls(
            id=entry_id,
            name=str(raw.get("name") or entry_id),
            exe=exe,
            workdir=workdir,
            prefix=prefix,
            icon=str(raw.get("icon") or ""),
            runner=str(raw.get("runner") or "auto"),
            window_mode=str(raw.get("window_mode") or "windowed"),
            resolution=str(raw.get("resolution") or "1920x1080"),
            renderer=str(raw.get("renderer") or "dxvk"),
            vkd3d=bool(raw.get("vkd3d", False)),
            display_driver=str(raw.get("display_driver") or "xwayland"),
            dxvk_vsync=str(raw.get("dxvk_vsync") or "off"),
            fps_limit=raw.get("fps_limit", 0),
            dxvk_hud=str(raw.get("dxvk_hud") or "none"),
            args=list(raw.get("args") or []) if isinstance(raw.get("args"), list) else [],
            env=(
                {str(k): str(v) for k, v in raw["env"].items()}
                if isinstance(raw.get("env"), Mapping)
                else {}
            ),
            notes=str(raw.get("notes") or ""),
            favorite=bool(raw.get("favorite", False)),
            last_played=(raw_last_played if isinstance(raw_last_played, str) else ""),
        )


@dataclass
class LibraryConfig:
    """Root configuration model for games.json."""

    version: int = CURRENT_SCHEMA
    settings: AppSettings = field(default_factory=AppSettings)
    games: dict[str, GameEntry] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        validated_games: dict[str, dict[str, Any]] = {}
        for gid, entry in self.games.items():
            validate_id(gid)
            validate_id(entry.id)
            if gid != entry.id:
                raise InvalidIdError(
                    f"Game key {gid!r} does not match entry.id {entry.id!r}"
                )
            validate_id(entry.prefix)
            validated_games[gid] = entry.to_dict()
        return {
            "version": int(self.version),
            "settings": self.settings.to_dict(),
            "games": validated_games,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LibraryConfig:
        version = raw.get("version", CURRENT_SCHEMA)
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError(f"Invalid schema version value: {version!r}")  # noqa: TRY004
        if version > CURRENT_SCHEMA:
            raise SchemaVersionError(
                f"Config schema version {version} is newer than supported version {CURRENT_SCHEMA}"
            )
        if version < 1:
            raise ValueError(f"Invalid schema version: {version}")

        raw_settings = raw.get("settings")
        if raw_settings is not None and not isinstance(raw_settings, Mapping):
            raise ValueError("'settings' must be a JSON object")
        settings = AppSettings.from_dict(raw_settings or {})

        raw_games = raw.get("games", {})
        if not isinstance(raw_games, Mapping):
            raise ValueError("'games' must be a JSON object")  # noqa: TRY004
        games: dict[str, GameEntry] = {}
        for gid, entry_raw in raw_games.items():
            if not isinstance(entry_raw, Mapping):
                raise ValueError(f"Game entry {gid!r} must be a JSON object")  # noqa: TRY004
            entry = GameEntry.from_dict(str(gid), entry_raw)
            games[entry.id] = entry

        return cls(version=version, settings=settings, games=games)


def _fsync_dir(directory: Path) -> None:
    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


@contextlib.contextmanager
def _config_lock(paths: AppPaths) -> Iterator[None]:
    """Acquire an exclusive flock on the dedicated never-unlinked lock file."""
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    with open(paths.games_lock, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _backup_corrupt_config(path: Path) -> Path:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = path.with_name(f"{path.name}.corrupt.{ts}")
    idx = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.corrupt.{ts}.{idx}")
        idx += 1
    os.replace(path, candidate)
    _fsync_dir(path.parent)
    return candidate


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        _fsync_dir(path.parent)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return path


def _load_unlocked(paths: AppPaths) -> LibraryConfig:
    path = paths.games_config
    if not path.exists():
        return LibraryConfig()

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("Top-level config must be a JSON object")  # noqa: TRY004
    except (json.JSONDecodeError, ValueError) as exc:
        backup = _backup_corrupt_config(path)
        print(
            f"Warning: corrupt config {path} ({exc}); backed up to {backup} and reset.",
            file=sys.stderr,
        )
        fresh = LibraryConfig()
        _atomic_write_json(path, fresh.to_dict())
        return fresh

    # Fail closed on newer schema versions WITHOUT touching or backing up the file.
    version = data.get("version", CURRENT_SCHEMA)
    if not isinstance(version, bool) and isinstance(version, int) and version > CURRENT_SCHEMA:
        raise SchemaVersionError(
            f"Config schema version {version} is newer than supported version {CURRENT_SCHEMA}"
        )

    return LibraryConfig.from_dict(data)


def load_config(paths: AppPaths) -> LibraryConfig:
    """Load LibraryConfig under the config lock."""
    with _config_lock(paths):
        return _load_unlocked(paths)


def save_config(paths: AppPaths, config: LibraryConfig) -> Path:
    """Validate and atomically persist LibraryConfig under the config lock."""
    if config.version > CURRENT_SCHEMA:
        raise SchemaVersionError(
            f"Cannot save unsupported schema version {config.version} > {CURRENT_SCHEMA}"
        )
    payload = config.to_dict()
    with _config_lock(paths):
        return _atomic_write_json(paths.games_config, payload)


def update_config(
    paths: AppPaths,
    fn: Callable[[LibraryConfig], LibraryConfig | None],
) -> LibraryConfig:
    """
    Execute a locked read-modify-write cycle on games.json.

    `fn` may mutate the passed LibraryConfig in place and return None,
    or return a replacement LibraryConfig instance.
    """
    with _config_lock(paths):
        cfg = _load_unlocked(paths)
        result = fn(cfg)
        updated = result if isinstance(result, LibraryConfig) else cfg
        if updated.version > CURRENT_SCHEMA:
            raise SchemaVersionError(
                f"Cannot save unsupported schema version {updated.version} > {CURRENT_SCHEMA}"
            )
        payload = updated.to_dict()
        _atomic_write_json(paths.games_config, payload)
        return updated
