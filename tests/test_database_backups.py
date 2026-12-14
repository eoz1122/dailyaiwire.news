"""Backups must restore cleanly without touching live media or rollback trees."""

import gzip
import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest


def make_database(path):
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY, audio_male TEXT)")
    connection.execute("INSERT INTO articles VALUES (1, '/static/audio/keep.mp3')")
    connection.commit()
    connection.close()


def test_online_backup_restores_committed_wal_and_preserves_source(tmp_path):
    from scripts.database_backups import backup_database, verify_archive

    database = tmp_path / "news.db"
    make_database(database)
    writer = sqlite3.connect(database)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("INSERT INTO articles VALUES (2, '/static/audio/also-keep.mp3')")
    writer.commit()
    writer.execute("INSERT INTO articles VALUES (3, '/static/audio/uncommitted.mp3')")
    try:
        result = backup_database(database, tmp_path / "database-daily")
        archive = Path(result["archive"])
        assert verify_archive(archive)["tables"] == {"articles": 2}
        assert archive.stat().st_mode & 0o777 == 0o600
        assert archive.parent.stat().st_mode & 0o777 == 0o700
        assert not list(archive.parent.glob(".restore-*"))
        assert writer.execute("SELECT count(*) FROM articles").fetchone()[0] == 3
    finally:
        writer.rollback()
        writer.close()


def test_missing_or_corrupt_source_never_publishes_backup(tmp_path):
    from scripts.database_backups import backup_database

    for name in ("missing.db", "broken.db"):
        source = tmp_path / name
        if name == "broken.db":
            source.write_bytes(b"not a sqlite database")
        with pytest.raises((OSError, sqlite3.Error, ValueError)):
            backup_database(source, tmp_path / "database-daily")
    assert not (tmp_path / "missing.db").exists()
    assert not list((tmp_path / "database-daily").glob("*.db.gz"))


def test_tampered_archive_fails_restore_verification(tmp_path):
    from scripts.database_backups import backup_database, verify_archive

    source = tmp_path / "news.db"
    make_database(source)
    archive = Path(backup_database(source, tmp_path / "database-daily")["archive"])
    archive.write_bytes(gzip.compress(b"bad database"))
    with pytest.raises(ValueError, match="checksum"):
        verify_archive(archive)


