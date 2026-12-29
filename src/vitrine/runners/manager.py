"""GitHub Releases runtime manager (Wine, DXVK, VKD3D-Proton, EasyTier) and safe extraction."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from vitrine.core.paths import AppPaths

GITHUB_REPOS: dict[str, str] = {
    "wine": "Kron4ek/Wine-Builds",
    "dxvk": "doitsujin/dxvk",
    "vkd3d": "HansKristian-Work/vkd3d-proton",
    "easytier": "EasyTier/EasyTier",
}

_USER_AGENT = "vitrine/0.1"
_CHUNK_SIZE = 64 * 1024
_MAX_SHA256SUMS_BYTES = 256 * 1024
MAX_RELEASES_JSON_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class ReleaseAsset:
    """Selected downloadable archive from a GitHub Release."""

    kind: str
    tag: str
    name: str
    download_url: str
    size: int
    sha256: str | None = None
    published_at: str = ""
    sha256sums_url: str | None = None


def _validate_rel_tar_path(name: str) -> PurePosixPath:
    if not name or "\x00" in name:
        raise ValueError(f"Invalid archive member name: {name!r}")
    if name.startswith(("/", "\\")) or _DRIVE_PREFIX_RE.match(name):
        raise ValueError(f"Absolute archive member path rejected: {name!r}")
    # Normalize leading ./ while preserving component checks
    parts = PurePosixPath(name.replace("\\", "/")).parts
    clean_parts: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"Path traversal in archive member: {name!r}")
        clean_parts.append(part)
    if not clean_parts:
        return PurePosixPath(".")
    return PurePosixPath(*clean_parts)


def _ensure_no_symlink_ancestors(dest_real: Path, target_parent: Path) -> None:
    try:
        rel = target_parent.relative_to(dest_real)
    except ValueError as exc:
        raise ValueError(f"Target escapes extraction root: {target_parent}") from exc

    cur = dest_real
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"Refusing to traverse symlinked directory in archive: {cur}")


@contextlib.contextmanager
def _open_tar_stream(archive_path: Path) -> Iterator[tarfile.TarFile]:
    lower = archive_path.name.lower()
    if lower.endswith((".tar.zst", ".tzst")):
        try:
            import compression.zstd as zstd_mod  # type: ignore[import-not-found]
        except ImportError:
            zstd_mod = None

        if zstd_mod is not None:
            with (
                zstd_mod.open(archive_path, "rb") as zfh,
                tarfile.open(fileobj=zfh, mode="r|") as tf,
            ):
                yield tf
                return

        zstd_bin = shutil.which("zstd")
        if not zstd_bin:
            raise RuntimeError("zstd is required to extract .tar.zst archives")
        proc = subprocess.Popen(
            [zstd_bin, "-dc", str(archive_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert proc.stdout is not None
        inner_exc = False
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                yield tf
        except BaseException:
            inner_exc = True
            raise
        finally:
            proc.stdout.close()
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            if proc.stderr:
                proc.stderr.close()
            rc = proc.wait()
            if rc != 0 and not inner_exc:
                raise RuntimeError(f"zstd decompression failed (exit {rc}): {stderr_out.strip()}")
        return

    with tarfile.open(archive_path, mode="r:*") as tf:
        yield tf


def extract_tar_safely(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
    max_members: int = 50_000,
) -> Path:
    """
    Safely extract a .tar / .tar.gz / .tar.xz / .tar.zst archive into `dest_dir`.

    Enforces:
      - No absolute paths or '..' traversal
      - No device or FIFO nodes
      - No symlinks or hardlinks resolving outside `dest_dir`
      - No writes through symlinked parent directories (O_NOFOLLOW)
      - Cumulative uncompressed byte budget and member count cap
    """
    archive = Path(archive_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_real = Path(os.path.realpath(dest))

    member_count = 0
    total_bytes = 0
    created_symlinks: list[Path] = []

    with _open_tar_stream(archive) as tf:
        for member in tf:
            member_count += 1
            if member_count > max_members:
                raise ValueError(
                    f"Archive exceeds maximum member limit ({max_members})"
                )

            if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
                raise ValueError(f"Special file node rejected in archive: {member.name!r}")

            rel = _validate_rel_tar_path(member.name)
            if rel == PurePosixPath("."):
                continue

            target = dest_real / Path(*rel.parts)
            target_norm = Path(os.path.normpath(str(target)))
            try:
                target_norm.relative_to(dest_real)
            except ValueError as exc:
                raise ValueError(f"Member escapes destination root: {member.name!r}") from exc

            _ensure_no_symlink_ancestors(dest_real, target_norm.parent)

            if member.isdir():
                if target_norm.is_symlink():
                    raise ValueError(
                        f"Refusing to follow symlink for directory in archive: {member.name!r}"
                    )
                target_norm.mkdir(parents=True, exist_ok=True)
                continue

            if member.issym():
                linkname = member.linkname
                if not linkname or "\x00" in linkname or linkname.startswith("/"):
                    raise ValueError(
                        f"Unsafe symlink target in archive: {member.name!r} -> {linkname!r}"
                    )
                joined_link = os.path.join(str(target_norm.parent), linkname)
                resolved_norm = Path(os.path.normpath(joined_link))
                resolved_real = Path(os.path.realpath(joined_link))
                try:
                    resolved_norm.relative_to(dest_real)
                    resolved_real.relative_to(dest_real)
                except ValueError as exc:
                    raise ValueError(
                        f"Symlink escapes extraction root: {member.name!r} -> {linkname!r}"
                    ) from exc
                target_norm.parent.mkdir(parents=True, exist_ok=True)
                if target_norm.is_symlink() or target_norm.is_file():
                    target_norm.unlink()
                os.symlink(linkname, target_norm)
                created_symlinks.append(target_norm)
                continue

            if member.islnk():
                link_rel = _validate_rel_tar_path(member.linkname)
                if link_rel == PurePosixPath("."):
                    raise ValueError(f"Invalid hardlink target: {member.linkname!r}")
                link_src = Path(os.path.normpath(str(dest_real / Path(*link_rel.parts))))
                try:
                    link_src.relative_to(dest_real)
                except ValueError as exc:
                    raise ValueError(
                        f"Hardlink escapes extraction root: {member.name!r} -> {member.linkname!r}"
                    ) from exc
                _ensure_no_symlink_ancestors(dest_real, link_src.parent)
                if link_src.is_symlink() or not link_src.is_file():
                    raise ValueError(
                        f"Hardlink target missing or unsafe: {member.linkname!r}"
                    )
                target_norm.parent.mkdir(parents=True, exist_ok=True)
                if target_norm.is_symlink() or target_norm.is_file():
                    target_norm.unlink()
                os.link(link_src, target_norm)
                continue

            if member.isreg():
                if member.size < 0 or total_bytes + member.size > max_bytes:
                    raise ValueError(
                        f"Archive exceeds uncompressed byte budget ({max_bytes} bytes)"
                    )
                src_fh = tf.extractfile(member)
                if src_fh is None:
                    continue
                target_norm.parent.mkdir(parents=True, exist_ok=True)
                if target_norm.is_symlink():
                    raise ValueError(
                        f"Refusing to overwrite symlink with regular file: {member.name!r}"
                    )
                mode = (member.mode & 0o755) | 0o600
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
                fd = os.open(target_norm, flags, mode)
                try:
                    with os.fdopen(fd, "wb") as out_fh:
                        while True:
                            chunk = src_fh.read(_CHUNK_SIZE)
                            if not chunk:
                                break
                            total_bytes += len(chunk)
                            if total_bytes > max_bytes:
                                raise ValueError(
                                    f"Archive exceeds uncompressed byte budget ({max_bytes} bytes)"
                                )
                            out_fh.write(chunk)
                        os.fchmod(out_fh.fileno(), mode)
                except BaseException:
                    try:
                        target_norm.unlink()
                    except OSError:
                        pass
                    raise
                continue

            raise ValueError(f"Unsupported archive member type: {member.name!r}")

    for sym_path in created_symlinks:
        if sym_path.is_symlink():
            final_real = Path(os.path.realpath(sym_path))
            try:
                final_real.relative_to(dest_real)
            except ValueError as exc:
                with contextlib.suppress(OSError):
                    sym_path.unlink()
                raise ValueError(
                    f"Symlink chain escapes extraction root: {sym_path}"
                ) from exc

    return dest_real


def extract_zip_safely(
    archive_path: str | Path,
    dest_dir: str | Path,
    *,
    max_bytes: int = 512 * 1024 * 1024,
    max_files: int = 10_000,
) -> Path:
    """
    Safely extract a .zip archive into `dest_dir`.

    Enforces:
      - No absolute paths, drive prefixes, NUL bytes, or '..' / '\\' traversal
      - No encrypted entries
      - No symlinks or special device/FIFO/socket nodes
      - No writes through symlinked parent directories (O_NOFOLLOW)
      - Streaming decompressed byte budget (never trusts ZipInfo.file_size) and file count cap
    """
    archive = Path(archive_path)
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    dest_real = Path(os.path.realpath(dest))

    file_count = 0
    total_bytes = 0

    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            file_count += 1
            if file_count > max_files:
                raise ValueError(f"Archive exceeds maximum file limit ({max_files})")

            if info.flag_bits & 0x1:
                raise ValueError(f"Encrypted archive member rejected: {info.filename!r}")

            unix_mode = info.external_attr >> 16
            file_type = stat.S_IFMT(unix_mode)
            if stat.S_ISLNK(unix_mode):
                raise ValueError(f"Symlink rejected in zip archive: {info.filename!r}")
            if (
                stat.S_ISBLK(unix_mode)
                or stat.S_ISCHR(unix_mode)
                or stat.S_ISFIFO(unix_mode)
                or stat.S_ISSOCK(unix_mode)
            ):
                raise ValueError(f"Special file node rejected in archive: {info.filename!r}")
            if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise ValueError(f"Unsupported archive member type: {info.filename!r}")

            rel = _validate_rel_tar_path(info.filename)
            if rel == PurePosixPath("."):
                continue

            target = dest_real / Path(*rel.parts)
            target_norm = Path(os.path.normpath(str(target)))
            try:
                target_norm.relative_to(dest_real)
            except ValueError as exc:
                raise ValueError(f"Member escapes destination root: {info.filename!r}") from exc

            _ensure_no_symlink_ancestors(dest_real, target_norm.parent)

            if info.is_dir() or stat.S_ISDIR(unix_mode):
                if target_norm.is_symlink():
                    raise ValueError(
                        f"Refusing to follow symlink for directory in archive: {info.filename!r}"
                    )
                target_norm.mkdir(parents=True, exist_ok=True)
                continue

            if info.file_size < 0:
                raise ValueError(f"Invalid negative file size in zip member: {info.filename!r}")

            target_norm.parent.mkdir(parents=True, exist_ok=True)
            if target_norm.is_symlink():
                raise ValueError(
                    f"Refusing to overwrite symlink with regular file: {info.filename!r}"
                )

            perm_bits = unix_mode & 0o777
            mode = ((perm_bits & 0o755) | 0o600) if perm_bits else 0o644
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
            fd = os.open(target_norm, flags, mode)
            fd_owned = True
            try:
                with zf.open(info, "r") as src_fh, os.fdopen(fd, "wb") as out_fh:
                    fd_owned = False
                    while True:
                        to_read = min(_CHUNK_SIZE, (max_bytes - total_bytes) + 1)
                        chunk = src_fh.read(to_read)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise ValueError(
                                f"Archive exceeds uncompressed byte budget ({max_bytes} bytes)"
                            )
                        out_fh.write(chunk)
                    os.fchmod(out_fh.fileno(), mode)
            except BaseException:
                if fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    target_norm.unlink()
                except OSError:
                    pass
                raise

    return dest_real


def parse_sha256sums(content: str, filename: str) -> str | None:
    """
    Strictly parse a SHA256SUMS manifest and return the lowercase 64-hex digest
    matching `filename` (exact name or exact basename), or None if absent/ambiguous.
    """
    if not content or not filename or "\x00" in filename:
        return None
    target_exact = filename.strip()
    target_base = PurePosixPath(target_exact.replace("\\", "/")).name
    if not target_base or target_base in (".", ".."):
        return None

    matched: str | None = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _SHA256SUMS_LINE_RE.match(line)
        if not m:
            continue
        digest_hex = m.group(1).lower()
        entry_name = m.group(2).strip()
        if not entry_name or "\x00" in entry_name:
            continue
        normalized_entry = entry_name.replace("\\", "/").removeprefix("./")
        entry_parts = PurePosixPath(normalized_entry).parts
        if ".." in entry_parts:
            continue
        entry_base = PurePosixPath(normalized_entry).name
        if normalized_entry == target_exact or entry_base == target_base:
            if matched is not None and matched != digest_hex:
                return None
            matched = digest_hex
    return matched


def _is_valid_sha256(value: str | None) -> bool:
    return isinstance(value, str) and bool(_SHA256_HEX_RE.fullmatch(value.strip()))


def _select_asset(kind: str, assets: list[dict[str, Any]]) -> dict[str, Any] | None:
    names_and_assets = [
        (str(a.get("name") or ""), a)
        for a in assets
        if isinstance(a, dict) and a.get("browser_download_url")
    ]
    if kind == "wine":
        for pattern in ("*staging-tkg-amd64-wow64*.tar.xz", "*amd64-wow64*.tar.xz"):
            for name, asset in names_and_assets:
                if fnmatch.fnmatch(name.lower(), pattern):
                    return asset
        return None
    if kind == "dxvk":
        for name, asset in names_and_assets:
            if fnmatch.fnmatch(name.lower(), "dxvk-*.tar.gz"):
                return asset
        return None
    if kind == "vkd3d":
        for pattern in ("vkd3d-proton-*.tar.zst", "vkd3d-proton-*.tar.gz"):
            for name, asset in names_and_assets:
                if fnmatch.fnmatch(name.lower(), pattern):
                    return asset
        return None
    if kind == "easytier":
        arch = platform.machine().lower()
        if arch in ("x86_64", "amd64"):
            pattern = "easytier-linux-x86_64-*.zip"
        elif arch in ("aarch64", "arm64"):
            pattern = "easytier-linux-aarch64-*.zip"
        else:
            return None
        for name, asset in names_and_assets:
            if fnmatch.fnmatch(name.lower(), pattern):
                return asset
        return None
    return None


def _validate_download_url(url: str) -> str:
    """Strictly validate that `url` is an HTTPS GitHub release/asset URL without userinfo."""
    if not isinstance(url, str) or not url:
        raise ValueError("Download URL must be a non-empty string")
    for ch in url:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch.isspace():
            raise ValueError(
                f"Download URL contains forbidden whitespace or control character: {url!r}"
            )
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise ValueError(f"Download URL must use https scheme: {url!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError(f"Download URL must not contain userinfo: {url!r}")
    host = (parsed.hostname or "").lower()
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        raise ValueError(f"Download URL has invalid hostname: {url!r}")
    if not (
        host == "github.com" or host.endswith((".github.com", ".githubusercontent.com"))
    ):
        raise ValueError(f"Download URL host is not in GitHub allowlist: {host!r}")
    return url


class _SafeGitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """HTTPRedirectHandler that blocks scheme downgrades and non-GitHub redirect targets."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved_url = urllib.parse.urljoin(req.full_url, newurl)
        _validate_download_url(resolved_url)
        return super().redirect_request(req, fp, code, msg, headers, resolved_url)


