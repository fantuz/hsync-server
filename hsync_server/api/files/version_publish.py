# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""Publish arbitrated uploads and deltas, then capture their WebSocket event metadata."""

from __future__ import annotations

import asyncio

from hsync_common.models.file import File as LocalFile
from hsync_common.models.file import is_hidden_file

from hsync_server.arbitration import ArbitrationResult
from hsync_server.publish_state import publish_file
from hsync_server.versions import server_version_info


async def record_published_version(
    *,
    bucket: str,
    local_bucket: str,
    file_location: str,
    staging_file: str,
    base_hash: str,
    version_id: str | None,
    origin_cid: str | None,
    arbitration: ArbitrationResult,
) -> LocalFile | None:
    """Publish verified bytes and capture the committed generation for subscribers."""
    publish_file(
        bucket,
        local_bucket,
        file_location,
        staging_file,
        digest=base_hash,
        vclock=arbitration.record_vclock,
        version_id=version_id,
        origin_cid=origin_cid,
        corrected_mtime=arbitration.record_corrected_mtime,
    )
    if is_hidden_file(file_location):
        return None
    src = await asyncio.to_thread(LocalFile.get, file_location)
    if src is not None:
        src.version = server_version_info(bucket, local_bucket, file_location)
    return src
