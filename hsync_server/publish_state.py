# SPDX-License-Identifier: BSD-3-Clause
"""Recover a verified same-directory upload across the SQLite/rename boundary."""

from __future__ import annotations

import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path, PurePosixPath
from unicodedata import normalize
from uuid import uuid4

from hsync_common.hashing import compute_sha256
from hsync_common.models.file import invalidate_sha256_cache
from hsync_common.models.sqlstore import StateDb
from hsync_common.models.tombstone import tombstone_key
from hsync_common.path_validation import is_valid_bucket_name, resolve_within
from loguru import logger as log

from hsync_server.config import get_state_db_path
from hsync_server.hashes import set_sha256_hash
from hsync_server.store_registry import bucket_transaction, worker_state_db
from hsync_server.tombstones import forget_tombstone_store, get_tombstone_store, tombstone_lock
from hsync_server.versions import forget_version_store, get_version_store, version_lock

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_publish (
    bucket TEXT PRIMARY KEY, path TEXT NOT NULL, token TEXT NOT NULL,
    previous TEXT, identity TEXT NOT NULL, digest TEXT NOT NULL, version TEXT NOT NULL
) WITHOUT ROWID
"""
_STAGE = re.compile(r"\.hsync-publish-([0-9a-f]{32})\.part\.part\Z")
_finished: dict[tuple[Path, str], str] = {}
_HAS_TABLE = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_publish'"


def _file_id(item: os.stat_result) -> str:
    return f"{item.st_dev}:{item.st_ino}:{item.st_mode}:{item.st_size}:{item.st_mtime_ns}"


def _identity(path: Path) -> str | None:
    try:
        return _file_id(path.lstat())
    except FileNotFoundError:
        return None


def _staging_path(target: Path, token: str) -> Path:
    name = f".hsync-publish-{token}.part.part"
    if not _STAGE.fullmatch(name):
        raise OSError("Invalid staged publication name")
    return target.with_name(name)


def _row(db: StateDb, bucket: str) -> sqlite3.Row | None:
    return db.conn.execute("SELECT * FROM pending_publish WHERE bucket=?", (bucket,)).fetchone()


@contextmanager
def _reserve(db: StateDb) -> Iterator[None]:
    """Hold the inter-process write reservation for filesystem work without a commit."""
    with db._lock:
        db.begin_immediate()
        try:
            yield
        finally:
            db.rollback()


def _target(root: str, relpath: str, token: str) -> Path | None:
    resolved = resolve_within(root, relpath, resolve_final=False)
    if resolved is None or not Path(resolved).parent.is_dir():
        # A consumed receipt may outlive the directory that contained this
        # upload. Never follow a replacement directory symlink out of the
        # bucket. Look for a moved, still-unpublished stage only in this rare
        # case, before deciding that the old receipt is harmless.
        name = _staging_path(Path("destination"), token).name
        for directory, dirs, files in os.walk(root, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.isjunction(os.path.join(directory, d))]
            if name in files:
                raise OSError("Staging directory changed during publication recovery")
        return None
    # The upload directory is normalized by resolve_within. Its validated leaf
    # keeps the spelling supplied by the multipart upload, including NFD names.
    return Path(resolved).with_name(PurePosixPath(relpath).name)


def _promote(stage: Path, target: Path, previous: str | None, digest: str) -> None:
    if _identity(target) != previous:
        raise OSError("Destination changed during publication")
    os.replace(stage, target)
    invalidate_sha256_cache(str(target))
    set_sha256_hash(str(target), digest)


def _settle(db: StateDb, bucket: str, root: str, row: sqlite3.Row) -> None:
    """Only promote this receipt's inode, over its original destination generation."""
    target = _target(root, row["path"], row["token"])
    if target is None:
        return
    stage = _staging_path(target, row["token"])
    try:
        item = stage.lstat()
    except FileNotFoundError:
        # Success consumes the private name. A later delete or rename must stand.
        return
    if _file_id(item) != row["identity"] or not stat.S_ISREG(item.st_mode):
        raise OSError("Staging file identity changed during recovery")
    folder = db.ensure_bucket_id(bucket)
    key = tombstone_key(normalize("NFC", row["path"]))
    version = db.conn.execute(
        "SELECT base_hash, version_id FROM versions WHERE folder_id=? AND key=?",
        (folder, key),
    ).fetchone()
    marker = db.conn.execute(
        "SELECT 1 FROM tombstones WHERE folder_id=? AND key=?", (folder, key)
    ).fetchone()
    if version is None or tuple(version) != (row["digest"], row["version"]) or marker:
        stage.unlink(missing_ok=True)
        return
    if compute_sha256(str(stage)) != row["digest"]:
        raise OSError("Staging file checksum changed during recovery")
    _promote(stage, target, row["previous"], row["digest"])