def _open_safe_url(req: urllib.request.Request, *, timeout: float = 30.0) -> Any:
    _validate_download_url(req.full_url)
    opener = urllib.request.build_opener(_SafeGitHubRedirectHandler())
    return opener.open(req, timeout=timeout)


def _select_sha256sums_url(assets: list[dict[str, Any]]) -> str | None:
    for a in assets:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "").strip()
        url = a.get("browser_download_url")
        if name.upper() in ("SHA256SUMS", "SHA256SUMS.TXT") and isinstance(url, str) and url:
            try:
                return _validate_download_url(url)
            except ValueError:
                continue
    return None


def _find_easytier_binaries(base_dir: Path) -> tuple[Path, Path] | None:
    if base_dir.is_symlink() or not base_dir.is_dir():
        return None
    base_real = Path(os.path.realpath(base_dir))
    bin_dir = base_dir / "bin"
    bin_dir_safe = bin_dir.is_dir() and not bin_dir.is_symlink()

    def _locate(binary_name: str) -> Path | None:
        candidates = [base_dir / binary_name]
        if bin_dir_safe:
            candidates.append(bin_dir / binary_name)
        for candidate in candidates:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            cand_real = Path(os.path.realpath(candidate))
            try:
                cand_real.relative_to(base_real)
            except ValueError:
                continue
            return cand_real
        return None

    core_bin = _locate("easytier-core")
    cli_bin = _locate("easytier-cli")
    if core_bin is None or cli_bin is None:
        return None
    return (core_bin, cli_bin)


