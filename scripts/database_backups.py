"""Private SQLite snapshots with mandatory isolated restore verification.

No application imports, provider calls, audio deletion, or service restarts.
Legacy compression is explicit and limited to cold deploy snapshots over 60 days old.
"""

import argparse
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import time


DAILY_NAME = re.compile(r"snapshot-v1-\d{8}T\d{12}Z\.db\.gz\Z")


def checked_path(path):
    path = Path(os.path.abspath(path))
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise ValueError("symlink paths are not allowed")
    return path


def private_directory(path):
    path = checked_path(path)
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    if not path.is_dir() or path.stat().st_uid != os.geteuid():
        raise ValueError("backup directory must be owned by this user")
    path.chmod(0o700)
    return path


def private_file(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(directory):
    fd = os.open(directory / ".backup.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inspect_database(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as connection:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        tables = {}
        for (name,) in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
            quoted = '"' + name.replace('"', '""') + '"'
            tables[name] = connection.execute("SELECT count(*) FROM " + quoted).fetchone()[0]
        schema = connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
        ).fetchall()
        return {"tables": tables, "schema_sha256": hashlib.sha256(
            json.dumps(schema).encode("utf-8")).hexdigest()}


def compress_verified(database, archive):
    """Publish neither manifest nor archive until gzip round-trip is proven."""
    report = inspect_database(database)
    report.update({"version": 1, "database_sha256": file_hash(database),
                   "database_bytes": database.stat().st_size,
                   "created_at": datetime.now(timezone.utc).isoformat()})
    manifest = Path(str(archive) + ".json")
    if archive.exists() or manifest.exists() or archive.is_symlink() or manifest.is_symlink():
        raise FileExistsError("backup destination already exists")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=archive.parent) as temporary:
        temporary = Path(temporary)
        packed = temporary / "snapshot.gz"
        with private_file(packed) as output, database.open("rb") as source:
            with gzip.GzipFile(fileobj=output, mode="wb", filename="", mtime=0, compresslevel=6) as gz:
                shutil.copyfileobj(source, gz, 1024 * 1024)
            output.flush()
            os.fsync(output.fileno())
        restored = temporary / "restored.db"
        with private_file(restored) as output, gzip.open(packed, "rb") as source:
            shutil.copyfileobj(source, output, 1024 * 1024)
        if file_hash(restored) != report["database_sha256"] or inspect_database(restored) != {
                key: report[key] for key in ("tables", "schema_sha256")}:
            raise ValueError("restored database does not match snapshot")
        report.update({"archive_sha256": file_hash(packed), "archive_bytes": packed.stat().st_size})
        metadata = temporary / "manifest.json"
        with private_file(metadata) as output:
            output.write((json.dumps(report, sort_keys=True) + "\n").encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
        # Hard links publish without replacing an existing rollback artifact.
        os.link(packed, archive)
        os.link(metadata, manifest)
        sync_directory(archive.parent)
    return report


@contextmanager
def _verified_restore(archive, parent):
    archive = checked_path(archive)
    manifest = checked_path(str(archive) + ".json")
    report = json.loads(manifest.read_text())
    if not isinstance(report, dict) or report.get("version") != 1:
        raise ValueError("invalid backup manifest")
    remaining = report.get("database_bytes")
    if type(remaining) is not int or remaining < 0:
        raise ValueError("invalid restored size")
    if file_hash(archive) != report.get("archive_sha256"):
        raise ValueError("archive checksum mismatch")
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=parent) as temporary:
        restored = Path(temporary) / "news.db"
        with private_file(restored) as output, gzip.open(archive, "rb") as source:
            # Read at most one byte beyond the trusted manifest's declared size.
            while chunk := source.read(min(1024 * 1024, remaining + 1)):
                remaining -= len(chunk)
                if remaining < 0:
                    raise ValueError("restored size mismatch")
                output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
        if remaining or file_hash(restored) != report.get("database_sha256"):
            raise ValueError("database checksum mismatch")
        if inspect_database(restored) != {key: report.get(key) for key in ("tables", "schema_sha256")}:
            raise ValueError("restored schema or row counts do not match")
        yield restored, report


