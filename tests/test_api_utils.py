"""
Tests for API utility functions.
"""

import os
from datetime import datetime
from unittest.mock import patch

import pytest
from hsync_common.permissions import is_valid_octal_permissions, octal_to_mode

from hsync_server.api.file_utils import (
    update_file_timestamp,
)
from hsync_server.api.utils import (
    build_content_disposition,
    enforce_size_cap,
    ensure_disk_space,
    get_permissions,
    is_valid_bucket,
    open_within_bucket,
    read_request_body_capped,
    resolve_within_bucket,
    set_directory_permissions,
    set_permissions,
)
from hsync_server.exceptions import (
    FileTooLargeError,
    InsufficientStorageError,
    ValidationError,
)


class TestIsValidPermissionFormat:
    """Tests for is_valid_octal_permissions function."""

    def test_valid_file_permissions(self):
        """Valid octal permission formats."""
        assert is_valid_octal_permissions("644") is True
        assert is_valid_octal_permissions("755") is True
        assert is_valid_octal_permissions("777") is True
        assert is_valid_octal_permissions("000") is True

    def test_valid_special_bits(self):
        """Four-digit octal strings carry the special bits."""
        assert is_valid_octal_permissions("4755") is True
        assert is_valid_octal_permissions("0644") is True
        assert is_valid_octal_permissions("1777") is True

    def test_invalid_too_short(self):
        """Too short strings are invalid."""
        assert is_valid_octal_permissions("64") is False
        assert is_valid_octal_permissions("") is False

    def test_invalid_too_long(self):
        """Too long strings are invalid."""
        assert is_valid_octal_permissions("06440") is False

    def test_invalid_characters(self):
        """Invalid characters are rejected."""
        assert is_valid_octal_permissions("-rw-r--r--") is False
        assert is_valid_octal_permissions("648") is False
        assert is_valid_octal_permissions("64x") is False


class TestUpdateFileTimestamp:
    """Tests for update_file_timestamp function."""

    def test_update_with_unix_timestamps(self, tmp_path):
        """Update file with Unix timestamp strings."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        mtime = "1705320700"

        update_file_timestamp(str(temp_path), mtime)

        stat = os.stat(str(temp_path))
        # mtime is restored from the mtime argument
        assert abs(stat.st_mtime - 1705320700) < 1
        # atime mirrors mtime
        assert abs(stat.st_atime - 1705320700) < 1

    def test_update_with_iso_format(self, tmp_path):
        """Update file with ISO format strings."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        iso_time = "2024-01-15T12:30:00+00:00"

        update_file_timestamp(str(temp_path), mtime=iso_time)

        expected_ts = datetime.fromisoformat(iso_time).timestamp()
        stat = os.stat(str(temp_path))
        assert abs(stat.st_mtime - expected_ts) < 1

    def test_update_only_mtime(self, tmp_path):
        """Update only modification time."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        mtime = "1705320700"

        update_file_timestamp(str(temp_path), mtime=mtime)

        stat = os.stat(str(temp_path))
        assert abs(stat.st_mtime - 1705320700) < 1

    def test_update_no_timestamps(self, tmp_path):
        """No update when both timestamps are None."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        original_mtime = os.stat(str(temp_path)).st_mtime

        update_file_timestamp(str(temp_path), mtime=None)

        # Timestamp should be unchanged
        assert os.stat(str(temp_path)).st_mtime == original_mtime


