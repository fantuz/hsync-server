# HSYNC Server — Infrastructure & cross-cutting

Config, security, rate limiting, hashing, compression, errors, logging. Most leaf
helpers are thin wrappers over `hsync_common`; check there first (DRY, `AGENTS.md`).

## Configuration (`config.py`)

- `Settings(BaseSettings)` (`hsync_server/config.py::Settings`) — pydantic-settings model; all knobs are
  `HSYNC_*` env vars. Singleton via `get_settings()` (`hsync_server/config.py::get_settings`).
- `min_free_disk_space` (`hsync_server/config.py::Settings.min_free_disk_space`) is stored in
  **bytes** (default `MIN_FREE_DISK_SPACE_DEFAULT`) but its env value is a size
  string with an explicit unit — `HSYNC_MIN_FREE_DISK_SPACE=500MB` — parsed by
  `parse_size` (`hsync-common/hsync_common/format.py::parse_size`) in
  `validate_min_free_disk_space` (`hsync_server/config.py::Settings.validate_min_free_disk_space`).
  A bare non-zero number is rejected (it would be silently read as bytes), an
  empty value falls back to the shared default, and `0` disables the guard.
- `load_env_file` (`hsync_server/config.py::load_env_file`) loads a dotenv before settings resolve.
- Network exposure: `host` (`hsync_server/config.py::Settings.host`) defaults to
  `DEFAULT_BIND_ADDRESS` (`hsync_server/constants.py::DEFAULT_BIND_ADDRESS`, loopback), so
  the API is unreachable from the network until the operator binds a routable
  interface (`HSYNC_HOST` or `--host`, resolved by
  `hsync_server/__main__.py::_resolve_bind_host_port`). `allow_plaintext`
  (`hsync_server/config.py::Settings.allow_plaintext`) gates the cleartext case:
  `main()` refuses to start when TLS is off **and** the bind is not loopback
  (`hsync_server/__main__.py::_is_loopback_host`) unless it is set — the only
  sanctioned use is a backend whose sole reachable path is a TLS terminator.
  The container image sets `HSYNC_HOST=0.0.0.0` for its own namespace; `docker.sh`
  publishes the plaintext port on loopback only and passes the opt-in.
- Packaged conffile: a frozen (`.deb`/`.rpm`) process loads
  `SYSTEM_CONFIG_FILE` (`hsync_server/constants.py::SYSTEM_CONFIG_FILE`) at startup
  through `_load_system_env_file` (`hsync_server/__main__.py::_load_system_env_file`),
  for the serve command and the `admin` subcommands alike; an explicit
  `--env-file` replaces it, a source checkout never reads it, and a conffile the
  caller cannot read (root-only) stops a CLI run instead of falling back to the
  built-in defaults. The packaged unit runs the daemon as `_hsync-server` and lets
  systemd read the root-only file as root via `EnvironmentFile=`; when those
  settings are already in the environment (`hsync_server/__main__.py::_config_injected_by_systemd`),
  the daemon's own failed read is tolerated instead of aborting the service.
- Storage defaults: `_STORAGE_ROOT` (`hsync_server/config.py::_STORAGE_ROOT`) is the
  project root in a checkout and the CWD in a frozen build (the PyInstaller
  bundle directory is read-only); `buckets`/`state_dir` are canonicalised by
  `Settings.resolve_storage_paths` (`hsync_server/config.py::Settings.resolve_storage_paths`).
  `main()` (`hsync_server/__main__.py::main`) rejects a missing buckets directory
  with an actionable CLI error before uvicorn starts, so the lifespan preload
  (`hsync_server/hashes.py::set_sha256_hashes`) is never reached with a bad path.
