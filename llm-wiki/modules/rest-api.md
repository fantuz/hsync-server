# HSYNC Server — REST API (`api/`)

All paths are prefixed `/api/v1` from the shared SSOT
(`hsync-common/hsync_common/protocol/rest.py::REST_API_PREFIX`). Endpoints attach to
`auth_router` (Bearer key) unless noted; `public_router` serves health/time and
the WebSocket endpoint only.
Human-oriented flow diagrams: `../docs/internal/architecture.md`; the machine-readable REST
contract is the generated OpenAPI snapshot in `hsync-common` (`hsync-common/hsync_common/protocol/rest/openapi.json`).

The route decorators do not hard-code literals: they use the shared path names in
`hsync_common.protocol.rest` (`REST_*` constants, `rest_bucket_template`,
`rest_delta_data_path`, `REST_BUCKET_EVENTS_PATH_TEMPLATE`). `REST_PATH_TEMPLATES`
is asserted **byte-for-byte** against the committed snapshot by
`hsync-common/tests/test_protocol_rest.py`, so the server, the snapshot and the
client mirrors cannot drift.

## Endpoint map

| Method + path | Handler | Auth | Rate limit |
| ------------- | ------- | ---- | ---------- |
| `GET /buckets/{bucket}` | `buckets.get_bucket` (`hsync_server/api/buckets.py::get_bucket`) | key | default |
| `POST /buckets` | `buckets.create_bucket` (`hsync_server/api/buckets.py::create_bucket`) | key | default |
| `DELETE /buckets/{bucket}` | `buckets.delete_bucket` (`hsync_server/api/buckets.py::delete_bucket`) | admin | default |
| `GET /buckets/{bucket}/files` | `files/list.get_files` (`hsync_server/api/files/list.py::get_files`) | key | default |
| `GET /buckets/{bucket}/files/upload-status` | `files/list.get_upload_status` (`hsync_server/api/files/list.py::get_upload_status`) | key | default |
| `GET /buckets/{bucket}/dirs` | `files/list.get_dirs` (`hsync_server/api/files/list.py::get_dirs`) | key | default |
| `GET /buckets/{bucket}/tombstones` | `files/list.get_tombstones` (`hsync_server/api/files/list.py::get_tombstones`) | key | default |
| `POST /buckets/{bucket}/tombstones` | `files/list.post_tombstones` (`hsync_server/api/files/list.py::post_tombstones`) | key | default |
| `POST /buckets/{bucket}/files` | `files/upload.upload_file` (`hsync_server/api/files/upload.py::upload_file`) | key | upload |
| `GET /buckets/{bucket}/files/download` | `files/download.download_file` (`hsync_server/api/files/download.py::download_file`) | key | download |
| `PATCH /buckets/{bucket}/files` | `files/rename.rename_file` (`hsync_server/api/files/rename.py::rename_file`) | key | default |
| `PATCH /buckets/{bucket}/files/permissions` | `files/permissions.patch_file_permissions` (`hsync_server/api/files/permissions.py::patch_file_permissions`) | key | default |
| `POST /buckets/{bucket}/symlinks` | `files/symlinks.create_symlink` (`hsync_server/api/files/symlinks.py::create_symlink`) | key | default |
| `DELETE /buckets/{bucket}/files` | `files/delete.delete_file` (`hsync_server/api/files/delete.py::delete_file`) | key | default |
| `GET /buckets/{bucket}/members` | `members.list_members` (`hsync_server/api/members.py::list_members`) | key (owner/admin) | default |
| `POST /buckets/{bucket}/members` | `members.grant_member` (`hsync_server/api/members.py::grant_member`) | key (owner/admin) | default |
| `DELETE /buckets/{bucket}/members/{client_id}` | `members.revoke_member` (`hsync_server/api/members.py::revoke_member`) | key (owner/admin) | default |
| `POST /buckets/{bucket}/owner` | `members.transfer_or_reclaim_owner` (`hsync_server/api/members.py::transfer_or_reclaim_owner`) | key (owner/admin) | default |
| `GET /buckets/{bucket}/presence` | `presence.get_presence` (`hsync_server/api/presence.py::get_presence`) | key | default |
| `GET /buckets/{bucket}/files/delta/signatures` | `files/delta.signatures.get_delta_signatures` (`hsync_server/api/files/delta/signatures.py::get_delta_signatures`) | key | delta |
| `POST /buckets/{bucket}/files/delta/signatures` | `files/delta.signatures.post_delta_signatures` (`hsync_server/api/files/delta/signatures.py::post_delta_signatures`) | key | delta |
| `POST /buckets/{bucket}/files/delta/apply` | `files/delta.apply.delta_apply` (`hsync_server/api/files/delta/apply.py::delta_apply`) | key | delta |
| `GET /buckets/{bucket}/files/delta/data/{token}` | `files/delta.data.get_delta_data` (`hsync_server/api/files/delta/data.py::get_delta_data`) | key | delta |
| `GET /api/v1/admin/clients` | `admin.list_clients` (`hsync_server/api/admin.py::list_clients`) | admin | admin |
| `POST /api/v1/admin/clients` | `admin.create_client` (`hsync_server/api/admin.py::create_client`) | admin | admin |
| `POST /api/v1/admin/clients/{client_id}/rotate-key` | `admin.rotate_key` (`hsync_server/api/admin.py::rotate_key`) | admin | admin |
| `PATCH /api/v1/admin/clients/{client_id}/expiry` | `admin.set_expiry` (`hsync_server/api/admin.py::set_expiry`) | admin | admin |
| `POST /api/v1/admin/clients/{client_id}/disable` | `admin.disable_client` (`hsync_server/api/admin.py::disable_client`) | admin | admin |
| `POST /api/v1/admin/clients/{client_id}/enable` | `admin.enable_client` (`hsync_server/api/admin.py::enable_client`) | admin | admin |
| `DELETE /api/v1/admin/clients/{client_id}` | `admin.delete_client` (`hsync_server/api/admin.py::delete_client`) | admin | admin |
| `GET /api/v1/admin/buckets` | `admin.list_all_buckets` (`hsync_server/api/admin.py::list_all_buckets`) | admin | admin |
| `POST /api/v1/admin/buckets` | `admin.create_bucket_on_behalf` (`hsync_server/api/admin.py::create_bucket_on_behalf`) | admin | admin |
| `GET /api/v1/admin/buckets/{bucket}/history` | `admin.list_bucket_history` (`hsync_server/api/admin.py::list_bucket_history`) | admin | admin |
| `POST /api/v1/admin/buckets/{bucket}/history/{entry_id}/restore` | `admin.restore_bucket_history_entry` (`hsync_server/api/admin.py::restore_bucket_history_entry`) | admin | admin |
| `GET /health` | `health.root` (`hsync_server/api/health.py::root`) | none | — |
| `GET /api/v1/time` | `health.get_time` (`hsync_server/api/health.py::get_time`) | none | — |
| `GET /metrics` | `metrics.metrics_endpoint` (`hsync_server/metrics.py::metrics_endpoint`) | key | — |
| `WS /buckets/{bucket}/events/{cid}` | `events.ws_events` (`hsync_server/api/events.py::ws_events`) | key (auth frame) | — |