class TestGetPermissions:
    """Tests for get_permissions function."""

    @pytest.mark.asyncio
    async def test_get_file_permissions(self, tmp_path):
        """Get permissions of a file."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        os.chmod(str(temp_path), 0o644)
        permissions = await get_permissions(str(temp_path))
        assert permissions == "644"

    @pytest.mark.asyncio
    async def test_get_directory_permissions(self, tmp_path):
        """Get permissions of a directory."""
        test_dir = tmp_path / "testdir"
        test_dir.mkdir()
        os.chmod(test_dir, 0o755)

        permissions = await get_permissions(str(test_dir))
        assert permissions == "755"

    @pytest.mark.asyncio
    async def test_get_executable_permissions(self, tmp_path):
        """Get permissions of an executable file."""
        temp_path = tmp_path / "test.sh"
        temp_path.write_text("#!/bin/bash")

        os.chmod(str(temp_path), 0o755)
        permissions = await get_permissions(str(temp_path))
        assert permissions == "755"


class TestSetPermissions:
    """Tests for set_permissions function."""

    def test_octal_to_mode(self):
        """Octal permission strings are converted to numeric mode."""
        assert octal_to_mode("664") == 0o664
        assert octal_to_mode("755") == 0o755

    def test_octal_to_mode_special_bits(self):
        """Optional leading digit and special bits are preserved."""
        assert octal_to_mode("0644") == 0o644
        assert octal_to_mode("4755") == 0o4755

    @pytest.mark.asyncio
    async def test_set_file_permissions(self, tmp_path):
        """Set permissions on a file."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        await set_permissions(str(temp_path), "664")
        stat = os.stat(str(temp_path))
        assert stat.st_mode & 0o777 == 0o664

    @pytest.mark.asyncio
    async def test_set_executable_permissions(self, tmp_path):
        """Set executable permissions on a file."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        await set_permissions(str(temp_path), "755")
        stat = os.stat(str(temp_path))
        assert stat.st_mode & 0o777 == 0o755

    @pytest.mark.asyncio
    async def test_set_numeric_permissions(self, tmp_path):
        """Numeric permissions do not collapse to chmod 000."""
        temp_path = tmp_path / "test.txt"
        temp_path.write_bytes(b"test")

        await set_permissions(str(temp_path), "644")
        stat = os.stat(str(temp_path))
        assert stat.st_mode & 0o777 == 0o644

    @pytest.mark.asyncio
    async def test_set_directory_permissions_keeps_owner_access(self, tmp_path):
        """Bucket directories must remain accessible to the server owner."""
        test_dir = tmp_path / "restricted"
        test_dir.mkdir()

        await set_directory_permissions(str(test_dir), "000")

        stat = os.stat(test_dir)
        assert stat.st_mode & 0o700 == 0o700


class TestIsValidBucket:
    """Tests for is_valid_bucket function."""

    def test_valid_bucket_names(self):
        """Valid bucket names are accepted."""
        assert is_valid_bucket("mybucket") is True
        assert is_valid_bucket("my-bucket") is True
        assert is_valid_bucket("my_bucket") is True
        assert is_valid_bucket("bucket123") is True
        assert is_valid_bucket("my-bucket_123") is True
        assert is_valid_bucket("a") is True
        assert is_valid_bucket("a1") is True

    def test_invalid_bucket_start_end(self):
        """Bucket names starting/ending with hyphen or underscore are rejected."""
        assert is_valid_bucket("-bucket") is False
        assert is_valid_bucket("bucket-") is False
        assert is_valid_bucket("_bucket") is False
        assert is_valid_bucket("bucket_") is False

    def test_invalid_bucket_with_dots(self):
        """Bucket names with dots are rejected."""
        assert is_valid_bucket("my..bucket") is False
        assert is_valid_bucket("../escape") is False
        assert is_valid_bucket("my.bucket") is False

    def test_invalid_bucket_empty(self):
        """Empty bucket name is rejected."""
        assert is_valid_bucket("") is False

    def test_invalid_bucket_special_chars(self):
        """Bucket names with special characters are rejected."""
        assert is_valid_bucket("my@bucket") is False
        assert is_valid_bucket("my bucket") is False
        assert is_valid_bucket("my/bucket") is False


class TestResolveWithinBucket:
    """Tests for resolve_within_bucket (per-bucket confinement)."""

    def test_valid_paths(self, tmp_path):
        """Valid relative paths resolve inside the bucket."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            assert resolve_within_bucket("b", "subdir") == str(
                (tmp_path / "b" / "subdir").resolve()
            )
            assert resolve_within_bucket("b", "subdir/nested") == str(
                (tmp_path / "b" / "subdir" / "nested").resolve()
            )
            # Empty and "." refer to the bucket root
            assert resolve_within_bucket("b", "") == str((tmp_path / "b").resolve())
            assert resolve_within_bucket("b", ".") == str((tmp_path / "b").resolve())

    def test_path_traversal_rejected(self, tmp_path):
        """Path traversal attempts are rejected."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            assert resolve_within_bucket("b", "../escape") is None
            assert resolve_within_bucket("b", "subdir/../../escape") is None

    def test_cross_bucket_rejected(self, tmp_path):
        """A path escaping into a sibling bucket is rejected."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            assert resolve_within_bucket("A", "../B/x") is None

    def test_backslash_and_absolute_rejected(self, tmp_path):
        """Windows separators and absolute paths are rejected."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            assert resolve_within_bucket("b", "..\\..\\evil") is None
            assert resolve_within_bucket("b", "/etc/passwd") is None

    def test_internal_names_rejected(self, tmp_path):
        """Engine-owned files are rejected."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            assert resolve_within_bucket("b", ".hsyncignore") is None
            assert resolve_within_bucket("b", "sub/.hsyncstate") is None
            assert resolve_within_bucket("b", ".hsyncfolder") is None


