## v1.1.0 (2026-12-07)

# Queued pulls, flag-gated statuses and a loopback Control API

Version 1.1.0 turns the tidy bot into the archive bot: one Discord process owns thread lifecycle, queued pulls, flag-gated status changes, event alarms, deterministic archive packages and a loopback Control API for the crawler and the workstation console.

### Added

- Added `/ctf pull` with a modal rule builder, a confirmation card, saved presets and a rate-limit-aware queue with `/ctf queue status`.
- Added `/ctf submit` and `/ctf writeup`: a flag digest plus AES-GCM ciphertext, confirmation-gated solve status, manager reveal and revert, and optional Markdown write-ups with up to five attachments.
- Added `/ctf download`: an asynchronous packager that writes a deterministic tar.gz with `manifest.json`, `README.md`, optional `thread_log.md` and expanded `attachments/` files.
- Added `/ctf alarm set|list|cancel` with offset reminders, time-zone and epoch parsing, optional scheduled events, and alert-only or auto-crawl T-0 behaviour.
- Added a loopback FastAPI Control API with pull, alarm, archive and health routes plus a signed ChallengeBundle v1 ingest for the crawler.
- Added versioned SQLite migrations (schema 2), preset, alarm, job, submission, write-up and audit repositories, and a one-time copy of the legacy runtime database.
- Added capped thread transcripts, reversible path components, third-party notices and the crawler bundle expansion used by the packager.

### Changed

- Renamed the distribution, package, console entry point and systemd unit to ctf-archive-bot; `ctf-tidy` remains a deprecated shim.
- Status changes now come only from a confirmed flag submission. Manual renames are observed and shown as unverified, and managers can restore the previous status through an audited action.
- Moved environment configuration to the `CTF_ARCHIVE_BOT_` prefix with legacy aliases, and renamed the runtime database to `archive.sqlite3`.
- Reworked the README, environment example and architecture and operations guides for the v1.1.0 command surface.

### Fixed

- Fixed the cockpit drift rule, which watched a non-existent `src/` tree instead of the renamed package.
- Added a 950-thread headroom check and the `Bypass Slowmode` permission to the documented setup, avoiding the thread-cap error during large pulls.
- Replaced the plaintext token-only setup notes with a key provider chain for flag material and a confined Control API.

### Removed

- Removed the picker status selector; flags are the only supported route to a solved thread.
- Removed the old `bot.sqlite3` runtime filename from new installations after the one-time migration copy.

### Tests

- `python -m unittest discover -s tests -v` passed all 94 application tests, including the Control API, packager, thread-log, alarm and download suites.

### Verified

- `python3 tools/version_code.py --check` reports version 1.1.0 with code 1010000.
- `python3 tools/docs/manage.py check` passes after the documentation refresh.
- An independent packager probe rebuilt the same input twice and produced byte-identical archives with stable sha256 digests.

### Known limitations

- The Control API test client needs `httpx`, which is installed in the development environment but is not a runtime dependency.
- Docker artefacts are still absent; deployment uses the systemd user unit documented in the README.

**Version code/name: 1010000 / 1.1.0.**