`GET /health` accepts an optional `size` query param (bounded to
`HEALTH_MAX_PROBE_BYTES`, `hsync_server/api/health.py::HEALTH_MAX_PROBE_BYTES`): it returns that many NUL bytes so
the client's autotune can measure throughput (`measure_bandwidth_active`).

**Bucket creation is explicit.** Only the upload endpoint creates a missing
bucket on the fly (`hsync_server/api/authz.py::ensure_bucket_access`); every
other bucket-scoped endpoint calls `hsync_server/api/authz.py::check_bucket_access`,
which answers 404 both for a missing bucket and for one the caller has no
membership on (existence is never leaked). The auto-create delegates the
ownership decision to the same
`hsync_server/bucket_provisioning.py::create_bucket` used by `POST /buckets` and
the admin CLI, so a request that loses a creation race (a second worker, the
admin CLI) gets `ConflictError` and only re-checks membership: it never rolls
back a directory another writer created. The same call passes
`enforce_quota=True`, so a first upload cannot slip a new bucket past
`HSYNC_MAX_BUCKETS_PER_ACCOUNT` (`BucketQuotaExceededError`, 403, nothing
created). A client sync starts with the listing,
so a bucket that does not exist must be created first — `POST /buckets` (the
creator becomes the owner, 409 when it exists) or `hsync-server admin bucket
create`. The desktop offers that creation from Settings and the wizard's
connection test (`hsync-desktop/hsync_desktop/engine/probes.py::create_server_bucket`).
Default (no `size`) is the empty 200 readiness probe.

Rate-limit values: `hsync_server/config.py::get_rate_limit_default` /
`hsync_server/config.py::get_rate_limit_upload` / `hsync_server/config.py::get_rate_limit_download` /
`hsync_server/config.py::get_rate_limit_admin` / `hsync_server/config.py::get_rate_limit_delta`.

## Buckets (`api/buckets.py` + `bucket_provisioning.py`)

- Name validation via `is_valid_bucket_name` (shared SSOT,
  `hsync_common.path_validation`) → `InvalidBucketNameError`.
- Per-account bucket quota: `create_bucket` refuses with `403`
  (`BucketQuotaExceededError`, `HSYNC-3005`) when the owner already owns
  `get_max_buckets_per_account` (`hsync_server/config.py::get_max_buckets_per_account`);
  `0` = unlimited. It is enforced when the caller passes
  `enforce_quota=True` — the two self-service paths, `POST /buckets` and the
  upload auto-create — and skipped by the admin CLI and the admin
  create-on-behalf endpoint. The check runs before `mkdir`, so a refusal leaves
  no directory behind. It is a **policy** cap, not a hard invariant: two
  creations racing across processes (a second worker, the admin CLI) can both
  read the same count and land one bucket over — the same count-then-create
  window the endpoint always had.
