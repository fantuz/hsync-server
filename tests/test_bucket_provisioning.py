"""Tests for bucket provisioning ownership and rollback.

The admin CLI creates buckets as root on a packaged install; the directory must
end up owned by the account the server runs as, otherwise every upload fails
with ``EACCES``.

The same module is the single creation decision for the REST endpoint, the
upload auto-create and the admin CLI, so the rollback rules are covered here:
a losing creator never removes a directory it did not create, and an ownership
failure withdraws only an empty directory.
"""

import errno
import hashlib
import io
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from hsync_common.models.sqlstore import reset_state_db_cache
from httpx import AsyncClient

from hsync_server import bucket_provisioning, config
from hsync_server.api import authz
from hsync_server.auth import AuthContext
from hsync_server.auth_store import BUILTIN_ADMIN_ID, AuthStore, get_auth_store
from hsync_server.exceptions import (
    BucketNotFoundError,
    BucketQuotaExceededError,
    ConflictError,
    DeleteError,
)


def _buckets_root() -> Path:
    """The root the fixture points the provisioning layer at."""
    return Path(bucket_provisioning.get_buckets_path())


def _create(bucket: str) -> Path:
    bucket_provisioning.create_bucket(bucket, owner_account_id=BUILTIN_ADMIN_ID, owner_name="admin")
    return _buckets_root() / bucket


class TestBucketOwnership:
    def test_root_run_adopts_the_buckets_root_owner(self, monkeypatch):
        """A root CLI must not leave the bucket owned by root:root."""
        chowns: list[tuple[str, int, int]] = []
        monkeypatch.setattr(bucket_provisioning.os, "geteuid", lambda: 0)
        monkeypatch.setattr(
            bucket_provisioning.os,
            "chown",
            lambda path, uid, gid: chowns.append((str(path), uid, gid)),
        )

        created = _create("photos")

        root_stat = _buckets_root().stat()
        assert chowns == [(str(created), root_stat.st_uid, root_stat.st_gid)]

    def test_non_root_run_does_not_chown(self, monkeypatch):
        """The REST path runs as the service user: nothing to hand over."""
        chowns: list[tuple[str, int, int]] = []
        monkeypatch.setattr(bucket_provisioning.os, "geteuid", lambda: 1000)
        monkeypatch.setattr(bucket_provisioning.os, "chown", lambda *args: chowns.append(args))

        created = _create("photos")

        assert created.is_dir()
        assert chowns == []


class _FailingOwnerStore:
    """Auth store whose owner insert fails like a duplicate-owner conflict."""

    def set_owner_on_create(self, bucket: str, account_id: str) -> None:
        raise sqlite3.IntegrityError("UNIQUE constraint failed: bucket_members.bucket")


class _StoreWritingThenFailing(_FailingOwnerStore):
    """A racing writer that obtained access and wrote before the insert failed."""

    def __init__(self, bucket_dir: Path) -> None:
        self._bucket_dir = bucket_dir

    def set_owner_on_create(self, bucket: str, account_id: str) -> None:
        (self._bucket_dir / "racing.bin").write_bytes(b"racing payload")
        super().set_owner_on_create(bucket, account_id)


class _RacePath:
    """Path stand-in whose first existence check misses an existing directory.

    Reproduces the upload auto-create window: the directory is absent when the
    handler checks and present by the time the creation runs.
    """

    def __init__(self, real: Path) -> None:
        self._real = real
        self._misses = 1

    def exists(self) -> bool:
        if self._misses:
            self._misses -= 1
            return False
        return self._real.exists()


def _racy_bucket_dir(real_root: Path) -> Callable[[str], _RacePath]:
    """Return a ``_bucket_dir`` replacement that misses the first check."""
    seen: dict[str, _RacePath] = {}

    def _resolve(name: str) -> _RacePath:
        return seen.setdefault(name, _RacePath(real_root / name))

    return _resolve


