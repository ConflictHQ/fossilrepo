import fcntl
import hashlib
import io
import sqlite3
import subprocess
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command

from core.backup import BackupError, archive_data, dump_database, run_backup

WEDNESDAY = datetime(2026, 12, 2, 3, 17, tzinfo=UTC)
SUNDAY = datetime(2026, 12, 6, 3, 17, tzinfo=UTC)


class FakeS3:
    """Records what would have been uploaded, keyed by object key."""

    def __init__(self):
        self.objects = {}

    def upload_file(self, filename, bucket, key):
        self.objects[key] = (bucket, Path(filename).read_bytes())


def make_repo(path: Path, rows: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("create table blob (n integer)")
    db.executemany("insert into blob values (?)", [(i,) for i in range(rows)])
    db.commit()
    db.close()
    path.chmod(0o600)


def rows_in(fossil_bytes: bytes, tmp_path: Path) -> int:
    copy = tmp_path / "restored.fossil"
    copy.write_bytes(fossil_bytes)
    db = sqlite3.connect(copy)
    try:
        return db.execute("select count(*) from blob").fetchone()[0]
    finally:
        db.close()


@pytest.fixture
def data_dir(tmp_path):
    root = tmp_path / "data"
    make_repo(root / "repos" / "alpha.fossil", rows=3)
    make_repo(root / "repos" / "repos" / "beta.fossil", rows=1)
    (root / "repos" / "notes.fossil.bak").write_bytes(b"not a database")
    (root / "media" / "release").mkdir(parents=True)
    (root / "media" / "release" / "asset.bin").write_bytes(b"\x00asset")
    (root / "git-mirrors").mkdir()
    (root / "lost+found").mkdir()
    (root / "lost+found" / "stray").write_bytes(b"x")
    (root / ".restore").mkdir()
    (root / ".restore" / "old.dump").write_bytes(b"x")
    return root


class TestArchiveData:
    def test_archives_app_dirs_with_consistent_fossil_copies(self, data_dir, tmp_path):
        # A writer holds an open transaction: its rows are not committed and
        # SQLite has a hot journal next to the repository while we archive.
        writer = sqlite3.connect(data_dir / "repos" / "alpha.fossil", isolation_level=None)
        writer.execute("begin immediate")
        writer.execute("insert into blob values (99)")
        assert (data_dir / "repos" / "alpha.fossil-journal").exists()
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        try:
            count = archive_data(data_dir, tmp_path / "data.tar.gz", scratch)
        finally:
            writer.execute("rollback")
            writer.close()

        with tarfile.open(tmp_path / "data.tar.gz") as tar:
            names = set(tar.getnames())
            assert names == {
                "repos",
                "repos/alpha.fossil",
                "repos/notes.fossil.bak",
                "repos/repos",
                "repos/repos/beta.fossil",
                "media",
                "media/release",
                "media/release/asset.bin",
                "git-mirrors",
            }
            assert count == 4
            alpha = tar.getmember("repos/alpha.fossil")
            assert alpha.mode == 0o600
            assert rows_in(tar.extractfile(alpha).read(), tmp_path) == 3
            assert rows_in(tar.extractfile("repos/repos/beta.fossil").read(), tmp_path) == 1
            assert tar.extractfile("repos/notes.fossil.bak").read() == b"not a database"
            assert tar.extractfile("media/release/asset.bin").read() == b"\x00asset"
        assert list(scratch.iterdir()) == []

    def test_missing_dirs_are_skipped(self, tmp_path):
        make_repo(tmp_path / "data" / "repos" / "only.fossil", rows=2)
        count = archive_data(tmp_path / "data", tmp_path / "data.tar.gz", tmp_path)
        with tarfile.open(tmp_path / "data.tar.gz") as tar:
            assert tar.getnames() == ["repos", "repos/only.fossil"]
        assert count == 1


@pytest.mark.django_db
class TestDumpDatabase:
    def test_writes_a_custom_format_dump_of_the_schema(self, tmp_path):
        dump = tmp_path / "db.dump"
        dump_database(dump)
        assert dump.read_bytes()[:5] == b"PGDMP"
        listing = subprocess.run(["pg_restore", "--list", str(dump)], capture_output=True, text=True, check=True).stdout
        assert "TABLE public auth_user " in listing
        assert "TABLE public fossil_fossilrepository " in listing

    def test_failure_raises_with_pg_dump_message(self, tmp_path):
        from django.db import connections

        db = connections["default"].settings_dict
        original = db["NAME"]
        db["NAME"] = "no_such_database_for_backup_test"
        try:
            with pytest.raises(BackupError, match="no_such_database_for_backup_test"):
                dump_database(tmp_path / "db.dump")
        finally:
            db["NAME"] = original


@pytest.mark.django_db
class TestRunBackup:
    def test_uploads_daily_set_with_matching_checksums(self, data_dir, settings):
        settings.BACKUP_BUCKET = "fossilrepo-backups"
        settings.BACKUP_BUCKET_PREFIX = ""
        s3 = FakeS3()

        summary = run_backup(now=WEDNESDAY, s3=s3, data_dir=data_dir)

        folder = "daily/2026-12-02/"
        expected = [folder + name for name in ("fossilrepo-db.dump", "fossilrepo-data.tar.gz", "SHA256SUMS")]
        assert summary["keys"] == expected
        assert sorted(s3.objects) == sorted(expected)
        assert {bucket for bucket, _ in s3.objects.values()} == {"fossilrepo-backups"}
        sums = s3.objects[folder + "SHA256SUMS"][1].decode()
        assert sums == "".join(
            f"{hashlib.sha256(s3.objects[folder + name][1]).hexdigest()}  {name}\n"
            for name in ("fossilrepo-db.dump", "fossilrepo-data.tar.gz")
        )
        with tarfile.open(fileobj=io.BytesIO(s3.objects[folder + "fossilrepo-data.tar.gz"][1])) as tar:
            assert "repos/alpha.fossil" in tar.getnames()
        assert summary["data_files"] == 4
        assert summary["database_bytes"] == len(s3.objects[folder + "fossilrepo-db.dump"][1])

    def test_sunday_also_writes_weekly_set_under_prefix(self, data_dir, settings):
        settings.BACKUP_BUCKET = "fossilrepo-backups"
        settings.BACKUP_BUCKET_PREFIX = "/fossilrepo/"
        s3 = FakeS3()

        run_backup(now=SUNDAY, s3=s3, data_dir=data_dir)

        assert sorted(s3.objects) == sorted(
            f"fossilrepo/{kind}/2026-12-06/{name}"
            for kind in ("daily", "weekly")
            for name in ("fossilrepo-db.dump", "fossilrepo-data.tar.gz", "SHA256SUMS")
        )

    def test_refuses_without_a_bucket(self, settings):
        settings.BACKUP_BUCKET = ""
        s3 = FakeS3()
        with pytest.raises(BackupError, match="BUCKET_NAME"):
            run_backup(s3=s3)
        with pytest.raises(CommandError, match="BUCKET_NAME"):
            call_command("backup")
        assert s3.objects == {}

    def test_refuses_while_another_backup_runs(self, data_dir, settings, tmp_path, monkeypatch):
        settings.BACKUP_BUCKET = "fossilrepo-backups"
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        s3 = FakeS3()
        with open(tmp_path / "fossilrepo-backup.lock", "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(BackupError, match="already running"):
                run_backup(now=WEDNESDAY, s3=s3, data_dir=data_dir)
        assert s3.objects == {}
        run_backup(now=WEDNESDAY, s3=s3, data_dir=data_dir)
        assert len(s3.objects) == 3