- Typed accessors (used everywhere instead of touching `Settings` directly):
  `get_port` (`hsync_server/config.py::get_port`),
  `get_host` (`hsync_server/config.py::get_host`) / `get_allow_plaintext`
  (`hsync_server/config.py::get_allow_plaintext`),
  `get_workers` (`hsync_server/config.py::get_workers`),
  `get_buckets_path` (`hsync_server/config.py::get_buckets_path`),
  `get_state_dir` (`hsync_server/config.py::get_state_dir`),
  `get_admin_key` (`hsync_server/config.py::get_admin_key`), `get_max_upload_size` (`hsync_server/config.py::get_max_upload_size`),
  `get_max_request_body_size` (`hsync_server/config.py::get_max_request_body_size`; derives `max_upload_size + 64 MiB` when
  `max_request_body_size` is 0; 0 = uncapped),
  `get_compression_enabled` (`hsync_server/config.py::get_compression_enabled`), SSL getters
  (`hsync_server/config.py::get_ssl_enabled` / `::get_ssl_certfile` / `::get_ssl_keyfile` / `::get_ssl_cert_dir`),
  WS getters (`hsync_server/config.py::get_ws_auth_timeout` / `::get_ws_heartbeat_interval` /
  `::get_ws_heartbeat_timeout` / `::get_ws_max_connections` / `::get_ws_max_connections_per_ip`),
  rate-limit getters (`hsync_server/config.py::get_rate_limit_default` / `::get_rate_limit_upload` /
  `::get_rate_limit_download` / `::get_rate_limit_ws_messages` / `::get_rate_limit_admin` / `::get_rate_limit_delta`),
  `get_tombstone_ttl_days` (`hsync_server/config.py::get_tombstone_ttl_days`), delta getters (`hsync_server/config.py::get_delta_enabled`,
  `hsync_server/config.py::get_delta_token_ttl` only — worthwhileness is client-side
  (`hsync_common` constants), so the server has no min-file-size / change-ratio
  knobs).
- Validation sets: `VALID_LOG_LEVELS` (`hsync_server/config.py::VALID_LOG_LEVELS`), `VALID_LOG_FORMATS` (`hsync_server/config.py::VALID_LOG_FORMATS`).
- Admin-key validity (64 lowercase hex) enforced by a field_validator at load
  time; the `lifespan` creates the built-in admin account (`hsync_server/main.py::lifespan`).
- Response disclosure: `expose_version_headers` (`hsync_server/config.py::Settings.expose_version_headers`
  → `HSYNC_EXPOSE_VERSION_HEADERS`, default `false`) gates the
  `X-Server-Version`/`X-Protocol-Version` headers in `VersionMiddleware`; protocol
  enforcement does not depend on it. The uvicorn banner is disabled
  (`server_header=False`, `hsync_server/__main__.py::main`), and enabling
  `enable_docs` on a non-loopback bind logs a warning
  (`hsync_server/__main__.py::_is_loopback_host`).
- Delta transfer config that **takes effect**: `delta_enabled` (default
  `true`), `delta_token_ttl` (300s), `rate_limit_delta` ("100/minute").

## Authentication (`auth.py` + `auth_store/`)

`verify_api_key` (`hsync_server/auth.py::verify_api_key`) — Bearer account token `hs_<id>_<secret>`; scrypt
verify against the account store (`auth_store/`) with a KDF cache (SHA-256 of
the token → `(account_id, generation, key_kind, prior_key_hash)`) and a
per-request DB re-check of status/generation/expiry. A cached **prior** entry is
trusted only while the account's current `prior_key_hash` matches the cached
fingerprint: a later rotation replaces the prior secret, so the entry stops
matching and falls through to a full verify — a rotated-out key cannot survive
the next grace window, while repeated requests within one grace window still
skip scrypt. `key_prefix` (8 hex) is logged instead of the secret. Wired as a
router-level dependency on `auth_router`; `require_admin` (`hsync_server/auth.py::require_admin`) gates `admin_router`.
Bucket membership is enforced by `check_bucket_access` (`hsync_server/api/authz.py::check_bucket_access`).

## Rate limiting (`rate_limiter.py`)

- slowapi `limiter` + `rate_limit_exceeded_handler` (`hsync_server/rate_limiter.py::rate_limit_exceeded_handler`), wired in
  `hsync_server/main.py::app`.
- Client IP resolution honoring trusted proxies: `get_client_ip` (`hsync_server/rate_limiter.py::get_client_ip`)
  and `resolve_client_ip` (`hsync_server/rate_limiter.py::resolve_client_ip`, WebSocket slots) use the
  rightmost untrusted `X-Forwarded-For` hop (`hsync_server/rate_limiter.py::_rightmost_untrusted_hop`), so a
  client-supplied prefix cannot spoof the IP; `TRUSTED_PROXIES` (`hsync_server/rate_limiter.py::TRUSTED_PROXIES`
  ← `config.get_trusted_proxies` `hsync_server/config.py::get_trusted_proxies`).
- Limits: `hsync_server/config.py::get_rate_limit_default` / `::get_rate_limit_upload` /
  `::get_rate_limit_download` / `::get_rate_limit_ws_messages`.
- WS message budget: `TokenBucket` (`hsync_server/rate_limiter.py::TokenBucket`), `create_ws_message_bucket` (`hsync_server/rate_limiter.py::create_ws_message_bucket`),
  parsed from `WS_MESSAGES_DEFAULT` via `_parse_ws_rate` (`hsync_server/rate_limiter.py::_parse_ws_rate`).

