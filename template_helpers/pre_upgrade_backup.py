"""Automatic pre-upgrade backup of the Hermes home (template-owned, standard library only).

The first time a new Hermes release boots over an existing volume, server.py runs this before
ANY Hermes code touches the data: before the preparation worker, before config migration, and
before the dashboard or gateway open a database. It must never import Hermes; server.py runs it
as `python -I -S`, so not even the wrapper venv's .pth reaches it.

Format. The archive is what `hermes backup` writes, so Setup → Backup & Restore (which runs
`hermes import`) restores it on the old release and on the new one:
  * members are HERMES_HOME-relative POSIX paths with no prefix, ZIP_DEFLATED level 6;
  * every *.db is a sqlite3 backup() snapshot (WAL-safe), never the raw file plus sidecars;
  * the file selection is hermes' own walk policy. The rules below are v0.23.4's
    (hermes_cli/backup.py, home_data_layout.py, backup_staging.py), a strict superset of
    v0.22.2's: everything either release deliberately leaves out — regenerable runtimes, caches,
    venvs, sidecars, pid files, secret caches, prior backups — stays out. tests/ compares the
    selection with hermes' own _iter_backup_files, and the release test restores the archive with
    both releases' `hermes import`.
  * nothing the template invents goes inside the zip (an extra file would be restored into the
    home). Bookkeeping lives beside it in backups/, which hermes never archives.

Re-check these rules on every Hermes bump (CLAUDE.md upgrade checklist).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
import zipfile
from pathlib import Path

# --- hermes' backup walk policy (v1.0.3 ⊇ v0.23.4 ⊇ v0.22.2) ---
EXCLUDED_DIRS = frozenset({
    "hermes-agent", "__pycache__", ".git", "node_modules", "backups", "state-snapshots", "checkpoints",
    "browser-profiles", "browser-profile", ".venv", "venv", "site-packages",
    ".cache", ".tox", ".nox", ".pytest_cache", ".mypy_cache", ".ruff_cache",
})
EXCLUDED_ROOT_DIRS = frozenset({"models", "runtimes", "node", "installs", "tools"})
EXCLUDED_BACKUP_ROOT_ENTRIES = frozenset({
    "browser_profiles", "bws_cache.json", "bws_cache.enc.json", "op_cache.json", "photon-sidecar.json",
})
KEPT_CACHE_SUBDIRS = frozenset({"images", "audio", "videos", "documents", "screenshots", "citations", "generated"})
BRIDGE_LOG_PARTS = frozenset(
    (*parent, name) for parent in (("platforms", "whatsapp"), ("whatsapp",)) for name in ("bridge.log", "bridge.log.1"))
PROVIDER_PLUGIN_SNAPSHOT_PARTS = ("runtime", "provider-plugins")
SIDECAR_SUFFIXES = (".db-wal", ".db-shm", ".db-journal")
EXCLUDED_SUFFIXES = (".pyc", ".pyo", *SIDECAR_SUFFIXES)
EXCLUDED_NAMES = frozenset({".backup.lock", "gateway.pid", "cron.pid"})
# v1.0.x: state.db.replaced- is what its update guard overwrote.
EXCLUDED_PREFIXES = ("state.db.pre-update-emergency-", "state.db.replaced-", "state.db.retired-wal-")
# v1.0.x (hermes_cli/home_data_layout.py): host-managed trees at the Hermes root only, and a
# profile's `hermes proxy` caller token, a credential Hermes regenerates and never archives.
HOST_MANAGED_ROOT_DIRS = frozenset({"portal-recovery", "lost+found"})
PROXY_TOKEN_FILE = "proxy_token"
STAGING_DIR_RE = re.compile(r"\.hermes-backup-stage-[0-9a-f]{32}\Z")

# --- template bookkeeping (all inside backups/, which no backup includes) ---
RECORD_NAME = "pre-upgrade.json"
MARKER_NAME = "last-hermes-ref"
# Archives are named upgrade-backup-* since v1.0.3. Going BACK runs the older
# release's own copy of this step, and v0.23.4's removes every other
# "pre-upgrade-*.zip" (and its alias) to keep one: under the old name, rolling
# back deleted the very backup the rollback needs. Its glob cannot see this name.
# Both names are still read, so an older release's archive stays managed here.
ARCHIVE_PREFIX = "upgrade-backup"
ARCHIVE_GLOBS = ("upgrade-backup-*.zip", "pre-upgrade-*.zip")
ARCHIVE_RE = re.compile(r"(?:upgrade-backup|pre-upgrade)-\d{8}T\d{6}Z-to-[A-Za-z0-9._-]+\.zip\Z")
# The newest three are kept, the same rule as every other kind of backup (each is a
# full copy; create_backup() checks free space first; maintainer's choice in
# v1.0.3/2, ten before). At least two must stay: after a rollback the older
# release's archive of the newer data is newest, and the one that rollback restores
# is next.
ARCHIVES_KEPT = 3
# Same shape as the Setup safety snapshots, so the OLD release's Setup lists it for download.
ALIAS_RE = re.compile(r"pre-restore-\d+-[0-9a-f]+\.zip\Z")
FREE_SPACE_MARGIN = 64 * 1024 * 1024
DB_BUSY_TIMEOUT_S = 30.0


def emit(message: str, **fields: object) -> None:
    print(json.dumps({"phase": "pre_upgrade_backup", "message": message, **fields}), flush=True)


def _profile_relative(parts: tuple[str, ...]) -> tuple[str, ...]:
    return parts[2:] if len(parts) >= 3 and parts[0] == "profiles" else parts


def is_proxy_token(parts: tuple[str, ...]) -> bool:
    """hermes' is_proxy_token_path: the token or its staging file at a profile-home root (case-folded)."""
    folded = tuple(part.casefold() for part in parts)
    name = folded[2] if len(folded) >= 3 and folded[0] == "profiles" else (folded[0] if folded else "")
    return name == PROXY_TOKEN_FILE or (name.startswith(f".{PROXY_TOKEN_FILE}.") and name.endswith(".tmp"))


