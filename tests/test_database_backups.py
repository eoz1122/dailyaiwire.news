"""Backups must restore cleanly without touching live media or rollback trees."""

import gzip
import os
import sqlite3
import time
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


def test_idle_wal_snapshot_is_archived_without_changing_database_bytes(tmp_path):
    from scripts.database_backups import archive_legacy

    root = tmp_path / "ops" / "deploy-backups"
    root.mkdir(parents=True)
    source = root / "old.db"
    make_database(source)
    connection = sqlite3.connect(source)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.close()
    original = source.read_bytes()
    old = time.time() - 100 * 86400
    os.utime(source, (old, old))
    archive = Path(archive_legacy(source, root)["archive"])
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
