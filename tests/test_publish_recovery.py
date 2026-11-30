# SPDX-License-Identifier: BSD-3-Clause
"""Publication recovery at the real full-upload, delta, and status endpoints."""

import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest
from hsync_common.models.sqlstore import reset_state_db_cache

from hsync_server import publish_state, rename_state, store_registry, tombstones, versions
from hsync_server.hashes import set_sha256_hashes

CID = "TestClientX1234567890"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


async def _upload(client, url, body, counter):
    return await client.post(
        url,
        files={"file": ("sample.bin", body, "application/octet-stream")},
        data={
            "cid": CID,
            "sha256sum": _sha(body),
            "permissions": "644",
            "mtime": "1700000000",
            "corrected_mtime": "1700000000",
            "vclock": json.dumps({CID: counter}),
            "version_id": f"generation-{counter}",
        },
    )


async def _delta(client, url, filename, old, new):
    meta = {
        "cid": CID,
        "base_sha256": _sha(old),
        "new_sha256": _sha(new),
        "new_size": len(new),
        "block_size": 4096,
        "compressed": False,
        "payload_size": len(new),
        "ops": [{"type": "data", "offset": 0, "length": len(new), "data_offset": 0}],
        "permissions": "644",
        "mtime": "1700000000",
        "corrected_mtime": 1700000000,
        "vclock": {CID: 4},
        "version_id": "generation-4",
    }
    return await client.post(
        f"{url}/delta/apply",
        data={"path": filename, "metadata": json.dumps(meta)},
        files={"file": ("delta.bin", new, "application/octet-stream")},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["upload", "delta"])
