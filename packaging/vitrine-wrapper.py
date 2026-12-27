#!/usr/bin/python3
"""Launcher wrapper for system and user-space Vitrine installations."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def _resolve_lib_dir() -> Path | None:
    candidates: list[Path] = []

    env_dir = os.environ.get("VITRINE_LIB_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))

    prefix = Path(__file__).resolve().parent.parent
    candidates.append(prefix / "share" / "vitrine")
    candidates.append(prefix / "share" / "vitrine" / "app")

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    data_home = (
        Path(xdg_data)
        if xdg_data and os.path.isabs(xdg_data)
        else Path.home() / ".local" / "share"
    )
    candidates.append(data_home / "vitrine" / "app")
    candidates.append(Path("/usr/share/vitrine"))

    for cand in candidates:
        if (cand / "vitrine" / "__init__.py").is_file():
            return cand
    return None


def main() -> int:
    lib_dir = _resolve_lib_dir()
    if lib_dir is not None:
        lib_str = str(lib_dir)
        if lib_str not in sys.path:
            sys.path.insert(0, lib_str)

    from vitrine.cli import main as cli_main

    return int(cli_main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
