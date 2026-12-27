"""Application directory layout (portable root or XDG Base Directory)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AppPaths:
    """Resolved directory layout for Vitrine."""

    root: Path | None
    config_dir: Path
    data_dir: Path
    state_dir: Path
    cache_dir: Path

    @property
    def is_portable(self) -> bool:
        return self.root is not None

    @property
    def games_config(self) -> Path:
        return self.config_dir / "games.json"

    @property
    def games_lock(self) -> Path:
        return self.config_dir / "games.json.lock"

    @property
    def dxvk_conf_dir(self) -> Path:
        return self.config_dir / "dxvk"

    @property
    def prefixes_dir(self) -> Path:
        return self.data_dir / "prefixes"

    @property
    def runtimes_dir(self) -> Path:
        return self.data_dir / "runtimes"

    @property
    def icons_dir(self) -> Path:
        return self.data_dir / "icons"

    @property
    def logs_dir(self) -> Path:
        return self.state_dir / "logs"

    def ensure_dirs(self) -> None:
        """Create all required application directories if they do not exist."""
        for directory in (
            self.config_dir,
            self.dxvk_conf_dir,
            self.data_dir,
            self.prefixes_dir,
            self.runtimes_dir,
            self.icons_dir,
            self.state_dir,
            self.logs_dir,
            self.cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def _xdg_base(env_var: str, default_rel: Path) -> Path:
    raw = os.environ.get(env_var, "").strip()
    if raw and os.path.isabs(raw):
        return Path(raw)
    return Path.home() / default_rel


def resolve_paths(root: str | Path | None = None) -> AppPaths:
    """Resolve Vitrine paths from explicit root, VITRINE_ROOT, or XDG defaults."""
    env_root = os.environ.get("VITRINE_ROOT", "").strip()
    chosen_root = root if root is not None else (env_root or None)

    if chosen_root is not None:
        base = Path(chosen_root).expanduser().resolve()
        return AppPaths(
            root=base,
            config_dir=base / "config",
            data_dir=base,
            state_dir=base,
            cache_dir=base / "cache",
        )

    return AppPaths(
        root=None,
        config_dir=_xdg_base("XDG_CONFIG_HOME", Path(".config")) / "vitrine",
        data_dir=_xdg_base("XDG_DATA_HOME", Path(".local") / "share") / "vitrine",
        state_dir=_xdg_base("XDG_STATE_HOME", Path(".local") / "state") / "vitrine",
        cache_dir=_xdg_base("XDG_CACHE_HOME", Path(".cache")) / "vitrine",
    )
