# SPDX-License-Identifier: BSD-3-Clause
"""Publication recovery at the real full-upload, delta, and status endpoints."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from hsync_common.models.sqlstore import reset_state_db_cache

from hsync_server import publish_state, tombstones, versions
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
            response = await client.post(
                f"{url}/delta/apply",
                data={"path": target.name, "metadata": json.dumps(meta)},
                files={"file": ("delta.bin", new, "application/octet-stream")},
            )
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
