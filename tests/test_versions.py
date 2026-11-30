"""Tests for the server SQLite version store (ADR-0025)."""

import os
import sqlite3

import pytest
from hsync_common.constants import HSYNCSTATE_FILENAME, HSYNCTOMBSTONES_FILENAME
from hsync_common.models.sqlstore import get_state_db, reset_state_db_cache

from hsync_server.tombstones import get_tombstone_store, record_deletion
from hsync_server.tombstones import reset_cache as reset_ts
from hsync_server.versions import (
    clear_version,
    get_server_cid,
    get_version_store,
    record_version,
    reset_cache,
    server_version_info,
    server_version_info_for_relpath,
)


class TestVersionStorePersistence:
    def test_durable_replacement_supersedes_failed_clear(self, tmp_path, monkeypatch):
        cid = "Cid123456789012345678"
        bucket = str(tmp_path)
        path = str(tmp_path / "a")
        other = str(tmp_path / "b")
        record_version("photos", bucket, path, "ab" * 32, {cid: 1})
        record_version("photos", bucket, other, "ac" * 32, {cid: 2})
        db = get_version_store("photos").database

        def fail(*args):
            raise sqlite3.OperationalError("injected failed clear")

        with monkeypatch.context() as fault:
            fault.setattr(db, "delete_versions", fail)
            with pytest.raises(sqlite3.OperationalError):
                clear_version("photos", bucket, path)
        record_version("photos", bucket, path, "cd" * 32, {cid: 3})
        clear_version("photos", bucket, other)
        reset_cache()
        reset_state_db_cache()
        assert get_version_store("photos").base_hash("a") == "cd" * 32

    def test_counter_folder_and_version_share_one_commit(self, tmp_path):
        store = get_version_store("photos")
        db = get_state_db(store.db_path)
        writes = []
        commits = []

        def trace(sql):
            if sql.lstrip().upper().startswith("INSERT "):
                table = sql.split("INTO ", 1)[1].split()[0]
                writes.append((table, db.conn.in_transaction))
            if sql == "COMMIT":
                commits.append(sql)

        db.conn.set_trace_callback(trace)
        try:
            record_version("photos", str(tmp_path), str(tmp_path / "a"), "ab" * 32, {"node": 7})
        finally:
            db.conn.set_trace_callback(None)
        assert {table.split("(")[0] for table, _ in writes} == {"counters", "folders", "versions"}
        assert all(in_txn for _, in_txn in writes)
        assert len(commits) == 1
        assert db.conn.execute("PRAGMA synchronous").fetchone()[0] == 2

    @pytest.mark.parametrize("failure", ["begin", "row", "commit"])
    def test_failed_record_preserves_cache_and_reopened_database(
        self, tmp_path, monkeypatch, failure
    ):
        bucket = str(tmp_path)
        path = str(tmp_path / "a")
        cid = "Cid123456789012345678"
        record_version("photos", bucket, path, "ab" * 32, {cid: 4})
        store = get_version_store("photos")
        db = get_state_db(store.db_path)
        original = store.get("a")

        def fail(*args, **kwargs):
            raise sqlite3.OperationalError("injected transaction failure")

        with monkeypatch.context() as inject:
            method = {"begin": "begin_immediate", "row": "upsert_version", "commit": "commit"}
            inject.setattr(db, method[failure], fail)
            with pytest.raises((sqlite3.OperationalError, OSError)):
                record_version("photos", bucket, path, "cd" * 32, {cid: 15})
        assert store.get("a") == original
        assert not db.conn.in_transaction
        assert db.counter("vclock") == 4
        reset_cache()
        reset_state_db_cache()
        assert get_version_store("photos").get("a") == original
        record_version("photos", bucket, path, "cd" * 32, {cid: 15})
        reset_cache()
        reset_state_db_cache()
        reopened = get_version_store("photos")
        assert reopened.base_hash("a") == "cd" * 32
        assert reopened.get("a")["vclock"] == {cid: 15}
        assert get_state_db(reopened.db_path).counter("vclock") == 15

    def test_record_survives_cache_reset(self, tmp_path):
        bucket = tmp_path / "photos"
        bucket.mkdir()
        path = bucket / "a.txt"
        path.write_text("hi")
        record_version(
            "photos", str(bucket), str(path), "ab" * 32, vclock={"Cid123456789012345678": 1}
        )
        reset_cache()
        info = server_version_info("photos", str(bucket), str(path))
        assert info is not None
        assert info["vclock"] == {"Cid123456789012345678": 1}
        assert get_version_store("photos").base_hash("a.txt") == "ab" * 32

    def test_relpath_variant_matches_the_absolute_lookup(self, tmp_path):
        bucket = tmp_path / "photos"
        bucket.mkdir()
        path = bucket / "a.txt"
        path.write_text("hi")
        record_version(
            "photos", str(bucket), str(path), "ab" * 32, vclock={"Cid123456789012345678": 1}
        )

        absolute = server_version_info("photos", str(bucket), str(path))
        relative = server_version_info_for_relpath("photos", "a.txt")
        assert absolute is not None
        assert relative is not None
        assert relative["vclock"] == absolute["vclock"] == {"Cid123456789012345678": 1}
        assert server_version_info_for_relpath("photos", "") is None
        assert server_version_info_for_relpath("photos", "missing.txt") is None

    def test_no_sidecar_in_bucket(self, tmp_path):
        bucket = tmp_path / "photos"
        bucket.mkdir()
        path = bucket / "a.txt"
        path.write_text("hi")
        record_version("photos", str(bucket), str(path), "ab" * 32)
        record_deletion("photos", str(bucket), str(bucket / "gone.txt"), sha256sum="cd" * 32)
        names = {p.name for p in bucket.iterdir()}
        assert HSYNCSTATE_FILENAME not in names
        assert HSYNCTOMBSTONES_FILENAME not in names
        assert ".hsyncfolder" not in names

    def test_server_cid_persists_beside_db(self, tmp_path, monkeypatch):
        from hsync_server import versions

        state = tmp_path / "state"
        monkeypatch.setattr(versions, "get_state_dir", lambda: str(state))
        first = get_server_cid()
        assert len(first) == 21
        assert (state / ".hsyncnodeid").is_file()
        assert get_server_cid() == first

    def test_server_cid_memoization_resets(self, tmp_path, monkeypatch):
        """Regression: the memoized server cid is invalidated by ``reset_cache``.

        ``get_server_cid`` caches the minted id in-process; a state-dir change
        (tests, tear-down) must re-read/re-mint from the new directory instead
        of serving the stale cached value.
        """
        from hsync_server import versions

        state_a = tmp_path / "state_a"
        state_b = tmp_path / "state_b"
        monkeypatch.setattr(versions, "get_state_dir", lambda: str(state_a))
        first = get_server_cid()
        assert get_server_cid() == first  # memoized within one state dir

        reset_cache()
        monkeypatch.setattr(versions, "get_state_dir", lambda: str(state_b))
        second = get_server_cid()
        assert (state_b / ".hsyncnodeid").read_text(encoding="utf-8").strip() == second
        assert get_server_cid() == second  # memoized again in the new dir

    def test_rebind_after_fork_drops_cache(self, tmp_path):
        bucket = tmp_path / "photos"
        bucket.mkdir()
        path = bucket / "a.txt"
        path.write_text("hi")
        record_version("photos", str(bucket), str(path), "ab" * 32)
        store = get_version_store("photos")
        from hsync_server import versions

        # Simulate a worker fork: the registry's recorded PID differs from the
        # current one, so the next access must drop the cached store and the
        # shared DB-handle cache before rebuilding.
        versions._registry._pid = os.getpid() + 1
        reloaded = get_version_store("photos")
        assert reloaded is not store
        assert reloaded.base_hash("a.txt") == "ab" * 32

    def test_tombstone_roundtrip(self, tmp_path):
        bucket = tmp_path / "photos"
        bucket.mkdir()
        gone = bucket / "gone.txt"
        record_deletion("photos", str(bucket), str(gone), sha256sum="cd" * 32)
        reset_ts()
        entry = get_tombstone_store("photos").get("gone.txt")
        assert entry is not None
        assert entry["sha256"] == "cd" * 32
