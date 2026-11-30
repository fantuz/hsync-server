# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""
Per-bucket version store for HSYNC Server.

Wraps :class:`hsync_common.models.version.SyncStateStore` with one persisted
store per bucket, backed by the installation ``state DB`` and keyed by a
folder UUID in the ``buckets`` table (ADR-0025). No marker is written into
served bucket directories. The server records the causal version of every
file it accepts on upload, so its listings and events can advertise version
metadata and its upload arbitration can compare incoming versions causally
(ADR-0022).

The connection is opened lazily on first request (never at import) so a
uvicorn multi-worker fork does not inherit a parent's SQLite handle. A
per-bucket :class:`threading.RLock` serializes mutations.

The server is not an author of content, but out-of-band edits on its disk
(third-party writes to the bucket directory) are detected at arbitration time
(disk hash ≠ stored base_hash) and self-recorded with a **reserved server node
cid** — a stable 21-char id minted once and persisted next to the DB.
"""

from __future__ import annotations

import threading
from os import walk
from os.path import relpath
from pathlib import Path

from hsync_common.ids import is_valid_cid
from hsync_common.models.sqlstore import StateDb
from hsync_common.models.version import FileVersion, SyncStateStore, VersionInfo, relpath_in_bucket

from hsync_server.config import get_state_dir
from hsync_server.constants import mint_alnum_id
from hsync_server.store_registry import PerBucketStores, bucket_state_identity, bucket_transaction

__all__ = [
    "clear_version",
    "get_server_cid",
    "get_version_store",
    "move_version",
    "move_version_prefix",
    "record_version",
    "reset_cache",
    "server_version_info",
    "server_version_info_for_relpath",
    "version_lock",
]


class BucketVersionStore(SyncStateStore):
    def stage_record(
        self,
        relpath: str,
        base_hash: str,
        vclock: dict[str, int] | None,
        version_id: str | None,
        origin_cid: str | None,
        corrected_mtime: int = 0,
    ) -> SyncStateStore:
        """Write one row on the caller's reserved transaction without altering the live cache."""
        staged = SyncStateStore(self.db_path, self.folder_id, canonical_path=self.canonical_path)
        staged._db = self.database
        staged.record(
            relpath,
            base_hash=base_hash,
            vclock=vclock,
            version_id=version_id,
            origin_cid=origin_cid,
            corrected_mtime=corrected_mtime,
        )
        staged.save()
        return staged

    def adopt(self, staged: SyncStateStore) -> None:
        """Expose committed entries and supersede any failed clear for those paths."""
        self._data.update(staged._data)
        self._deleted_keys.difference_update(staged._data)
        self._dirty_keys.difference_update(staged._data)
        self._dirty = bool(self._deleted_keys or self._dirty_keys)

    @property
    def database(self) -> StateDb:
        db = self._backend()
        assert db is not None
        return db

    def record_committed(
        self,
        relpath: str,
        base_hash: str,
        vclock: dict[str, int] | None,
        version_id: str | None,
        origin_cid: str | None,
        corrected_mtime: int = 0,
    ) -> None:
        with bucket_transaction(self.database):
            staged = self.stage_record(
                relpath, base_hash, vclock, version_id, origin_cid, corrected_mtime
            )
        self.adopt(staged)


# Fork-safe, thread-safe per-bucket registry (shared scaffolding with
# ``tombstones.py``; see ``store_registry.PerBucketStores``).
_registry: PerBucketStores[BucketVersionStore] = PerBucketStores()
version_lock = _registry.lock
forget_version_store = _registry.forget

_SERVER_CID_FILENAME = ".hsyncnodeid"

# Memoized server node cid: minted once and persisted, so it is cached after the
# first read instead of re-reading the sidecar file on every upload arbitration
# (get_server_cid runs on the per-upload hot path). Invalidated by reset_cache().
_server_cid: str | None = None
_server_cid_lock = threading.Lock()


def get_version_store(bucket: str) -> BucketVersionStore:
    """Return the cached store for a bucket, loading it on first use."""

    def _build() -> BucketVersionStore:
        db_path, folder_id = bucket_state_identity(bucket)
        store = BucketVersionStore(
            db_path=db_path,
            folder_id=folder_id,
            canonical_path=f"bucket:{bucket}",
        )
        store.load()
        return store

    return _registry.get_or_create(bucket, _build)


def record_version(
    bucket: str,
    bucket_dir: str,
    abs_path: str,
    base_hash: str,
    vclock: dict[str, int] | None = None,
    version_id: str | None = None,
    origin_cid: str | None = None,
    corrected_mtime: int = 0,
) -> None:
    """Record (overwrite) the version for an absolute path and persist the store.

    ``corrected_mtime`` is the ADR-0023 offset-corrected modification time of
    the content; 0 ⇒ unknown and is stored verbatim (the hash fallback applies
    on comparison).
    """
    relpath = relpath_in_bucket(abs_path, bucket_dir)
    if not relpath:
        return
    with _registry.lock(bucket):
        store = get_version_store(bucket)
        store.record_committed(
            relpath,
            base_hash=base_hash,
            vclock=vclock,
            version_id=version_id,
            origin_cid=origin_cid,
            corrected_mtime=corrected_mtime,
        )


def clear_version(bucket: str, bucket_dir: str, abs_path: str) -> None:
    """Drop the version entry for a path (e.g. on deletion) and persist."""
    relpath = relpath_in_bucket(abs_path, bucket_dir)
    if not relpath:
        return
    with _registry.lock(bucket):
        store = get_version_store(bucket)
        if store.clear(relpath):
            store.save()