## SSL / TLS (`ssl_utils.py`)

- The server TLS identity follows the shared service-identity model (ADR-0037):
  **ECDSA P-256**, an **unencrypted** PKCS#8 key (`0600`) in a `0700` directory,
  and a **20-year** validity (`DEFAULT_CERT_VALIDITY_DAYS =
  SERVICE_CERT_VALIDITY_DAYS`, `hsync_server/ssl_utils.py::DEFAULT_CERT_VALIDITY_DAYS`). `generate_self_signed_cert`
  (`hsync_server/ssl_utils.py::generate_self_signed_cert`) builds the subject/SANs locally and
  persists the pair through the shared `hsync_common.ssl_utils.write_pem_keypair`
  (owner-only key/dir, `0o644` certificate because clients must receive it); the
  certificate is authenticated by fingerprint pinning, not a passphrase, so no
  key password is configured.
- `ensure_certificates` (`hsync_server/ssl_utils.py::ensure_certificates`) persists a cert/key pair under `get_ssl_cert_dir()` so the
  fingerprint is stable across restarts (pinning by clients); `get_ssl_config`
  (`hsync_server/ssl_utils.py::get_ssl_config`) returns the uvicorn SSL kwargs gated by `get_ssl_enabled()`.
- **Two transport topologies** (server TLS is optional):
  (1) behind a TLS-terminating reverse proxy → `get_ssl_enabled()` is `false`, the
  server listens on plain HTTP, and `TRUSTED_PROXIES` gates `X-Forwarded-For`
  (`hsync_server/rate_limiter.py::TRUSTED_PROXIES`); (2) built-in TLS on a trusted LAN → `get_ssl_enabled()`
  is `true` and uvicorn terminates HTTPS/WSS with the persisted self-signed cert.
  Clients always use `https://`/`wss://` in both cases. User-facing description:
  `../docs/internal/architecture.md` (Transport and TLS).
- `hsync-server admin tls fingerprint` (`__main__.py`, `tls_app`) prints the
  persisted certificate's `sha256:<hex>` (`fingerprint_from_der`,
  `hsync_common.ssl_utils`) for the out-of-band step clients use with
  `hsync trust server add`; `--json` emits `{fingerprint, certificate}`. It reads
  `get_ssl_certfile()` (explicit) or `get_ssl_cert_dir()/server.crt`, and exits
  non-zero when TLS is disabled or the certificate is missing.
- `hsync-server admin tls rotate [--hostname NAME]` regenerates the persisted
  cert/key, then **re-reads the pair it wrote**, verifies it with
  `hsync_common.ssl_utils.verify_keypair_matches` (`hsync_server/__main__.py::tls_rotate`) and
  prints the fingerprint derived from the re-parsed certificate (the
  auto-generated identity only — an explicit
  `HSYNC_SSL_CERTFILE`/`HSYNC_SSL_KEYFILE` is refused). Rotation is **explicit,
  not hot**: the command writes the files, but a running server keeps serving the
  certificate loaded at bind, so the operator must restart and then verify the
  *served* fingerprint (`hsync trust server fingerprint <host>`); both the
  command output and `docs/operations.md` state this. `admin tls fingerprint`
  reads the persisted **file** and is therefore not a served-certificate check.
  Startup logs a warning when the served certificate is within
  `_CERT_EXPIRY_WARN_DAYS` (30, `hsync_server/__main__.py::_CERT_EXPIRY_WARN_DAYS`) of expiry.

## Hash cache (`hashes.py`)

