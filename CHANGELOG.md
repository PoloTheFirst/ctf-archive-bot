## v1.2.0 (2026-12-08)

# A linked Control API for the workstation console

Version 1.2.0 closes the gap between the public bot and the private workstation console: the Control API now reports its own release identity and Discord surface, the console can drive alarm lifecycle and synchronization without a Discord token, and archive packages expose their digest, size and manifest.

### Added

- Added `ctf_archive_bot/version.py` with one release identity for the API, the health route and the documentation checks.
- Added `/api/v1/meta` with the API version, bot version, version code, schema version and a capability list.
- Added `/api/v1/discord/metadata` with channels, categories, roles and a filtered, paginated member list, plus `challenge_categories` so a client can offer the catalog's own challenge-category vocabulary per event instead of guessing from Discord channel categories.
- Added `PATCH` and `DELETE /api/v1/alarms/{alarm_id}` for partial alarm edits and one-way cancellation.
- Added `POST /api/v1/alarms/{alarm_id}/run` and `POST /api/v1/alarms/{alarm_id}/end` to crawl early and to close an event.
- Added `POST /api/v1/sync`, which reconciles the catalog in a worker thread and records a `sync` job.
- Added `POST /api/v1/archives/{job_id}/ticket` and one-shot `?ticket=` downloads with a 300-second expiry.
- Added `GET /api/v1/archives/{job_id}/manifest` and persisted `artifact_sha256` and `artifact_bytes` on archive jobs.
- Added `POST /api/v1/archives`, the console package request, and advertised the `package` capability; the job is queued on the downloader without a Discord interaction.
- Added package retention at startup and after each package job, governed by `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (default 168).
- Added `dry_run` to `POST /api/v1/pull`: the preview resolves the plan and answers `200` with the event, scope, mode, challenge count, member count and ETA, queues no job and saves no preset, so an empty resolution is a `200` preview with `challenges: 0`;
  a `save` or `both` dry run does not require a preset, because nothing is persisted.

### Changed

- `/health` now reports the API version, bot version, version code, thread headroom and the watcher snapshot; the archive path and channel URL appear only for a bearer-authenticated caller.
- `POST /api/v1/pull` now honours `mode` and `thread`: `save` and `both` persist the named preset before queueing, and `scope: thread` without a thread id is refused with `thread_unsupported`.
- Schema version 3 adds the artifact digest and byte count to archive jobs through an additive migration.
- Polling `POST /api/v1/sync` and alarm-triggered crawls reuse the job store, so `/ctf queue status` and `/api/v1/pull/{job_id}` show them.

### Fixed

- Fixed the alarm end transition, which now returns the stored alarm after stamping its end and completion state.
- Fixed archive downloads so a console holding no long-lived token can redeem exactly one ticket instead of a bearer header.
- Fixed `POST /api/v1/alarms/{alarm_id}/run` so a failing crawl answers `502 crawl_failed` instead of the `409 no_matches` message reserved for an alarm that resolves to nothing.

### Removed

- Removed the unused `PresetRule` contract; nothing referenced it. `DownloadConfig` is now the request model for `POST /api/v1/archives`.

### Tests

- `uv run --frozen python -m unittest discover -s tests -v` passed all 116 application tests.
- Added coverage for the metadata routes, partial alarm updates and cancellation, sync/run/end transitions, a failing crawl, the package request through the downloader, digest persistence, the retention sweeper, ticket single-use and expiry, the manifest route, pull mode and thread handling, dry-run pull previews, and an unauthenticated `/health` no-id and no-path check.

### Verified

- `python3 tools/version_code.py --check` reports version 1.2.0 with code 1020000.
- `python3 tools/docs/manage.py check` passes after the documentation refresh.
- A FastAPI test client probe confirmed the new `/health` fields, `/api/v1/meta` capabilities, one-shot ticket redemption and the unchanged unauthenticated error envelope.

### Known limitations

- Downloaded tickets are held in process memory, so a restart invalidates unexpired tickets; mint another one.
- The Control API test client needs `httpx`, which is a development dependency rather than a runtime one.

**Version code/name: 1020000 / 1.2.0.**