def _carry_entry(store: SyncStateStore, dst_rel: str, entry: FileVersion) -> None:
    """Re-record a stored entry at a new relative path, carried over unchanged.

    Single definition of the field mapping shared by :func:`move_version` and
    :func:`move_version_prefix`: a rename is not a content edit, so the hash,
    clock and identity are preserved (no tick).
    """
    store.record(
        dst_rel,
        base_hash=entry["base_hash"],
        vclock=entry["vclock"],
        version_id=entry["version_id"],
        origin_cid=entry["origin_cid"],
        timestamp=entry["ts"],
        corrected_mtime=entry.get("corrected_mtime", 0),
    )


def move_version(bucket: str, bucket_dir: str, src_abs: str, dst_abs: str) -> None:
    """Move the version entry from src to dst (rename) and persist.

    A rename is not a content edit: the hash and clock are carried over
    unchanged (no tick).
    """
    src_rel = relpath_in_bucket(src_abs, bucket_dir)
    dst_rel = relpath_in_bucket(dst_abs, bucket_dir)
    if not src_rel or not dst_rel:
        return
    with _registry.lock(bucket):
        store = get_version_store(bucket)
        entry = store.get(src_rel)
        if entry is None:
            return
        store.clear(src_rel)
        _carry_entry(store, dst_rel, entry)
        store.save()


def move_version_prefix(bucket: str, bucket_dir: str, src_abs_dir: str, dst_abs_dir: str) -> None:
    """Move the version entries of every file under a renamed directory.

    The store is keyed by ``sha256(relpath)`` (privacy), so a prefix remap
    cannot be derived from the stored keys; the destination tree is walked
    instead (the source no longer exists after the rename) and each file's
    entry is carried over with the same semantics as :func:`move_version`.
    Entries whose destination file no longer exists are left at the old prefix
    (they are stale and pruned like any unrecorded path).
    """
    moves: list[tuple[str, str]] = []
    for root, _dirs, files in walk(dst_abs_dir):
        for name in files:
            dst_abs = str(Path(root) / name)
            src_abs = str(Path(src_abs_dir) / relpath(dst_abs, dst_abs_dir))
            src_rel = relpath_in_bucket(src_abs, bucket_dir)
            dst_rel = relpath_in_bucket(dst_abs, bucket_dir)
            if src_rel and dst_rel:
                moves.append((src_rel, dst_rel))
    if not moves:
        return
    with _registry.lock(bucket):
        store = get_version_store(bucket)
        carried: list[tuple[str, FileVersion]] = []
        for src_rel, dst_rel in moves:
            entry = store.get(src_rel)
            if entry is None:
                continue
            store.clear(src_rel)
            carried.append((dst_rel, entry))
        for dst_rel, entry in carried:
            _carry_entry(store, dst_rel, entry)
        if carried:
            store.save()


def server_version_info(bucket: str, bucket_dir: str, abs_path: str):
    """Return the :class:`VersionInfo` for a path, or None if unrecorded."""
    relpath = relpath_in_bucket(abs_path, bucket_dir)
    if not relpath:
        return None
    return server_version_info_for_relpath(bucket, relpath)


def listing_version_source(bucket: str) -> tuple[SyncStateStore, threading.RLock]:
    """Return the cached store and its lock for one whole listing pass.

    Consumer: ``api/files/list.py`` (a listing joins the version of every
    entry). Calling ``get_version_store`` per entry paid a registry lookup and
    an ``os.getpid`` fork check per file; the listing fetches both once and only
    takes the lock around each read.
    """
    return get_version_store(bucket), _registry.lock(bucket)


def version_info_from_entry(entry: FileVersion | None) -> VersionInfo | None:
    """Build the wire ``VersionInfo`` from a store entry, or ``None`` (pure)."""
    if entry is None:
        return None
    return VersionInfo(
        vclock=entry["vclock"],
        version_id=entry["version_id"],
        origin_cid=entry["origin_cid"],
        ts=entry["ts"],
        corrected_mtime=entry.get("corrected_mtime", 0),
    )


def server_version_info_for_relpath(bucket: str, relpath: str) -> VersionInfo | None:
    """Return the :class:`VersionInfo` for an already-resolved relative path.

    Listings already resolve each entry's bucket-relative path (to emit the
    wire ``filepath``), so the JOIN must not recompute it: this variant skips a
    second component split per entry on the per-listing hot path.
    """
    if not relpath:
        return None
    store, lock = listing_version_source(bucket)
    with lock:
        entry = store.get(relpath)
    return version_info_from_entry(entry)


def get_server_cid() -> str:
    """Return the server's reserved node cid, minting and persisting it once.

    The cid is a 21-char alphanumeric string (``is_valid_cid``-compliant) used
    solely as the author of out-of-band edits detected at arbitration time.
    Persisted next to ``state DB`` (outside any served bucket).

    The value is memoized in-process after the first read: it is minted once
    and never changes, so the per-upload arbitration path must not re-read the
    sidecar file (and re-validate it) on every call.
    """
    global _server_cid
    if _server_cid is not None:
        return _server_cid
    with _server_cid_lock:
        if _server_cid is not None:
            return _server_cid
        cid_path = Path(get_state_dir()) / _SERVER_CID_FILENAME
        if cid_path.exists():
            cid = cid_path.read_text(encoding="utf-8").strip()
            if is_valid_cid(cid):
                _server_cid = cid
                return cid
        cid = mint_alnum_id()
        cid_path.parent.mkdir(parents=True, exist_ok=True)
        cid_path.write_text(cid, encoding="utf-8")
        _server_cid = cid
        return cid


def reset_cache() -> None:
    """Clear the in-memory store cache (primarily for tests)."""
    global _server_cid
    _registry.clear()
    _server_cid = None