In-memory `FILE_HASHES: dict[str, tuple[str, int, int, int]]` (`hsync_server/hashes.py::FILE_HASHES`)
mapping `sha256(filepath) -> (file_sha256, mtime_ns, ctime_ns, size)`, bounded as an LRU:
past `FILE_HASHES_MAX_SIZE` (`hsync_server/hashes.py::FILE_HASHES_MAX_SIZE`, 100 000) the
least-recently-used entry is evicted. The map is keyed by every path the server
lists or accepts, so an unbounded map would grow with the whole file population;
a fresh or moved file is only ever a cache miss, never a wrong result. A fresh
read marks the entry most-recently-used, and a stale mtime/size on read drops
it. `set_sha256_hash` (`hsync_server/hashes.py::set_sha256_hash`) captures
the current (mtime_ns, size) with the digest; `get_sha256_hash` (`hsync_server/hashes.py::get_sha256_hash`) serves the
digest **only while the file's current `(mtime_ns, ctime_ns, size)` matches the
captured triple** (`ctime_ns` catches a rewrite that restores mtime and size) —
a changed or vanished file drops the stale entry and returns `None`, so
callers (download checksum header, upload dup-skip, delta race check) always
recompute instead of trusting an outdated checksum. Every access to `FILE_HASHES` is serialized by `_hashes_lock`
(`hsync_server/hashes.py::_hashes_lock`): since the provider routes listing
lookups here, the map is read from anyio worker threads while the event loop
mutates it, and the LRU touch/eviction are compound operations.
`register_sha256_cache_provider`
(`hsync_server/hashes.py::register_sha256_cache_provider`, called from
`hsync_server/main.py::lifespan` before the preload) installs this cache as
hsync-common's `File.get` provider, so the file listing reads the preloaded
digests (fresh on `mtime_ns`/`size`) instead of hashing into hsync-common's
separate 10k LRU. `set_sha256_hashes`
(`hsync_server/hashes.py::set_sha256_hashes`) walks the buckets tree at startup (called from `hsync_server/main.py::lifespan`) for fast
duplicate detection without recompute. `del_sha256_hash` (`hsync_server/hashes.py::del_sha256_hash`) removes an
entry.

## Prometheus metrics (`metrics.py`)

Delta transfer operations expose Prometheus metrics for monitoring:

- `hsync_delta_transfer_total` (`hsync_server/metrics.py::hsync_delta_transfer_total`): Counter for delta transfer attempts (labels:
  `direction` = upload/download, `status` = success/failure/rejected/conflict)
- `hsync_delta_bytes_saved` (`hsync_server/metrics.py::hsync_delta_bytes_saved`): Counter for bytes saved by delta transfer vs full
  transfer (label: `direction`)
- `hsync_delta_transfer_duration_seconds` (`hsync_server/metrics.py::hsync_delta_transfer_duration_seconds`): Histogram of transfer duration by phase
  (labels: `direction`, `phase` = signatures/match/apply/data/total)
- `hsync_delta_block_change_ratio` (`hsync_server/metrics.py::hsync_delta_block_change_ratio`): Histogram of block change ratios (label:
  `direction`) — helps identify when files are too different for delta
- `hsync_delta_active_tokens` (`hsync_server/metrics.py::hsync_delta_active_tokens`): Gauge for currently active download tokens
- `hsync_delta_temp_storage_bytes` (`hsync_server/metrics.py::hsync_delta_temp_storage_bytes`): Gauge for total bytes used by temp files

Metrics are recorded in the delta endpoints (`signatures.py`, `apply.py`, `data.py`,
`tokens.py`) and exposed via the authenticated `/metrics` route
(`hsync_server/metrics.py::metrics_endpoint` — any valid account token, not public). Helper functions: `record_delta_transfer` (`hsync_server/metrics.py::record_delta_transfer`), `record_bytes_saved`
(`hsync_server/metrics.py::record_bytes_saved`), `record_transfer_duration` (`hsync_server/metrics.py::record_transfer_duration`), `record_change_ratio`
(`hsync_server/metrics.py::record_change_ratio`), `update_active_tokens` (`hsync_server/metrics.py::update_active_tokens`), `update_temp_storage`
(`hsync_server/metrics.py::update_temp_storage`).

## Compression (`compression.py`)

