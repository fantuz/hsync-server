# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Commit each verified upload's causal version, clock floor, tombstone removal
  and recovery record in one SQLite transaction. After a worker stops, the hub
  can finish publishing a full upload or delta on restart or the next request.
- Upload status returns offset zero for an empty file with an incompatible partial.

## [1.2.0]

### Added

- `hsync-server admin maintenance prune-backups` reclaims the `<path>.backup`
  snapshots left by an interrupted publish. A snapshot whose file is missing is
  kept: the download endpoint serves it as the last complete copy.
- `bench/bench_api.py` measures per-endpoint REST latency plus the
  listing/download concurrency curve with the node's CPU% (the single-process
  ceiling); `bench/server_process.py` is the shared launcher it and `soak.py`
  now use.
- `HSYNC_EXPOSE_VERSION_HEADERS` (default `false`) opts in to the
  `X-Server-Version`/`X-Protocol-Version` response headers.
- `GET /api/v1/admin/buckets/{bucket}/history` and
  `POST /api/v1/admin/buckets/{bucket}/history/{entry_id}/restore` expose a
  bucket's preserved versions over the admin API, delegating the causal part to
  the same restore the CLI uses, for a deployment without a shell.
- The history store prunes itself: a daily sweep (with an immediate first pass)
  applies the retention window and the volume share, and a failed sweep is logged
  and retried instead of stopping the server.
- `HSYNC_HOST` sets the bind address (loopback by default) and
  `HSYNC_ALLOW_PLAINTEXT` opts in to cleartext HTTP/WS on a non-loopback bind.

### Changed

- Upload arbitration orders concurrent uploads by the advertised corrected mtimes
  (a fixed one-second guard; content identity within it). The receiver's own clock
  trust never gates it: a host that cannot vouch for its clock already advertises
  `corrected_mtime = 0`, so the decision is a pure function of the replicated
  metadata and the server (which never measures a reference) still ranks the
  uploads chronologically (ADR-0054).
- `POST /delta/apply` requires `payload_size` in the metadata part (the literal
  payload's wire bytes): a missing or non-numeric value is a `400`, mirroring the
  P2P master. The field is the progress total the peer reports on.
- The file listing resolves each entry's bucket-relative path once and fetches
  the version store and its lock once per pass, instead of a registry lookup
  (with an `os.getpid` fork check) per entry.
- Responses no longer advertise the server build by default: the version headers
  are opt-in, uvicorn's `Server` header is suppressed, a `426` echoes only the
  caller's own protocol value, and 404/405 answer a generic `{"error": …}`
  envelope instead of the framework's `{"detail": …}` shape.
- A validation error (`422`) keeps its field-level `validation_errors` in the log
  only, so the response no longer maps the request schema to the caller.
- Enabling `HSYNC_ENABLE_DOCS` on a non-loopback bind logs a warning: the shipped
  Swagger UI and OpenAPI schema describe the whole API to whoever reaches them.
- The server binds `127.0.0.1` by default: serving the network is an explicit
  `HSYNC_HOST`/`--host` decision, and a cleartext bind on a routable interface is
  refused at startup unless `HSYNC_ALLOW_PLAINTEXT=true`.

### Fixed

- Upload, resume and overwrite files with names up to 255 UTF-8 bytes without exceeding the filesystem limit for temporary files.
- `DELETE …/files` prunes the directory the deletion emptied (and its emptied
  ancestors) instead of keeping it as an intentional empty folder, so a folder a
  peer deleted no longer comes back while its files stay deleted.
- The file listing no longer re-hashes the bucket at startup or past 10k files:
  it reads the preloaded SHA-256 cache through `register_sha256_cache_provider`,
  and the streamed JSON is batched, so a 1,073-file listing drops from ~471 ms
  to ~39 ms p50 (and the first listing after the preload from ~158 ms to ~5 ms
  on a 200x1 MiB bucket).
- An upload whose filename exceeds 255 bytes answers `400`/`HSYNC-1007` instead
  of failing with a `500`: the portable-name policy rejects it before the
  filesystem write (`ENAMETOOLONG`).
- A graceful shutdown releases the process-wide state DB handles
  (`close_shared_state`), so the final WAL checkpoint runs and no connection is
  left to the garbage collector; the admin subcommands, which never enter the
  lifespan, close through `atexit`.
- A bucket-creation race no longer removes the winner's directory, and a failed
  ownership insert withdraws only a still-empty directory.
- A rename is journaled in the bucket's state DB before the filesystem move: an
  interrupted move is settled at the next start (or on the next request to the
  bucket) instead of leaving a deletion marker on a live source or a destination
  without its version, and a refused move leaves the source and its deletion
  history untouched.
- `DELETE …/files` and the live `deleted` handler remove a dangling symlink
  instead of leaving it on disk, and the marker belongs to the link path: the
  target is never read, so its digest is never attached to the deletion.
- The upload that creates a bucket enforces `HSYNC_MAX_BUCKETS_PER_ACCOUNT`
  too: a first upload can no longer exceed the per-account cap (403, nothing
  created); the admin CLI and the admin create-on-behalf endpoint stay exempt.
- A `deleted` event shaped as a directory for a symlink now removes the link
  (a dir-symlink included) instead of failing the `rmtree` and leaving it on the
  hub; the target tree is never touched.

## [1.1.0] - 2026-11-11

### Changed

- Dependency refresh: `typer` 0.29.

### Fixed

- A resumable upload whose preflight offset no longer matches the server's
  `.part` (a duplicate writer appended bytes, or the partial was already
  renamed) answers `202` with the true offset and keeps the partial — the peer
  re-probes and resumes instead of failing permanently.
- Concurrent uploads to the same destination are serialized, so a duplicate
  trigger (watcher + full sync) can no longer corrupt the `.part` with two
  concurrent writers.