class TestOpenWithInBucket:
    """Tests for open_within_bucket (TOCTOU-safe per-bucket file opening)."""

    def test_opens_existing_file(self, tmp_path):
        """An existing file can be opened and read through open_within_bucket."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        (bucket_dir / "file.txt").write_text("hello")
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "file.txt", os.O_RDONLY)
        try:
            assert fd is not None
            assert os.read(fd, 1024) == b"hello"
        finally:
            os.close(fd)

    def test_rejects_path_traversal(self, tmp_path):
        """Path traversal is rejected (returns None)."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "../escape.txt", os.O_RDONLY)
        assert fd is None

    def test_rejects_escaping_intermediate_symlink(self, tmp_path):
        """An intermediate symlink that escapes the bucket is rejected."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        outside = tmp_path / "outside_dir"
        outside.mkdir()
        (outside / "secret.txt").write_text("leaked")
        (bucket_dir / "hop").symlink_to(outside, target_is_directory=True)
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "hop/secret.txt", os.O_RDONLY)
        assert fd is None

    def test_rejects_escaping_final_symlink_resolve_final_false(self, tmp_path):
        """A final symlink escaping the bucket is rejected with resolve_final=False."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        outside = tmp_path / "outside_file.txt"
        outside.write_text("secret")
        (bucket_dir / "evil").symlink_to(outside)
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "evil", os.O_RDONLY, resolve_final=False)
        assert fd is None

    def test_follows_final_symlink_with_default_resolve_final(self, tmp_path):
        """A final symlink whose target stays inside the bucket is followed."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        (bucket_dir / "real.txt").write_text("target-content")
        (bucket_dir / "link.txt").symlink_to("real.txt")
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "link.txt", os.O_RDONLY)
        try:
            assert fd is not None
            assert os.read(fd, 1024) == b"target-content"
        finally:
            os.close(fd)

    def test_file_not_found_returns_none(self, tmp_path):
        """A non-existent file returns None (not an exception)."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "nonexistent.txt", os.O_RDONLY)
        assert fd is None

    def test_bucket_root_opens_as_directory(self, tmp_path):
        """Opening the bucket root (empty rel) returns a directory fd."""
        bucket_dir = tmp_path / "b"
        bucket_dir.mkdir()
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", "", os.O_RDONLY | os.O_DIRECTORY)
        try:
            assert fd is not None
            # Reading a directory should fail with EISDIR
            try:
                os.read(fd, 1024)
                raise AssertionError("should have raised IsADirectoryError")
            except IsADirectoryError:
                pass
        finally:
            os.close(fd)

    def test_internal_name_rejected(self, tmp_path):
        """Internal sync-engine filenames are rejected."""
        with patch("hsync_server.api.utils.get_buckets_path", return_value=str(tmp_path)):
            fd = open_within_bucket("b", ".hsyncignore", os.O_RDONLY)
        assert fd is None


# =============================================================================
# Path Validation Tests
# =============================================================================


from hsync_common.path_validation import (
    FORBIDDEN_FILENAME_CHARS,
    has_control_chars,
    has_forbidden_chars,
    has_problematic_trailing,
    is_reserved_name,
    is_safe_path_component,
    is_valid_filename,
)