def verify_archive(archive):
    with _verified_restore(archive, checked_path(archive).parent) as (_, report):
        return report


def _same_link(source, destination):
    try:
        return os.path.samestat(source.lstat(), destination.lstat())
    except FileNotFoundError:
        return False


def restore_archive(archive, destination):
    """Stage verified bytes in a fresh directory, never in an existing database tree."""
    destination = checked_path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    with _verified_restore(archive, destination.parent) as (restored, report):
        destination.mkdir(mode=0o700, exist_ok=False)
        staged = destination / "news.db"
        try:
            os.link(restored, staged)
            sync_directory(destination)
            sync_directory(destination.parent)
        except OSError:
            if _same_link(restored, staged):
                staged.unlink()
            with suppress(OSError):
                destination.rmdir()  # Only remove the new directory if still empty.
            raise
    return {**report, "restored": str(staged)}


def backup_database(database, destination, keep=7):
    database = checked_path(database)
    if not database.is_file():
        raise FileNotFoundError(database)
    if keep < 1:
        raise ValueError("keep must be positive")
    destination = private_directory(destination)
    with locked(destination), tempfile.TemporaryDirectory(prefix=".restore-", dir=destination) as temporary:
        snapshot = Path(temporary) / "news.db"
        with private_file(snapshot):
            pass
        deadline = time.monotonic() + 120

        def progress(status, remaining, total):
            if time.monotonic() > deadline:
                raise TimeoutError("online backup exceeded 120 seconds")

        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)) as source:
            with closing(sqlite3.connect(snapshot)) as target:
                source.backup(target, pages=256, progress=progress, sleep=0.05)
        archive = destination / ("snapshot-v1-" + datetime.now(timezone.utc).strftime(
            "%Y%m%dT%H%M%S%fZ") + ".db.gz")
        report = compress_verified(snapshot, archive)
        verify_archive(archive)
        # Retention is confined to this script's completed, manifested daily pairs.
        owned = []
        for path in sorted(destination.iterdir(), reverse=True):
            if not DAILY_NAME.fullmatch(path.name) or path.is_symlink() or not path.is_file():
                continue
            metadata = Path(str(path) + ".json")
            if metadata.is_symlink() or not metadata.is_file():
                continue
            try:
                previous = json.loads(metadata.read_text())
                if (isinstance(previous, dict) and previous.get("version") == 1
                        and file_hash(path) == previous["archive_sha256"]):
                    owned.append(path)
            except (OSError, ValueError, KeyError):
                continue
        for path in owned[keep:]:
            path.unlink()
            Path(str(path) + ".json").unlink()
        sync_directory(destination)
        return {**report, "archive": str(archive), "pruned": len(owned[keep:])}


def _check_snapshot(database, before, wal_identity):
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(database) + suffix)
        if not sidecar.exists() and not sidecar.is_symlink():
            continue
        info = sidecar.lstat()
        if (suffix != "-wal" or not stat.S_ISREG(info.st_mode) or info.st_size
                or (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns) != wal_identity):
            raise ValueError("snapshot sidecar changed; original retained")
    after = database.lstat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise ValueError("snapshot changed; original retained")


@contextmanager
def _publish_legacy(database, staged, archive):
    """Keep the original until the verified pair is durable, without overwriting other jobs."""
    published = []
    try:
        for suffix in ("", ".json"):
            src = Path(str(staged) + suffix)
            dst = Path(str(archive) + suffix)
            os.link(src, dst)
            published.append((src, dst))
        sync_directory(archive.parent)
        if not all(_same_link(src, dst) for src, dst in published):
            raise ValueError("published archive changed; original retained")
        yield
    except (OSError, ValueError):
        # Never discard the only copy or a competing job's replacement file.
        if database.exists():
            for src, dst in reversed(published):
                if _same_link(src, dst):
                    dst.unlink()
            sync_directory(archive.parent)
        raise