- Filesystem + ownership logic lives in `bucket_provisioning.py`, the single
  path shared by the REST endpoint AND the local admin CLI
  (`admin bucket create` / `admin bucket delete`, `__main__.py`):
  - `create_bucket` (`hsync_server/bucket_provisioning.py::create_bucket`) mkdir under
    `get_buckets_path()` + `AuthStore.set_owner_on_create`; on ownership
    failure the orphan directory is withdrawn with `rmdir` before raising
    `DeleteError`, so only a still-empty directory is removed and payload bytes
    are never deleted. This is the single ownership decision for the REST
    endpoint, the upload auto-create and the admin CLI.
    Existing name → `ConflictError` (REST maps it to 409). The admin
    create-on-behalf endpoint (`api/admin.py`) delegates here too, so it
    inherits the same name validation and orphan rollback.
    When the caller is root (the packaged admin CLI), the new directory adopts
    the buckets root's uid/gid (`hsync_server/bucket_provisioning.py::_adopt_root_ownership`)
    so the service user can write inside it; the REST path is a no-op there.
  - `delete_bucket` (`hsync_server/bucket_provisioning.py::delete_bucket`) validates the name, then
    delegates to `AuthStore.delete_bucket` (DB rows + `shutil.rmtree`). With
    `delete_files=False` it calls `AuthStore.delete_bucket_db` only — the CLI
    exposes it as `admin bucket delete --bucket <name> --db-only` to clean up
    "ghost" rows whose directory no longer exists.
- `buckets.py` only translates outcomes to HTTP: create catches
  `ConflictError` → 409, delete re-raises for the standard handler mapping
  (the REST endpoint never uses `delete_files=False`). The REST delete runs the
  blocking `delete_bucket` (whole-tree `shutil.rmtree` + DB rows) on a worker
  thread (`asyncio.to_thread`, `hsync_server/api/buckets.py::delete_bucket`) so a large bucket cannot stall
  the event loop; the admin CLI path stays synchronous (it has no loop to free).
  A concurrent delete that loses the race (directory already gone when the
  removal runs) maps to 404, not 500 (`hsync_server/bucket_provisioning.py::delete_bucket`).
