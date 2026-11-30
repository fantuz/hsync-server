# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""
Bucket provisioning: create/delete bucket directories and record ownership.

This module is the single path for bucket creation and deletion used by both
the REST endpoints (``hsync_server.api.buckets``) and the local admin CLI
(``hsync_server.__main__`` → ``admin bucket create`` / ``admin bucket delete``),
so the filesystem, ownership and cleanup rules cannot drift between the two
interfaces.
"""

from __future__ import annotations

import os
from pathlib import Path

from hsync_common.path_validation import is_valid_bucket_name
from loguru import logger as log

from hsync_server.auth_store import get_auth_store
from hsync_server.config import get_buckets_path, get_max_buckets_per_account
from hsync_server.exceptions import (
    BucketNotFoundError,
    BucketQuotaExceededError,
    ConflictError,
    DeleteError,
    InvalidBucketNameError,
)

__all__ = ["create_bucket", "delete_bucket"]


def _assert_under_quota(bucket: str, account_id: str) -> None:
    """Raise ``BucketQuotaExceededError`` when *account_id* is at its cap.

    Only the self-service paths pass ``enforce_quota=True`` — ``POST /buckets``
    and the upload auto-create. The admin CLI and the admin create-on-behalf
    endpoint provision for a tenant without the cap, and the refusal happens
    before the directory is created, so a refused request leaves nothing behind.
    """
    max_buckets = get_max_buckets_per_account()
    if max_buckets > 0 and get_auth_store().count_owned_buckets(account_id) >= max_buckets:
        raise BucketQuotaExceededError(
            details={"bucket": bucket, "max_buckets_per_account": max_buckets}
        )


def _adopt_root_ownership(directory: Path) -> None:
    """Hand a freshly created bucket directory to the storage root's owner.

    The admin CLI runs as root on a packaged install, so ``mkdir`` alone would
    leave the bucket owned by ``root:root`` and the service user could not write
    inside it (every upload would fail with ``EACCES``). Adopting the parent's
    uid/gid keeps the whole buckets tree owned by the account the server runs
    as. No-op for the REST path, which already runs as that account.
    """
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    parent = directory.parent
    try:
        st = parent.stat()
    except OSError as exc:
        log.warning(f"Cannot read the ownership of {parent}: {exc}")
        return
    try:
        os.chown(directory, st.st_uid, st.st_gid)
    except OSError as exc:
        log.warning(
            f"Cannot hand {directory} to {st.st_uid}:{st.st_gid} ({exc}); the "
            f"server cannot write in it until: chown -R {st.st_uid}:{st.st_gid} {directory}"
        )


def create_bucket(
    bucket: str,
    *,
    owner_account_id: str,
    owner_name: str,
    enforce_quota: bool = False,
) -> str:
    """Create a bucket directory and assign its owner atomically.

    Args:
        bucket: Bucket name (validated against the shared SSOT rules).
        owner_account_id: Account id that becomes the owner.
        owner_name: Owner account name (for logging only).
        enforce_quota: Refuse the creation when the owner already owns
            ``get_max_buckets_per_account()`` buckets (the self-service paths:
            ``POST /buckets`` and the upload auto-create). Admin provisioning
            leaves it off.

    Returns:
        The created bucket's name.

    Raises:
        InvalidBucketNameError: The bucket name is invalid.
        BucketQuotaExceededError: ``enforce_quota`` is on and the owner is at
            its cap; nothing is created.
        ConflictError: A bucket (directory) with the same name already exists.
        DeleteError: The directory was created but ownership could not be
            recorded; the orphan directory is removed before raising when it is
            still empty (a directory holding data is never deleted).
    """
    if not is_valid_bucket_name(bucket):
        raise InvalidBucketNameError(details={"bucket": bucket})

    if enforce_quota:
        _assert_under_quota(bucket, owner_account_id)

    bucket_directory = Path(get_buckets_path()) / bucket

    try:
        bucket_directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        log.warning(f"Bucket already exists: {bucket_directory}")
        raise ConflictError(f"Bucket '{bucket}' already exists.") from None

    _adopt_root_ownership(bucket_directory)

    store = get_auth_store()
    try:
        store.set_owner_on_create(bucket, owner_account_id)
    except Exception:
        # INSERT failed after mkdir — withdraw the orphan directory. Only an
        # EMPTY directory is removed: a racing writer that obtained access
        # first may already have written into it, and a lost ownership row must
        # never delete payload bytes.
        log.error(f"Failed to record ownership for bucket '{bucket}'", exc_info=True)
        try:
            bucket_directory.rmdir()
        except OSError:
            pass  # Not empty (or already gone): keep what is there.
        raise DeleteError(
            message=f"Failed to create bucket: {bucket}",
            details={"bucket": bucket},
        )

    log.info(f'Bucket: "{bucket}" created (owner: {owner_name})')
    return bucket


def delete_bucket(bucket: str, *, delete_files: bool = True) -> str:
    """Delete a bucket: DB rows and, by default, its filesystem directory.

    Args:
        bucket: Bucket name.
        delete_files: When False, only the DB rows are removed (cleanup of
            "ghost" buckets whose directory no longer exists on disk). The
            REST endpoint always uses the default ``True``.

    Returns:
        The deleted bucket's name.

    Raises:
        InvalidBucketNameError: The bucket name is invalid.
        BucketNotFoundError: ``delete_files`` is True and no directory exists
            for the bucket (checked before and, on removal failure, after, so a
            concurrent delete that wins the race is a 404 rather than a 500).
        DeleteError: The directory could not be removed.
    """
    if not is_valid_bucket_name(bucket):
        raise InvalidBucketNameError(details={"bucket": bucket})

    bucket_dir = Path(get_buckets_path()) / bucket
    if delete_files and not bucket_dir.exists():
        raise BucketNotFoundError(details={"bucket": bucket})

    store = get_auth_store()
    if delete_files:
        try:
            store.delete_bucket(bucket)
        except OSError as e:
            # Another delete can win the race after the exists() check above
            # (the REST endpoint yields while this runs on a worker thread):
            # a now-missing directory is a 404, not a server error.
            if not bucket_dir.exists():
                raise BucketNotFoundError(details={"bucket": bucket}) from None
            log.error(f"Failed to delete bucket {bucket}: {e}", exc_info=True)
            raise DeleteError(
                message=f"Failed to delete bucket: {bucket}",
                details={"bucket": bucket, "reason": type(e).__name__},
            ) from None
    else:
        store.delete_bucket_db(bucket)

    log.info(f'Bucket: "{bucket}" deleted (files={"yes" if delete_files else "db-only"})')
    return bucket
