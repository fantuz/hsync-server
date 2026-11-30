"""
Integration tests for file operations API.
"""

import hashlib
import io
import os
from pathlib import Path

import pytest
from hsync_common.models.tombstone import tombstone_key
from httpx import AsyncClient


class TestFileUpload:
    """Tests for file upload endpoint."""

    @pytest.mark.asyncio
    async def test_upload_file(self, client: AsyncClient, temp_buckets_dir: str):
        """Upload a file to a bucket."""
        bucket_path = os.path.join(temp_buckets_dir, "uploadbucket")
        os.makedirs(bucket_path)

        # Upload file - cid is required
        file_content = b"Hello, World!"
        response = await client.post(
            "/api/v1/buckets/uploadbucket/files",
            files={"file": ("test.txt", io.BytesIO(file_content), "text/plain")},
            data={
                "cid": "TestClientX1234567890",
                "path": "",
                "permissions": "644",
                "sha256sum": hashlib.sha256(file_content).hexdigest(),
            },
        )

        assert response.status_code == 201
        data = response.json()
        assert data["info"] == "File uploaded successfully"

        uploaded_file = os.path.join(bucket_path, "test.txt")
        assert os.path.exists(uploaded_file)
        with open(uploaded_file, "rb") as f:
            assert f.read() == file_content

    @pytest.mark.asyncio
    async def test_upload_file_with_path(self, client: AsyncClient, temp_buckets_dir: str):
        """Upload a file to a subdirectory."""
        bucket_path = os.path.join(temp_buckets_dir, "uploadbucket2")
        os.makedirs(bucket_path)

        response = await client.post(
            "/api/v1/buckets/uploadbucket2/files",
            files={"file": ("nested.txt", io.BytesIO(b"nested"), "text/plain")},
            data={
                "cid": "TestClientX1234567890",
                "path": "subdir/deep",
                "permissions": "644",
                "sha256sum": hashlib.sha256(b"nested").hexdigest(),
            },
        )

        assert response.status_code == 201

        nested_file = os.path.join(bucket_path, "subdir", "deep", "nested.txt")
        assert os.path.exists(nested_file)

    @pytest.mark.asyncio
    async def test_upload_creates_directory(self, client: AsyncClient, temp_buckets_dir: str):
        """Upload creates directory structure if needed."""
        # When uploading to a new bucket, the directory is created automatically
        response = await client.post(
            "/api/v1/buckets/newbucket/files",
            files={"file": ("test.txt", io.BytesIO(b"test"), "text/plain")},
            data={
                "cid": "TestClientX1234567890",
                "path": "subdir",
                "permissions": "644",
                "sha256sum": hashlib.sha256(b"test").hexdigest(),
            },
        )

        # Upload succeeds and creates the directory structure
        assert response.status_code == 201

        expected_path = os.path.join(temp_buckets_dir, "newbucket", "subdir", "test.txt")
        assert os.path.exists(expected_path)

    @pytest.mark.asyncio
    async def test_upload_does_not_resurrect_a_destination_deleted_mid_upload(
        self, client: AsyncClient, temp_buckets_dir: str, monkeypatch
    ):
        """A destination removed mid-upload is not re-created by the commit."""
        bucket_name = "racebucket"
        bucket_path = Path(temp_buckets_dir) / bucket_name
        bucket_path.mkdir()
        target = bucket_path / "test.txt"
        target.write_bytes(b"old content")
        content = b"new content"

        from hsync_server.api.files import upload as upload_module
        from hsync_server.tombstones import record_deletion

        real_arbitrate = upload_module.arbitrate_upload

        def _arbitrate_then_remove(*args, **kwargs):
            result = real_arbitrate(*args, **kwargs)
            # The destination disappears while the upload is being processed.
            target.unlink()
            record_deletion(bucket_name, str(bucket_path), str(target), origin_cid="testcid")
            return result

        monkeypatch.setattr(upload_module, "arbitrate_upload", _arbitrate_then_remove)

        response = await client.post(
            f"/api/v1/buckets/{bucket_name}/files",
            files={"file": ("test.txt", io.BytesIO(content), "text/plain")},
            data={
                "cid": "TestClientX1234567890",
                "path": "",
                "permissions": "644",
                "sha256sum": hashlib.sha256(content).hexdigest(),
            },
        )
        assert response.status_code == 409
        assert response.json()["detail"] == "destination_changed"
        assert not target.exists()


