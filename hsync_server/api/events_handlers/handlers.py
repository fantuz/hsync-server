# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""
WebSocket event handlers for HSYNC Server.

This module provides handler functions for different event types:
- handle_added_event: Create new files/directories
- handle_modified_event: Update existing files/directories
- handle_deleted_event: Remove files/directories
- handle_renamed_event: Rename/move files or directories
- handle_symlink_event: Create or update symbolic links
"""

from os import remove, rename, unlink
from os import symlink as os_symlink
from pathlib import Path
from shutil import rmtree
from typing import Any

from hsync_common.deletions import begin_tree_delete, covered_by_tree_delete, end_tree_delete
from hsync_common.models.dir import Dir
from hsync_common.models.event import Event, EventName
from hsync_common.models.file import File
from hsync_common.models.symlink import Symlink
from hsync_common.path_validation import is_safe_symlink_target
from loguru import logger as log

from hsync_server.api.events_handlers.validation import (
    is_path_within_bucket,
)
from hsync_server.api.file_utils import (
    cleanup_empty_dir,
    ensure_sentinel_in_dir,
    is_sentinel_file,
)
from hsync_server.api.utils import set_directory_permissions
from hsync_server.constants import ActionLabel
from hsync_server.hashes import del_sha256_hash
from hsync_server.tombstones import (
    clear_deletion,
    clear_deletion_tree,
    record_deletion_tree,
    record_path_deletion,
)
from hsync_server.versions import clear_version, move_version, move_version_prefix

# ---------------------------------------------------------------------------
# Shared validation helpers (DRY: replaces 8 duplicated path-validation blocks)
# ---------------------------------------------------------------------------


def _validate_path(path: str | None, bucket_dir: str, *, allow_root: bool = True) -> bool:
    """Return False when *path* is missing or escapes *bucket_dir*, logging the attempt."""
    if path is None or not is_path_within_bucket(path, bucket_dir, allow_root=allow_root):
        log.warning(f"{ActionLabel.SECURITY} Rejected path traversal attempt: {path!r}")
        return False
    return True


def _drop_inside_tree_delete(path: str) -> bool:
    """True when *path* sits inside a subtree a recursive delete is removing.

    Materialising it would recreate content the deleting peer asked to remove:
    the ``rmtree`` would fail with ``ENOTEMPTY`` and the tree would stay half
    present. A dropped event is recovered by the reconcile of either side, after
    the removal completed.
    """
    if not covered_by_tree_delete(path):
        return False
    log.debug(f"[TREE-DELETE] Dropped a write inside an in-flight delete: {path}")
    return True


def _rmtree_converging(path: str, attempts: int = 3) -> None:
    """Remove a tree even when content is written into it mid-removal.

    ``rmtree`` walks depth-first and raises ``ENOTEMPTY`` when an entry appears
    inside a directory after its children were removed. The in-flight window
    keeps new writers out, but one already past the gate (a streaming upload on
    a worker thread) can still land a byte: the delete is the peer's intent, so
    retry instead of reporting a half-deleted tree as an error.
    """
    for attempt in range(attempts):
        try:
            rmtree(path, ignore_errors=False)
            return
        except FileNotFoundError:
            # A concurrent request removed the tree first.
            return
        except OSError:
            if attempt == attempts - 1 or not Path(path).exists():
                raise
            log.debug(f"[TREE-DELETE] Retrying a recursive delete after a concurrent write: {path}")


def _remove_entry(
    bucket: str,
    bucket_dir: str,
    path: str,
    *,
    sha256sum: str | None,
    cid: str,
) -> bool:
    """Remove one non-directory entry (a file or a link) and book its deletion.

    Shared by the file branch and by a directory-shaped event that names a
    symlink: a link is an entry, never a tree (``rmtree`` refuses a symlink and
    the walk behind it would mark nothing). Returns True when the entry was
    present, so each caller logs the outcome with its own label.
    """
    entry = Path(path)
    present = entry.is_symlink() or entry.exists()
    if present:
        remove(path)
        parent = str(entry.parent)
        if is_sentinel_file(path):
            cleanup_empty_dir(parent, bucket_root=bucket_dir)
        else:
            ensure_sentinel_in_dir(parent)
    del_sha256_hash(path)
    # Causal tombstone (ADR-0003): inherit the stored version clock for the path
    # and tick it by the deleting peer; sentinel helpers drop any stale marker
    # instead (never exchanged, never tombstoned).
    if record_path_deletion(bucket, bucket_dir, path, sha256sum=sha256sum, cid=cid):
        # Drop the causal version entry so a re-created path starts fresh.
        clear_version(bucket, bucket_dir, path)
    return present


# ---------------------------------------------------------------------------
# Shared create-or-modify handler (DRY: added + modified were ~90% identical)
# ---------------------------------------------------------------------------


async def _handle_create_or_modify(
    src: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
    event_name: EventName,
    *,
    create_dir: bool = False,
) -> Event | None:
    """Common logic for ``added`` and ``modified`` events."""
    if not src:
        return None

    label = ActionLabel.CREATE if create_dir else ActionLabel.MODIFY
    verb = "Added" if create_dir else "Modified"

    if "path" in src:
        dir_obj = Dir.from_dict(src, bucket_dir)
        if not _validate_path(dir_obj.path, bucket_dir):
            return None
        if dir_obj.path and _drop_inside_tree_delete(dir_obj.path):
            return None
        if dir_obj.path and dir_obj.permissions:
            log.info(f'{label} {verb} dir "{dir_obj.path}" (CID: {cid})')
            if create_dir:
                Path(dir_obj.path).mkdir(parents=True, exist_ok=True)
            await set_directory_permissions(dir_obj.path, dir_obj.permissions)
            return Event(cid, bucket_dir, bucket, event_name, dir_obj)

    elif "filepath" in src:
        file_obj = File.from_dict(src, bucket_dir, False)
        filepath = file_obj.filepath
        if filepath is None or not _validate_path(filepath, bucket_dir):
            return None
        if _drop_inside_tree_delete(filepath):
            return None
        log.info(f'{label} {verb} file "{filepath}" (CID: {cid})')
        # A (re-)created file invalidates any prior deletion marker so peers
        # do not delete the freshly added file on their next full sync.
        if not is_sentinel_file(filepath):
            clear_deletion(bucket, bucket_dir, filepath)
        return Event(cid, bucket_dir, bucket, event_name, file_obj)

    return None


# ---------------------------------------------------------------------------
# Public event handlers
# ---------------------------------------------------------------------------


async def handle_added_event(
    src: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
) -> Event | None:
    """Handle 'added' events — create new files/directories."""
    return await _handle_create_or_modify(
        src,
        bucket_dir,
        bucket,
        cid,
        EventName.added,
        create_dir=True,
    )


async def handle_modified_event(
    src: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
) -> Event | None:
    """Handle 'modified' events — update existing files/directories."""
    return await _handle_create_or_modify(
        src,
        bucket_dir,
        bucket,
        cid,
        EventName.modified,
        create_dir=False,
    )


async def handle_deleted_event(
    src: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
) -> Event | None:
    """
    Handle 'deleted' events - remove files/directories.

    Args:
        src: Source object data from the event.
        bucket_dir: Full path to the bucket directory.
        bucket: Bucket name.
        cid: Client ID.

    Returns:
        Event object if successful, None otherwise.
    """
    if not src:
        return None

    if "path" in src:
        dir_obj = Dir.from_dict(src, bucket_dir)
        # allow_root=False rejects an attempt to rmtree the bucket directory itself
        if not _validate_path(dir_obj.path, bucket_dir, allow_root=False):
            return None
        if dir_obj.path:
            entry = Path(dir_obj.path)
            if entry.is_symlink():
                # A dir-symlink is a LINK, not a tree: rmtree refuses it and the
                # walk behind it would mark nothing, so the entry is unlinked
                # exactly as the client and the p2p master apply this event. The
                # producer cannot tell the two shapes apart — the watcher reports
                # the removal of a link as a directory event, and by then the
                # entry itself is gone — so the tolerance belongs here.
                if _remove_entry(bucket, bucket_dir, dir_obj.path, sha256sum=None, cid=cid):
                    log.info(f'{ActionLabel.DELETE} Deleted link "{dir_obj.path}" (CID: {cid})')
                else:
                    log.debug(
                        f'{ActionLabel.DELETE} Link: "{dir_obj.path}" vanished before removal.'
                    )
            elif not entry.exists():
                log.warning(f'{ActionLabel.DELETE} Dir: "{dir_obj.path}" not found.')
            else:
                # A recursive directory event replaces the per-descendant
                # delete stream: record the descendants' causal tombstones
                # before the tree disappears (ADR-0003). Tombstone walk and
                # rmtree stay synchronous ON PURPOSE: offloading them would
                # let uploads publish new descendants into the tree mid-walk
                # that the rmtree then removes without a tombstone — a
                # resurrection regression.
                record_deletion_tree(bucket, bucket_dir, dir_obj.path, cid=cid)
                log.info(f'{ActionLabel.DELETE} Deleted dir "{dir_obj.path}" (CID: {cid})')
                # The window closes the tree for the whole removal: the event
                # loop is blocked here, but an upload/delta streaming on a
                # worker thread can still publish a file inside it, and the
                # rmtree would then fail with ENOTEMPTY and leave the tree half
                # present. Writers consult the same registry and are refused
                # (409) while it is open; see hsync_common.deletions.
                begin_tree_delete(dir_obj.path)
                try:
                    _rmtree_converging(dir_obj.path)
                finally:
                    end_tree_delete(dir_obj.path)
            return Event(cid, bucket_dir, bucket, EventName.deleted, dir_obj)

    elif "filepath" in src:
        file_obj = File.from_dict(src, bucket_dir, False)
        if not _validate_path(file_obj.filepath, bucket_dir):
            return None
        if file_obj.filepath:
            # A symlink entry exists even when its target does not: ``exists()``
            # follows the link, so a dangling one must still be unlinked here
            # (the REST endpoint and ``delete_path_state`` share the rule).
            if _remove_entry(
                bucket,
                bucket_dir,
                file_obj.filepath,
                sha256sum=file_obj.sha256sum,
                cid=cid,
            ):
                log.info(f'{ActionLabel.DELETE} Deleted file "{file_obj.filepath}" (CID: {cid})')
            else:
                log.warning(f'{ActionLabel.DELETE} File: "{file_obj.filepath}" not found.')
            return Event(cid, bucket_dir, bucket, EventName.deleted, file_obj)

    return None


async def handle_renamed_event(
    src: dict[str, Any] | None,
    dst: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
) -> Event | None:
    """
    Handle 'renamed' events - rename/move files or directories.

    Args:
        src: Source object data from the event.
        dst: Destination object data from the event.
        bucket_dir: Full path to the bucket directory.
        bucket: Bucket name.
        cid: Client ID.

    Returns:
        Event object if successful, None otherwise.
    """
    if not src or not dst:
        return None

    if src.get("path"):
        return _handle_dir_rename(src, dst, bucket_dir, bucket, cid)
    if src.get("filepath"):
        return _handle_file_rename(src, dst, bucket_dir, bucket, cid)
    return None


def _handle_dir_rename(
    src: dict[str, Any], dst: dict[str, Any], bucket_dir: str, bucket: str, cid: str
) -> Event | None:
    """Apply a directory rename event; None when it is redundant or rejected."""
    src_dir = Dir.from_dict(src, bucket_dir)
    dst_dir = Dir.from_dict(dst, bucket_dir)
    if not _validate_path(src_dir.path, bucket_dir):
        return None
    if not _validate_path(dst_dir.path, bucket_dir):
        return None
    if not (src_dir.path and dst_dir.path):
        return None
    try:
        rename(src_dir.path, dst_dir.path)
    except FileNotFoundError:
        # A move is reported for a directory *and* its descendants (the polling
        # watcher and scan-based pairing do that). The ancestor event is applied
        # first, so the descendant's source is already gone while its destination
        # exists: this event is redundant, not an error.
        if not Path(dst_dir.path).exists():
            raise
        log.debug(
            f"{ActionLabel.RENAME} Skipped already-applied directory rename "
            f'"{src_dir.path}" -> "{dst_dir.path}" (CID: {cid})'
        )
        return None
    log.info(f'{ActionLabel.RENAME} Renamed "{src_dir.path}" -> "{dst_dir.path}" (CID: {cid})')
    # Causal bookkeeping is best-effort: the on-disk rename already happened, so a
    # failure here must not abort the event broadcast (peers would never learn).
    try:
        move_version_prefix(bucket, bucket_dir, src_dir.path, dst_dir.path)
        # The destination may carry deletion markers from an earlier delete; the
        # rename repopulates it, so they must be dropped or peers could treat the
        # renamed tree as deleted.
        clear_deletion_tree(bucket, bucket_dir, dst_dir.path)
    except Exception as e:  # pragma: no cover - best-effort bookkeeping
        log.warning(f"Could not update causal state for {dst_dir.path}: {e}")
    return Event(cid, bucket_dir, bucket, EventName.renamed, src_dir, dst_dir)


def _handle_file_rename(
    src: dict[str, Any], dst: dict[str, Any], bucket_dir: str, bucket: str, cid: str
) -> Event | None:
    """Apply a file rename event; None when it is redundant or rejected."""
    src_file = File.from_dict(src, bucket_dir, False)
    dst_file = File.from_dict(dst, bucket_dir, False)
    if not _validate_path(src_file.filepath, bucket_dir):
        return None
    if not _validate_path(dst_file.filepath, bucket_dir):
        return None
    if not (src_file.filepath and dst_file.filepath):
        return None
    try:
        rename(src_file.filepath, dst_file.filepath)
    except FileNotFoundError:
        # Same redundancy as the directory branch: a descendant was moved by its
        # renamed ancestor, so its own event has nothing left to do.
        if not Path(dst_file.filepath).exists():
            raise
        log.debug(
            f"{ActionLabel.RENAME} Skipped already-applied rename "
            f'"{src_file.filepath}" -> "{dst_file.filepath}" (CID: {cid})'
        )
        return None
    log.info(
        f'{ActionLabel.RENAME} Renamed "{src_file.filepath}" -> "{dst_file.filepath}" (CID: {cid})'
    )
    # Causal bookkeeping is best-effort (see the directory branch).
    try:
        move_version(bucket, bucket_dir, src_file.filepath, dst_file.filepath)
        # The destination may carry a stale deletion marker from an earlier delete;
        # creating content there (as in upload/add) must drop it.
        clear_deletion(bucket, bucket_dir, dst_file.filepath)
    except Exception as e:  # pragma: no cover - best-effort bookkeeping
        log.warning(f"Could not update causal state for {dst_file.filepath}: {e}")
    return Event(cid, bucket_dir, bucket, EventName.renamed, src_file, dst_file)


async def handle_symlink_event(
    src: dict[str, Any] | None,
    bucket_dir: str,
    bucket: str,
    cid: str,
) -> Event | None:
    """
    Handle 'symlink' events - create or update symbolic links.

    Args:
        src: Source object data from the event.
        bucket_dir: Full path to the bucket directory.
        bucket: Bucket name.
        cid: Client ID.

    Returns:
        Event object if successful, None otherwise.
    """
    if not src:
        return None

    if src.get("type") == "symlink":
        link = Symlink.from_dict(src, strip_dir_prefix=False)
        link.filepath = f"{bucket_dir}/{link.filepath.lstrip('/')}"
        target = link.target

        if link.filepath and target:
            if not _validate_path(link.filepath, bucket_dir):
                return None

            if not is_safe_symlink_target(link.filepath, target, bucket_dir):
                log.warning(
                    f"{ActionLabel.SECURITY} Rejected unsafe symlink {link.filepath!r} -> {target!r} "
                    f"(target escapes bucket directory)"
                )
                return None

            log.info(f'{ActionLabel.SYMLINK} Symlink "{link.filepath}" -> "{target}" (CID: {cid})')
            parent_dir = str(Path(link.filepath).parent)
            if not Path(parent_dir).exists():
                Path(parent_dir).mkdir(parents=True, exist_ok=True)

            if Path(link.filepath).is_symlink() or Path(link.filepath).exists():
                unlink(link.filepath)

            os_symlink(target, link.filepath)
            return Event(cid, bucket_dir, bucket, EventName.symlink, link)

    return None
