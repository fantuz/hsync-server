# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2025 Alberto Basso

"""
Delta apply endpoint (upload delta): rebuild a file from client instructions.

The client uploads ``multipart/form-data`` with the bucket-relative ``path``,
a JSON ``metadata`` part (delta instructions + expected hashes) and the
binary literal payload. The server:

1. verifies ``base_sha256`` against the current file (409 on race),
2. validates every op against base/literal bounds and total coverage (422),
3. rebuilds into a ``.delta.part`` sibling and verifies the final SHA-256
   (422 on mismatch — the file is never corrupted in place),
4. commits the causal metadata and publication receipt, promotes the verified
   inode, then broadcasts the ``modified`` event just as a full upload does.
"""

from __future__ import annotations

import asyncio
import json
import time
from os import fsync, remove, replace
from pathlib import Path
from shutil import copy2
from typing import Annotated, Any, Literal, cast

import zstandard as zstd
from aiofiles.ospath import isfile
from aiofiles.tempfile import NamedTemporaryFile
from fastapi import Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse
from hsync_common.clock import clamp_incoming_corrected_mtime
from hsync_common.constants import (
    DELTA_MAX_LITERAL_SIZE,
    HISTORY_REASON_OVERWRITE,
    PARTIAL_DELTA_SUFFIX,
)
from hsync_common.deletions import covered_by_tree_delete
from hsync_common.delta import (
    MISMATCH_HASH,
    DeltaError,
    ReconstructionMismatch,
    reconstruct_and_verify,
)
from hsync_common.format import format_duration
from hsync_common.hashing import is_sha256_hex
from hsync_common.ids import is_valid_cid
from hsync_common.models.delta import (
    DeltaOp,
    sanitize_op_list,
    validate_op_bounds,
)
from hsync_common.models.event import Event, EventName
from hsync_common.models.version import decode_wire_vclock, relpath_in_bucket
from hsync_common.permissions import is_valid_octal_permissions
from hsync_common.protocol.rest import REST_DELTA_APPLY_SUFFIX, rest_bucket_template
from hsync_common.time_utils import conflict_timestamp
from hsync_common.transfer_paths import transfer_sidecar
from loguru import logger as log

from hsync_server.api.connection_manager import bucket_manager
from hsync_server.api.file_utils import update_file_timestamp
from hsync_server.api.files._conflicts import plan_conflict_rejection
from hsync_server.api.files.delta._util import delta_preflight
from hsync_server.api.files.upload import _flush_to_disk
from hsync_server.api.files.version_publish import record_published_version
from hsync_server.api.utils import (
    enforce_size_cap,
    ensure_disk_space,
    resolve_within_bucket,
    set_permissions,
)
from hsync_server.arbitration import (
    ArbitrationOutcome,
    arbitrate_upload,
    conflicted_copy_name,
)
from hsync_server.auth import AuthContext, verify_api_key
from hsync_server.compression import decompress_file_to_file
from hsync_server.config import get_buckets_path, get_max_upload_size
from hsync_server.exceptions import (
    ConflictError,
    ConflictLostError,
    InsufficientStorageError,
    InvalidBucketNameError,
    InvalidPathError,
    SupersededError,
    UploadError,
    ValidationError,
)
from hsync_server.exceptions import (
    FileNotFoundError as HSyncFileNotFoundError,
)
from hsync_server.file_lock_manager import get_file_lock_manager
from hsync_server.hashes import get_or_compute_sha256, get_sha256_hash
from hsync_server.history import capture_file
from hsync_server.metrics import (
    record_bytes_saved,
    record_delta_transfer,
    record_transfer_duration,
)
from hsync_server.rate_limiter import RATE_LIMIT_DELTA, limiter
from hsync_server.routers import auth_router
from hsync_server.tombstones import (
    MarkerSnapshot,
    deletion_marker_snapshot,
    destination_mutation_since,
)


def _unprocessable(detail: str, **extra: Any) -> JSONResponse:
    """422 response for malformed instructions or failed verification."""
    return JSONResponse(status_code=422, content={"detail": detail, **extra})


def _record_delta_upload(start_time: float, status: str) -> None:
    """Record a delta upload outcome and its total duration."""
    record_delta_transfer("upload", status)
    record_transfer_duration("upload", "total", time.time() - start_time)