class TestFileDownload:
    """Tests for file download endpoint."""

    @pytest.mark.asyncio
    async def test_download_file(self, client: AsyncClient, temp_buckets_dir: str):
        """Download a file from a bucket."""
        # Create bucket and file (use alphanumeric name)
        bucket_path = os.path.join(temp_buckets_dir, "downloadbucket")
        os.makedirs(bucket_path)
        file_path = os.path.join(bucket_path, "download.txt")
        with open(file_path, "w") as f:
            f.write("Download content")

        response = await client.get(
            "/api/v1/buckets/downloadbucket/files/download", params={"filename": "download.txt"}
        )

        assert response.status_code == 200
        assert response.content == b"Download content"

    @pytest.mark.asyncio
    async def test_download_nonexistent_file(self, client: AsyncClient, temp_buckets_dir: str):
        """Download non-existent file returns 404."""
        bucket_path = os.path.join(temp_buckets_dir, "downloadbucket2")
        os.makedirs(bucket_path)

        response = await client.get(
            "/api/v1/buckets/downloadbucket2/files/download", params={"filename": "missing.txt"}
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_download_compressed_streaming(self, client: AsyncClient, temp_buckets_dir: str):
        """A large compressible file is streamed zstd-compressed and round-trips (2.11)."""
        from unittest.mock import patch

        bucket_path = os.path.join(temp_buckets_dir, "compressbucket")
        os.makedirs(bucket_path)
        file_path = os.path.join(bucket_path, "big.txt")
        # Compressible content above the 10KB download threshold.
        content = ("compressible streaming download line\n" * 5000).encode()
        with open(file_path, "wb") as f:
            f.write(content)

        with patch("hsync_server.api.files.download.get_compression_enabled", return_value=True):
            response = await client.get(
                "/api/v1/buckets/compressbucket/files/download",
                params={"filename": "big.txt"},
            )

        assert response.status_code == 200
        assert response.headers.get("Content-Encoding") == "zstd"
        # The chunked compressed body carries its final (uncompressed) size so a
        # client can still show progress without the listing.
        assert response.headers.get("X-Uncompressed-Size") == str(len(content))
        # httpx transparently decodes the zstd Content-Encoding, so reaching the
        # original bytes proves the streamed body is a single, valid zstd frame
        # decodable by a real client (one-shot decompression compatibility).
        assert response.content == content

    @pytest.mark.asyncio
    async def test_download_range_is_identity(self, client: AsyncClient, temp_buckets_dir: str):
        """A Range (resume) request is served identity, so byte offsets are exact."""
        from unittest.mock import patch

        bucket_path = os.path.join(temp_buckets_dir, "rangebucket")
        os.makedirs(bucket_path)
        content = ("compressible streaming download line\n" * 5000).encode()
        with open(os.path.join(bucket_path, "big.txt"), "wb") as f:
            f.write(content)

        with patch("hsync_server.api.files.download.get_compression_enabled", return_value=True):
            response = await client.get(
                "/api/v1/buckets/rangebucket/files/download",
                params={"filename": "big.txt"},
                headers={"Range": "bytes=0-99"},
            )

        assert response.status_code == 206
        assert response.headers.get("Content-Encoding") in (None, "", "identity")
        assert response.headers.get("X-Uncompressed-Size") is None
        assert response.content == content[:100]


class TestFileList:
    """Tests for file listing endpoint."""

    @pytest.mark.asyncio
    async def test_list_files(self, client: AsyncClient, temp_buckets_dir: str):
        """List files in a bucket."""
        # Create bucket with files (use alphanumeric name)
        bucket_path = os.path.join(temp_buckets_dir, "listbucket")
        os.makedirs(bucket_path)

        for i in range(3):
            with open(os.path.join(bucket_path, f"file{i}.txt"), "w") as f:
                f.write(f"content {i}")

        response = await client.get("/api/v1/buckets/listbucket/files")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 3

    @pytest.mark.asyncio
    async def test_list_files_relative_buckets_config_yields_relpaths(
        self,
        client: AsyncClient,
        temp_buckets_dir: str,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A relative HSYNC_BUCKETS config must never leak absolute paths on the wire.

        Regression: ``get_files`` compared the (resolved, absolute) walk paths
        against a raw relative ``bucket_root``. ``File.from_dict``'s
        ``relative_to`` then failed and fell back to the verbatim ABSOLUTE
        path, which peers reject as an unsafe remote listing entry.

        Only the two modules consulted by ``get_files`` path math are switched
        to a relative config string (resolving to the very same buckets dir),
        exactly what the shipped ``./buckets`` default does inside the
        container.
        """
        from hsync_server.api import utils as utils_module
        from hsync_server.api.files import list as list_module

        bucket_path = os.path.join(temp_buckets_dir, "rellistbucket")
        os.makedirs(bucket_path)
        with open(os.path.join(bucket_path, "file0.txt"), "w") as f:
            f.write("content")

        # Relative spelling of the same absolute buckets dir.
        rel_config = os.path.relpath(temp_buckets_dir, os.getcwd())
        monkeypatch.setattr(utils_module, "get_buckets_path", lambda: rel_config)
        monkeypatch.setattr(list_module, "get_buckets_path", lambda: rel_config)

        response = await client.get("/api/v1/buckets/rellistbucket/files")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        filepath = data[0]["filepath"]
        assert filepath == "file0.txt"
        assert not filepath.startswith("/")

    @pytest.mark.asyncio
    async def test_list_files_empty_bucket(self, client: AsyncClient, temp_buckets_dir: str):
        """List files in empty bucket returns empty list."""
        bucket_path = os.path.join(temp_buckets_dir, "emptybucket")
        os.makedirs(bucket_path)

        response = await client.get("/api/v1/buckets/emptybucket/files")

        assert response.status_code == 200
        assert response.json() == []


class TestFileDelete:
    """Tests for file deletion endpoint."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("target_exists", [False, True])
    async def test_delete_symlink_preserves_target(
        self, client: AsyncClient, temp_buckets_dir: str, target_exists: bool
    ):
        bucket = Path(temp_buckets_dir, "links")
        bucket.mkdir()
        target = bucket / "target"
        if target_exists:
            target.write_bytes(b"keep me")
        link = bucket / "alias"
        link.symlink_to(target.name)

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/links/files",
            data={"cid": "TestClientX1234567890", "filename": "alias"},
        )
        assert response.status_code == 200
        assert not os.path.lexists(link)
        if target_exists:
            assert target.read_bytes() == b"keep me"
        else:
            assert not target.exists()
        markers = (await client.get("/api/v1/buckets/links/tombstones")).json()
        assert set(markers) == {tombstone_key("alias")}
        assert markers[tombstone_key("alias")]["sha256"] is None

    @pytest.mark.asyncio
    async def test_delete_file(self, client: AsyncClient, temp_buckets_dir: str):
        """Delete a file from a bucket."""
        # Create bucket and file (use alphanumeric name)
        bucket_path = os.path.join(temp_buckets_dir, "deletebucket")
        os.makedirs(bucket_path)
        file_path = os.path.join(bucket_path, "todelete.txt")
        with open(file_path, "w") as f:
            f.write("delete me")

        # delete_file requires cid and filename as form data
        # httpx.delete() doesn't support data, use request() instead
        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletebucket/files",
            data={"cid": "TestClientX1234567890", "filename": "todelete.txt"},
        )

        assert response.status_code == 200
        assert not os.path.exists(file_path)

        # Verify tombstone was recorded — a critical side-effect for sync consistency
        tombs_resp = await client.get("/api/v1/buckets/deletebucket/tombstones")
        assert tombs_resp.status_code == 200
        tombs = tombs_resp.json()
        assert len(tombs) == 1

    @pytest.mark.asyncio
    async def test_delete_removes_a_dangling_symlink(
        self, client: AsyncClient, temp_buckets_dir: str
    ):
        """The link is the entry: a missing target must not block its removal."""
        bucket_path = os.path.join(temp_buckets_dir, "deletelink")
        os.makedirs(bucket_path)
        link = os.path.join(bucket_path, "dangling.bin")
        try:
            os.symlink("missing-target.bin", link)
        except OSError:
            pytest.skip("symlink creation is not permitted on this platform")

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletelink/files",
            data={"cid": "TestClientX1234567890", "filename": "dangling.bin"},
        )

        assert response.status_code == 200
        assert not os.path.lexists(link)
        # The marker still has to be recorded, or an offline peer would
        # resurrect the path on its next reconcile.
        tombs = (await client.get("/api/v1/buckets/deletelink/tombstones")).json()
        assert len(tombs) == 1

    @pytest.mark.asyncio
    async def test_delete_removes_a_link_but_not_its_target(
        self, client: AsyncClient, temp_buckets_dir: str
    ):
        """Deleting a link removes the directory entry, never the target."""
        bucket_path = os.path.join(temp_buckets_dir, "deletelinktarget")
        os.makedirs(bucket_path)
        target = os.path.join(bucket_path, "target.bin")
        with open(target, "wb") as f:
            f.write(b"payload")
        link = os.path.join(bucket_path, "link.bin")
        try:
            os.symlink("target.bin", link)
        except OSError:
            pytest.skip("symlink creation is not permitted on this platform")

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletelinktarget/files",
            data={"cid": "TestClientX1234567890", "filename": "link.bin"},
        )

        assert response.status_code == 200
        assert not os.path.lexists(link)
        with open(target, "rb") as f:
            assert f.read() == b"payload"

    @pytest.mark.asyncio
    async def test_delete_nonexistent_file(self, client: AsyncClient, temp_buckets_dir: str):
        """Delete non-existent file returns 404."""
        bucket_path = os.path.join(temp_buckets_dir, "deletebucket2")
        os.makedirs(bucket_path)

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletebucket2/files",
            data={"cid": "TestClientX1234567890", "filename": "missing.txt"},
        )

        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_failure_does_not_leak_filesystem_path(
        self, client: AsyncClient, temp_buckets_dir: str, monkeypatch
    ):
        """An OSError message (absolute path) stays server-side."""
        bucket_path = os.path.join(temp_buckets_dir, "deletebucket3")
        os.makedirs(bucket_path)
        file_path = os.path.join(bucket_path, "x.txt")
        with open(file_path, "w") as f:
            f.write("x")

        secret_path = "/var/lib/hsync-server/buckets/private/secret.txt"

        def boom(_path):
            raise OSError(f"Permission denied: '{secret_path}'")

        monkeypatch.setattr("os.remove", boom)

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletebucket3/files",
            data={"cid": "TestClientX1234567890", "filename": "x.txt"},
        )

        assert response.status_code == 500
        assert secret_path not in response.text
        details = response.json()["details"]
        assert "error" not in details
        assert details["reason"] == "OSError"


