# Security Policy

## Supported Versions

| Version | Supported |
| :--- | :--- |
| 0.3.x | Yes |
| 0.2.x | Yes |
| < 0.2 | No |

## Reporting a Vulnerability

Please report security vulnerabilities privately via [GitHub Security Advisories](https://github.com/0xCoDSnet/vitrine/security/advisories/new).

**Do not open public GitHub issues for security vulnerabilities.**

Include as much of the following as you can:

- Affected Vitrine version and installation method (`.rpm`, `.deb`, `.pkg.tar.zst`, `install.sh`, or from source)
- Component involved (prefix isolation, archive extraction, auto-updater, P2P LAN / EasyTier, `.lnk`/PE parsing)
- Reproduction steps or proof of concept
- Impact assessment and any suggested fix

We will acknowledge reports and coordinate a fix and release advisory before public disclosure.

## Security Model & Trust Boundaries

Vitrine runs desktop applications and external game installers locally without root privileges whenever possible. Its core invariants (documented in [ARCHITECTURE.md](ARCHITECTURE.md)) are:

- **Wine prefix confinement & home-symlink isolation** (`src/vitrine/core/prefix.py`): Game and prefix IDs are restricted to `^[a-z0-9][a-z0-9_-]{0,63}$`. `resolve_managed_prefix` and `is_managed_prefix` verify `os.path.realpath` containment under `prefixes_dir`, and `isolate_user_dirs` replaces Wine's default symlinks to host user folders (`Documents`, `Desktop`, `Downloads`, etc.) with real directories inside `drive_c`.
- **Fail-closed SHA-256 verification & atomic updates** (`src/vitrine/core/updater.py`, `src/vitrine/runners/manager.py`): App updates and EasyTier downloads require fail-closed SHA-256 verification against release digests/`SHA256SUMS`. Archive extraction (`extract_tar_safely`, `extract_zip_safely`) rejects path traversal, external symlinks/hardlinks, device/FIFO nodes, encrypted zips, and symlinked parent directories (`O_NOFOLLOW`) with size/count caps. User-space updates validate Python AST syntax and `__version__` before an atomic swap with rollback.
- **Locked `0600` LAN room configs & `lan_rooms.json`** (`src/vitrine/core/lan.py`): Saved rooms are stored in `0600` `lan_rooms.json` under `fcntl` locking. Active EasyTier configs are written atomically with `0600` permissions inside a `0700` runtime directory under `$XDG_RUNTIME_DIR/vitrine-lan`, secrets are never passed on process command lines, and temporary files are removed when the LAN session stops.
- **Loopback-only EasyTier RPC** (`src/vitrine/core/lan.py`): `easytier-core` is launched with `--disable-env-parsing`, loopback-only RPC (`-r 127.0.0.1:<port>`), `private_mode = true`, `enable_exit_node = false`, and `accept_dns = false`.
- **Explicit `CAP_NET_ADMIN` / `pkexec` privilege boundary** (`src/vitrine/core/lan.py`): Privileged operations are limited to `easytier-core` tunnel creation. One-click `grant_cap_net_admin` verifies file ownership, regular-file `lstat`, absence of symlinks, containment inside `runtimes/easytier`, and inode identity before invoking `pkexec setcap` (with fallback to `pkexec`).
- **Anti-SSRF relay pinning & HTTPS allowlist** (`src/vitrine/core/lan.py`, `src/vitrine/core/updater.py`): Public community relay probing pins resolved public IP addresses before TCP/TLS connections to prevent SSRF and DNS rebinding. The auto-updater enforces an HTTPS GitHub-only allowlist and SemVer anti-downgrade checks.