def test_restore_cli_stages_committed_rows_only(tmp_path):
    import scripts.database_backups as backups

    source = tmp_path / "live.db"
    make_database(source)
    stage = tmp_path / "recovery"
    with closing(sqlite3.connect(source)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("INSERT INTO articles VALUES (2, 'committed')")
        writer.commit()
        writer.execute("INSERT INTO articles VALUES (3, 'pending')")
        backup = backups.backup_database(source, tmp_path / "daily")
        result = subprocess.run(
            [sys.executable, "-I", backups.__file__, "restore", backup["archive"], stage],
            check=True, capture_output=True, text=True, timeout=15,
        )
        assert writer.execute("SELECT COUNT(*) FROM articles").fetchone() == (3,)
    restored = stage / "news.db"
    assert Path(json.loads(result.stdout)["restored"]) == restored
    assert list(stage.iterdir()) == [restored]
    assert stage.stat().st_mode & 0o777 == 0o700
    assert restored.stat().st_mode & 0o777 == 0o600
    assert backups.file_hash(restored) == backup["database_sha256"]
    with closing(sqlite3.connect(restored.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT id FROM articles ORDER BY id").fetchall() == [(1,), (2,)]


@pytest.mark.parametrize("damage", ["archive", "missing", "size", "hash", "schema", "counts"])
def test_restore_rejects_bad_pair_without_publishing(tmp_path, damage):
    from scripts.database_backups import backup_database, restore_archive

    source = tmp_path / "news.db"
    make_database(source)
    archive = Path(backup_database(source, tmp_path / "daily")["archive"])
    manifest = Path(str(archive) + ".json")
    if damage == "archive":
        archive.write_bytes(b"damaged")
    elif damage == "missing":
        manifest.unlink()
    else:
        report = json.loads(manifest.read_text())
        key, value = {
            "size": ("database_bytes", -2),
            "hash": ("database_sha256", "incorrect"),
            "schema": ("schema_sha256", "incorrect"),
            "counts": ("tables", {"articles": 9}),
        }[damage]
        report[key] = value
        manifest.write_text(json.dumps(report))
    stage = tmp_path / "stage"
    with pytest.raises((ValueError, FileNotFoundError)):
        restore_archive(archive, stage)
    assert not stage.exists()
    assert not list(tmp_path.glob(".restore-*"))


def test_restore_refuses_existing_or_symlink_destinations(tmp_path):
    from scripts.database_backups import backup_database, restore_archive

    source = tmp_path / "news.db"
    make_database(source)
    archive = backup_database(source, tmp_path / "daily")["archive"]
    original = source.read_bytes()
    sidecar = tmp_path / "news.db-wal"
    sidecar.write_bytes(b"keep")
    link = tmp_path / "redirect"
    link.symlink_to(tmp_path, target_is_directory=True)
    for path in (tmp_path, source, link, link / "stage"):
        with pytest.raises((FileExistsError, ValueError)):
            restore_archive(archive, path)
    assert source.read_bytes() == original
    assert sidecar.read_bytes() == b"keep"
    assert not (tmp_path / "stage").exists()


def test_restore_publish_failure_allows_retry(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    source = tmp_path / "live.db"
    make_database(source)
    archive = backups.backup_database(source, tmp_path / "daily")["archive"]
    stage = tmp_path / "stage"

    def fail_sync(path):
        raise OSError("disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(backups, "sync_directory", fail_sync)
        with pytest.raises(OSError, match="disk failure"):
            backups.restore_archive(archive, stage)
    assert not stage.exists()
    assert backups.restore_archive(archive, stage)["tables"] == {"articles": 1}


def test_symlink_paths_fail_closed(tmp_path):
    from scripts.database_backups import backup_database

    source = tmp_path / "news.db"
    make_database(source)
    link = tmp_path / "link"
    link.symlink_to(tmp_path, target_is_directory=True)
    for database, output in ((link / "news.db", tmp_path / "database-daily"),
                             (source, link / "database-daily")):
        with pytest.raises(ValueError, match="symlink"):
            backup_database(database, output)


def test_retention_only_removes_own_verified_backup_pairs(tmp_path):
    from scripts.database_backups import backup_database

    source = tmp_path / "news.db"
    make_database(source)
    output = tmp_path / "database-daily"
    first = Path(backup_database(source, output, keep=2)["archive"])
    protected = output / "source-before.tgz"
    protected.write_bytes(b"rollback")
    unknown = output / "snapshot-v1-20000101T000000000000Z.db.gz"
    unknown.write_bytes(b"no manifest, not owned")
    second = Path(backup_database(source, output, keep=2)["archive"])
    third = Path(backup_database(source, output, keep=2)["archive"])
    assert not first.exists()
    assert not Path(str(first) + ".json").exists()
    assert second.exists() and third.exists()
    assert protected.read_bytes() == b"rollback"
    assert unknown.exists()


def test_failed_restore_never_prunes_existing_backups(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    source = tmp_path / "news.db"
    make_database(source)
    output = tmp_path / "database-daily"
    archive = Path(backups.backup_database(source, output)["archive"])

    def fail(*args):
        raise ValueError("restore failed")

    monkeypatch.setattr(backups, "verify_archive", fail)
    with pytest.raises(ValueError, match="restore failed"):
        backups.backup_database(source, output, keep=1)
    assert archive.exists()


def test_legacy_compression_is_lossless_and_scoped(tmp_path):
    from scripts.database_backups import archive_legacy

    root = tmp_path / "ops" / "deploy-backups"
    snapshot = root / "old-release" / "news.db"
    snapshot.parent.mkdir(parents=True)
    make_database(snapshot)
    original = snapshot.read_bytes()
    old = time.time() - 100 * 86400
    os.utime(snapshot, (old, old))
    result = archive_legacy(snapshot, root)
    assert not snapshot.exists()
    assert gzip.decompress(Path(result["archive"]).read_bytes()) == original
    assert Path(result["archive"]).stat().st_mode & 0o777 == 0o600
    assert Path(str(result["archive"]) + ".json").exists()
    assert set(snapshot.parent.iterdir()) == {Path(result["archive"]), Path(str(result["archive"]) + ".json")}


def test_concurrent_backup_fails_without_pruning(tmp_path):
    from scripts.database_backups import backup_database, locked

    source = tmp_path / "news.db"
    make_database(source)
    output = tmp_path / "database-daily"
    first = Path(backup_database(source, output)["archive"])
    with locked(output), pytest.raises(BlockingIOError):
        backup_database(source, output, keep=1)
    assert first.exists()


def test_changed_legacy_snapshot_is_not_removed(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    original_verify = backups.verify_archive

    def change_after_verification(archive):
        result = original_verify(archive)
        os.utime(source, None)
        return result

    monkeypatch.setattr(backups, "verify_archive", change_after_verification)
    with pytest.raises(ValueError, match="snapshot changed"):
        backups.archive_legacy(source, root)
    assert source.exists()
    assert not list(root.glob("old.db.gz*"))


def test_failed_compression_keeps_original_and_existing_archive(tmp_path):
    from scripts.database_backups import archive_legacy

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    archive = Path(str(source) + ".gz")
    archive.write_bytes(b"existing rollback")
    with pytest.raises(FileExistsError):
        archive_legacy(source, root)
    assert source.exists()
    assert archive.read_bytes() == b"existing rollback"


def test_non_object_manifest_does_not_block_retention(tmp_path):
    from scripts.database_backups import backup_database

    source = tmp_path / "news.db"
    make_database(source)
    output = tmp_path / "database-daily"
    first = Path(backup_database(source, output, keep=1)["archive"])
    unknown = output / "snapshot-v1-20000101T000000000000Z.db.gz"
    unknown.write_bytes(b"unknown")
    Path(str(unknown) + ".json").write_text("[]")
    backup_database(source, output, keep=1)
    assert not first.exists()
    assert unknown.exists()


def test_concurrent_wal_commit_cannot_bypass_legacy_guard(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.close()
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    original_verify = backups.verify_archive
    writers = []

    def commit_during_verification(archive):
        result = original_verify(archive)
        writer = sqlite3.connect(source, timeout=0.01)
        writers.append(writer)
        writer.execute("INSERT INTO articles VALUES (2, '/static/audio/new.mp3')")
        writer.commit()
        return result

    monkeypatch.setattr(backups, "verify_archive", commit_during_verification)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            backups.archive_legacy(source, root)
        assert source.exists()
    finally:
        for writer in writers:
            writer.close()


def test_new_sidecar_during_verification_preserves_original(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    original_verify = backups.verify_archive

    def add_sidecar(archive):
        result = original_verify(archive)
        Path(str(source) + "-journal").write_bytes(b"unexpected journal")
        return result

    monkeypatch.setattr(backups, "verify_archive", add_sidecar)
    with pytest.raises(ValueError, match="sidecar"):
        backups.archive_legacy(source, root)
    assert source.exists()
    assert not list(root.glob("old.db.gz*"))
    journal = root / "old.db-journal"
    assert journal.read_bytes() == b"unexpected journal"
    journal.unlink()  # Remove only the injected test fixture.
    monkeypatch.setattr(backups, "verify_archive", original_verify)
    result = backups.archive_legacy(source, root)
    assert original_verify(result["archive"])["tables"] == {"articles": 1}


def test_legacy_manifest_collision_preserves_foreign_file(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    manifest = root / "old.db.gz.json"
    link = os.link

    def collide(src, dst):
        if dst == manifest:
            manifest.write_bytes(b"other job")
        link(src, dst)

    monkeypatch.setattr(os, "link", collide)
    with pytest.raises(FileExistsError):
        backups.archive_legacy(source, root)
    assert source.exists()
    assert not (root / "old.db.gz").exists()
    assert manifest.read_bytes() == b"other job"


@pytest.mark.parametrize("change", ["source", "sidecar", "archive"])
def test_legacy_change_during_publication_keeps_original(tmp_path, monkeypatch, change):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    archive = root / "old.db.gz"
    sync = backups.sync_directory

    def change_during_sync(path):
        if path == root and (root / "old.db.gz.json").exists():
            if change == "source":
                os.utime(source, None)
            elif change == "sidecar":
                (root / "old.db-journal").touch()
            else:
                archive.unlink()
                archive.write_bytes(b"other job")
        sync(path)

    monkeypatch.setattr(backups, "sync_directory", change_during_sync)
    with pytest.raises(ValueError, match="changed"):
        backups.archive_legacy(source, root)
    assert source.exists()
    assert not (root / "old.db.gz.json").exists()
    if change == "archive":
        assert archive.read_bytes() == b"other job"
    else:
        assert not archive.exists()


def test_legacy_unlink_failure_is_retryable(tmp_path, monkeypatch):
    import scripts.database_backups as backups

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    unlink = Path.unlink

    def refuse(path, *args, **kwargs):
        if path == source:
            raise PermissionError("test refusal")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        with pytest.raises(PermissionError, match="test refusal"):
            backups.archive_legacy(source, root)
    assert source.exists()
    assert not list(root.glob("old.db.gz*"))
    assert backups.archive_legacy(source, root)["tables"] == {"articles": 1}


@pytest.fixture
def cold_wal_snapshot(tmp_path):
    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    return source


@pytest.mark.parametrize("failure", ["sync", "close", "foreign_wal", "new_wal", "staging_cleanup"])
def test_legacy_after_removal_warns_without_losing_archive(
    cold_wal_snapshot, failure, monkeypatch, capsys
):
    import scripts.database_backups as backups

    source = cold_wal_snapshot
    root = source.parent
    if failure == "new_wal":
        with closing(sqlite3.connect(source)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
        old = time.time() - 100 * 86400
        os.utime(source, (old, old))
    original = source.read_bytes()
    wal = root / "old.db-wal"
    sync = backups.sync_directory
    connect = sqlite3.connect
    cleanup = backups.tempfile.TemporaryDirectory.cleanup

    def fail_final_sync(path):
        if failure == "sync" and path == root and not source.exists():
            raise OSError("final sync failed")
        sync(path)

    class Guard(sqlite3.Connection):
        def close(self):
            super().close()
            if not source.exists():
                if failure == "close":
                    raise sqlite3.OperationalError("guard close failed")
                if failure in ("foreign_wal", "new_wal"):
                    wal.write_bytes(b"unexpected WAL")

    def connect_guard(path, **kwargs):
        if "?mode=rw" in path:
            kwargs["factory"] = Guard
        return connect(path, **kwargs)

    def fail_staging_cleanup(directory):
        cleanup(directory)
        if failure == "staging_cleanup" and Path(directory.name).name.startswith(".archive-"):
            raise OSError("staging cleanup failed")

    monkeypatch.setattr(backups, "sync_directory", fail_final_sync)
    monkeypatch.setattr(sqlite3, "connect", connect_guard)
    monkeypatch.setattr(backups.tempfile.TemporaryDirectory, "cleanup", fail_staging_cleanup)
    monkeypatch.setattr(sys, "argv", ["database_backups.py", "archive-legacy", str(source), str(root)])
    backups.main()
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["status"] == "archived_with_warnings"
    assert "do not retry" in output.err.lower()
    assert not source.exists()
    archive = Path(result["archive"])
    assert backups.verify_archive(archive)["database_sha256"] == result["database_sha256"]
    assert gzip.decompress(archive.read_bytes()) == original
    if failure in ("foreign_wal", "new_wal"):
        assert wal.read_bytes() == b"unexpected WAL"


def test_legacy_after_removal_never_reports_unverified_pair(cold_wal_snapshot, monkeypatch):
    import scripts.database_backups as backups

    source = cold_wal_snapshot
    archive = source.parent / "old.db.gz"
    sync = backups.sync_directory

    def damage_at_final_sync(path):
        if path == source.parent and not source.exists():
            archive.write_bytes(b"corrupt")
            raise OSError("final sync failed")
        sync(path)

    monkeypatch.setattr(backups, "sync_directory", damage_at_final_sync)
    with pytest.raises(RuntimeError, match="original removed.*do not retry"):
        backups.archive_legacy(source, source.parent)
    assert not source.exists()
    assert archive.exists() and Path(str(archive) + ".json").exists()


def test_idle_wal_snapshot_is_archived_without_changing_database_bytes(cold_wal_snapshot):
    from scripts.database_backups import archive_legacy

    source = cold_wal_snapshot
    root = source.parent
    original = source.read_bytes()
    result = archive_legacy(source, root)
    assert result["status"] == "archived"
    archive = Path(result["archive"])
    assert gzip.decompress(archive.read_bytes()) == original
    assert {p.name for p in root.iterdir()} == {
        ".backup.lock", "old.db.gz", "old.db.gz.json",
    }


@pytest.mark.parametrize("kind", ["recent", "audio", "rollback", "symlink", "sidecar", "hardlink"])
def test_legacy_compression_refuses_protected_or_unsafe_files(tmp_path, kind):
    from scripts.database_backups import archive_legacy

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    snapshot = root / "old.db"
    if kind == "audio":
        snapshot = tmp_path / "static" / "audio" / "used.db"
    elif kind == "rollback":
        snapshot = tmp_path / "backups" / "dependencies-20261109" / "news.db"
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    make_database(snapshot)
    old = time.time() - 100 * 86400
    if kind != "recent":
        os.utime(snapshot, (old, old))
    if kind == "symlink":
        target = root / "target"
        snapshot.rename(target)
        snapshot.symlink_to(target)
    if kind == "sidecar":
        Path(str(snapshot) + "-wal").touch()
    if kind == "hardlink":
        os.link(snapshot, root / "second.db")
    with pytest.raises(ValueError):
        archive_legacy(snapshot, root)
    assert snapshot.exists()
    assert not Path(str(snapshot) + ".gz").exists()