def _parse_metadata(raw: str) -> dict[str, Any]:
    """Parse and shape-check the JSON metadata part."""
    try:
        meta = json.loads(raw)
    except ValueError as exc:
        raise ValidationError(message="Invalid delta metadata JSON") from exc
    if not isinstance(meta, dict):
        raise ValidationError(message="Invalid delta metadata shape")
    return meta


def _validate_instructions(meta: dict[str, Any]) -> tuple[str, str, int, list[DeltaOp]]:
    """Extract and validate the instruction fields from the metadata part."""
    base_sha256 = meta.get("base_sha256")
    new_sha256 = meta.get("new_sha256")
    new_size = meta.get("new_size")
    if not is_sha256_hex(base_sha256) or not is_sha256_hex(new_sha256):
        raise ValidationError(message="Invalid SHA-256 in delta metadata")
    if not isinstance(new_size, int) or isinstance(new_size, bool) or new_size < 0:
        raise ValidationError(message="Invalid new_size in delta metadata")
    # The wire literal's declared byte count: both ends report progress on it,
    # so it is part of the contract even though the rebuild does not need it.
    payload_size = meta.get("payload_size")
    if not isinstance(payload_size, int) or isinstance(payload_size, bool) or payload_size < 0:
        raise ValidationError(message="Invalid payload_size in delta metadata")
    ops = sanitize_op_list(meta.get("ops"))
    if ops is None:
        raise ValidationError(message="Invalid ops in delta metadata")
    parsed = [
        DeltaOp(
            type=cast(Literal["copy", "data"], o["type"]),
            offset=o["offset"],
            length=o["length"],
            data_offset=o["data_offset"],
        )
        for o in ops
    ]
    # Type narrowing: after validation, these are guaranteed to be the correct types
    assert isinstance(base_sha256, str)
    assert isinstance(new_sha256, str)
    return base_sha256, new_sha256, new_size, parsed


async def _resolve_delta_target(
    bucket: str, path: str
) -> tuple[str, str, bool, MarkerSnapshot | None]:
    """Resolve the base file and snapshot it before the body streams.

    The final component is NOT dereferenced: the base file is read and then
    replaced atomically. A symlink at the endpoint is a structural entry that a
    delta cannot patch (no analogue does — rsync/git recreate links, never patch
    them); it is refused explicitly so the rebuild can never turn a link into a
    regular file. The snapshot lets the final move refuse a destination that was
    deleted, renamed away or recreated while the delta ran (same contract as the
    client/P2P gates). Returns ``(file_location, bucket_root, dest_existed,
    dest_marker)``.
    """
    file_location = resolve_within_bucket(bucket, path, resolve_final=False)
    if file_location is None:
        raise InvalidPathError(details={"path": path})
    # A delta writes the destination: refuse it while a recursive delete owns
    # the tree (see hsync_common.deletions).
    if covered_by_tree_delete(file_location):
        log.debug(
            f"[TREE-DELETE] Refused a delta apply inside an in-flight delete: {file_location}"
        )
        raise ConflictError(
            message="Path is being deleted",
            details={"bucket": bucket, "filename": path},
        )
    if Path(file_location).is_symlink():
        raise ValidationError(
            message="Delta apply does not support symlink paths",
            details={"path": path},
        )
    if not await isfile(file_location):
        raise HSyncFileNotFoundError(details={"bucket": bucket, "filename": path})
    bucket_root = f"{get_buckets_path()}/{bucket}"
    dest_existed = Path(file_location).exists()
    dest_marker = deletion_marker_snapshot(bucket, bucket_root, file_location)
    return file_location, bucket_root, dest_existed, dest_marker


