# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""Black-box tests for the delta-transfer use case.

Drives the real server's delta REST endpoints using only the shared
``hsync_common.delta`` algorithm (the public wire-contract library a real
client uses) — no server internals are imported or mocked.
"""

import hashlib
import json
import os
from pathlib import Path

import httpx
import pytest

_BB_SERVER_ENABLED = os.environ.get("HSYNC_BB_SERVER") == "1"
_BB_SERVER_REASON = "Black-box server-mode tests require HSYNC_BB_SERVER=1"

pytestmark = [
    pytest.mark.skipif(not _BB_SERVER_ENABLED, reason=_BB_SERVER_REASON),
    pytest.mark.usefixtures("bb_http"),
]
import zstandard as zstd
from hsync_common.delta import apply_delta, compute_signatures, find_matches, optimal_block_size
from hsync_common.models.delta import DeltaOp


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestDeltaDownloadHappy:
    def test_delta_reconstructs_new_file_from_base(
        self, bb_upload, bb_http: httpx.Client, bb_bucket: str, tmp_path: Path
    ):
        # Given a base (v1) the client already has, and a newer version (v2)
        # on the server that differs by a single block. Each base block is
        # distinct (different fill byte) so the matcher produces clean ops.
        v1 = b"".join(bytes([i]) * 4096 for i in range(5))  # 5 distinct 4KB blocks
        v2 = v1[:4096] + bytes([255]) * 4096 + v1[8192:]  # one 4KB block changed
        assert len(v1) == len(v2)
        bb_upload(bb_http, bb_bucket, "delta.bin", v2, sha256sum=_sha(v2))
        base_path = tmp_path / "base.bin"
        base_path.write_bytes(v1)

        # When computing base signatures and requesting a download delta
        block_size = optimal_block_size(len(v1))
        sigs = compute_signatures(str(base_path), block_size)
        match = bb_http.post(
            f"/api/v1/buckets/{bb_bucket}/files/delta/signatures",
            json={
                "path": "delta.bin",
                "block_size": block_size,
                "signatures": [s.to_dict() for s in sigs],
            },
        )
        assert match.status_code == 200
        body = match.json()
        assert body["delta"] is True

        # And fetching the literal payload referenced by the token
        data_url = body["data_url"]
        data_resp = bb_http.get(data_url)
        assert data_resp.status_code == 200
        literals = data_resp.content
        if body.get("compressed"):
            literals = zstd.ZstdDecompressor().decompress(literals)

        # Then applying the ops reconstructs the server's new file exactly
        ops = [
            DeltaOp(
                type=o["type"], offset=o["offset"], length=o["length"], data_offset=o["data_offset"]
            )
            for o in body["instructions"]["ops"]
        ]
        out_path = tmp_path / "rebuilt.bin"
        apply_delta(str(base_path), ops, literals, str(out_path))
        assert out_path.read_bytes() == v2
        assert _sha(out_path.read_bytes()) == body["new_sha256"]


class TestDeltaNegative:
    def test_invalid_token_returns_404(self, bb_http: httpx.Client, bb_bucket: str):
        # Given a non-existent delta data token
        # When fetching it
        r = bb_http.get(f"/api/v1/buckets/{bb_bucket}/files/delta/data/not-a-real-token")

        # Then the server reports it as not found
        assert r.status_code == 404

    def test_signatures_for_missing_file_returns_404(self, bb_http: httpx.Client, bb_bucket: str):
        # Given a bucket with no such file
        # When requesting its delta signatures
        r = bb_http.get(
            f"/api/v1/buckets/{bb_bucket}/files/delta/signatures", params={"path": "nope.bin"}
        )

        # Then the server reports it as not found
        assert r.status_code == 404

    def test_delta_disabled_returns_404(self, start_live_server, bb_upload):
        # Given a server with delta transfer disabled
        with start_live_server({"HSYNC_DELTA_ENABLED": "false"}) as (base, api_key):
            auth = {"Authorization": f"Bearer {api_key}"}
            with httpx.Client(base_url=base, headers=auth, timeout=15.0) as c:
                bucket = "bbnodelta"
                assert c.post("/api/v1/buckets", params={"bucket": bucket}).status_code == 201
                assert bb_upload(c, bucket, "f.bin", b"x" * 100).status_code == 201

                # When requesting delta signatures
                r = c.get(
                    f"/api/v1/buckets/{bucket}/files/delta/signatures", params={"path": "f.bin"}
                )

                # Then the endpoint reports not found with the delta-disabled
                # detail (not a missing-file 404)
                assert r.status_code == 404
                assert r.json().get("detail") == "delta_disabled"


class TestDeltaApplyHappy:
    """POST /api/v1/buckets/{bucket}/files/delta/apply — upload-side delta."""

    @pytest.mark.parametrize("at_limit", [False, True], ids=["short", "limit"])
    def test_delta_apply_reconstructs_file_from_base(
        self,
        bb_upload,
        bb_http: httpx.Client,
        bb_bucket: str,
        bb_sample,
        tmp_path: Path,
        at_limit: bool,
    ):
        # Given a base file (v1) already on the server, and a newer version (v2)
        # that differs by one block
        s = bb_sample(suffix=".bin", prefix="apply", size=0)
        filename = "d" * 251 + ".bin" if at_limit else s.name
        v1 = b"".join(bytes([i]) * 4096 for i in range(5))
        v2 = v1[:4096] + bytes([255]) * 4096 + v1[8192:]
        bb_upload(bb_http, bb_bucket, filename, v1, sha256sum=_sha(v1))
        base_path = tmp_path / "base.bin"
        base_path.write_bytes(v1)

        # When computing the upload delta (ops + literals) from v1 → v2
        block_size = optimal_block_size(len(v1))
        sigs = compute_signatures(str(base_path), block_size)
        ops, literals = find_matches(v2, sigs, block_size)
        metadata = {
            "cid": "bbclient0001bbcltBB10",
            "base_sha256": _sha(v1),
            "new_sha256": _sha(v2),
            "new_size": len(v2),
            "block_size": block_size,
            "compressed": False,
            "payload_size": len(literals),
            "ops": [op.to_dict() for op in ops],
        }
        r = bb_http.post(
            f"/api/v1/buckets/{bb_bucket}/files/delta/apply",
            data={"path": filename, "metadata": json.dumps(metadata)},
            files={"file": ("literal", literals, "application/octet-stream")},
        )

        # Then the server reconstructs v2 and reports success
        assert r.status_code == 200, f"{r.status_code} {r.text}. {s.ctx}"
        body = r.json()
        assert body["status"] == "ok"
        assert body["sha256"] == _sha(v2)
        assert body["size"] == len(v2)

        # And downloading the file returns the reconstructed v2 content
        dl = bb_http.get(
            f"/api/v1/buckets/{bb_bucket}/files/download",
            params={"filename": filename, "cid": "bbclient0001bbcltBB10"},
        )
        assert dl.status_code == 200, f"download failed: {dl.status_code}. {s.ctx}"
        assert dl.content == v2, f"reconstructed file mismatch. {s.ctx}"


class TestDeltaApplyNegative:
    def test_delta_apply_on_missing_base_returns_404(self, bb_http: httpx.Client, bb_bucket: str):
        # Given a file that does not exist on the server
        # When applying a delta to it
        metadata = {
            "cid": "bbclient0001bbcltBB10",
            "base_sha256": _sha(b""),
            "new_sha256": _sha(b"x"),
            "new_size": 1,
            "block_size": 4096,
            "compressed": False,
            "payload_size": 1,
            "ops": [{"type": "data", "offset": 0, "length": 1, "data_offset": 0}],
        }
        r = bb_http.post(
            f"/api/v1/buckets/{bb_bucket}/files/delta/apply",
            data={"path": "no_such_base.bin", "metadata": json.dumps(metadata)},
            files={"file": ("literal", b"x", "application/octet-stream")},
        )

        # Then the server reports the base file as not found
        assert r.status_code == 404