def retry_pending_publish(bucket: str, root: str, *, startup: bool = False) -> None:
    """Settle an interrupted worker before an authorized request observes the bucket."""
    path = get_state_db_path(bucket)
    if not Path(path).is_file():
        return
    db = worker_state_db(path)
    with tombstone_lock(bucket), version_lock(bucket), db._lock:
        if not db.conn.execute(_HAS_TABLE).fetchone():
            return
        row = _row(db, bucket)
        if row is None or (not startup and _finished.get((db.db_path, bucket)) == row["token"]):
            return
        target = _target(root, row["path"], row["token"])
        if target is not None and _staging_path(target, row["token"]).exists():
            # All workers re-read the receipt under the same reservation before
            # consuming a stage. A completed rename only needs a read.
            with _reserve(db):
                row = _row(db, bucket)
                assert row is not None
                _settle(db, bucket, root, row)
        forget_version_store(bucket)
        forget_tombstone_store(bucket)
        _finished[(db.db_path, bucket)] = row["token"]


def publish_file(
    bucket: str,
    root: str,
    target_name: str,
    source_name: str,
    digest: str,
    vclock: dict[str, int],
    version_id: str | None,
    origin_cid: str | None,
    corrected_mtime: int,
) -> None:
    """Commit the version and a redo receipt before consuming the verified staging file."""
    target = Path(target_name).absolute()
    source = Path(source_name).absolute()
    bucket_dir = Path(root).absolute()
    try:
        rel = target.relative_to(bucket_dir).as_posix()
    except ValueError:
        # resolve_within returns a physical parent even when the configured
        # buckets directory itself is a symlink.
        rel = target.relative_to(bucket_dir.resolve()).as_posix()
    causal_path = normalize("NFC", rel)
    if source.parent != target.parent or source == target:
        raise OSError("Publication requires a same-directory staging file")
    token = uuid4().hex
    stage = _staging_path(target, token)
    with tombstone_lock(bucket), version_lock(bucket):
        versions = get_version_store(bucket)
        tombstones = get_tombstone_store(bucket)
        db = versions.database
        committed = False
        parked = False
        try:
            with bucket_transaction(db):
                db.conn.execute(_SCHEMA)
                previous = _row(db, bucket)
                if previous and _finished.get((db.db_path, bucket)) != previous["token"]:
                    _settle(db, bucket, root, previous)
                os.replace(source, stage)
                parked = True
                item = stage.lstat()
                if not stat.S_ISREG(item.st_mode):
                    raise OSError("Publication staging file is unavailable")
                identity = _file_id(item)
                staged = versions.stage_record(
                    causal_path, digest, vclock, version_id, origin_cid, corrected_mtime
                )
                entry = staged.get(causal_path)
                assert entry is not None and versions.folder_id is not None
                db.delete_tombstones(versions.folder_id, [tombstone_key(causal_path)])
                old = _identity(target)
                db.conn.execute(
                    "INSERT OR REPLACE INTO pending_publish VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (bucket, rel, token, old, identity, digest, entry["version_id"]),
                )
            committed = True
            with _reserve(db):
                current = _row(db, bucket)
                # A later upload settles this receipt before it replaces it.
                if current is not None and current["token"] == token:
                    if stage.exists():
                        _promote(stage, target, old, digest)
                    versions.adopt(staged)
                    tombstones.forget_committed(causal_path)
                    _finished[(db.db_path, bucket)] = token
                else:
                    forget_version_store(bucket)
                    forget_tombstone_store(bucket)
        finally:
            if parked and not committed:
                # A COMMIT can complete before its acknowledgement is lost.
                # Leave that receipt's inode for replay even if commit() raised.
                with _reserve(db):
                    current = _row(db, bucket) if db.conn.execute(_HAS_TABLE).fetchone() else None
                    if current is None or current["token"] != token:
                        stage.unlink(missing_ok=True)


def discard_orphan_stage(buckets_root: str, filename: str) -> None:
    """Reclaim a private inode left by a worker that died before its metadata commit."""
    stage = Path(filename)
    match = _STAGE.fullmatch(stage.name)
    if match is None:
        return
    relative = stage.relative_to(buckets_root)
    if len(relative.parts) < 2 or not is_valid_bucket_name(relative.parts[0]):
        return
    bucket = relative.parts[0]
    path = get_state_db_path(bucket)
    if not Path(path).is_file():
        return
    db = worker_state_db(path)
    with _reserve(db):
        row = _row(db, bucket) if db.conn.execute(_HAS_TABLE).fetchone() else None
        if row is None or row["token"] != match[1]:
            stage.unlink(missing_ok=True)


def recover_publications(buckets_root: str) -> None:
    """Replay receipts on startup; leave unopened bucket databases out of the cache."""
    root = Path(buckets_root)
    if not root.is_dir():
        return
    for directory in root.iterdir():
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or not is_valid_bucket_name(directory.name)
        ):
            continue
        path = Path(get_state_db_path(directory.name))
        if not path.is_file():
            continue
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
                if not reader.execute(_HAS_TABLE).fetchone():
                    continue
                row = reader.execute(
                    "SELECT path, token FROM pending_publish WHERE bucket=?", (directory.name,)
                ).fetchone()
                if row is None:
                    continue
                target = _target(str(directory), row[0], row[1])
                if target is None or not _staging_path(target, row[1]).exists():
                    continue
            retry_pending_publish(directory.name, str(directory), startup=True)
        except (OSError, sqlite3.Error):
            log.exception(f"Could not recover publication in bucket {directory.name}")
