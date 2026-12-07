## v1.3.0 (2026-12-08)

# One prepared message into an allow-listed channel

Version 1.3.0 adds the only Discord write the Control API exposes: a single message, into a channel the operator named in advance, with mass mentions refused and a preview available before anything is sent. The admin console needs it to announce a change without a human reaching for the Discord client, and the allow-list keeps the route from becoming a general-purpose posting tool.

### Added

- Added `POST /api/v1/messages` taking `{channel, content, dry_run}`: bearer-authenticated, one message into one allow-listed channel, refusing `@everyone` and `@here`, sending with `AllowedMentions.none()`, and answering `200 {dry_run, channel, channel_name, characters, mentions}` for a preview without sending anything.
- Added the allow-list `CTF_ARCHIVE_BOT_BROADCAST_CHANNELS` (comma-separated positive channel ids; an empty list disables the route with `400 broadcast_disabled`, an off-list channel answers `400 channel_not_allowed`, a channel the bot cannot see answers `404 channel_not_found`).
- Added `broadcast.channels` to `GET /api/v1/meta` plus the `messages` capability name, so the console learns where it may post without guessing.
- Added `MessageConfig` to `contracts.py` and a per-process rate limit of ten messages a minute (`429 rate_limited`).
- Added an audit row `message.send` with the channel subject and the first 500 characters of the body.

### Changed

- Changed the release identity to 1.3.0 (code 1030000) in `ctf_archive_bot/version.py`, `version.txt`, `pyproject.toml` and `docs/_meta/versions.json`.
- Changed the route contract test and the `/meta` capability assertion to carry the new route and capability.
- Changed `.env.example` and the README route table to document the allow-list and the route.

### Fixed

- Fixed nothing in existing behaviour; the route is additive and the sixteen earlier routes are unchanged.

### Removed

- Removed nothing. `API_VERSION` stays 2 because the change is additive and every caller gates on `capabilities`.

### Tests

- 141 application tests pass (131 before), including eleven broadcast tests: disabled allow-list, off-list channel, missing token, dry-run preview, a real send with mentions disabled and its audit row, mass-mention refusal, the ten-a-minute limit, a Discord refusal mapped to `502 send_failed`, an empty body rejected as `422`, and `/meta` exposing the list only to an authenticated caller.

### Verified

- `uv run --frozen python -m unittest discover -s tests -q` passes with 141 tests.
- `python3 tools/version_code.py --check` prints `1.3.0 1030000` and exits 0.
- `python3 tools/docs/manage.py check` exits 0 after `python3 tools/docs/manage.py refresh`.
- The dry run and the refusals were exercised through FastAPI's test client only; a live deployment is pending the console release.

### Known limitations

- The allow-list is an environment variable, so changing it needs a unit restart; there is no route to edit it.
- The rate limit lives in one process's memory and resets when the bot restarts.
- A broadcast is a plain message: embeds, attachments and components are not accepted.

**Version code/name: 1030000 / 1.3.0.**
