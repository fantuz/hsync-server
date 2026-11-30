"""Tests for the server overwrite backup helper (hard link with copy fallback)."""

import os
from pathlib import Path

from hsync_common.constants import PARTIAL_DELTA_SUFFIX, PARTIAL_DOWNLOAD_SUFFIX
from hsync_common.path_validation import MAX_PATH_COMPONENT_BYTES, is_internal_name

from hsync_server import transfer_paths
from hsync_server.api.files import upload as upload_mod
from hsync_server.api.files.upload import _backup_existing_file
from hsync_server.constants import BACKUP_SUFFIX
from hsync_server.transfer_paths import transfer_sidecar


class TestBackupExistingFile:
    def test_prefers_hard_link(self, tmp_path):
        src = tmp_path / "orig.bin"
        src.write_bytes(b"previous content")
        backup = tmp_path / "orig.bin.backup"

        _backup_existing_file(str(src), str(backup))

        assert backup.read_bytes() == b"previous content"
        assert backup.stat().st_ino == src.stat().st_ino

        # Publishing a new inode (the upload path's atomic replace) must leave
        # the snapshot untouched.
        new = tmp_path / "new.bin"
        new.write_bytes(b"new content")
        os.replace(new, src)
        assert backup.read_bytes() == b"previous content"
        assert src.read_bytes() == b"new content"

    def test_falls_back_to_copy_when_link_unsupported(self, tmp_path, monkeypatch):
        src = tmp_path / "orig.bin"
        src.write_bytes(b"previous content")
        backup = tmp_path / "orig.bin.backup"

        def _no_link(*args, **kwargs):
            raise OSError("links unsupported")

        monkeypatch.setattr(upload_mod, "link", _no_link)
        _backup_existing_file(str(src), str(backup))

        assert backup.read_bytes() == b"previous content"
        assert backup.stat().st_ino != src.stat().st_ino

    def test_stale_backup_is_replaced(self, tmp_path):
        src = tmp_path / "orig.bin"
        src.write_bytes(b"previous content")
        backup = tmp_path / "orig.bin.backup"
        backup.write_bytes(b"stale")

        # A pre-existing backup makes link fail with FileExistsError; the copy
        # fallback overwrites it with the current content.
        _backup_existing_file(str(src), str(backup))

        assert backup.read_bytes() == b"previous content"

    def test_stale_self_link_is_reused(self, tmp_path):
        src = tmp_path / "orig.bin"
        src.write_bytes(b"previous content")
        backup = tmp_path / "orig.bin.backup"
        # Simulate a crash between the link and the atomic publish: the stale
        # snapshot is the same inode as the target.
        os.link(src, backup)

        _backup_existing_file(str(src), str(backup))

        # The existing link is already a valid snapshot: no SameFileError, and
        # the target must survive.
        assert backup.read_bytes() == b"previous content"
        assert backup.stat().st_ino == src.stat().st_ino
        assert src.read_bytes() == b"previous content"


def test_transfer_sidecars_switch_at_each_suffix_limit(tmp_path):
    for suffix in (PARTIAL_DOWNLOAD_SUFFIX, PARTIAL_DELTA_SUFFIX, BACKUP_SUFFIX):
        last_short = "a" * (MAX_PATH_COMPONENT_BYTES - len(suffix))
        assert transfer_sidecar(tmp_path / last_short, suffix) == str(
            tmp_path / (last_short + suffix)
        )
        first_long = tmp_path / (last_short + "a")
        compact = Path(transfer_sidecar(first_long, suffix))
        assert compact.parent == tmp_path
        assert len(compact.name.encode()) <= MAX_PATH_COMPONENT_BYTES
        assert is_internal_name(compact.name)
        assert is_internal_name(compact.stem)
        assert compact != Path(transfer_sidecar(tmp_path / (last_short + "b"), suffix))
    target = tmp_path / ("a" * MAX_PATH_COMPONENT_BYTES)
    assert (
        len(
            {
                transfer_sidecar(target, suffix)
                for suffix in (PARTIAL_DOWNLOAD_SUFFIX, PARTIAL_DELTA_SUFFIX, BACKUP_SUFFIX)
            }
        )
        == 3
    )


def test_resume_finds_an_existing_multibyte_legacy_partial(tmp_path, monkeypatch):
    # Model a volume accepting more bytes than the portable component limit.
    monkeypatch.setattr(transfer_paths, "MAX_PATH_COMPONENT_BYTES", 240)
    destination = tmp_path / ("界" * 80)
    legacy = destination.with_name(destination.name + PARTIAL_DOWNLOAD_SUFFIX)
    legacy.write_bytes(b"partial")
    assert transfer_sidecar(destination, PARTIAL_DOWNLOAD_SUFFIX) == str(legacy)
