# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""
Shared authorization helper for bucket-scoped REST endpoints.

``check_bucket_access`` is the single source of truth for the imperative
"caller may access this bucket" check used by the file, tombstone, symlink,
delta and bucket-management endpoints. It raises:

- ``InvalidBucketNameError`` (400) when the bucket name is malformed.
- ``BucketNotFoundError`` (404) when the bucket directory does not exist
  **or** the authenticated account is neither admin nor a member — the two
  cases are deliberately indistinguishable so the endpoint never leaks the
  existence of a bucket the caller cannot access.

The check is intended to run as the first statement of an endpoint body,
before any request data is read or filesystem work is performed, so an
unauthorized caller is rejected with no side effects. The caller obtains
``ctx`` from the ``verify_api_key`` FastAPI dependency (already enforced
router-wide on ``auth_router``); this helper only enforces data-level
bucket authorization.
"""

from pathlib import Path

from hsync_server import rename_state
from hsync_server.api.utils import is_valid_bucket
from hsync_server.auth import AuthContext
from hsync_server.auth_store import get_auth_store
from hsync_server.bucket_provisioning import create_bucket
from hsync_server.config import get_buckets_path
from hsync_server.exceptions import BucketNotFoundError, ConflictError, InvalidBucketNameError
from hsync_server.publish_state import retry_pending_publish

__all__ = ["bucket_or_404", "check_bucket_access", "ensure_bucket_access"]


def _bucket_dir(bucket: str) -> Path:
    """Return the bucket directory path, rejecting a malformed name (400)."""
    if not is_valid_bucket(bucket):
        raise InvalidBucketNameError(details={"bucket": bucket})
    return Path(get_buckets_path()) / bucket


def bucket_or_404(bucket: str) -> Path:
    """Return the bucket directory, raising 400 (bad name) or 404 (absent).

    The shared prologue of every bucket-scoped check: a malformed name is a
    400 and a missing directory a 404, so the callers agree on the two
    rejections before applying their own authorization decision.
    """
    bucket_dir = _bucket_dir(bucket)
    if not bucket_dir.exists():
        raise BucketNotFoundError(details={"bucket": bucket})
    return bucket_dir


def check_bucket_access(bucket: str, ctx: AuthContext) -> None:
    """Raise 404 if the caller cannot access *bucket* (or it doesn't exist).

    Returns ``None`` on success.  A nonexistent bucket and a bucket the
    caller has no membership on both map to ``BucketNotFoundError`` (404) so
    that existence is never leaked; a malformed name is a 400.
    """
    directory = bucket_or_404(bucket)
    store = get_auth_store()
    if not store.has_access(ctx.id, bucket, is_admin=(ctx.role == "admin")):
        # 404 to avoid leaking existence.
        raise BucketNotFoundError(details={"bucket": bucket})
    rename_state.retry_pending_rename(bucket, str(directory))
    retry_pending_publish(bucket, str(directory))


def ensure_bucket_access(bucket: str, ctx: AuthContext) -> None:
    """Auto-create *bucket* if absent (caller becomes owner), then check access.

    Used by the upload endpoint, which creates the bucket directory on first
    upload. The ownership decision is delegated to
    ``hsync_server.bucket_provisioning.create_bucket`` — the single
    provisioning path shared with ``POST /buckets`` and the local admin CLI —
    so a request that loses a creation race can never roll back a directory it
    did not create: the loser gets ``ConflictError`` and falls through to the
    membership check (404 for a non-member, so existence is still not leaked).
    If the directory already exists, this is equivalent to
    :func:`check_bucket_access`.
    """
    if not _bucket_dir(bucket).exists():
        try:
            create_bucket(bucket, owner_account_id=ctx.id, owner_name=ctx.name, enforce_quota=True)
        except ConflictError:
            # Another writer (a second worker, the admin CLI) created it
            # between the existence check and the creation.
            pass
    # Bucket exists — check access.
    check_bucket_access(bucket, ctx)