class TestCreationRace:
    """A losing creator never removes a directory it did not create."""

    def test_an_existing_bucket_is_a_conflict_and_keeps_its_files(self) -> None:
        bucket = "racebucket"
        winner = _buckets_root() / bucket
        winner.mkdir()
        (winner / "keep.bin").write_bytes(b"winner payload")

        with pytest.raises(ConflictError):
            bucket_provisioning.create_bucket(
                bucket, owner_account_id=BUILTIN_ADMIN_ID, owner_name="admin"
            )

        assert (winner / "keep.bin").read_bytes() == b"winner payload"

    def test_upload_auto_create_keeps_the_winners_files(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A lost race re-checks access instead of rolling back the winner."""
        bucket = "uploadrace"
        winner = _buckets_root() / bucket
        winner.mkdir()
        (winner / "payload.bin").write_bytes(b"payload")
        store = get_auth_store()
        owner_id, _token = store.create_account("race-winner", "client")
        store.set_owner_on_create(bucket, owner_id)

        loser = AuthContext(id="race-loser-id", name="race-loser", role="client", key_generation=1)
        monkeypatch.setattr(authz, "_bucket_dir", _racy_bucket_dir(_buckets_root()))

        with pytest.raises(BucketNotFoundError):
            authz.ensure_bucket_access(bucket, loser)

        assert (winner / "payload.bin").read_bytes() == b"payload"
        owner = store.get_owner(bucket)
        assert owner is not None and owner.id == owner_id


class TestUploadAutoCreate:
    """The first upload to an absent bucket creates it and assigns its owner."""

    @pytest.mark.asyncio
    async def test_first_upload_creates_the_bucket_and_its_owner(
        self, client: AsyncClient, temp_buckets_dir: str
    ) -> None:
        bucket = "autocreated"
        content = b"first upload"

        response = await client.post(
            f"/api/v1/buckets/{bucket}/files",
            files={"file": ("first.bin", io.BytesIO(content), "application/octet-stream")},
            data={
                "cid": "TestClientX1234567890",
                "path": "",
                "permissions": "644",
                "sha256sum": hashlib.sha256(content).hexdigest(),
            },
        )

        assert response.status_code == 201, response.text
        assert Path(temp_buckets_dir, bucket, "first.bin").read_bytes() == content
        owner = get_auth_store().get_owner(bucket)
        assert owner is not None and owner.id == BUILTIN_ADMIN_ID


class TestOwnershipFailureRollback:
    """A failed ownership insert withdraws only an empty directory."""

    def test_an_empty_orphan_is_removed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bucket_provisioning, "get_auth_store", _FailingOwnerStore)

        with pytest.raises(DeleteError):
            bucket_provisioning.create_bucket(
                "orphanbucket", owner_account_id=BUILTIN_ADMIN_ID, owner_name="admin"
            )

        assert not (_buckets_root() / "orphanbucket").exists()

    def test_a_directory_holding_data_survives(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bucket = "busybucket"
        monkeypatch.setattr(
            bucket_provisioning,
            "get_auth_store",
            lambda: _StoreWritingThenFailing(_buckets_root() / bucket),
        )

        with pytest.raises(DeleteError):
            bucket_provisioning.create_bucket(
                bucket, owner_account_id=BUILTIN_ADMIN_ID, owner_name="admin"
            )

        payload = _buckets_root() / bucket / "racing.bin"
        assert payload.read_bytes() == b"racing payload"


class TestBucketQuota:
    """The self-service cap is enforced where the bucket is created."""

    @staticmethod
    def _owner() -> str:
        owner_id, _token = get_auth_store().create_account("quota-owner", "client")
        return owner_id

    def test_the_cap_refuses_a_new_bucket_before_creating_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HSYNC_MAX_BUCKETS_PER_ACCOUNT", "1")
        config.get_settings.cache_clear()
        owner_id = self._owner()
        bucket_provisioning.create_bucket(
            "capped-first", owner_account_id=owner_id, owner_name="quota-owner"
        )

        with pytest.raises(BucketQuotaExceededError):
            bucket_provisioning.create_bucket(
                "capped-second",
                owner_account_id=owner_id,
                owner_name="quota-owner",
                enforce_quota=True,
            )

        assert not (_buckets_root() / "capped-second").exists()

    def test_admin_provisioning_bypasses_the_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("HSYNC_MAX_BUCKETS_PER_ACCOUNT", "1")
        config.get_settings.cache_clear()
        owner_id = self._owner()
        bucket_provisioning.create_bucket(
            "admin-first", owner_account_id=owner_id, owner_name="quota-owner"
        )

        bucket_provisioning.create_bucket(
            "admin-second", owner_account_id=owner_id, owner_name="quota-owner"
        )

        assert (_buckets_root() / "admin-second").is_dir()


@pytest.fixture
def provisioning_store(tmp_path, monkeypatch):
    store = AuthStore(str(tmp_path / "ownership.db"))
    for module in (bucket_provisioning, authz):
        monkeypatch.setattr(module, "get_buckets_path", lambda: tmp_path)
        monkeypatch.setattr(module, "get_auth_store", lambda: store)
    yield store
    reset_state_db_cache()


def test_first_upload_records_one_owner_and_checks_membership(provisioning_store, tmp_path):
    owner_id, _ = provisioning_store.create_account("alice", "client")
    ctx = AuthContext(id=owner_id, name="alice", role="client", key_generation=1)

    authz.ensure_bucket_access("photos", ctx)

    assert (tmp_path / "photos").is_dir()
    guest_id, _ = provisioning_store.create_account("guest", "client")
    guest = AuthContext(id=guest_id, name="guest", role="client", key_generation=1)
    with pytest.raises(BucketNotFoundError):
        authz.ensure_bucket_access("photos", guest)
    with closing(sqlite3.connect(tmp_path / "ownership.db")) as reader:
        assert reader.execute(
            "SELECT client_id FROM bucket_members WHERE bucket=? AND role='owner'", ("photos",)
        ).fetchall() == [(owner_id,)]


@pytest.mark.parametrize("member", [True, False])
def test_creation_conflict_rechecks_access(provisioning_store, monkeypatch, member):
    ctx = AuthContext(id="alice-id", name="alice", role="client", key_generation=0)
    create = Mock(side_effect=ConflictError("Bucket already exists"))
    check = Mock(side_effect=None if member else BucketNotFoundError(details={"bucket": "photos"}))
    monkeypatch.setattr(authz, "create_bucket", create)
    monkeypatch.setattr(authz, "check_bucket_access", check)

    if member:
        authz.ensure_bucket_access("photos", ctx)
    else:
        with pytest.raises(BucketNotFoundError):
            authz.ensure_bucket_access("photos", ctx)

    create.assert_called_once_with(
        "photos", owner_account_id=ctx.id, owner_name=ctx.name, enforce_quota=True
    )
    check.assert_called_once_with("photos", ctx)
    assert provisioning_store.get_owner("photos") is None


def test_owner_insert_failure_respects_empty_directory_cleanup(
    provisioning_store, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        provisioning_store, "set_owner_on_create", Mock(side_effect=sqlite3.OperationalError())
    )
    with patch.object(
        Path, "rmdir", autospec=True, side_effect=OSError(errno.ENOTEMPTY, "busy")
    ) as remove:
        with pytest.raises(DeleteError):
            _create("photos")

    remove.assert_called_once_with(tmp_path / "photos")
    assert (tmp_path / "photos").is_dir()