class TestIsValidFilename:
    """Tests for is_valid_filename function."""

    def test_valid_filenames(self):
        """Valid filenames are accepted."""
        assert is_valid_filename("file.txt") is True
        assert is_valid_filename("document.pdf") is True
        assert is_valid_filename("image-2024.png") is True
        assert is_valid_filename("data_file.csv") is True

    def test_empty_filename_rejected(self):
        """Empty filename is rejected."""
        assert is_valid_filename("") is False

    def test_forbidden_chars_rejected(self):
        """Filenames with forbidden characters are rejected."""
        assert is_valid_filename("file<name>.txt") is False
        assert is_valid_filename("file:name.txt") is False
        assert is_valid_filename('file"name.txt') is False
        assert is_valid_filename("file|name.txt") is False
        assert is_valid_filename("file?name.txt") is False
        assert is_valid_filename("file*name.txt") is False

    def test_control_chars_rejected(self):
        """Filenames with control characters are rejected."""
        assert is_valid_filename("file\x01name.txt") is False
        assert is_valid_filename("file\x1fname.txt") is False

    def test_nul_char_rejected(self):
        """Filenames with NUL character are rejected."""
        assert is_valid_filename("file\x00name.txt") is False

    def test_reserved_names_rejected(self):
        """Windows reserved names are rejected."""
        assert is_valid_filename("CON") is False
        assert is_valid_filename("PRN") is False
        assert is_valid_filename("AUX") is False
        assert is_valid_filename("NUL") is False
        assert is_valid_filename("COM1") is False
        assert is_valid_filename("LPT1") is False

    def test_reserved_names_case_insensitive(self):
        """Reserved names are rejected regardless of case."""
        assert is_valid_filename("con") is False
        assert is_valid_filename("Con") is False
        assert is_valid_filename("nul") is False

    def test_reserved_names_with_extension_rejected(self):
        """Reserved names with extensions are rejected."""
        assert is_valid_filename("NUL.txt") is False
        assert is_valid_filename("COM1.log") is False
        assert is_valid_filename("con.exe") is False

    def test_reserved_names_all_ports(self):
        """All COM and LPT port numbers are rejected."""
        for i in range(1, 10):
            assert is_valid_filename(f"COM{i}") is False
            assert is_valid_filename(f"LPT{i}") is False

    def test_reserved_names_superscript(self):
        """Superscript digit variants of COM and LPT are rejected."""
        assert is_valid_filename("COM\u00b9") is False  # COM¹
        assert is_valid_filename("COM\u00b2") is False  # COM²
        assert is_valid_filename("COM\u00b3") is False  # COM³
        assert is_valid_filename("LPT\u00b9") is False  # LPT¹

    def test_trailing_space_rejected(self):
        """Filenames with trailing space are rejected."""
        assert is_valid_filename("file.txt ") is False
        assert is_valid_filename("name ") is False

    def test_trailing_period_rejected(self):
        """Filenames with trailing period are rejected."""
        assert is_valid_filename("file.") is False
        assert is_valid_filename("name.") is False


class TestHasForbiddenChars:
    """Tests for has_forbidden_chars function."""

    def test_no_forbidden_chars(self):
        """Returns False when no forbidden chars."""
        assert has_forbidden_chars("valid_name.txt", FORBIDDEN_FILENAME_CHARS) is False

    def test_has_forbidden_chars(self):
        """Returns True when forbidden chars present."""
        assert has_forbidden_chars("file<name", FORBIDDEN_FILENAME_CHARS) is True
        assert has_forbidden_chars("file>name", FORBIDDEN_FILENAME_CHARS) is True


class TestHasControlChars:
    """Tests for has_control_chars function."""

    def test_no_control_chars(self):
        """Returns False when no control chars."""
        assert has_control_chars("valid_name.txt") is False

    def test_has_control_chars(self):
        """Returns True when control chars present."""
        assert has_control_chars("file\x01name") is True
        assert has_control_chars("file\x1fname") is True


class TestIsReservedName:
    """Tests for is_reserved_name function."""

    def test_not_reserved(self):
        """Returns False for normal names."""
        assert is_reserved_name("document.txt") is False
        assert is_reserved_name("console.log") is False  # 'console' is not reserved

    def test_reserved(self):
        """Returns True for reserved names."""
        assert is_reserved_name("CON") is True
        assert is_reserved_name("NUL.txt") is True


class TestHasProblematicTrailing:
    """Tests for has_problematic_trailing function."""

    def test_no_problematic_trailing(self):
        """Returns False when no problematic trailing."""
        assert has_problematic_trailing("file.txt") is False

    def test_trailing_space(self):
        """Returns True for trailing space."""
        assert has_problematic_trailing("file ") is True

    def test_trailing_period(self):
        """Returns True for trailing period."""
        assert has_problematic_trailing("file.") is True


class TestIsSafePathComponent:
    """Tests for is_safe_path_component function."""

    def test_valid_paths(self):
        """Valid path components are accepted."""
        assert is_safe_path_component("file.txt") is True
        assert is_safe_path_component("subdir") is True
        assert is_safe_path_component("path/to/file") is True

    def test_absolute_path_rejected(self):
        """Absolute paths are rejected."""
        assert is_safe_path_component("/etc/passwd") is False
        assert is_safe_path_component("/absolute/path") is False

    def test_windows_absolute_rejected(self):
        """Windows absolute paths are rejected."""
        assert is_safe_path_component("C:\\windows") is False
        assert is_safe_path_component("D:\\data") is False

    def test_traversal_rejected(self):
        """Path traversal attempts are rejected."""
        assert is_safe_path_component("../etc/passwd") is False
        assert is_safe_path_component("..") is False
        assert is_safe_path_component("../../etc") is False
        assert is_safe_path_component("dir/../../../etc") is False


