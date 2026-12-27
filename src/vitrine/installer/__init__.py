"""Windows installer session, shortcut parser, and PE icon extraction."""

from __future__ import annotations

from vitrine.installer.lnk_parser import MAX_LNK_SIZE, LnkInfo, parse_lnk
from vitrine.installer.pe_icon import (
    MAX_ICON_DIM,
    MAX_ICON_ENTRIES,
    MAX_ICON_PAYLOAD,
    extract_ico_bytes_from_pe,
    extract_icon_from_pe,
)
from vitrine.installer.wizard import (
    InstallCandidate,
    InstallerSession,
    detect_candidates,
    is_noise_executable,
    resolve_windows_path,
    snapshot_prefix,
)

__all__ = [
    "MAX_ICON_DIM",
    "MAX_ICON_ENTRIES",
    "MAX_ICON_PAYLOAD",
    "MAX_LNK_SIZE",
    "InstallCandidate",
    "InstallerSession",
    "LnkInfo",
    "detect_candidates",
    "extract_ico_bytes_from_pe",
    "extract_icon_from_pe",
    "is_noise_executable",
    "parse_lnk",
    "resolve_windows_path",
    "snapshot_prefix",
]