async def _park_literal_payload(
    file: UploadFile, file_location: str, *, compressed: bool
) -> tuple[str, int]:
    """Stream the literal payload to a temp sibling; return ``(path, size)``.

    The temp is removed before an error propagates, so the caller never has to
    track a file it was not handed; a compressed payload is decompressed in place
    under the same anti-bomb cap.
    """
    file_directory = str(Path(file_location).parent)
    literal_tmp: str | None = None
    decompressed_tmp: str | None = None
    try:
        async with NamedTemporaryFile(
            delete=False, dir=file_directory, prefix=".hsync-delta-lit-"
        ) as tmp:
            literal_tmp = str(tmp.name)
            total = 0
            while chunk := await file.read(8192):
                total += len(chunk)
                if total > DELTA_MAX_LITERAL_SIZE:
                    raise ValidationError(
                        message="Literal payload exceeds maximum size",
                        details={"max": DELTA_MAX_LITERAL_SIZE},
                    )
                await tmp.write(chunk)
            await _flush_to_disk(tmp)
        literal_size = total
        if compressed:
            # Anti decompression-bomb: expansion is hard-capped.
            decompressed_tmp = f"{literal_tmp}.decompressed"
            try:
                literal_size = await asyncio.to_thread(
                    decompress_file_to_file,
                    literal_tmp,
                    decompressed_tmp,
                    DELTA_MAX_LITERAL_SIZE,
                )
            except zstd.ZstdError as exc:
                raise ValidationError(message=f"Invalid compressed payload: {exc}") from exc
            replace(decompressed_tmp, literal_tmp)
            decompressed_tmp = None
        return literal_tmp, literal_size
    except BaseException:
        # On any failure remove every temp we created (a partial ``.decompressed``
        # is otherwise left behind in the bucket on a bad compressed payload).
        for leftover in (literal_tmp, decompressed_tmp):
            if leftover is not None:
                Path(leftover).unlink(missing_ok=True)
        raise


def _incoming_corrected_mtime(meta: dict[str, Any]) -> int:
    """Decode the ADR-0023 corrected mtime; 0 when absent or unusable."""
    raw_corrected = meta.get("corrected_mtime")
    if isinstance(raw_corrected, int) and not isinstance(raw_corrected, bool) and raw_corrected > 0:
        return int(clamp_incoming_corrected_mtime(float(raw_corrected)))
    return 0


def _raise_on_delta_conflict(
    delta_result: Any, file_location: str, part_path: str, rebuilt_sha256: str
) -> None:
    """Raise the conflict error for a rejected delta, parking/removing the artifact.

    The caller's cleanup is guarded by an existence check, so the ``.delta.part``
    path it holds need not be reset here.
    """
    rejection = plan_conflict_rejection(
        delta_result,
        kind="Delta upload",
        final_path=file_location,
        sha_prefix=rebuilt_sha256[:12],
    )
    if rejection is None:
        return
    if rejection.conflicted_path is not None:
        # Preserve the incoming bytes under the FINAL path name: the `.delta.part`
        # artifact must never leak into the synced tree (ADR-0021 canonical
        # `<stem>_conflicted_copy_…`).
        replace(part_path, rejection.conflicted_path)
    elif part_path and Path(part_path).exists():
        remove(part_path)
    raise rejection.error


async def _publish_delta(
    *,
    part_path: str,
    file_location: str,
    bucket: str,
    bucket_root: str,
    local_bucket: str,
    dest_existed: bool,
    dest_marker: Any,
    meta: dict[str, Any],
    permissions: str | None,
    cid: str,
    delta_result: Any,
    rebuilt_sha256: str,
    new_size: int,
    literal_size: int,
    rebuild_duration: float,
    start_time: float,
    path: str,
) -> JSONResponse:
    """Publish a verified delta rebuild: timestamps, atomic rename, cache, event."""
    resolution = delta_result.outcome.value
    if (
        delta_result.outcome is ArbitrationOutcome.accepted_conflict_won
        and Path(file_location).exists()
    ):
        ts = conflict_timestamp()
        conflicted = conflicted_copy_name(file_location, delta_result.loser_cid, ts)
        # Preserve the previous (losing) content before overwriting.
        copy2(file_location, conflicted)
        log.warning(
            f"Delta conflict on {path}: previous version preserved as {Path(conflicted).name}"
        )
    update_file_timestamp(part_path, str(meta.get("mtime") or ""))
    if permissions:
        await set_permissions(part_path, permissions)
    # Preserve the content this publish replaces (ADR-0057).
    await asyncio.to_thread(
        capture_file,
        bucket,
        file_location,
        bucket_dir=local_bucket,
        reason=HISTORY_REASON_OVERWRITE,
        cid=cid,
    )
    if destination_mutation_since(bucket, bucket_root, file_location, dest_existed, dest_marker):
        log.info(f"Delta apply rejected (destination changed): {file_location}")
        return JSONResponse(status_code=409, content={"detail": "destination_changed"})
    src = await record_published_version(
        bucket=bucket,
        local_bucket=local_bucket,
        file_location=file_location,
        staging_file=part_path,
        base_hash=rebuilt_sha256,
        version_id=str(meta.get("version_id") or "") or None,
        origin_cid=cid if is_valid_cid(cid) else None,
        arbitration=delta_result,
    )
    if src:
        manager = bucket_manager.get_manager(bucket)
        await manager.send_message(Event(cid, local_bucket, bucket, EventName.modified, src))
    record_delta_transfer("upload", "success")
    record_transfer_duration("upload", "apply", rebuild_duration)
    record_transfer_duration("upload", "total", time.time() - start_time)
    # Bytes saved = new file size - literal size (what was actually uploaded)
    record_bytes_saved("upload", max(0, new_size - literal_size))
    log.info(
        f"Delta apply completed for {path} ({new_size} bytes) "
        f"{format_duration(time.time() - start_time, subsecond=True)}"
    )
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "sha256": rebuilt_sha256,
            "size": new_size,
            "resolution": resolution,
        },
    )