def _parse_sha256_digest(asset: dict[str, Any] | str | None) -> str | None:
    if isinstance(asset, dict):
        digest = asset.get("digest")
        if isinstance(digest, str) and digest.lower().startswith("sha256:"):
            hex_part = digest.split(":", 1)[1].strip().lower()
            if len(hex_part) == 64 and all(c in "0123456789abcdef" for c in hex_part):
                return hex_part
        return None
    if isinstance(asset, str):
        raw = asset.strip()
        if raw.lower().startswith("sha256:"):
            hex_part = raw.split(":", 1)[1].strip().lower()
        else:
            hex_part = raw.lower()
        if len(hex_part) == 64 and all(c in "0123456789abcdef" for c in hex_part):
            return hex_part
    return None


def _is_runtime_in_use(target_dir: Path, proc_root: Path = Path("/proc")) -> bool:
    if not proc_root.is_dir():
        return False
    target_real = Path(os.path.realpath(target_dir))
    my_uid = os.getuid()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return False

    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            st = os.stat(entry)
        except OSError:
            continue
        if st.st_uid != my_uid:
            continue
        try:
            stat_txt = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                rest = stat_txt[rparen + 2 :].lstrip()
                if rest and rest[0] == "Z":
                    continue
        except OSError:
            continue
        try:
            exe_real = Path(os.path.realpath(entry / "exe"))
            exe_real.relative_to(target_real)
            return True
        except (OSError, ValueError):
            continue
    return False