Compressed downloads run **off the event loop**. `async_compress_stream`
(`hsync_server/compression.py::async_compress_stream`) reads the file on the loop via `aiofiles`, coalesces reads into
`_COMPRESS_BATCH_BYTES` (~1 MiB, `hsync_server/compression.py::_COMPRESS_BATCH_BYTES`) batches and compresses each batch on a
dedicated worker pool (`_COMPRESS_MAX_WORKERS`, `hsync_server/compression.py::_COMPRESS_MAX_WORKERS`, resolved from the cgroup
CPU quota clamped by `os.cpu_count()`; never the
shared asyncio default executor that hashing/decompression use). The batch size
is kept at 1 MiB on purpose: a larger batch removes a few offload hops but the
consumer receives nothing until the whole batch is compressed, and a sweep
measured first-byte latency growing steeply with the batch. A worker is
held only while a batch is compressed, **never while the consumer is parked on
socket backpressure**, so a small CPU-sized pool serves many concurrent — even
slow — downloads with no starvation. `_StreamSink` (`hsync_server/compression.py::_StreamSink`) buffers the writer
output and is drained (and yielded) on the loop after each batch. Each call owns
its `ZstdCompressor` for the whole transfer (python-zstandard instances are not
safe to share across concurrent/interleaved operations — a module-level
compressor is forbidden); `write`/`close` are always awaited one at a time, so
the pool may run them on different threads but never concurrently. Construction,
writes and the finalizing `close()` all run on the pool; the single-frame header
embeds the uncompressed size so one-shot client/Android decompression still
works, and memory is bounded to one batch per transfer. Construction costs
~1.1 us at level 3 (`bench/bench_compression.py`), negligible against the
>= 10 KB streams this path serves. The delta-literal payload is matched straight
into a temp file (`hsync_common.delta::BoundedLiteralSink`, which stops writing
past `DELTA_MAX_LITERAL_SIZE` and flags it) and then compressed file→file with
`hsync_common.compression.compress_file_to_file`, so a multi-GB literal payload
is never resident in RAM (one `bytes` object plus its compressed
copy would be up to ~2 GB per request). The parked payload is adopted by
`DeltaTokenStore.issue_from_file` (`hsync-common/hsync_common/delta/token_store.py::DeltaTokenStore.issue_from_file`)
with an atomic `os.replace`, never a bytes write.
Decompression: `decompress_file_to_file` (`hsync_server/compression.py::decompress_file_to_file`, capped streaming
file→file, fsync'd — run it via `asyncio.to_thread`, used by uploads so
neither the payload nor the event loop is blocked) plus the
`hsync_common.compression` primitives (`decompress_stream` capped streaming,
`decompress_data` one-shot capped). Policy/levels come from
`hsync_common.compression`.

## Errors (`error_handlers.py` + `exceptions.py`)

- Domain tree rooted at `HSyncError` (`hsync_server/exceptions.py::HSyncError`, extends the common base):
  `ValidationError` (`hsync_server/exceptions.py::ValidationError`) → bucket/path/permission/checksum/size/filename errors;
  `ResourceNotFoundError` (`hsync_server/exceptions.py::ResourceNotFoundError`) → bucket/file; `AuthenticationError`
  (`hsync_server/exceptions.py::AuthenticationError`) → missing/invalid key; `FileOperationError` (`hsync_server/exceptions.py::FileOperationError`) →
  upload/download/delete/storage.
- `register_exception_handlers` (`hsync_server/error_handlers.py::register_exception_handlers`) installs:
  `http_exception_handler` (`hsync_server/error_handlers.py::http_exception_handler`) — 404/405 answer
  `{"error": ...}` (the `Allow` header is preserved) while every other `HTTPException`
  keeps FastAPI's `{"detail": ...}` body and headers (401 + `WWW-Authenticate`);
  `hsync_exception_handler` (`hsync_server/error_handlers.py::hsync_exception_handler`) using `get_status_code_for_exception` (`hsync_server/error_handlers.py::get_status_code_for_exception`) +
  `EXCEPTION_STATUS_CODES` map (`hsync_server/error_handlers.py::EXCEPTION_STATUS_CODES`);
  `validation_exception_handler` (`hsync_server/error_handlers.py::validation_exception_handler`) — generic envelope,
  the field-level `validation_errors` stays in the log; `global_exception_handler`
  (`hsync_server/error_handlers.py::global_exception_handler`). All emit a JSON error
  envelope; none echoes a server-side build identifier.

## Logging (`logger.py`)

`InterceptHandler` (`hsync_server/logger.py::InterceptHandler`) extends the common `BaseInterceptHandler` to
route stdlib logging into loguru. `setup_logging` (`hsync_server/logger.py::setup_logging`) honors
`get_log_level`/`get_log_format`/`get_log_file`/rotation (`hsync_server/config.py::get_log_level` /
`hsync_server/config.py::get_log_format` / `hsync_server/config.py::get_log_file`).
An unwritable `HSYNC_LOG_FILE` (a root-owned leftover from a manual run, a
read-only mount) is translated by `main()` (`hsync_server/__main__.py::main`)
into a one-line CLI error instead of a loguru traceback.
Timestamps are rendered in the configured IANA timezone (`get_tz`,
`hsync_server/config.py::get_tz`; `HSYNC_TZ`, default `UTC` — validated by a `field_validator`
on `Settings.tz`) via the tz-aware formatter built in `_build_formatters`
(`hsync_server/logger.py::_build_formatters`) and passed to
`hsync_common.logger.build_record_formatter`.
Console colors are gated by `hsync_common.runtime.color_output_enabled` with the
`--color` mode (`auto`: TTY + `NO_COLOR`; `always`; `never`). At startup the entry
point logs
`hsync_common.runtime.runtime_summary()` (`hsync-common/hsync_common/runtime.py::runtime_summary`) with the detected
container runtime, cgroup memory/CPU limits and TTY state.
Request correlation via `get_request_id`/`set_request_id` (`hsync_server/logger.py::get_request_id` /
`hsync_server/logger.py::set_request_id`), set by
`RequestIdMiddleware` (`hsync_server/middleware.py::RequestIdMiddleware`).