@auth_router.post(rest_bucket_template(REST_DELTA_APPLY_SUFFIX))
@limiter.limit(RATE_LIMIT_DELTA)
async def delta_apply(
    request: Request,  # Required by rate limiter
    bucket: str,
    ctx: Annotated[AuthContext, Depends(verify_api_key)],
    path: str = Form(...),
    metadata: str = Form(...),
    file: UploadFile = File(...),
) -> JSONResponse:
    """Apply a client-computed delta to the server-side base file."""
    start_time, refusal = delta_preflight(bucket, ctx)
    if refusal is not None:
        return refusal

    literal_tmp: str | None = None
    part_path: str | None = None
    try:
        file_location, bucket_root, dest_existed, dest_marker = await _resolve_delta_target(
            bucket, path
        )

        meta = _parse_metadata(metadata)
        base_sha256, new_sha256, new_size, ops = _validate_instructions(meta)

        # The rebuild materialises `new_size` bytes on disk: enforce the same
        # size cap and free-space reserve as a full upload. Without this, N copy
        # ops (all <= base_size) can declare an arbitrarily large new_size and
        # amplify a small request into a disk-exhausting write.
        enforce_size_cap(new_size, get_max_upload_size(), label="Delta result")
        ensure_disk_space(new_size)

        cid = meta.get("cid", "delta")
        if not is_valid_cid(cid):
            raise ValidationError(message="Invalid client ID format", details={"cid": cid})
        permissions = meta.get("permissions")
        if permissions and not is_valid_octal_permissions(permissions):
            raise ValidationError(
                message="Invalid permission format", details={"permissions": permissions}
            )

        # Acquire per-file lock to serialize concurrent delta applies on the same file.
        # This prevents race conditions where multiple applies would write to the same
        # .delta.part file simultaneously.
        lock_manager = get_file_lock_manager()
        async with lock_manager.acquire(file_location):
            # 1. Race check: the base file must still be what the client saw.
            # This check MUST be inside the lock to prevent TOCTOU races.
            current_base = await get_or_compute_sha256(file_location)
            if current_base == new_sha256:
                # Idempotent apply: a concurrent upload/apply already stored the
                # exact desired content. Return success instead of rewriting the
                # file (and instead of a spurious 409 when the base moved).
                record_delta_transfer("upload", "already_applied")
                log.info(f"Delta apply already satisfied for {path} ({new_size} bytes)")
                return JSONResponse(
                    status_code=200,
                    content={
                        "status": "ok",
                        "sha256": new_sha256,
                        "size": new_size,
                        "resolution": "already_applied",
                    },
                )
            if current_base != base_sha256:
                log.info(f"Delta apply rejected (base changed): {file_location}")

                _record_delta_upload(start_time, "rejected")

                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "base_file_changed",
                        "expected_base_sha256": base_sha256,
                        "actual_base_sha256": current_base,
                    },
                )

            # Park the literal payload on disk (streamed, never fully in RAM).
            literal_tmp, literal_size = await _park_literal_payload(
                file, file_location, compressed=meta.get("compressed") is True
            )

            # 2. Validate ops against the real bounds before touching anything.
            base_size = Path(file_location).stat().st_size
            invalid = validate_op_bounds(
                ops, base_size=base_size, literal_size=literal_size, new_size=new_size
            )
            if invalid is not None:
                return _unprocessable(invalid)

            # 3. Rebuild into a .delta.part sibling, verifying hash and size in
            # the shared helper (one implementation for server, LAN master and
            # client download).
            part_path = transfer_sidecar(file_location, PARTIAL_DELTA_SUFFIX)

            rebuild_start = time.time()

            def _rebuild(target: str) -> str:
                with open(literal_tmp, "rb") as literal_stream:
                    digest = reconstruct_and_verify(
                        file_location,
                        ops,
                        literal_stream,
                        target,
                        expected_sha256=new_sha256,
                        expected_size=new_size,
                    )
                # The common helper closes and verifies its output. Match full
                # uploads' data flush before the publication receipt can commit.
                with open(target, "r+b") as rebuilt:
                    fsync(rebuilt.fileno())
                return digest

            try:
                rebuilt_sha256 = await asyncio.to_thread(_rebuild, part_path)
            except ReconstructionMismatch as mismatch:
                details = dict(mismatch.details)
                reason = str(details.pop("reason", MISMATCH_HASH))
                return _unprocessable(reason, **details)
            rebuild_duration = time.time() - rebuild_start

            # 4. Causal arbitration: compare the rebuilt version against the
            # stored one (same contract as full upload, ADR-0022).
            buckets_path = get_buckets_path()
            local_bucket = f"{buckets_path}/{bucket}"
            delta_relpath = relpath_in_bucket(file_location, local_bucket) or ""
            delta_disk_hash = get_sha256_hash(file_location)
            # The client sends the causal clock as a JSON *string* (same wire
            # contract as the full upload form field). Decode it before the
            # arbitration: parse_vclock only accepts a dict, so passing the raw
            # string would silently yield an empty clock and mark every delta
            # "superseded" by the stored version.
            raw_vclock = meta.get("vclock")
            incoming_vclock_raw = decode_wire_vclock(raw_vclock)

            incoming_corrected = _incoming_corrected_mtime(meta)
            delta_result = arbitrate_upload(
                bucket=bucket,
                relpath=delta_relpath,
                incoming_hash=rebuilt_sha256,
                incoming_vclock_raw=incoming_vclock_raw,
                incoming_version_id=str(meta.get("version_id") or ""),
                incoming_origin_cid=cid if is_valid_cid(cid) else None,
                disk_hash=delta_disk_hash,
                incoming_corrected_mtime=incoming_corrected,
            )

            _raise_on_delta_conflict(delta_result, file_location, part_path, rebuilt_sha256)

            # 5. Publish: timestamps/permissions, atomic rename, cache, broadcast.
            return await _publish_delta(
                part_path=part_path,
                file_location=file_location,
                bucket=bucket,
                bucket_root=bucket_root,
                local_bucket=local_bucket,
                dest_existed=dest_existed,
                dest_marker=dest_marker,
                meta=meta,
                permissions=permissions,
                cid=cid,
                delta_result=delta_result,
                rebuilt_sha256=rebuilt_sha256,
                new_size=new_size,
                literal_size=literal_size,
                rebuild_duration=rebuild_duration,
                start_time=start_time,
                path=path,
            )
    except (
        InvalidBucketNameError,
        InvalidPathError,
        HSyncFileNotFoundError,
        SupersededError,
        ConflictLostError,
        InsufficientStorageError,
        ValidationError,
    ):
        _record_delta_upload(start_time, "failure")
        raise
    except DeltaError as exc:
        _record_delta_upload(start_time, "failure")
        return _unprocessable("delta_apply_failed", error=exc.message)
    except Exception as exc:
        _record_delta_upload(start_time, "failure")
        log.error(f"Delta apply failed for {path}: {exc}", exc_info=True)
        raise UploadError(
            message="Delta apply failed",
            details={"path": path, "error": type(exc).__name__},
        ) from exc
    finally:
        for leftover in (literal_tmp, part_path):
            if leftover and Path(leftover).exists():
                try:
                    Path(leftover).unlink()
                except OSError:
                    log.warning(f"Cannot remove delta leftover: {leftover}")