# Public aliases for reuse across modules (e.g., vitrine.core.updater)
validate_download_url = _validate_download_url
open_safe_url = _open_safe_url
parse_sha256_digest = _parse_sha256_digest
is_valid_sha256 = _is_valid_sha256
is_runtime_in_use = _is_runtime_in_use
SafeGitHubRedirectHandler = _SafeGitHubRedirectHandler


class RuntimeManager:
    """Downloads, caches, verifies, installs, and removes Wine/DXVK/VKD3D runtimes."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.paths = paths
        self._opener = opener or _open_safe_url

    def _validate_kind(self, kind: str) -> str:
        if kind not in GITHUB_REPOS:
            raise ValueError(f"Unsupported runtime kind: {kind!r}")
        return kind

    def _cache_path(self, kind: str) -> Path:
        return self.paths.cache_dir / f"github_{kind}.json"

    def _kind_dir(self, kind: str) -> Path:
        return self.paths.runtimes_dir / kind

    def _read_cache(self, kind: str) -> tuple[str | None, list[dict[str, Any]]]:
        cpath = self._cache_path(kind)
        if not cpath.is_file():
            return None, []
        try:
            raw = json.loads(cpath.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("releases"), list):
                etag = raw.get("etag")
                return (str(etag) if etag else None), raw["releases"]
        except (OSError, json.JSONDecodeError):
            pass
        return None, []

    def _write_cache(self, kind: str, etag: str | None, releases: list[dict[str, Any]]) -> None:
        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        cpath = self._cache_path(kind)
        tmp = cpath.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"etag": etag, "releases": releases}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, cpath)

    def fetch_releases(
        self,
        kind: str,
        *,
        limit: int = 15,
        force_refresh: bool = False,
        timeout: float = 15.0,
        include_prereleases: bool = False,
    ) -> list[ReleaseAsset]:
        """
        Fetch available GitHub releases for `kind` with ETag caching.

        Skips drafts and (by default) prereleases. Returns cached data on HTTP 304
        or network/rate-limit errors.
        """
        self._validate_kind(kind)
        repo = GITHUB_REPOS[kind]
        per_page = max(15, min(limit, 50))
        url = f"https://api.github.com/repos/{repo}/releases?per_page={per_page}"

        cached_etag, cached_releases = self._read_cache(kind)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": _USER_AGENT,
        }
        if cached_etag and not force_refresh:
            headers["If-None-Match"] = cached_etag

        req = urllib.request.Request(url, headers=headers)
        releases_data = cached_releases
        try:
            with self._opener(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                if status == 304:
                    releases_data = cached_releases
                else:
                    raw_body = resp.read(MAX_RELEASES_JSON_BYTES + 1)
                    if len(raw_body) > MAX_RELEASES_JSON_BYTES:
                        raise ValueError(
                            f"GitHub releases response exceeds maximum allowed size "
                            f"({MAX_RELEASES_JSON_BYTES} bytes)"
                        )
                    body = raw_body.decode("utf-8")
                    parsed = json.loads(body)
                    if isinstance(parsed, list):
                        releases_data = parsed
                        new_etag = None
                        resp_headers = getattr(resp, "headers", None)
                        if resp_headers is not None:
                            new_etag = resp_headers.get("ETag") or resp_headers.get("etag")
                        self._write_cache(kind, new_etag, releases_data)
        except urllib.error.HTTPError as exc:
            if exc.code == 304 or cached_releases:
                releases_data = cached_releases
            else:
                raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if cached_releases:
                releases_data = cached_releases
            else:
                raise

        results: list[ReleaseAsset] = []
        for rel in releases_data:
            if not isinstance(rel, dict) or rel.get("draft"):
                continue
            if not include_prereleases and rel.get("prerelease"):
                continue
            tag = str(rel.get("tag_name") or "").strip()
            if not tag:
                continue
            assets = rel.get("assets")
            if not isinstance(assets, list):
                continue
            chosen = _select_asset(kind, assets)
            if chosen is None:
                continue
            results.append(
                ReleaseAsset(
                    kind=kind,
                    tag=tag,
                    name=str(chosen["name"]),
                    download_url=str(chosen["browser_download_url"]),
                    size=int(chosen.get("size") or 0),
                    sha256=_parse_sha256_digest(chosen),
                    published_at=str(rel.get("published_at") or ""),
                    sha256sums_url=_select_sha256sums_url(assets),
                )
            )
            if len(results) >= limit:
                break
        return results

    def _validate_tag(self, tag: str) -> str:
        clean = tag.strip()
        if not clean or clean in (".", "..", "current") or "/" in clean or "\\" in clean or "\x00" in clean:
            raise ValueError(f"Invalid runtime tag: {tag!r}")
        return clean

    def _fetch_sha256_from_sums(
        self,
        sums_url: str,
        filename: str,
        *,
        timeout: float = 30.0,
    ) -> str | None:
        safe_url = _validate_download_url(sums_url)
        req = urllib.request.Request(
            safe_url,
            headers={"User-Agent": _USER_AGENT},
        )
        with self._opener(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_SHA256SUMS_BYTES + 1)
        if len(raw) > _MAX_SHA256SUMS_BYTES:
            raise ValueError(
                f"SHA256SUMS file exceeds maximum allowed size ({_MAX_SHA256SUMS_BYTES} bytes)"
            )
        return parse_sha256sums(raw.decode("utf-8", errors="replace"), filename)

    def install_release(
        self,
        asset: ReleaseAsset,
        *,
        set_current: bool = True,
        progress_cb: Callable[[int, int], None] | None = None,
        timeout: float = 120.0,
        require_sha256: bool | None = None,
        max_download_bytes: int = _DEFAULT_MAX_DOWNLOAD_BYTES,
    ) -> Path:
        """
        Download, verify SHA256 (required by default for EasyTier, verified when
        provided for other runtimes), safely extract, and atomically install
        `asset` under runtimes/<kind>/<tag>.
        """
        self._validate_kind(asset.kind)
        tag = self._validate_tag(asset.tag)
        safe_download_url = _validate_download_url(asset.download_url)
        enforce_sha256 = (
            (asset.kind == "easytier") if require_sha256 is None else bool(require_sha256)
        )

        digest_sha: str | None = None
        if asset.sha256 is not None:
            if not _is_valid_sha256(asset.sha256):
                raise ValueError(f"Invalid SHA256 digest for {asset.name}: {asset.sha256!r}")
            digest_sha = asset.sha256.strip().lower()

        sums_sha: str | None = None
        if asset.sha256sums_url:
            sums_sha = self._fetch_sha256_from_sums(
                asset.sha256sums_url,
                asset.name,
                timeout=min(timeout, 30.0),
            )
            if sums_sha is not None:
                sums_sha = sums_sha.strip().lower()

        if digest_sha is not None and sums_sha is not None and digest_sha != sums_sha:
            raise ValueError(
                f"SHA256 mismatch between release digest ({digest_sha}) "
                f"and SHA256SUMS ({sums_sha}) for {asset.name}"
            )

        expected_sha256: str | None = digest_sha or sums_sha

        if enforce_sha256 and not _is_valid_sha256(expected_sha256):
            raise ValueError(
                f"SHA256 checksum is required for {asset.kind} ({asset.name}) "
                "but no valid digest or SHA256SUMS entry was found"
            )

        self.paths.cache_dir.mkdir(parents=True, exist_ok=True)
        kind_dir = self._kind_dir(asset.kind)
        kind_dir.mkdir(parents=True, exist_ok=True)

        dl_path = self.paths.cache_dir / f".dl-{uuid.uuid4().hex}-{Path(asset.name).name}"
        tmp_extract = kind_dir / f".tmp-{uuid.uuid4().hex}"
        target_dir = kind_dir / tag

        try:
            req = urllib.request.Request(
                safe_download_url,
                headers={"User-Agent": _USER_AGENT},
            )
            hasher = hashlib.sha256()
            downloaded = 0
            dl_fd = os.open(
                dl_path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            dl_fd_owned = True
            try:
                with self._opener(req, timeout=timeout) as resp, os.fdopen(dl_fd, "wb") as out:
                    dl_fd_owned = False
                    total = asset.size
                    if not total and getattr(resp, "headers", None) is not None:
                        try:
                            total = int(resp.headers.get("Content-Length") or 0)
                        except ValueError:
                            total = 0
                    if total > max_download_bytes:
                        raise ValueError(
                            f"Download exceeds maximum allowed size ({max_download_bytes} bytes)"
                        )
                    while True:
                        chunk = resp.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > max_download_bytes:
                            raise ValueError(
                                f"Download exceeds maximum allowed size ({max_download_bytes} bytes)"
                            )
                        out.write(chunk)
                        hasher.update(chunk)
                        if progress_cb is not None:
                            progress_cb(downloaded, total)
            except BaseException:
                if dl_fd_owned:
                    with contextlib.suppress(OSError):
                        os.close(dl_fd)
                raise

            if expected_sha256 is not None:
                actual = hasher.hexdigest().lower()
                if actual != expected_sha256:
                    raise ValueError(
                        f"SHA256 mismatch for {asset.name}: "
                        f"expected {expected_sha256}, got {actual}"
                    )

            if dl_path.name.lower().endswith(".zip"):
                extract_zip_safely(dl_path, tmp_extract)
            else:
                extract_tar_safely(dl_path, tmp_extract)

            # Flatten single top-level directory common in release archives
            children = [p for p in tmp_extract.iterdir()]
            if len(children) == 1 and children[0].is_dir() and not children[0].is_symlink():
                inner = children[0]
                flattened = kind_dir / f".tmp-flat-{uuid.uuid4().hex}"
                os.replace(inner, flattened)
                shutil.rmtree(tmp_extract, ignore_errors=True)
                tmp_extract = flattened

            if asset.kind == "easytier":
                bins = _find_easytier_binaries(tmp_extract)
                if bins is None:
                    raise ValueError(
                        f"EasyTier archive {asset.name} is missing required binaries "
                        "(easytier-core, easytier-cli)"
                    )
                for bin_path in bins:
                    os.chmod(bin_path, 0o755)

            if target_dir.exists():
                shutil.rmtree(target_dir)
            os.replace(tmp_extract, target_dir)
            tmp_extract = Path()  # mark moved

            if set_current:
                self.set_current(asset.kind, tag)

            return target_dir
        finally:
            if dl_path.exists():
                try:
                    dl_path.unlink()
                except OSError:
                    pass
            if str(tmp_extract) and tmp_extract != Path() and tmp_extract.exists():
                shutil.rmtree(tmp_extract, ignore_errors=True)

    def set_current(self, kind: str, tag: str) -> Path:
        """Atomically point runtimes/<kind>/current -> <tag>."""
        self._validate_kind(kind)
        clean_tag = self._validate_tag(tag)
        kind_dir = self._kind_dir(kind)
        target = kind_dir / clean_tag
        if not target.is_dir():
            raise FileNotFoundError(f"Runtime {kind}/{clean_tag} is not installed")

        tmp_link = kind_dir / f".current-{uuid.uuid4().hex}.tmp"
        current_link = kind_dir / "current"
        try:
            os.symlink(clean_tag, tmp_link)
            os.replace(tmp_link, current_link)
        except BaseException:
            if tmp_link.is_symlink() or tmp_link.exists():
                try:
                    tmp_link.unlink()
                except OSError:
                    pass
            raise
        return current_link

    def list_installed(self, kind: str) -> list[str]:
        """List installed runtime tags for `kind`, sorted descending."""
        self._validate_kind(kind)
        kind_dir = self._kind_dir(kind)
        if not kind_dir.is_dir():
            return []
        tags: list[str] = []
        for entry in kind_dir.iterdir():
            if entry.name == "current" or entry.name.startswith("."):
                continue
            if entry.is_dir() and not entry.is_symlink():
                tags.append(entry.name)
        tags.sort(reverse=True)
        return tags

    def get_active_dir(self, kind: str) -> Path | None:
        """Return the active runtime directory for `kind` (current or newest installed)."""
        self._validate_kind(kind)
        kind_dir = self._kind_dir(kind)
        if not kind_dir.exists():
            return None
        kind_real = Path(os.path.realpath(kind_dir))
        current = kind_dir / "current"
        if current.is_dir():
            resolved = Path(os.path.realpath(current))
            if resolved.parent == kind_real and not resolved.name.startswith("."):
                return resolved
            return None
        installed = self.list_installed(kind)
        if installed:
            candidate = Path(os.path.realpath(kind_dir / installed[0]))
            if candidate.parent == kind_real:
                return candidate
        return None

    def get_active_dxvk_dir(self) -> Path | None:
        return self.get_active_dir("dxvk")

    def get_active_vkd3d_dir(self) -> Path | None:
        return self.get_active_dir("vkd3d")

    def get_active_easytier_dir(self) -> Path | None:
        return self.get_active_dir("easytier")

    def get_easytier_binaries(self) -> tuple[Path, Path] | None:
        """Return (easytier-core, easytier-cli) paths for the active EasyTier runtime."""
        active = self.get_active_easytier_dir()
        if active is None:
            return None
        return _find_easytier_binaries(active)

    def active_easytier_core(self) -> Path | None:
        """Return the active `easytier-core` binary path, or None if unavailable."""
        bins = self.get_easytier_binaries()
        return bins[0] if bins is not None else None

    def delete_runtime(
        self,
        kind: str,
        tag: str,
        *,
        proc_root: Path = Path("/proc"),
    ) -> None:
        """
        Delete an installed runtime version.

        Refuses with RuntimeError if any live process is currently executing
        a binary from that runtime directory.
        """
        self._validate_kind(kind)
        clean_tag = self._validate_tag(tag)
        kind_dir = self._kind_dir(kind)
        target = kind_dir / clean_tag
        if not target.exists():
            return
        if target.is_symlink():
            raise ValueError(f"Refusing to delete symlinked runtime: {target}")

        target_real = Path(os.path.realpath(target))
        kind_real = Path(os.path.realpath(kind_dir))
        if target_real.parent != kind_real:
            raise ValueError(f"Runtime path escapes {kind_dir}: {target}")

        if _is_runtime_in_use(target_real, proc_root=proc_root):
            raise RuntimeError(
                f"Cannot delete runtime {kind}/{clean_tag}: currently in use by a running process"
            )

        current_link = kind_dir / "current"
        if current_link.is_symlink():
            try:
                if Path(os.path.realpath(current_link)) == target_real:
                    current_link.unlink()
            except OSError:
                pass

        shutil.rmtree(target_real)