class TestBuildContentDisposition:
    """Tests for the RFC 6266 download Content-Disposition builder."""

    def test_ascii_name_uses_quoted_form(self):
        """A plain ASCII basename keeps the simple quoted filename form."""
        assert build_content_disposition("report.txt") == 'attachment; filename="report.txt"'

    def test_latin1_accented_name_is_percent_encoded(self):
        """Any non-ASCII name takes the percent-encoded form.

        ``quote()`` passes ASCII through untouched and percent-encodes every
        non-ASCII code point, so this matches Starlette's ``FileResponse``
        (which compares ``quote(filename) != filename``): the two download
        branches advertise names identically.
        """
        assert (
            build_content_disposition("dati-\u00f1") == "attachment; filename*=utf-8''dati-%C3%B1"
        )

    def test_non_latin1_name_is_percent_encoded(self):
        """A character outside latin-1 must be emitted as filename*=utf-8''.

        Header values are serialized as latin-1, so the former quoted form
        raised UnicodeEncodeError and turned the download into a 500.
        """
        value = build_content_disposition("dati-\u010d-large")
        assert value == "attachment; filename*=utf-8''dati-%C4%8D-large"
        value.encode("latin-1")  # must be header-serializable

    def test_non_latin1_name_is_header_serializable(self):
        """Every produced value survives the latin-1 header encoding."""
        for name in ("plain", "dati-\u010d", "\u0142", "\u6d4b\u8bd5.txt", "emoji-\U0001f600"):
            build_content_disposition(name).encode("latin-1")


class TestReadRequestBodyCapped:
    """The capped reader must reject oversized bodies without buffering them."""

    @pytest.mark.anyio
    async def test_declared_length_over_cap_is_rejected_without_reading(self):
        from starlette.requests import Request

        async def _unreachable_receive():  # pragma: no cover - must not run
            raise AssertionError("body must not be read")

        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [(b"content-length", b"100")],
            },
            _unreachable_receive,
        )

        with pytest.raises(ValidationError):
            await read_request_body_capped(request, 10)

    @pytest.mark.anyio
    async def test_stream_aborts_before_draining_the_body(self):
        from starlette.requests import Request

        chunks = [b"x" * 8, b"x" * 8, b"x" * 8]
        consumed = 0

        async def receive():
            nonlocal consumed
            chunk = chunks[consumed] if consumed < len(chunks) else b""
            consumed += 1
            return {
                "type": "http.request",
                "body": chunk,
                "more_body": consumed < len(chunks),
            }

        request = Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)

        with pytest.raises(ValidationError):
            await read_request_body_capped(request, 10)

        # The third chunk was never requested: the cap tripped on the second.
        assert consumed == 2

    @pytest.mark.anyio
    async def test_body_within_cap_is_returned(self):
        from starlette.requests import Request

        async def receive():
            return {"type": "http.request", "body": b"hello", "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)

        assert await read_request_body_capped(request, 10) == b"hello"


class TestEnsureDiskSpace:
    """The shared free-space guard used by upload and delta apply."""

    def test_raises_when_below_reserve(self, monkeypatch, tmp_path):
        from hsync_server.api import utils as utils_module

        class _Settings:
            min_free_disk_space = 10**18

        monkeypatch.setattr(utils_module, "get_settings", lambda: _Settings())
        monkeypatch.setattr(utils_module, "get_buckets_path", lambda: str(tmp_path))

        with pytest.raises(InsufficientStorageError):
            ensure_disk_space(1)

    def test_noop_when_reserve_disabled(self, monkeypatch, tmp_path):
        from hsync_server.api import utils as utils_module

        class _Settings:
            min_free_disk_space = 0

        monkeypatch.setattr(utils_module, "get_settings", lambda: _Settings())
        monkeypatch.setattr(utils_module, "get_buckets_path", lambda: str(tmp_path))

        ensure_disk_space(10**18)  # must not raise


class TestEnforceSizeCap:
    """The shared anti-DoS size-cap guard (upload + delta apply)."""

    def test_raises_above_cap(self):
        with pytest.raises(FileTooLargeError):
            enforce_size_cap(11, 10, label="Delta result")

    def test_allows_at_cap(self):
        enforce_size_cap(10, 10)

    def test_non_positive_cap_means_unlimited(self):
        enforce_size_cap(10**18, 0)
