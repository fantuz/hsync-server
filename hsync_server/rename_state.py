# SPDX-License-Identifier: BSD-3-Clause
"""Recover the boundary between a filesystem rename and its SQLite bookkeeping."""

import sqlite3
from contextlib import closing
from os import lstat, replace
from pathlib import Path

from hsync_common.models.file import invalidate_sha256_cache
from hsync_common.models.sqlstore import StateDb
from hsync_common.path_validation import is_valid_bucket_name
from loguru import logger as log

from hsync_server.api.utils import resolve_within_bucket
from hsync_server.config import get_state_db_path
from hsync_server.store_registry import bucket_transaction, worker_state_db
from hsync_server.tombstones import (
    clear_deletion,
    clear_deletion_tree,
    get_tombstone_store,
    record_deletion_tree,
    record_path_deletion,
    tombstone_lock,
)
from hsync_server.versions import get_version_store, move_version, move_version_prefix, version_lock

_pending: set[str] = set()


def _file_id(path: str) -> str:
    st = lstat(path)
    return f"{st.st_dev}:{st.st_ino}"


def _matches(path: str, identity: str) -> bool:
    try:
        return _file_id(path) == identity
    except FileNotFoundError:
        return False


def _settle(db: StateDb, root: str, bucket: str) -> None:
    row = db.conn.execute("SELECT * FROM pending_rename WHERE bucket=?", (bucket,)).fetchone()
    if row is None:
        return
    src = resolve_within_bucket(bucket, row["src"], resolve_final=False)
    dst = resolve_within_bucket(bucket, row["dst"], resolve_final=False)
    if src is None or dst is None:
        raise OSError("Cannot recover rename outside its bucket")
    if _matches(src, row["identity"]):
        if _matches(dst, row["identity"]):
            raise OSError("Both endpoints match the pending rename")
        # No move took place. The original markers and versions are still intact.
        with bucket_transaction(db):
            db.conn.execute("DELETE FROM pending_rename WHERE bucket=?", (bucket,))
        return
    if not _matches(dst, row["identity"]):
        raise OSError("Cannot identify either endpoint of the pending rename")

    with tombstone_lock(bucket), version_lock(bucket):
        try:
            with bucket_transaction(db):
                if Path(dst).is_dir():
                    record_deletion_tree(bucket, root, dst, cid=row["cid"], moved_from=src)
                    move_version_prefix(bucket, root, src, dst)
                    clear_deletion_tree(bucket, root, dst)
                else:
                    record_path_deletion(bucket, root, src, sha256sum=row["digest"], cid=row["cid"])
                    move_version(bucket, root, src, dst)
                    clear_deletion(bucket, root, dst)
                db.conn.execute("DELETE FROM pending_rename WHERE bucket=?", (bucket,))
        except Exception:
            # Nested store saves also mutate their process-local mirrors.
            get_tombstone_store(bucket).load()
            get_version_store(bucket).load()
            raise
    invalidate_sha256_cache(src)
    invalidate_sha256_cache(dst)


def retry_pending_rename(bucket: str, root: str) -> None:
    if bucket in _pending:
        _settle(worker_state_db(get_state_db_path(bucket)), str(Path(root).resolve()), bucket)
        _pending.discard(bucket)


def _reserve(
    db: StateDb, bucket: str, root: str, src: str, dst: str, cid: str, digest: str | None
) -> None:
    """Journal the intended move, or raise ``OSError`` when it cannot be reserved.

    ``sqlite3`` failures are translated to ``OSError`` so the rename endpoint
    reports them exactly like any other filesystem refusal. A taken slot is
    never settled from here: the row may belong to a rename still in flight in
    another worker, and settling it would race that move.
    """
    try:
        with bucket_transaction(db):
            db.conn.execute(
                "CREATE TABLE IF NOT EXISTS pending_rename (bucket TEXT PRIMARY KEY, src TEXT, dst TEXT, "
                "identity TEXT, cid TEXT, digest TEXT)"
            )
            db.conn.execute(
                "INSERT INTO pending_rename VALUES (?, ?, ?, ?, ?, ?)",
                (
                    bucket,
                    str(Path(src).relative_to(root)),
                    str(Path(dst).relative_to(root)),
                    _file_id(src),
                    cid,
                    digest,
                ),
            )
    except sqlite3.IntegrityError as exc:
        # The single per-bucket journal slot is taken: a concurrent rename in
        # another worker owns it, or a crashed worker left it behind (settled
        # when that worker restarts). The caller may retry.
        raise OSError("A rename is already pending for this bucket") from exc
    except sqlite3.Error as exc:
        raise OSError(f"Could not journal the rename: {exc}") from exc


def move_and_record(
    bucket: str, root: str, src: str, dst: str, cid: str, digest: str | None
) -> None:
    db = worker_state_db(get_state_db_path(bucket))
    root = str(Path(root).resolve())
    retry_pending_rename(bucket, root)
    _reserve(db, bucket, root, src, dst, cid, digest)
    _pending.add(bucket)
    try:
        replace(src, dst)
    finally:
        retry_pending_rename(bucket, root)


def recover_pending_renames(buckets_root: str) -> None:
    """Finish interrupted moves before the REST API serves listings or tombstones."""
    root = Path(buckets_root)
    if not root.is_dir():
        return
    for directory in root.iterdir():
        if (
            not is_valid_bucket_name(directory.name)
            or not directory.is_dir()
            or directory.is_symlink()
        ):
            continue
        path = get_state_db_path(directory.name)
        if not Path(path).is_file():
            continue
        try:
            # A startup scan must not pin a live SQLite connection for every
            # bucket.
            with closing(
                sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
            ) as reader:
                if not reader.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_rename'"
                ).fetchone():
                    continue
                if not reader.execute(
                    "SELECT 1 FROM pending_rename WHERE bucket=?", (directory.name,)
                ).fetchone():
                    continue
        except sqlite3.Error as exc:
            # Another worker settling its own row holds the write lock, or the
            # file is briefly unreadable. Recovery must never keep a worker from
            # starting; the row's owner settles it.
            log.warning(f"Cannot inspect the rename journal of {directory.name}: {exc}")
            continue
        _pending.add(directory.name)
        retry_pending_rename(directory.name, str(directory))
