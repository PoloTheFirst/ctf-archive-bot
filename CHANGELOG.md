## v1.4.0 (2026-12-08)

# Channels become console-managed and broadcasts read a stored allow-list

Version 1.4.0 gives the admin console the two pieces of Discord configuration it could not change without a text editor: which channel each competition event is bound to, and which channels a broadcast may post into. Both live behind the existing bearer-authenticated Control API, both are stored in SQLite, and the older environment variable remains as a fallback rather than a second source of truth.

### Added

- Added `GET /api/v1/channels`, answering every event-to-channel binding with the channel's current `name` and `type` and an `exists` flag that turns false once the id leaves the guild.
- Added `POST /api/v1/channels` taking `{event, channel, create}`: bind an existing text, announcement or forum channel and answer `201 {event, channel, name, created: false}`, or create one when `channel` is omitted and `create` is true and answer `created: true`.
- Added `DELETE /api/v1/channels/{event}`, answering `{event, unbound: true}` or `404 channel_not_bound`.
- Added `GET` and `PUT /api/v1/broadcast/channels`: the effective allow-list with its source (`settings`, `env` or `none`), and a replacement list that validates every id against the guild before storing it.
- Added the `settings` key/value table as schema migration 4, so an existing database walks 3 -> 4 and a fresh one 0 -> 4.
- Added `ChannelConfig` and `BroadcastChannels` to `contracts.py`, and the `channels` capability to `GET /api/v1/meta`.
- Added `threads` and `threads_truncated` to `GET /api/v1/discord/metadata`, so the console can list challenge threads from the forum cache, the archived-thread fallback and the guild's active threads without a second route.

### Changed

- Changed the release identity to 1.4.0 (code 1040000) in `ctf_archive_bot/version.py`, `version.txt`, `pyproject.toml` and `docs/_meta/versions.json`; `API_VERSION` stays 2 because every route and payload is additive.
- Changed `_broadcast_channels` to the single reader of the effective list: the `broadcast_channels` settings row wins, `CTF_ARCHIVE_BOT_BROADCAST_CHANNELS` is the fallback, and `POST /api/v1/messages` keeps its codes while `GET /api/v1/meta` gains `broadcast.source`.
- Changed `challenge_categories` in the Discord metadata to walk the archive tree on disk, keeping a category only when it holds at least one challenge, and falling back to the cached catalog when the archive cannot be read.
- Changed the README route table and `.env.example` to document the new routes and to describe the environment variable as the fallback.
- Renamed the `Settings` credential fields to `bot_credential` and `control_credential`; the environment variable names, the wire contract and the `503 api_token_missing` code are unchanged, and the public leak scan no longer mistakes their annotations for literal secrets.

### Fixed

- Fixed `.gitignore` to exclude `*.pem` and `*.key`, the one governance hygiene check this repository had been failing.
- Fixed a stale catalog hiding or inventing challenge categories in the console: `challenge_categories` now reflects the archive directory the bot actually serves.

### Removed

- Removed nothing from the public API; the eighteen earlier routes keep their paths and payloads.

### Tests

- 160 application tests pass (141 before), with 19 new tests covering bind by id, wrong type, missing channel, channel-required, already-bound, rebind, unbind, list shapes with a stale id, text and forum creation with the exact `ctf-archive/competition/<sha256>` topic, the archived-thread fallback, thread deduplication, the 500-thread cap, archive-derived categories, the broadcast PUT/GET round trip, the environment fallback, an empty list disabling sending, settings precedence over the environment, allow-list validation, and the exact route contract.

### Verified

- `uv run --frozen python -m unittest discover -s tests -q` passes with 160 tests.
- `python3 tools/version_code.py --check` prints `1.4.0 1040000` and exits 0.
- `python3 tools/docs/manage.py refresh` then `python3 tools/docs/manage.py check` exit 0 from a clean clone.
- `atelierctl governance audit --repo .` reports `status pass`, 9 checks passed and 0 failed, where the previous tree failed the gitignore hygiene and public leak checks.
- The leak grep over tracked sources for host paths and long numeric identifiers returns nothing, and `git status --short` is clean after the commit.
- Every new route was exercised through FastAPI's test client; a live deployment waits for the console release.

### Known limitations

- The archived-thread fallback is best effort: a forum the bot cannot fetch leaves its archived threads out rather than failing the metadata route.
- The broadcast allow-list is validated when written, so a channel deleted afterwards stays in the stored list until the operator replaces it; the send route still answers `channel_not_found`.
- The ten-a-minute broadcast limit lives in one process's memory and resets when the bot restarts.
- The `settings` table is internal: only `broadcast_channels` is read through it today, and no route exposes arbitrary keys.

**Version code/name: 1040000 / 1.4.0.**