def _prepare_legacy(database, before, guard, staged):
    # Coordinate with SQLite, not just this script's flock. A WAL writer can
    # otherwise commit without changing the main-file hash or timestamps.
    guard.execute("PRAGMA locking_mode=EXCLUSIVE")
    guard.execute("BEGIN EXCLUSIVE")
    owned_wal = Path(str(database) + "-wal")
    wal_identity = None
    if owned_wal.exists():
        info = owned_wal.stat()
        if owned_wal.is_symlink() or info.st_size:
            raise ValueError("snapshot has an unexpected WAL sidecar")
        wal_identity = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    report = compress_verified(database, staged)
    verify_archive(staged)
    if file_hash(database) != report["database_sha256"]:
        raise ValueError("snapshot checksum changed; original retained")
    _check_snapshot(database, before, wal_identity)
    return report, owned_wal, wal_identity


def _remove_guard_wal(owned_wal, wal_identity):
    # SQLite may leave its own empty WAL after the main file is unlinked.
    try:
        info = owned_wal.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_size
            or (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns) != wal_identity):
        raise ValueError("unexpected sidecar retained after archival")
    owned_wal.unlink()


def archive_legacy(database, allowed_root):
    root = checked_path(allowed_root)
    database = checked_path(database)
    if root.name != "deploy-backups" or root.parent.name != "ops" or not database.is_relative_to(root):
        raise ValueError("only the legacy ops/deploy-backups tree is eligible")
    if database.suffix != ".db" or len(database.relative_to(root).parts) > 2:
        raise ValueError("only explicit legacy SQLite snapshots are eligible")
    before = database.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or time.time() - before.st_mtime < 60 * 86400:
        raise ValueError("snapshot must be a single-link regular file over 60 days old")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(database) + suffix)
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError("snapshot has a SQLite sidecar")
    archive = Path(str(database) + ".gz")
    removed = False
    try:
        with locked(root), tempfile.TemporaryDirectory(
            prefix=".archive-", dir=database.parent
        ) as staging:
            try:
                with closing(sqlite3.connect(
                    database.as_uri() + "?mode=rw", uri=True, timeout=1
                )) as guard:
                    staged = Path(staging) / archive.name
                    report, owned_wal, wal_identity = _prepare_legacy(database, before, guard, staged)
                    with _publish_legacy(database, staged, archive):
                        _check_snapshot(database, before, wal_identity)
                        database.unlink()
                        removed = True
                _remove_guard_wal(owned_wal, wal_identity)
            finally:
                if removed:
                    sync_directory(database.parent)
    except (OSError, sqlite3.Error, ValueError) as error:
        if not removed:
            raise
        # The source is gone. Never roll back the published pair or suggest a retry.
        try:
            if verify_archive(archive) != report:
                raise ValueError("published manifest changed")
        except Exception as verification_error:
            raise RuntimeError(
                f"original removed; cannot verify {archive}; do not retry, preserve both files for recovery"
            ) from verification_error
        return {
            **report, "archive": str(archive), "status": "archived_with_warnings",
            "warning": f"Archive reverified; do not retry. Inspect cleanup: {error}",
        }
    return {
        **report, "archive": str(archive), "status": "archived",
        "reclaimed_bytes": before.st_size - report["archive_bytes"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup")
    backup.add_argument("database", type=Path)
    backup.add_argument("destination", type=Path)
    backup.add_argument("--keep", type=int, default=7)
    verify = commands.add_parser("verify")
    verify.add_argument("archive", type=Path)
    restore = commands.add_parser("restore", help="Stage a verified database; never install it")
    restore.add_argument("archive", type=Path)
    restore.add_argument("destination", type=Path, help="New directory under an existing private parent")
    legacy = commands.add_parser("archive-legacy")
    legacy.add_argument("database", type=Path)
    legacy.add_argument("allowed_root", type=Path)
    args = parser.parse_args()
    if args.command == "backup":
        result = backup_database(args.database, args.destination, args.keep)
    elif args.command == "verify":
        result = verify_archive(args.archive)
    elif args.command == "restore":
        result = restore_archive(args.archive, args.destination)
    else:
        result = archive_legacy(args.database, args.allowed_root)
        if result["status"] == "archived_with_warnings":
            print(result["warning"], file=sys.stderr)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