def in_excluded_root(parts: tuple[str, ...]) -> bool:
    """hermes' _in_excluded_root_dir: trees skipped only at a profile-home root."""
    entry = parts[2] if len(parts) >= 3 and parts[0] == "profiles" else (parts[0] if parts else None)
    if entry in EXCLUDED_ROOT_DIRS or entry in EXCLUDED_BACKUP_ROOT_ENTRIES:
        return True
    if is_proxy_token(parts) or (parts and parts[0] in HOST_MANAGED_ROOT_DIRS):
        return True
    # v1.0.x is_profile_staging: an unpublished profiles/.<name>.staging-* tree.
    if len(parts) >= 2 and parts[0] == "profiles" and parts[1].startswith(".") and ".staging-" in parts[1]:
        return True
    rest = _profile_relative(parts)
    return (rest in BRIDGE_LOG_PARTS or rest[:2] == PROVIDER_PLUGIN_SNAPSHOT_PARTS
            or (len(rest) >= 2 and rest[0] == "cache" and rest[1] not in KEPT_CACHE_SUBDIRS))


def should_exclude(parts: tuple[str, ...]) -> bool:
    """hermes' _should_exclude for a HERMES_HOME-relative file path."""
    if in_excluded_root(parts):
        return True
    if any(p in EXCLUDED_DIRS and (p != "hermes-agent" or p == parts[0]) for p in parts):
        return True
    name = parts[-1]
    return name in EXCLUDED_NAMES or name.startswith(EXCLUDED_PREFIXES) or name.endswith(EXCLUDED_SUFFIXES)


def select_files(home: Path) -> tuple[list[tuple[Path, str, int]], list[str]]:
    """``([(path, arcname, size)], [unreadable])`` exactly as hermes' _iter_backup_files would."""
    selected: list[tuple[Path, str, int]] = []
    unreadable: list[str] = []

    def walk_error(error: OSError) -> None:
        unreadable.append(f"{error.filename}: {error.strerror or error}")

    for dirpath, dirnames, filenames in os.walk(home, followlinks=False, onerror=walk_error):
        rel_dir = Path(dirpath).relative_to(home)
        is_root = rel_dir == Path(".")
        kept = []
        for name in dirnames:
            parts = (rel_dir / name).parts
            if name in EXCLUDED_DIRS and not (name == "hermes-agent" and not is_root):
                continue
            if in_excluded_root(parts) or STAGING_DIR_RE.match(name):
                continue
            try:
                if stat.S_ISLNK(os.lstat(os.path.join(dirpath, name)).st_mode):
                    continue  # never follow a link out of the home
            except OSError:
                pass
            kept.append(name)
        dirnames[:] = sorted(kept)
        for name in sorted(filenames):
            rel = rel_dir / name
            if should_exclude(rel.parts):
                continue
            path = home / rel
            try:
                info = path.lstat()
            except OSError as exc:
                unreadable.append(f"{rel.as_posix()}: {exc}")
                continue
            if not stat.S_ISREG(info.st_mode):
                continue  # symlinks, sockets, devices: hermes skips them too
            selected.append((path, rel.as_posix(), info.st_size))
    return selected, unreadable