`MaxRequestSizeMiddleware` (`hsync_server/middleware.py::MaxRequestSizeMiddleware`) caps every HTTP request body at
`get_max_request_body_size()` bytes *before* FastAPI parses/spools it and
*before* the auth dependency runs: a declared `Content-Length` over the cap is
answered with 413 immediately, and a chunked body is aborted mid-stream (the
internal `_RequestBodyTooLarge` (`hsync_server/middleware.py::_RequestBodyTooLarge`) subclasses `BaseException` so FastAPI's
body-parse `except Exception` cannot swallow it into a 400). This is what bounds
what an unauthenticated client can make the server buffer on disk/in memory, the
per-endpoint checks being too late. `0` disables the cap.

**Action-label colorization**: the server has no project-local label table.
`ActionLabel` is re-exported from `hsync_common.labels`
(`hsync-common/hsync_common/labels.py::ActionLabel`), and the formatter's `message_transform`
calls `hsync_common.labels.colorize_labels` (via `hsync_server/logger.py::_transform_colored`) so the server's
log lines are colorized identically to the client's. REST/WS handlers emit
labels via `ActionLabel.*` (e.g. `[UPLOAD]`/`[DOWNLOAD]` in `api/files/`,
`[WS]` infra messages in `api/events.py` + `api/connection_manager.py`,
`[CREATE]`/`[MODIFY]`/`[DELETE]`/`[RENAME]`/`[SYMLINK]`/`[SECURITY]` in the
WS event `handlers.py`).

## Path validation

All primitives come straight from `hsync_common.path_validation`
(`is_valid_filename`, `sanitize_filename`, `validate_remote_relpath`,
`resolve_within`, `is_internal_name`) — the server does not duplicate or wrap
them and keeps no local `path_validation.py`. Per-bucket
confinement goes through `resolve_within_bucket` (`hsync_server/api/utils.py::resolve_within_bucket`).

## File lock manager (`file_lock_manager.py`)

Singleton manager for per-file `asyncio.Lock` instances used to serialize
concurrent operations on the same file path. The `FileLockManager` class
(`hsync_server/file_lock_manager.py::FileLockManager`) maintains a dictionary mapping file paths to Lock
objects, created on-demand and reused. The registry is **bounded**
(`hsync_server/file_lock_manager.py::FileLockManager.DEFAULT_MAX_LOCKS`): it is keyed by
every path ever uploaded or delta-applied, so a never-released map would grow
with the server's whole file history; idle, unreferenced locks are evicted
instead, and a lock is never evicted while a coroutine still claims it
(refcount), so two coroutines can never contend on different lock objects for
the same path. The `acquire` async context manager
(`hsync_server/file_lock_manager.py::FileLockManager.acquire`) ensures that only one coroutine can execute a
critical section for a given file path at a time.

The singleton is accessed via `get_file_lock_manager()` (`hsync_server/file_lock_manager.py::get_file_lock_manager`).
Used by the upload endpoint (`api/files/upload.py`) and the delta apply endpoint
(`api/files/delta/apply.py`) to serialize the causal arbitration critical
section (read store → decide → write file → record) per path, so concurrent
uploads for the same file are ordered (ADR-0022).

## Version store & arbitration (`versions.py`, `arbitration.py`)

- `versions.py` wraps `hsync_common.models.version.SyncStateStore` per bucket
  in `get_state_dir()/server/<bucket>.db` (bucket id via the `buckets` table,
  ADR-0025). Lazy connection (fork-safe); per-bucket `RLock`.
  `record_version`/`clear_version` maintain the store; `move_version` (`hsync_server/versions.py::move_version`) and
  `move_version_prefix` (`hsync_server/versions.py::move_version_prefix`) carry entries across a rename (single file, or every
  file under a renamed directory via a destination-tree walk — the store keys
  are `sha256(relpath)`, so a prefix remap cannot be derived from the store
  itself); `handle_renamed_event` calls them after the on-disk rename.
  `server_version_info` (`hsync_server/versions.py::server_version_info`) produces the wire `VersionInfo` for listings.
  `get_server_cid` (`hsync_server/versions.py::get_server_cid`) mints and persists a reserved 21-char server node id next
  to the DB for out-of-band edits (ADR-0022 §3.4.7); minting is shared with
  `auth_store.mint_account_id` via `constants.mint_alnum_id` (`hsync_server/constants.py::mint_alnum_id`; unbiased
  `secrets.choice`, validated on read with `is_valid_cid`).
