"""Back up the database and the /data volume to the object store.

One run writes three objects under ``daily/<YYYY-MM-DD>/`` (and, on Sundays,
the same three under ``weekly/<YYYY-MM-DD>/``):

* ``fossilrepo-db.dump``: ``pg_dump --format=custom`` of the database.
* ``fossilrepo-data.tar.gz``: the app's directories on the data volume. Each
  ``.fossil`` file is a copy taken with SQLite's online backup API, so it is
  consistent even while Fossil writes to the repository.
* ``SHA256SUMS``: checksums of the two files, for ``sha256sum -c``.

The bucket's lifecycle rules decide how long backups are kept. The Celery beat
entry ``core-backup`` runs this daily when ``BUCKET_NAME`` is set;
``python manage.py backup`` runs it by hand. Restore steps are in astrolift.toml.
"""

import fcntl
import hashlib
import logging
import os
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from django.conf import settings
from django.db import connections

logger = logging.getLogger(__name__)

# The data volume and the directories entrypoint.astrolift.sh creates on it.
DATA_DIR = Path("/data")
DATA_DIRS = ("repos", "media", "git-mirrors", "ssh-keys", "trash")
# SQLite's transient files. A stale journal restored next to a consistent copy
# would be rolled back into it, so they are never archived.
SQLITE_TRANSIENT_SUFFIXES = ("-journal", "-wal", "-shm")
DUMP_NAME = "fossilrepo-db.dump"
ARCHIVE_NAME = "fossilrepo-data.tar.gz"
SUMS_NAME = "SHA256SUMS"


class BackupError(Exception):
    pass


def dump_database(dest: Path, alias: str = "default") -> None:
    """Write a custom-format pg_dump of the database to ``dest``."""
    db = connections[alias].settings_dict
    cmd = [
        "pg_dump",
        "--format=custom",
        "--no-password",
        "--lock-wait-timeout=120000",
        f"--file={dest}",
        f"--host={db['HOST']}",
        f"--port={db['PORT']}",
        f"--username={db['USER']}",
        f"--dbname={db['NAME']}",
    ]
    env = {**os.environ, "PGPASSWORD": db["PASSWORD"] or ""}
    result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if result.returncode != 0:
        raise BackupError(f"pg_dump failed ({result.returncode}): {result.stderr.strip()}")


def sqlite_snapshot(src: Path, dest: Path) -> None:
    """Copy a SQLite database with the online backup API (one consistent step)."""
    source = sqlite3.connect(f"file:{src}?mode=rw", uri=True, timeout=60)
    try:
        target = sqlite3.connect(dest)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def archive_data(data_dir: Path, dest: Path, scratch: Path) -> int:
    """Write the app's data directories to a gzip tarball; return the file count."""
    files = 0
    with tarfile.open(dest, "w:gz", compresslevel=1) as tar:
        for top in DATA_DIRS:
            root = data_dir / top
            if not root.is_dir():
                continue
            for current, dirnames, filenames in os.walk(root):
                dirnames.sort()
                current_path = Path(current)
                tar.add(current_path, arcname=str(current_path.relative_to(data_dir)), recursive=False)
                for name in sorted(filenames):
                    path = current_path / name
                    arcname = str(path.relative_to(data_dir))
                    mode = path.lstat().st_mode
                    if name.endswith(SQLITE_TRANSIENT_SUFFIXES) or not (stat.S_ISREG(mode) or stat.S_ISLNK(mode)):
                        continue
                    if name.endswith(".fossil") and stat.S_ISREG(mode):
                        copy = scratch / "snapshot.fossil"
                        copy.unlink(missing_ok=True)
                        sqlite_snapshot(path, copy)
                        info = tar.gettarinfo(str(path), arcname=arcname)
                        info.size = copy.stat().st_size
                        with copy.open("rb") as fh:
                            tar.addfile(info, fh)
                        copy.unlink()
                    else:
                        tar.add(path, arcname=arcname, recursive=False)
                    files += 1
    return files


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _s3_client():
    import boto3

    return boto3.client("s3", region_name=settings.BACKUP_BUCKET_REGION or None)


def run_backup(*, now: datetime | None = None, s3=None, data_dir: Path | None = None) -> dict:
    """Dump, archive and upload one backup set. Returns a summary."""
    bucket = settings.BACKUP_BUCKET
    if not bucket:
        raise BackupError("BUCKET_NAME is not set, so there is nowhere to write the backup")
    now = now or datetime.now(UTC)
    data_dir = Path(data_dir or DATA_DIR)
    prefix = settings.BACKUP_BUCKET_PREFIX.strip("/")
    prefix = f"{prefix}/" if prefix else ""
    day = now.strftime("%Y-%m-%d")
    folders = [f"{prefix}daily/{day}/"]
    if now.weekday() == 6:
        folders.append(f"{prefix}weekly/{day}/")

    # The lock is released when the file is closed.
    with open(Path(tempfile.gettempdir()) / "fossilrepo-backup.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("another backup is already running") from None
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="fossilrepo-backup-") as tmp:
            tmp_path = Path(tmp)
            dump = tmp_path / DUMP_NAME
            archive = tmp_path / ARCHIVE_NAME
            dump_database(dump)
            data_files = archive_data(data_dir, archive, tmp_path)
            sums = tmp_path / SUMS_NAME
            sums.write_text("".join(f"{sha256_file(p)}  {p.name}\n" for p in (dump, archive)))

            s3 = s3 or _s3_client()
            keys = []
            for folder in folders:
                for path in (dump, archive, sums):
                    key = folder + path.name
                    s3.upload_file(str(path), bucket, key)
                    keys.append(key)
            summary = {
                "bucket": bucket,
                "keys": keys,
                "database_bytes": dump.stat().st_size,
                "data_bytes": archive.stat().st_size,
                "data_files": data_files,
                "seconds": round(time.monotonic() - started, 1),
            }
    logger.info("backup uploaded: %s", summary)
    return summary
