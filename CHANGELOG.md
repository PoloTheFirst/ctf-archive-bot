## v1.4.3 (2026-12-09)

# Transcripts are part of every package

A package is an archive of work, so the discussion that produced it is no longer optional. Version 1.4.3 removes the Include/Skip transcripts select from `/ctf download`: every package now carries `thread_log.md` beside each challenge, and the ready card says so. The release keeps the rest of 1.4.1 — presigned R2 delivery, the shared challenge picker, duplicate collapsing and the write-up fixes — byte for byte.

### Added

- Added a `Transcripts` field reading `Included` to the ready card, so a recipient sees what the package holds before fetching it.

### Changed

- Changed `/ctf download` to package transcripts unconditionally: the form is now Competition, Scope and Package, and the challenge drill-down expands the same message as before.
- Changed `POST /api/v1/archives` to always package transcripts. `include_thread_log` is still accepted so existing clients keep validating, but its value is ignored.
- Changed `manifest.json` to record `include_thread_log: true` for every job created by this build.

### Fixed

- Fixed the form copy that promised a transcript choice the form can no longer offer.

### Removed

- Removed the Include transcripts and Skip transcripts options, `DownloadForm.transcript_value`, `DownloadForm.pick_transcript`, the `thread_log` argument of `Downloads.enqueue` and `Downloads.enqueue_request`, and the transcript sentence in `DownloadForm.content()`.

### Tests

- 219 application tests pass. `DownloadFormTests` asserts the three-control form, the in-place challenge drill-down and the four-argument enqueue call; the archive-request test asserts the six-argument `enqueue_request` call.
- The packages produced for 1.4.1 were rebuilt on this branch: the 24-challenge job still reports 800,923,240 bytes and one `thread_log.md` per challenge.

### Verified

- `python -m unittest discover -s tests -q` reports 219 tests OK, `python3 tools/version_code.py --check` prints `1.4.3 1040300`, `python3 tools/docs/manage.py check` reports 0 legacy link exceptions and `atelierctl governance audit --repo .` exits 0.
- Deployed to the live host at tag `v1.4.3`: `/health` answers `bot_version` `1.4.3`, `version_code` 1040300 and schema 4.

### Known limitations

- Transcripts cannot be excluded from a package any more; a package shared outside the team carries whatever the threads said.
- An already-announced card cannot be re-delivered; run `/ctf download` again for a new job.
- Presigned links expire after `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS`, but R2 keeps the object until a lifecycle rule on `packages/` removes it.

**Version code/name: 1040300 / 1.4.3.**