- `arbitration.py` exposes `arbitrate_upload` (`hsync_server/arbitration.py::arbitrate_upload`) — the causal gate
  used by both the REST upload and the delta apply endpoint (DRY). The decision
  itself is the shared reference implementation in
  `hsync-common/hsync_common/models/arbitration.py::decide_arbitration` (also used by the
  client's P2P master); this module binds it to the per-bucket version store, the
  server CID and the immediate `save()`. Returns an
  `ArbitrationResult` (`hsync-common/hsync_common/models/arbitration.py::ArbitrationResult`; outcome + record clock + record corrected mtime + loser
  cid for conflict-copy naming). ADR-0023/ADR-0054: the tie-break compares the
  incoming `corrected_mtime` with the stored one (an unknown value is `0`) and
  falls back to SHA-256 on a missing value, a tie or a difference inside the
  fixed one-second guard; the receiver's own clock trust never gates it.
  `conflicted_copy_name` (`hsync-common/hsync_common/arbitration.py::conflicted_copy_name`) builds the canonical `_conflicted_copy_` path.
- `plan_conflict_rejection` (`hsync_server/api/files/_conflicts.py::plan_conflict_rejection`) — the shared
  rejection plan for a lost upload: `superseded` (discard the incoming bytes,
  no copy) or `conflict_lost` (preserve them as the canonical conflicted copy),
  with the error payload and the final-path naming rule (never the temp
  artifact). The upload and delta-apply endpoints execute the returned
  move/removal with their own bookkeeping (backup copy vs `.delta.part`).

## Storage maintenance (`maintenance.py`)

Opt-in sweeps shared by the REST delete path and `hsync-server admin maintenance`
(each takes `older_than_s`, an optional `bucket`, `dry_run` and an injectable
`now`; both walk the buckets through `hsync_server/maintenance.py::_iter_bucket_files`):

- `prune_conflicted_copies()` (`hsync_server/maintenance.py::prune_conflicted_copies`)
  removes `_conflicted_copy_<ts>_` siblings through
  `delete_path_state` + `cleanup_deleted_path`, so a sweep never desyncs the
  tombstones or the version store.
- `prune_orphaned_backups()` (`hsync_server/maintenance.py::prune_orphaned_backups`)
  removes `<path>.backup` snapshots left by an interrupted overwrite. It **skips a
  snapshot whose primary is missing**: `hsync_server/api/files/download.py` serves
  that file as the last complete copy. The suffix is hidden from listings and is
  not a synced path, so the removal takes no tombstone.

## History store (`history.py`, ADR-0057)

`hsync_server/history.py` preserves the bytes a write replaces or a delete
removes, per bucket, under `<state dir>/history` (contract:
`hsync-common/hsync_common/models/history.py::HistoryEntry`). Two hooks feed it:
`hsync_server/maintenance.py::delete_path_state` (`reason=delete`, before the
tombstone) and the upload publish path
(`hsync_server/api/files/upload.py`, `hsync_server/api/files/delta/apply.py`;
`reason=overwrite`, before the atomic `replace`).

- `capture_file()` (`hsync_server/history.py::capture_file`) hardlinks the source
  (copy fallback on another volume), writes `entry.json` atomically at 0640 and
  returns the entry id. It skips a symlink, a non-regular file and a path outside
  the bucket, and returns `None` instead of raising: a recovery copy must never
  abort the operation it makes recoverable. The link shares the inode with the
  live file, so the copy stays valid **only** because both capture hooks publish a
  new inode atomically (`.part` + `replace`, see `_copy_payload`
  `hsync_server/maintenance.py::_copy_payload` for the same pattern): an in-place
  rewrite of a live file would also rewrite the preserved bytes it protects.
- `entries()` / `buckets()` / `storage_bytes()` read the store; a damaged record
  is skipped rather than listed.
- `prune()` (`hsync_server/history.py::prune`) applies the age bound
  (`HISTORY_RETENTION_DAYS_DEFAULT`) and then the size bound, evicting the oldest
  entries first and counting the recorded payload size, not the record. An
  unparsable entry cannot be restored, so it is charged its directory size and
  reclaimed first. `dry_run` reports the same counts without deleting.

Restore is the inverse and lives in `hsync_server/maintenance.py::restore_entry`,
not in the store: it re-publishes the payload through a `.part` sibling, re-applies
the recorded mtime/mode, refreshes the SHA-256 cache, clears the deletion marker
(`hsync_server/tombstones.py::clear_deletion`) and records a version whose clock
merges the marker's (`hsync_server/tombstones.py::deletion_vclock`) and any
surviving version clock before ticking under the server cid — so the restored path
is causally *after* the deletion it replaces. It returns
`hsync_server/maintenance.py::RestoreOutcome` (`RestoreStatus`:
`restored` | `unchanged` | `conflict` | `missing` | `damaged` | `failed`), keeps
the entry (retention decides when the copy goes away) and never replaces a
symlink. `overwrite=True` captures the replaced content first, so a restore is
itself recoverable.

The admin surface is `hsync-server admin history list|prune|restore`
(`hsync_server/__main__.py::history_list` / `::history_prune` / `::history_restore`);
the default size budget comes from `hsync_common/disk.py::share_of_volume_bytes`
over the state dir, and `--max-size 0` leaves the age bound alone. `restore --json`
exits 0 for every status so the caller reads the report, not the exit code.
A deployment without a shell reaches the same store over the admin API
(`hsync_common/protocol/rest.py::REST_ADMIN_BUCKET_HISTORY_PATH` /
`::REST_ADMIN_BUCKET_HISTORY_RESTORE_PATH` →
`hsync_server/api/admin.py::list_bucket_history` /
`::restore_bucket_history_entry`), which delegates the causal part to the same
`restore_entry` instead of reimplementing it.

## History retention (`history_maintenance.py`, ADR-0057)

The store is bounded by policy, not by the operator remembering a command, so the
rules live in one module and every front-end applies the same ones:

- `default_bounds()` (`hsync_server/history_maintenance.py::default_bounds`)
  returns `PruneBounds` from `HISTORY_RETENTION_DAYS_DEFAULT` and
  `hsync_common/disk.py::share_of_volume_bytes` over the state dir
  (`HISTORY_QUOTA_PERCENT_DEFAULT` / `HISTORY_QUOTA_FLOOR_MB_DEFAULT`).
- `prune_now()` (`hsync_server/history_maintenance.py::prune_now`) applies bounds
  (default or explicit) through `hsync_server/history.py::prune` and logs what it
  reclaimed; the admin CLI passes its `--older-than-days` / `--max-size`
  overrides through it.
- `run_periodic_prune(stop)` (`hsync_server/history_maintenance.py::run_periodic_prune`)
  sweeps immediately and then every `SWEEP_INTERVAL_S`
  (`hsync_server/history_maintenance.py::SWEEP_INTERVAL_S`, one day), running the
  prune in a worker thread and logging a failure instead of ending the loop. It is
  started and cancelled by the `lifespan` (`hsync_server/main.py::lifespan`), next
  to the incremental vacuum task.

## State-DB maintenance (`state_maintenance.py`)

each state DB is compacted in place so pruned version/tombstone pages never
linger (ADR-0025, `auto_vacuum=INCREMENTAL`):

- `vacuum_on_startup()` / `vacuum_on_shutdown()` (`hsync_server/state_maintenance.py::vacuum_on_startup` / `hsync_server/state_maintenance.py::vacuum_on_shutdown`) run a
  full `VACUUM` at the process boundaries via `hsync_common`
  `vacuum_state_db` — safe because no request is in flight. Wired in the
  `lifespan` (`hsync_server/main.py::lifespan`). Two deployment guards keep them
  cheap: the startup VACUUM is **gated on `state_db_freelist_count`**
  (`_STARTUP_VACUUM_MIN_FREELIST_PAGES`, `hsync_server/state_maintenance.py::_STARTUP_VACUUM_MIN_FREELIST_PAGES`, skipped on clean restarts), and the
  boundary VACUUM is **single-flight across uvicorn workers** via a
  non-blocking `flock` on a sidecar lock file (`_acquire_vacuum_lock`,
  `hsync_server/state_maintenance.py::_acquire_vacuum_lock`).
- `run_periodic_incremental_vacuum(stop)` (`hsync_server/state_maintenance.py::run_periodic_incremental_vacuum`) is an
  asyncio task started in the lifespan (`hsync_server/main.py::lifespan`) that runs
  `incremental_vacuum_state_db` (bounded `INCREMENTAL_VACUUM_PAGES`) every
  `INCREMENTAL_VACUUM_INTERVAL_S`, offloaded to a worker thread so the event
  loop never blocks; cancelled on shutdown (`hsync_server/main.py::lifespan`). Idempotent and
  bounded, so one per uvicorn worker is safe.

> User-facing config reference (env vars, defaults): `../docs/` (architecture +
> deployment sections).