class TestADeleteNeverKeepsTheEmptiedDirectory:
    """A folder emptied by a delete must not survive as an empty shell.

    ``GET …/dirs`` lists every directory on disk, so a shell left behind is
    advertised back to the peer that deleted the folder and its reconcile
    re-creates it: the folder came back while its files stayed deleted.
    """

    @pytest.mark.asyncio
    async def test_deleting_the_last_file_removes_its_directory(
        self, client: AsyncClient, temp_buckets_dir: str
    ):
        bucket_path = os.path.join(temp_buckets_dir, "deleteemptied")
        os.makedirs(os.path.join(bucket_path, "Crono"))
        with open(os.path.join(bucket_path, "Crono", "01.mp3"), "w") as f:
            f.write("x")

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deleteemptied/files",
            data={"cid": "TestClientX1234567890", "filename": "Crono/01.mp3"},
        )

        assert response.status_code == 200
        assert not os.path.exists(os.path.join(bucket_path, "Crono"))

    @pytest.mark.asyncio
    async def test_emptied_ancestors_are_removed_too(
        self, client: AsyncClient, temp_buckets_dir: str
    ):
        """The whole vacated chain goes, not just the immediate parent."""
        bucket_path = os.path.join(temp_buckets_dir, "deletenested")
        os.makedirs(os.path.join(bucket_path, "Album", "CD1"))
        with open(os.path.join(bucket_path, "Album", "CD1", "01.mp3"), "w") as f:
            f.write("x")

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletenested/files",
            data={"cid": "TestClientX1234567890", "filename": "Album/CD1/01.mp3"},
        )

        assert response.status_code == 200
        assert not os.path.exists(os.path.join(bucket_path, "Album"))

    @pytest.mark.asyncio
    async def test_deleting_one_of_several_files_keeps_the_directory(
        self, client: AsyncClient, temp_buckets_dir: str
    ):
        bucket_path = os.path.join(temp_buckets_dir, "deletekept")
        os.makedirs(os.path.join(bucket_path, "Crono"))
        for name in ("01.mp3", "02.mp3"):
            with open(os.path.join(bucket_path, "Crono", name), "w") as f:
                f.write("x")

        response = await client.request(
            "DELETE",
            "/api/v1/buckets/deletekept/files",
            data={"cid": "TestClientX1234567890", "filename": "Crono/01.mp3"},
        )

        assert response.status_code == 200
        assert os.path.isdir(os.path.join(bucket_path, "Crono"))
        assert os.path.exists(os.path.join(bucket_path, "Crono", "02.mp3"))