@pytest.mark.parametrize("restart", [False, True])
async def test_interrupted_publish_recovers_exact_generation(
    client, temp_buckets_dir, monkeypatch, transport, restart
):
    root = Path(temp_buckets_dir) / "recovery"
    root.mkdir()
    url = "/api/v1/buckets/recovery/files"
    target = root / "sample.bin"
    old, new = b"old version", b"new verified bytes"
    response = await _upload(client, url, old, 2)
    assert response.status_code == 201, response.text

    def fail(*args):
        raise OSError("injected after commit, before rename")

    with monkeypatch.context() as fault:
        fault.setattr(publish_state, "_promote", fail)
        if transport == "upload":
            response = await _upload(client, url, new, 4)
        else:
            response = await _delta(client, url, target.name, old, new)
    assert response.status_code == 500, response.text
    assert target.read_bytes() == old
    (parked,) = root.glob(".hsync-publish-*.part.part")
    assert parked.read_bytes() == new
    if restart:
        versions.reset_cache()
        tombstones.reset_cache()
        reset_state_db_cache()
        publish_state.recover_publications(temp_buckets_dir)
        assert target.read_bytes() == new
    response = await client.get(
        f"{url}/upload-status",
        params={"filename": target.name, "sha256sum": _sha(new), "size": len(new)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "complete"
    assert target.read_bytes() == new
    assert int(target.stat().st_mtime) == 1700000000
    assert not parked.exists()
    entry = versions.get_version_store("recovery").get(target.name)
    assert entry["base_hash"] == _sha(new)
    assert entry["vclock"] == {CID: 4}
    assert entry["version_id"] == "generation-4"
    assert entry["corrected_mtime"] == 1700000000
    assert tombstones.get_tombstone_store("recovery").get(target.name) is None
    target.unlink()
    publish_state.recover_publications(temp_buckets_dir)
    assert not target.exists()


@pytest.mark.asyncio
async def test_failed_delta_flush_preserves_published_generation(
    client, temp_buckets_dir, monkeypatch
):
    root = Path(temp_buckets_dir) / "deltaflush"
    root.mkdir()
    url = "/api/v1/buckets/deltaflush/files"
    target = root / "sample.bin"
    old = b"stable"
    response = await _upload(client, url, old, 2)
    assert response.status_code == 201, response.text

    def fail(_fd):
        raise OSError("injected data flush failure")

    monkeypatch.setattr("hsync_server.api.files.delta.apply.fsync", fail)
    response = await _delta(client, url, target.name, old, b"replacement")
    assert response.status_code == 500, response.text
    assert target.read_bytes() == old
    assert versions.get_version_store("deltaflush").base_hash(target.name) == _sha(old)
    assert not list(root.glob("*.part"))


@pytest.mark.parametrize("ack_lost", [False, True])
def test_failed_commit_keeps_the_matching_generation(tmp_path, monkeypatch, ack_lost):
    root = tmp_path / "rollback"
    root.mkdir()
    target = root / "record"
    source = root / "record.part"
    old, new = b"stable", b"replacement"
    target.write_bytes(old)
    source.write_bytes(new)
    versions.record_version("rollback", str(root), str(target), _sha(old), {CID: 1})
    store = versions.get_version_store("rollback")
    tombstones.get_tombstone_store("rollback")
    db = store.database
    commit = db.commit

    def fail():
        if ack_lost:
            commit()
        raise sqlite3.OperationalError("injected commit failure")

    with monkeypatch.context() as fault:
        fault.setattr(db, "commit", fail)
        with pytest.raises(sqlite3.OperationalError):
            publish_state.publish_file(
                "rollback", str(root), str(target), str(source), _sha(new), {CID: 5}, "v5", CID, 0
            )
    assert target.read_bytes() == old
    assert store.base_hash(target.name) == _sha(old)
    versions.reset_cache()
    tombstones.reset_cache()
    reset_state_db_cache()
    publish_state.recover_publications(str(tmp_path))
    expected = new if ack_lost else old
    assert target.read_bytes() == expected
    assert versions.get_version_store("rollback").base_hash(target.name) == _sha(expected)
    assert not list(root.glob(".hsync-publish-*.part.part"))


def test_one_commit_for_version_tombstone_and_receipt(tmp_path):
    root = tmp_path / "batch"
    root.mkdir()
    target = root / "record"
    source = root / "record.part"
    source.write_bytes(b"body")
    tombstones.record_deletion("batch", str(root), str(target), origin_cid=CID)
    db = versions.get_version_store("batch").database
    trace = []
    db.conn.set_trace_callback(trace.append)
    try:
        publish_state.publish_file(
            "batch", str(root), str(target), str(source), _sha(b"body"), {CID: 7}, "v7", CID, 0
        )
    finally:
        db.conn.set_trace_callback(None)
    assert trace.count("COMMIT") == 1
    assert db.counter("vclock") == 7
    assert tombstones.get_tombstone_store("batch").get(target.name) is None
    assert db.conn.execute("SELECT COUNT(*) FROM tombstones").fetchone()[0] == 0
    assert db.conn.execute("PRAGMA synchronous").fetchone()[0] == 2


def _simulate_worker_fork(bucket, monkeypatch):
    versions.get_version_store(bucket)
    tombstones.get_tombstone_store(bucket)
    parent_pid = os.getpid() + 1
    monkeypatch.setattr(store_registry, "_db_pid", parent_pid)
    monkeypatch.setattr(versions._registry, "_pid", parent_pid)
    monkeypatch.setattr(tombstones._registry, "_pid", parent_pid)


def test_inherited_stores_rebind_to_the_same_worker_database(tmp_path, monkeypatch):
    root = tmp_path / "workers"
    root.mkdir()
    target = root / "file"
    source = root / "file.part"
    _simulate_worker_fork("workers", monkeypatch)
    source.write_bytes(b"body")
    publish_state.publish_file(
        "workers", str(root), str(target), str(source), _sha(b"body"), {CID: 7}, "v7", CID, 0
    )
    assert versions.get_version_store("workers").base_hash(target.name) == _sha(b"body")
    assert target.read_bytes() == b"body"


@pytest.mark.parametrize("already_moved", [False, True])
def test_first_worker_rename_uses_its_own_connection(temp_buckets_dir, monkeypatch, already_moved):
    bucket = "rename-worker"
    root = Path(temp_buckets_dir) / bucket
    root.mkdir()
    source = root / "before.txt"
    target = root / "after.txt"
    source.write_bytes(b"contents")
    digest = _sha(b"contents")
    versions.record_version(bucket, str(root), str(source), digest, {CID: 1})
    if already_moved:
        parent = versions.get_version_store(bucket).database
        rename_state._reserve(parent, bucket, str(root), str(source), str(target), CID, digest)
        source.replace(target)

    _simulate_worker_fork(bucket, monkeypatch)
    if already_moved:
        rename_state.recover_pending_renames(str(root.parent))
    else:
        rename_state.move_and_record(bucket, str(root), str(source), str(target), CID, digest)

    store = versions.get_version_store(bucket)
    assert target.read_bytes() == b"contents"
    assert not source.exists()
    assert store.get(source.name) is None
    assert store.base_hash(target.name) == digest
    assert store.database.conn.execute("SELECT COUNT(*) FROM pending_rename").fetchone()[0] == 0


def test_preload_reclaims_only_unreferenced_reserved_stages(tmp_path):
    root = tmp_path / "cleanup"
    root.mkdir()
    versions.get_version_store("cleanup")
    orphan = root / (".hsync-publish-" + "7" * 32 + ".part.part")
    orphan.write_bytes(b"uncommitted")
    other = root / ".hsync-publish-user.part.part"
    other.write_bytes(b"unrelated")
    set_sha256_hashes(str(tmp_path))
    assert not orphan.exists()
    assert other.read_bytes() == b"unrelated"


def test_recovery_preserves_leaf_spelling_and_canonical_state_key(tmp_path, monkeypatch):
    root = tmp_path / "unicode"
    root.mkdir()
    # Decomposed UTF-8 is a different physical leaf on some filesystems. Wire
    # version/tombstone keys always use the NFC spelling.
    target = root / "cafe\u0301"
    source = root / "record.part"
    source.write_bytes(b"fresh")
    tombstones.record_deletion("unicode", str(root), str(target), origin_cid=CID)

    def fail(*args):
        raise OSError("pause before rename")

    with monkeypatch.context() as fault:
        fault.setattr(publish_state, "_promote", fail)
        with pytest.raises(OSError):
            publish_state.publish_file(
                "unicode",
                str(root),
                str(target),
                str(source),
                _sha(b"fresh"),
                {CID: 2},
                "v2",
                CID,
                0,
            )
    publish_state.recover_publications(str(tmp_path))
    assert target.read_bytes() == b"fresh"
    assert versions.get_version_store("unicode").base_hash("caf\u00e9") == _sha(b"fresh")
    assert tombstones.get_tombstone_store("unicode").get("caf\u00e9") is None


def test_configured_symlink_root_and_consumed_receipt(tmp_path):
    physical = tmp_path / "physical"
    nested = physical / "archive" / "dir"
    nested.mkdir(parents=True)
    alias = tmp_path / "configured"
    try:
        alias.symlink_to(physical, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    target = nested / "file"
    source = nested / "file.part"
    source.write_bytes(b"fresh")
    publish_state.publish_file(
        "archive",
        str(alias / "archive"),
        str(target),
        str(source),
        _sha(b"fresh"),
        {CID: 2},
        "v2",
        CID,
        0,
    )
    assert target.read_bytes() == b"fresh"
    nested.rename(nested.with_name("moved"))
    nested.symlink_to(tmp_path, target_is_directory=True)
    publish_state.recover_publications(str(alias))
    publish_state.retry_pending_publish("archive", str(alias / "archive"), startup=True)
    assert (nested.with_name("moved") / "file").read_bytes() == b"fresh"


@pytest.mark.parametrize("changed", ["destination", "stage"])
def test_recovery_preserves_changed_destination_and_staged_evidence(tmp_path, monkeypatch, changed):
    root = tmp_path / "guard"
    root.mkdir()
    target = root / "file"
    source = root / "file.part"
    target.write_bytes(b"base")
    source.write_bytes(b"verified")

    def fail(*args):
        raise OSError("pause before rename")

    with monkeypatch.context() as fault:
        fault.setattr(publish_state, "_promote", fail)
        with pytest.raises(OSError):
            publish_state.publish_file(
                "guard",
                str(root),
                str(target),
                str(source),
                _sha(b"verified"),
                {CID: 1},
                "v1",
                CID,
                0,
            )
    (parked,) = root.glob(".hsync-publish-*.part.part")
    if changed == "destination":
        target.write_bytes(b"independent edit")
    else:
        parked.write_bytes(b"changed staged data")
    with pytest.raises(OSError):
        publish_state.retry_pending_publish("guard", str(root))
    assert target.read_bytes() == (b"independent edit" if changed == "destination" else b"base")
    assert parked.is_file()


@pytest.mark.asyncio
async def test_empty_upload_does_not_resume_stale_bytes(client, temp_buckets_dir):
    root = Path(temp_buckets_dir) / "emptyresume"
    root.mkdir()
    (root / "empty.bin.part").write_bytes(b"previous file")
    response = await client.get(
        "/api/v1/buckets/emptyresume/files/upload-status",
        params={"filename": "empty.bin", "sha256sum": _sha(b""), "size": 0},
    )
    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["offset"]) == ("new", 0)