def has_hermes_data(home: Path) -> bool:
    """A fresh volume has nothing to protect: start.sh only creates empty dirs and stamps."""
    for name in ("config.yaml", ".env", "state.db", "auth.json"):
        try:
            if (home / name).stat().st_size > 0:
                return True
        except OSError:
            continue
    try:
        return any(p.is_dir() for p in (home / "profiles").iterdir())
    except OSError:
        return False


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def read_marker(home: Path) -> str | None:
    try:
        value = (home / "backups" / MARKER_NAME).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def mark_prepared(home: str | Path, ref: str) -> None:
    """Record which Hermes release last finished preparing this volume (server.py calls it)."""
    path = Path(home) / "backups" / MARKER_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{MARKER_NAME}.{os.getpid()}.tmp")
    tmp.write_text(ref.strip() + "\n", encoding="utf-8")
    os.replace(tmp, path)


def read_record(home: str | Path) -> dict | None:
    return read_json(Path(home) / "backups" / RECORD_NAME)


def decide(home: Path, target: str) -> tuple[bool, str, str | None]:
    """(needed, reason, previous_ref)."""
    previous = read_marker(home)
    if previous == target:
        return False, f"this volume already runs {target}", previous
    record = read_record(home)
    if record and record.get("to") == target:
        # Taken (or deliberately skipped) on an earlier boot of this same upgrade. A retry now
        # would copy data the upgrade may already have changed, so never take a second one.
        return False, f"the automatic backup for the upgrade to {target} was already handled", previous
    if not has_hermes_data(home):
        return False, "fresh volume: there is no earlier data to back up", previous
    return True, "existing data from an earlier Hermes release", previous


def snapshot_db(src: Path, dst: Path) -> str:
    """WAL-safe copy of ``src`` into a new owner-only ``dst``; returns PRAGMA quick_check."""
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    try:
        source = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True, timeout=DB_BUSY_TIMEOUT_S)
        source.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error:
        # A hot rollback journal (or an absent WAL index) cannot be resolved read-only. Nothing
        # else runs at this point, so a normal open only does what the next Hermes open would.
        source = sqlite3.connect(str(src), timeout=DB_BUSY_TIMEOUT_S)
    try:
        target = sqlite3.connect(str(dst))
        try:
            source.backup(target, pages=1024)
            check = target.execute("PRAGMA quick_check").fetchone()
            return str(check[0]) if check else "unknown"
        finally:
            target.close()
    finally:
        source.close()


def verify_archive(path: Path, expected: set[str]) -> str | None:
    """Re-read every member (CRC-checked at EOF) and compare the member list."""
    with zipfile.ZipFile(path) as zf:
        names = {info.filename for info in zf.infolist() if not info.is_dir()}
        if names != expected:
            missing = sorted(expected - names)[:5]
            extra = sorted(names - expected)[:5]
            return f"archive members differ from the selection (missing {missing}, unexpected {extra})"
        for name in sorted(names):
            with zf.open(name) as member:
                while member.read(1 << 20):
                    pass
    return None


def _same_inode(a: Path, b: Path) -> bool:
    try:
        sa, sb = a.stat(), b.stat()
    except OSError:
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _remove_older_archives(backups: Path, keep: Path) -> None:
    """Keep the ARCHIVES_KEPT newest automatic backups (and aliases): each one is a full copy."""
    archives = {p for pattern in ARCHIVE_GLOBS for p in backups.glob(pattern) if ARCHIVE_RE.match(p.name)}
    archives.discard(keep)
    # mtime is the backup's start (create_backup sets it), so newest first.
    older = sorted(archives, key=lambda p: p.stat().st_mtime, reverse=True)[ARCHIVES_KEPT - 1:]
    for old in older:
        for alias in backups.glob("pre-restore-*.zip"):
            if ALIAS_RE.match(alias.name) and _same_inode(alias, old):
                alias.unlink(missing_ok=True)
        old.unlink(missing_ok=True)