- **Test isolation net**: `tests/conftest.py` adds autouse
  `no_tests_touch_real_repo_state`, which snapshots the repository's real
  `state/server/` and `buckets/` around each test and fails the
  offending test on any mutation (protection against test rows leaking into
  the developer's real DB).
- Missing bucket → `BucketNotFoundError` (`hsync_server/exceptions.py::BucketNotFoundError`).

## Upload (`hsync_server/api/files/upload.py::upload_file`)

Multipart form fields: `cid, file, path, ctime, mtime, sha256sum, permissions`
(default `664`), resumable fields `offset, size, compressed, compressed_size`,
and causal version fields `vclock` (JSON-encoded vector clock), `version_id`
(ADR-0022) and `corrected_mtime` (ADR-0023; the uploader's offset-corrected
modification time, 0 ⇒ unknown ⇒ hash fallback). Behavior:
- Filename validated/sanitized (`is_valid_filename`/`sanitize_filename` from
  `hsync_common.path_validation`); internal engine names
  (`.hsyncignore`/`.hsyncfolder`/`.hsyncstate`/`.hsynctombstones`, `*.part`) rejected with
  `InvalidFilenameError`; `cid` format checked with `is_valid_cid`.
- `sha256sum` is a **required** form field and must be a well-formed 64-hex
  digest (`is_sha256_hex`): the received bytes must hash to it
  (`hmac.compare_digest`) or the upload fails with `ChecksumMismatchError`.
- **Causal arbitration** (`arbitration.py`): the incoming version is compared
  against the stored version for the path (inside the per-file
  `FileLockManager`). Outcomes: `accepted`/`accepted_conflict_won` (201 with
  `resolution` and a `version` object carrying the recorded merged `vclock`
  and `corrected_mtime`), `superseded` (409, stale ancestor, no copy),
  `conflict_lost` (409, incoming loses tie-break, bytes preserved as
  conflicted copy). The chronological tie-break (ADR-0023) uses the incoming
  corrected mtimes (a version with none carries `0`): higher wins, while a
  missing value, a tie or a difference inside the fixed one-second guard falls
  back to SHA-256. The server's own clock trust never gates it (ADR-0054): the
  producer withholds the value when it cannot vouch for its clock.
- **Destination re-validation** (upload and delta apply): the destination is
  snapshotted (`existed_at_start` + tombstone marker, `tombstones.deletion_marker_snapshot`)
  before the body streams and re-checked right before the atomic commit
  (`tombstones.destination_mutation_since`). A destination deleted, renamed away
  or deleted-and-recreated while the body ran is answered `409 destination_changed`
  and the temp artifact is discarded — the commit never resurrects a removed
  name or clobbers a recreated file.
- Compressed uploads are **not resumable**: `compressed=true` with
  `offset > 0` is rejected up-front (the resumable path never decompresses).
- Subdir path and filename confined to the bucket via `resolve_within_bucket`
  (`hsync_server/api/utils.py::resolve_within_bucket`) — rejects cross-bucket escapes (`../other-bucket/x`).
- Resumable: `offset > 0` appends to a `.part` file; full write flushed via
  `_flush_to_disk` → `fsync` (`hsync_server/api/files/upload.py::_flush_to_disk`). In-flight temp files are
  dot-prefixed (`.hsync-upload-*`), so they never appear in `/files` listings.
  The append phase is **serialized per path** (`FileLockManager.acquire` on the
  `.part` path; the arbitration lock below keys the final path, so the two never
  collide). When the `.part` holds a different size than the offset the peer
  probed — a duplicate writer appended bytes, or the `.part` is gone because the
  completing writer renamed it — the server keeps the `.part`, never writes the
  client's body, and answers `202` with the **true** offset
  (`hsync_server/api/files/upload.py::_resync_upload_response`, mirroring the P2P master):
  the client re-probes `upload-status` and resumes (or restarts).
- **Full-length filenames**: `hsync-common/hsync_common/transfer_paths.py::transfer_sidecar` keeps the readable sibling name while it fits. Overflow artifacts use the filename digest, the transfer role and a reserved double `.part` suffix in the same directory. Status, upload, download fallback, delta, history and maintenance resolve the same paths. Backup pruning identifies compact snapshots from a surviving primary. `hsync_server/arbitration.py::conflicted_copy_name` bounds visible conflict-copy names and retains the shared conflict marker.
- **Overwrite backup**: when the target already exists, its previous content is
  snapshotted to `<path>.backup` by `_backup_existing_file` (`hsync_server/api/files/upload.py::_backup_existing_file`) — a
  hard link (O(1), same inode) with a `copy2` fallback when the filesystem has
  no link support or a stale backup blocks the link. The publish uses an atomic
  `replace` onto a new inode, so the snapshot never aliases the new content.
  The snapshot is only a **fallback** for the download endpoint when the primary
  is absent (see the download section below): normal downloads serve the primary,
  which the atomic publish keeps whole, and preferring the transient backup would
  be a TOCTOU that can 500 when the uploader removes it mid-request.
- Optional zstd payload expanded with `decompress_file_to_file`
  (`hsync_server/compression.py::decompress_file_to_file`, capped via `decompress_stream`) in a worker thread
  (`asyncio.to_thread`): the compressed temp file is decompressed
  chunk-by-chunk into a second temp file which is then renamed over it, so
  neither side is ever fully buffered in memory nor is the event loop
  stalled; the cap is the declared `size` (anti decompression-bomb) and a
  decompressed size different from `size` is rejected.
- Full upload and delta apply share `hsync_server/publish_state.py::publish_file`.
  The bucket transaction records the version, clock floor, tombstone removal
  and the name and identity of the verified staging file. An atomic rename
  consumes the staging file and the hash cache is updated. The handler
  captures the published model for the WebSocket broadcast afterwards.
  `retry_pending_publish` checks the receipt on authorized requests and at
  startup. It verifies the SHA-256 before replaying an interrupted rename.
- Size guard `get_max_upload_size()` (`hsync_server/config.py::get_max_upload_size`) → `FileTooLargeError`.
- **Filename policy** (`hsync_server/api/files/upload.py::_validate_upload_request`): the wire
  `filename` is validated with `is_valid_filename` — the portable policy shared
  with the client — and refused with `400`/`HSYNC-1007` when it is outside it
  (forbidden characters, trailing dot/space, a reserved name). The server never
  renames an upload: a renamed copy would stop matching the sender's.
- **Same-SHA metadata branch** (`hsync_server/api/files/upload.py::upload_file`): when the uploaded content
  hash equals the on-disk hash, the server does NOT reject the upload — it
  updates the file timestamp from the incoming `ctime`/`mtime`, then compares
  the incoming permissions against the stored file and, on a divergence,
  applies the new mode (`set_permissions`, sanitized) and re-broadcasts a
  `modified` event to the other connected clients, responding
  `200 {"info": "Permissions updated"}` (no byte rewrite, no version bump).
  Identical content with no metadata change keeps the
  `409 File already present` response. The metadata apply + `modified` re-broadcast is
  the shared `apply_metadata_to_existing_file` helper
  (`hsync_server/api/files/permissions.py::apply_metadata_to_existing_file`), also used by the dedicated `PATCH` endpoint.
- **`PATCH …/files/permissions`** (`hsync_server/api/files/permissions.py::patch_file_permissions`):
  metadata-only convergence (chmod and/or touch).
  Query params `filename` (validated with `is_valid_filename`; a path
  outside the portable policy is refused with `400`/`HSYNC-1007`),
  optional `mtime` (ADR-0023 corrected Unix timestamp), `vclock` (JSON-encoded
  effective vector clock) and `version_id`. Applies whatever diverges WITHOUT
  any file payload, records the change as a real causal version
  (`record_version`, so listings and future events advertise the new metadata
  instead of the peer re-detecting the divergence every sync) and re-broadcasts
  a causal `modified` event; `200 {"info": "Metadata updated"}` on change (or
  `"info": "Metadata already current"` when identical), `404` when the file
  does not exist, `400` on invalid permissions/path/name/vclock. Used by the
  client as the first-choice path for content-unchanged metadata uploads so a
  chmod or a plain `touch` on a large file never re-sends its bytes. Applying
  an mtime preserves the cached content digest so the next same-SHA upload
  still hits the dedup skip.
- **`GET …/dirs`** (`hsync_server/api/files/list.py::get_dirs`): directory metadata
  listing `[{"path": <bucket-relative>, "permissions": <octal>}, …]` in the
  deterministic per-directory walk order (`hsync-common/hsync_common/listing.py::iter_dir_entries`,
  siblings sorted, the tree not globally sorted — the same contract as
  `/files`); skips hidden dirs and dir-symlinks. Directories carry no content
  hash and never appear in `/files`, so this listing feeds the clients'
  download-only directory-permission converge.
- Permissions applied via `set_permissions` (`hsync_server/api/utils.py::set_permissions`), a
  `to_thread` wrapper over `hsync_common.permissions.apply_remote_permissions` —
  special bits (setuid/setgid/sticky) stripped, owner rwx floor for directories.
- Wire-supplied mtimes clamped to `now + 300 s` (SSOT
  `hsync-common/hsync_common/constants.py::CORRECTED_MTIME_MAX_FUTURE_SKEW`, imported in
  `api/file_utils.py` as `MTIME_MAX_FUTURE_SKEW_SECONDS`).
- Broadcasts an `added` event to bucket subscribers, skipping hidden files
  (see [websocket.md](websocket.md)).
- **No path leak on errors**: error responses never expose absolute
  filesystem paths. The 409 "file already present" returns a bucket-relative
  path; `UploadError.details` carries only the exception type name (not
  `str(e)`, which typically embeds absolute paths); the resume-missing-partial
  error carries no `partial_file` field. Full diagnostics remain
  in the server log (`log.error(..., exc_info=True)`).
- **Duration logging**: the `[UPLOAD]` success log includes the wall-clock
  duration via `format_duration(..., subsecond=True)` — e.g.
  `[UPLOAD] "bucket/path/file" (CID: abc) in 1.2s`.

## Download (`hsync_server/api/files/download.py::download_file`)

Streams the file; supports zstd via `compression.async_compress_stream`
(`hsync_server/compression.py::async_compress_stream`) when `get_compression_enabled()`
(`hsync_server/config.py::get_compression_enabled`); the
compression itself runs on a dedicated worker pool (see
`llm-wiki/modules/infrastructure.md#compression-compressionpy`), not the event
loop. The `filename` is confined with `resolve_within_bucket` (full resolve): a
symlink whose target stays inside the bucket is served **transparently**
(static-server semantics — this endpoint serves content on demand), while one
whose target escapes the bucket fails the confinement and is rejected (400).
Symlinks are *replicated* structurally via the WS `symlink` event and
`POST /symlinks`, never through this content endpoint. Missing file →
`FileNotFoundError` (`hsync_server/exceptions.py::FileNotFoundError`).

Readers always receive a **complete** file: the primary is served (every writer
publishes through an atomic `replace`, so a concurrent overwrite is observed as
the old or the new inode, never a partial one — the session returns the complete
previous version while an upload is in flight). The transient `<path>.backup`
snapshot is used only when the primary is absent, never preferred: picking it
first would be a TOCTOU, because the uploader can remove it between the
existence check and the stat / checksum / response and turn a benign concurrent
overwrite into a 500. A file removed between the stat and the checksum read
maps to the same `FileNotFoundError` (404).

> **Coding contract**: the response body carries no HTTP content coding other
> than `identity` or `Content-Encoding: zstd` (ADR 0010). The route is excluded
> from `TransferAwareGZipMiddleware` (`hsync_server/middleware.py::TransferAwareGZipMiddleware`), so a client that
> advertises gzip still receives the exact bytes with an ordinary
> `Content-Length` — clients abort a transfer on any other coding, and chunked
> gzip would invalidate the `Range`/resume offsets. The same exclusion applies
> to the delta literal payload (`files/delta/data/{token}`).

Accepts an optional `cid` query parameter (sent by the client) that is included
in the `[DOWNLOAD]` log line for request attribution. The log is deferred to a
`BackgroundTasks` callback so it can include the actual transfer duration
(measured from request start to last byte sent) via
`format_duration(..., subsecond=True)` — e.g.
`[DOWNLOAD] "bucket/file" (1500000 bytes) in 5.2s`.

## Presence (`api/presence.py`)

`GET /buckets/{bucket}/presence` returns the display-ready `{connected, total}`
pair for a bucket: `total` counts the non-admin bucket members
(`AuthStore.get_share_member_ids`), `connected` counts those members with a
live WebSocket on this worker (`BucketConnectionManager.presence_counts`). The
same pair is broadcast as a `presence` WebSocket frame on every join/leave
(see [websocket.md](websocket.md)) and, in p2p mode, advertised by the master
through the `connected` TXT value. Access follows `check_bucket_access` (404
when the bucket does not exist or the caller is not a member).

## List / upload-status / tombstones (`api/files/list.py`)

The `/files` and `/dirs` listings are **streamed** (`StreamingResponse` over a
sync generator, `hsync-common/hsync_common/listing.py::iter_json_array`, batched
in 64 KiB chunks): the body is a chunked JSON
array produced one entry at a time, so the server holds O(directory fanout + one
entry) instead of one dict per file. The generator is iterated on a worker thread, so the per-file
metadata read (`File.get`, `hsync-common/hsync_common/models/file.py::File.get`: stat + blocking
SHA-256 on a cache miss) neither blocks the loop nor needs a per-file
`asyncio.to_thread` hop. Entries are emitted in deterministic **path order**; a
consumer collects the whole array and applies the `mtime` (oldest-first) priority
locally. A failure mid-walk truncates the array (invalid JSON), so a consumer
fails loudly instead of acting on a partial listing.

`File.get` offloads elsewhere, and where the flow stays on the loop **on
purpose**: upload (`upload.py`) and delta apply (`apply.py`) capture their
broadcast metadata on a worker thread **inside the per-path FileLockManager
section**, so the broadcast describes exactly the generation that upload
published (no lock released → no same-path interleaving). The pre-delete hash
(`delete.py`) and the permission-only convergence read (`permissions.py`)
remain synchronous: offloading them would open an event-loop window in which a
same-path upload could mix generations into the tombstone/event metadata —
correctness over loop-freedom.

**Writes inside a tree being deleted are refused.** While a recursive `deleted`
event removes a tree, its window is open (`hsync-common/hsync_common/deletions.py::covered_by_tree_delete`), and the
upload, delta-apply, rename-destination and symlink endpoints answer
`409 Conflict` (`ConflictError`, `HSYNC-3004`, message `Path is being deleted`)
instead of recreating what the deleting peer removed: the server's `rmtree`
would otherwise fail with `ENOTEMPTY` and abandon a half-deleted tree. The
refusal is transient — the peer re-offers the content once the removal
completed, so a client retries on its next reconcile rather than treating the
409 as a permanent rejection. The publisher-side contract is in
[websocket.md](websocket.md#deleted-event-semantics).


- `get_files` (`hsync_server/api/files/list.py::get_files`) streams the bucket walk, skipping
  hidden/sentinel/`.part` files (`is_hidden_file`, `is_hidden_dir`,
  `PARTIAL_DOWNLOAD_SUFFIX`) and file-symlinks whose target escapes the bucket
  (`is_safe_symlink_target`, so `secret -> /etc/passwd` never leaks its
  hash/metadata through the listing), attaching cached hashes
  (`get_sha256_hash`, `hsync_server/hashes.py::get_sha256_hash`) and the version-store join,
  in path order.
- `get_upload_status` (`hsync_server/api/files/list.py::get_upload_status`) reports existing `.part` size for resume.
  **p2p parity**: the same endpoint is served by p2p masters too — Python
  (`hsync-client/hsync_client/p2p_server.py::_handle_upload_status`) and Android
  (`P2PServer.kt`, `handleUploadStatus`) — so the client resume logic works
  uniformly in both server mode and P2P mode.
- `get_tombstones` (`hsync_server/api/files/list.py::get_tombstones`) returns the bucket's tombstone entries from
  `get_tombstone_store` (`hsync_server/tombstones.py::get_tombstone_store`); the `POST` counterpart records
  client-side deletions into the same store. Its body is streamed with a 50 MB
  cap (`read_request_body_capped`, `hsync_server/api/utils.py::read_request_body_capped`) so a hostile member cannot
  buffer an unbounded body; an oversized body is a 400.

## Rename (`hsync_server/api/files/rename.py::rename_file`)

`PATCH …/files?src=&dst=&cid=[&expected_sha256&mtime&permissions]` — the
zero-byte move a peer uses when it renamed a file while it was offline
(ADR-0044). The same contract is served by the p2p master
(`hsync-client`'s `p2p_server._handle_rename`), so one request shape covers both
transports.

- Both endpoints go through `resolve_within_bucket(..., resolve_final=False)`
  (untrusted, bucket-confined, final component never dereferenced). A symlink
  source is refused with 400: links replicate structurally through
  `POST /symlinks`, never as a move.
- `dst` must not exist (409, never an overwrite) and an `expected_sha256` that
  no longer matches the source is a 409 — the caller then falls back to a normal
  upload. The whole check+move runs without an `await` in between, so on the
  single event loop it is atomic with respect to other requests (same reasoning
  as the delete endpoint).
- `hsync_server/rename_state.py::move_and_record` saves the intended move in
  the bucket's state DB before replacing the path. A filesystem error leaves
  the source's prior markers intact. `hsync_server/rename_state.py::recover_pending_renames`
  settles pending moves at startup by checking the recorded file identity.
  The private SQLite journal holds the two relative paths while the move is
  pending. A backup of the database or its write-ahead log can retain them.
  The tombstone API continues to expose hashed paths.
  For a completed move, a transaction records the source tombstones
  (`hsync_server/tombstones.py::record_path_deletion`; a directory mints one per descendant
  through `hsync_server/tombstones.py::record_deletion_tree`, which the delete handler shares),
  then `hsync_server/versions.py::move_version` / `hsync_server/versions.py::move_version_prefix` carry the
  stored clock to the destination unchanged (a rename is not an edit) and
  `clear_deletion` / `clear_deletion_tree` drop stale destination markers.
- The delete endpoint unlinks symbolic links, including dangling links, and
  records a marker for the link path without reading its target.
- The response is `{info, file, version}` — the destination listing entry plus
  the carried `VersionInfo` the caller records as its new merge base (a rename
  never ticks a clock). Metadata (`mtime`, sanitized `permissions`) is applied so
  the move converges what an upload would have carried, and the SHA-256 cache is
  primed for the new path instead of re-hashing the moved file.
- A `renamed` event goes to every connected peer (originator CID attached), so
  online peers apply a local move; offline peers pair the resulting
  delete+download on the client side.

## Delete (`hsync_server/api/files/delete.py::delete_file`)

Removes the file (for a symlink path, the **link itself**, never its target —
final component left unresolved by the confinement), drops its hash
(`del_sha256_hash`, `hsync_server/hashes.py::del_sha256_hash`), records a tombstone (`record_deletion`,
`hsync_server/tombstones.py::record_deletion`), removes the directories the deletion
emptied (`prune_empty_dirs`, `hsync_server/api/file_utils.py::prune_empty_dirs`), and
broadcasts a `deleted` event. Directories carry no tombstone, so a deleted folder
converges through its **absence**: `GET …/dirs` lists every directory on disk, and
keeping the emptied shell (an "intentional empty folder") advertises it back to the
peer that deleted it, whose reconcile re-creates it — the folder came back while its
files stayed deleted. An intentional empty folder carries a `.hsynckeep`, so it is
never empty and survives the prune; the bucket root is never removed. The delta apply
endpoint (`delta/apply.py`) **refuses symlink paths with 400**: a delta
patches file content and must never turn a symlink into a regular file.

**A link exists even when its target does not.** The REST endpoint, the shared
core (`hsync_server/maintenance.py::delete_path_state`) and the live `deleted`
handler (`hsync_server/api/events_handlers/handlers.py::handle_deleted_event`)
test the entry with `is_symlink() or exists()`, because `exists()` follows the
link: a dangling link is a real entry, so it is deleted (and tombstoned) instead
of being reported as missing. The handler also accepts a **directory-shaped**
event whose path is a link: it unlinks the entry through the shared
`_remove_entry` helper, never `rmtree` (a dir-symlink is a link; `rmtree` refuses
it and the walk behind it marks nothing), so the deletion of a dir-symlink
converges instead of failing. The returned model is the link path's and is
`None` for a dangling link, which has no content identity — the deletion then
converges through the marker, not through a broadcast. This mirrors the p2p
master (`hsync-client/hsync_client/p2p_server.py::P2PEndpointMixin._handle_delete`).

## Delta Transfer (`api/files/delta/`)

Delta transfer endpoints (rsync-style block sync) for efficient file updates.
See `../docs/delta-transfer.md` for user-facing documentation.

| Method + path | Handler | Auth | Rate limit |
| ------------- | ------- | ---- | ---------- |
| `GET /buckets/{bucket}/files/delta/signatures` | `delta.signatures.get_delta_signatures` (`hsync_server/api/files/delta/signatures.py::get_delta_signatures`) | key | delta |
| `POST /buckets/{bucket}/files/delta/signatures` | `delta.signatures.post_delta_signatures` (`hsync_server/api/files/delta/signatures.py::post_delta_signatures`) | key | delta |
| `POST /buckets/{bucket}/files/delta/apply` | `delta.apply.delta_apply` (`hsync_server/api/files/delta/apply.py::delta_apply`) | key | delta |
| `GET /buckets/{bucket}/files/delta/data/{token}` | `delta.data.get_delta_data` (`hsync_server/api/files/delta/data.py::get_delta_data`) | key | delta |

**Causal version & idempotence**: `delta_apply` decodes the incoming `vclock`
JSON string (the same wire contract as the full-upload form field) before
`arbitrate_upload`; passing the raw string makes `parse_vclock` return an empty
clock, so every delta looks `superseded` (409) once the server has a version.
When the current file already matches the delta's target `new_sha256`, the apply
is an idempotent 200 with `resolution: already_applied` (no rewrite and no
spurious base-changed 409).

**Concurrency**: The `delta_apply` endpoint uses a per-file lock manager
(`file_lock_manager.py`) to serialize concurrent delta applies on the same file.
Signature computation and matching (`compute_signatures`, `find_matches_file`),
literal compression and token issuance all run on **asyncio worker threads**
(`asyncio.to_thread`) so the event loop never blocks. Two shared caches are
cross-thread by design: `_signature_cache` (`hsync_server/api/files/delta/signatures.py::_signature_cache`, TTL 300 s,
FIFO cap 64, guarded by `_signature_cache_lock` — computed outside the lock)
and `delta_token_store` (`hsync_server/api/files/delta/tokens.py::delta_token_store`, a binding of
the shared `hsync-common/hsync_common/delta/token_store.py::DeltaTokenStore`; its
`threading.RLock` is held around
issue/lookup/consume/discard/cleanup so the token-cap and storage checks are
atomic). Regression coverage: `tests/test_concurrency_hardening.py`.
This prevents race conditions where multiple clients would write to the same
`.delta.part` file simultaneously. The lock is acquired before the base file
race check and released after the atomic rename, ensuring that the entire
apply operation is atomic with respect to other delta applies on the same file.
Publishing a rebuilt version reuses the same
`hsync_server/api/files/version_publish.py::record_published_version` call as
the full-upload endpoint, including its crash recovery and broadcast model.

**Caps and limits**:
- `POST /delta/signatures` body size: max 50 MB (`_MAX_SIGNATURES_BODY_SIZE`,
  `hsync_server/api/files/delta/signatures.py::_MAX_SIGNATURES_BODY_SIZE`),
  enforced by streaming (`read_request_body_capped`) so the body is never fully
  buffered first.
- `POST /delta/apply` result size: bounded by `get_max_upload_size()` and the
  same free-space reserve as a full upload (shared `enforce_size_cap` +
  `ensure_disk_space`, `hsync_server/api/utils.py::enforce_size_cap`). An over-cap `new_size` is a 400
  (`FileTooLargeError`), and a reserve breach is a 507 (`InsufficientStorageError`);
  otherwise N copy ops (each within `base_size`) could declare an arbitrarily
  large `new_size` and amplify a small request into a disk-filling write.
- Global request body: `MaxRequestSizeMiddleware` (`hsync_server/middleware.py::MaxRequestSizeMiddleware`) rejects any
  HTTP body over `get_max_request_body_size()` with 413 at the ASGI boundary
  (before parsing and before auth); see `infrastructure.md`.
- Total temp file storage: max 10 GB (`DELTA_MAX_TEMP_STORAGE_BYTES`,
  `hsync_server/api/files/delta/tokens.py::DELTA_MAX_TEMP_STORAGE_BYTES`)
- Active tokens: max 1000 (`DELTA_MAX_ACTIVE_TOKENS`,
  `hsync_server/api/files/delta/tokens.py::DELTA_MAX_ACTIVE_TOKENS`)
- Token TTL: 300s (configurable via `HSYNC_DELTA_TOKEN_TTL`)

**Metrics**: All delta endpoints record Prometheus metrics (see `metrics.py`):
transfer counts by status, bytes saved, duration by phase, block change ratios,
active tokens gauge, temp storage gauge. The `delta_apply` success log also
includes the wall-clock duration via `format_duration(..., subsecond=True)`.

## Shared helpers (`api/utils.py`, `api/file_utils.py`, `api/files/version_publish.py`)

- `api/utils.py`: bucket validation, `resolve_within_bucket` per-bucket
  confinement (`hsync_server/api/utils.py::resolve_within_bucket`), permission get/set
  (`hsync_server/api/utils.py::get_permissions` / `hsync_server/api/utils.py::set_permissions` / `hsync_server/api/utils.py::set_directory_permissions`,
  thin `to_thread` wrappers over `hsync_common.permissions`), free-space guard
  (`hsync_server/api/utils.py::ensure_disk_space`, over `hsync_common.disk.check_free_space`
  in bytes — `Settings.min_free_disk_space` is bytes, the client's is MB).
- `api/file_utils.py`: sentinel handling (`hsync-common/hsync_common/models/sentinel.py::is_sentinel_file` /
  `hsync_server/api/file_utils.py::ensure_sentinel_in_dir`), empty-dir cleanup (`hsync_server/api/file_utils.py::cleanup_empty_dir`),
  timestamp updates with far-future clamp (`hsync_server/api/file_utils.py::update_file_timestamp`).
- `api/files/version_publish.py` contains `record_published_version`, the
  full-upload and delta wrapper that captures the model after publication.

> Validation primitives are reused from `hsync_common` (path_validation,
> permissions); do not reimplement them here (DRY rule, `AGENTS.md`).