def create_backup(home: Path, target: str, previous: str | None) -> dict:
    backups = home / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    started = time.time()
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(started))
    safe_target = re.sub(r"[^A-Za-z0-9._-]", "_", target) or "unknown"
    record = {"to": target, "from": previous, "started_at": started}

    emit("Scanning Hermes data for the automatic pre-upgrade backup…")
    files, unreadable = select_files(home)
    total = sum(size for _, _, size in files)
    largest_db = max((size for _, arc, size in files if arc.endswith(".db")), default=0)
    needed = total + largest_db + FREE_SPACE_MARGIN
    free = shutil.disk_usage(backups).free
    if free < needed:
        record.update(status="skipped", reason="not_enough_space", needed_bytes=needed, free_bytes=free,
                      finished_at=time.time())
        emit("Skipped the automatic pre-upgrade backup: not enough free space on the volume.", warning=True,
             needed_bytes=needed, free_bytes=free)
        return record

    partial = backups / f".pre-upgrade-{stamp}.{os.getpid()}.partial"
    db_tmp = backups / f".pre-upgrade-{stamp}.{os.getpid()}.db.tmp"
    warnings: list[str] = [f"could not read {item}" for item in unreadable]
    databases: list[str] = []
    try:
        emit(f"Creating the automatic pre-upgrade backup ({len(files)} files, {total} bytes)…",
             files=len(files), bytes=total)
        archived: set[str] = set()
        # Owner-only from the first byte: the archive holds .env and auth.json.
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as raw, zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED, compresslevel=6,
                                                         allowZip64=True, strict_timestamps=False) as zf:
            for index, (path, arcname, _size) in enumerate(files, 1):
                try:
                    if arcname.endswith(".db"):
                        check = snapshot_db(path, db_tmp)
                        if check != "ok":
                            warnings.append(f"{arcname}: integrity check reported {check!r} (copied as-is)")
                        zf.write(db_tmp, arcname=arcname)
                        databases.append(arcname)
                    else:
                        zf.write(path, arcname=arcname)
                    archived.add(arcname)
                except (OSError, sqlite3.Error, ValueError) as exc:
                    warnings.append(f"{arcname}: {exc}")
                finally:
                    db_tmp.unlink(missing_ok=True)
                if index % 500 == 0:
                    emit(f"Creating the automatic pre-upgrade backup ({index}/{len(files)} files)…")
        with open(partial, "rb+") as stream:
            os.fsync(stream.fileno())
        emit("Verifying the automatic pre-upgrade backup…")
        problem = verify_archive(partial, archived)
        if problem:
            raise RuntimeError(problem)
        final = backups / f"{ARCHIVE_PREFIX}-{stamp}-to-{safe_target}.zip"
        os.replace(partial, final)
        alias = backups / f"pre-restore-{int(started)}-{secrets.token_hex(4)}.zip"
        try:
            os.link(final, alias)
            # The old release lists safety snapshots by mtime; keep the upgrade's own date on it.
            os.utime(final, (started, started))
        except OSError as exc:
            alias = None
            warnings.append(f"older releases' Setup cannot list this backup ({exc}); download it before switching")
        _fsync_dir(backups)
        _remove_older_archives(backups, final)
    except BaseException as exc:
        partial.unlink(missing_ok=True)
        db_tmp.unlink(missing_ok=True)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        record.update(status="failed", reason=str(exc), finished_at=time.time())
        emit(f"The automatic pre-upgrade backup failed: {exc}", warning=True)
        return record

    size = final.stat().st_size
    missing_db = sorted(arc for _, arc, _ in files if arc.endswith(".db") and arc not in archived)
    record.update(
        status="incomplete" if warnings else "created", file=final.name, alias=alias.name if alias else None,
        size=size, files=len(archived), databases=databases, missing_databases=missing_db,
        warnings=warnings[:50], finished_at=time.time(),
    )
    emit(f"Automatic pre-upgrade backup saved: {final.name}", warning=bool(warnings), file=final.name, size=size)
    return record


def run(home: Path, target: str) -> int:
    needed, reason, previous = decide(home, target)
    if not needed:
        emit(f"No automatic pre-upgrade backup needed ({reason}).", skipped=True)
        return 0
    emit(f"Automatic pre-upgrade backup: {reason}.")
    record = create_backup(home, target, previous)
    write_json_atomic(home / "backups" / RECORD_NAME, record)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--target", required=True)
    args = parser.parse_args(argv)
    if not args.home.is_dir():
        emit(f"Hermes home {args.home} does not exist yet; nothing to back up.", skipped=True)
        return 0
    return run(args.home.resolve(), args.target.strip())


if __name__ == "__main__":
    raise SystemExit(main())
