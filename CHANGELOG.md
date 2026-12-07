## v1.4.1 (2026-12-08)

# A download link teammates can install from

Version 1.4.1 closes the gap that made `/ctf download` useless for anything large: the ready card named a 763.8 MB package and offered no way to fetch it. A package above Discord's upload limit is now published to Cloudflare R2 and announced with a **Download** button, so a teammate installs it from their own machine without the bot's host or a bearer token. The same release replaces every free-text challenge argument with one shared picker and stops listing the same challenge twice. It sits on top of the 1.4.0 channel-management routes, which are unchanged.

### Added

- Added R2 delivery: `ctf_archive_bot/publish.py` signs a SigV4 `PUT` with the standard library only, uploads the package as `<prefix><job>.tar.gz` and returns a presigned `GET` URL valid for `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS`.
- Added `CTF_ARCHIVE_BOT_R2_ACCOUNT_ID`, `_BUCKET`, `_ACCESS_KEY_ID`, `_SECRET_ACCESS_KEY` and `_PREFIX`. While any of the four credential values is empty the bot skips the upload, says so on the ready card and keeps the package local.
- Added the **Download · size** link button to the ready card for packages above the 8 MiB attach limit; smaller packages are still attached to the message.
- Added the one-challenge scope to `/ctf download`: the form asks for competition, scope (unfinished, all, one challenge) and transcripts, and `One challenge` expands the same message with a category and a challenge select.
- Added `challenge_entries()` and `open_picker()` to the bot and moved `/ctf submit`, `/ctf writeup add`, `/ctf writeup accept`, `/ctf writeup reject`, `/ctf flag show`, `/ctf flag revert` and `/ctf mark` onto the competition → category → challenge picker. `accept` and `reject` still take a write-up id for scripted use.
- Added `WriteupChoice`, a select over the posted write-ups of the chosen challenge, with `Store.pending_writeups(challenge)` behind it.
- Added `ctf_archive_bot/duplicates.py` and `tools/duplicates.py`: challenges that differ only by category are grouped by event and name, one copy is kept (handouts first, then category, event and name order), and the tool prints the collisions without touching the archive.
- Added Markdown expansion to write-ups: a `.md` or `.markdown` attachment is posted in the thread as rendered Markdown (1800 characters per message, six messages, with a continued marker and a pointer to the file when it is longer) and folded into the archived `writeup.md` under its own filename heading.
- Added `challenge` to `DownloadConfig`, so `POST /api/v1/archives` can request a single-challenge package.
- Added `MentionConfig` (`users`, `roles`, `everyone`) to `POST /api/v1/messages` and the `mentions` capability to `/api/v1/meta`, so one broadcast can ping up to 25 members, 25 roles, or everyone.
- Added the mention counts and the `everyone` flag to the broadcast preview, the send response and the audit detail.

### Changed

- Changed the release identity to 1.4.1 (code 1040100) in `ctf_archive_bot/version.py`, `version.txt`, `pyproject.toml` and `docs/_meta/versions.json`; `API_VERSION` stays 2 and schema 4 is unchanged.
- Changed the write-up attachment limit to two files and 20 MB in total, in the form, the staging guard and the README.
- Changed `build_package` to return `challenges` (the number of packaged challenges) beside `files` (the number of manifest files).
- Changed the download job configuration to carry `challenge`; such a job resolves scope `all` and narrows it to that key.
- Changed every listing that feeds a picker to collapse duplicates before the view is built.
- Changed the broadcast send to build `discord.AllowedMentions` from the request: the route no longer refuses `@everyone` and `@here`; a message sent without `mentions` still pings nobody, whatever the body says.

### Fixed

- Fixed `/ctf download` announcing a package above 8 MiB with no attachment, no link and no button, which left the reported 763.8 MB archive undownloadable.
- Fixed the ready card reporting the manifest file count as `Challenges`; the count is now the number of packaged challenges.
- Fixed the write-up review path selecting nothing: write-ups are stored under the challenge digest, and the new pending-query uses it.
- Fixed `/ctf writeup add` answering "Update incomplete" once the challenge was picked: the write-up modal used `discord.ui.StringSelect`, which discord.py 2.7.1 does not have, so the form never opened.
- Fixed a picked menu answering "didn't respond in time" after it had finished, timed out or been invalidated by a restart: every menu now clears its controls when it hands off, on timeout, and answers a click that belongs to another member.
- Fixed `/ctf download` replacing the whole form with the picker as soon as a single challenge was wanted; the category and challenge selects now appear inside the form, with a Back button that restores the scope select.
- Fixed the solve message hiding the flag: `/ctf update` reported only a `Flag sha256` prefix, and now prints the submitted flag itself, falling back to the digest only when none is supplied.
- Fixed the remaining silent clicks: an interaction that no menu claims any more now gets "That menu is out of date. Run the command again for a fresh one." instead of Discord's generic timing-out card, and the unhandled click is logged with its message id.

### Removed

- Removed `DownloadModal` and `challenge_autocomplete`, replaced by `DownloadForm` and the picker. The preset autocomplete on `/ctf pull` is unchanged.

### Tests

- 220 application tests pass (160 before): 2 cover the flag line in the solve message; 7 cover the download form including the in-place challenge drill-down; 5 cover Markdown expansion and attachment limits; 13 widget tests build every View and Modal and check every `discord` attribute the package references, 6 menu tests cover the hand-off, timeout and foreign-click paths, 4 cover an unclaimed click and the attachment limit; 11 download tests including the one-challenge package, the presigned button and the attach path; 9 duplicate tests; 7 publish tests against a loopback S3 stand-in with an independent SigV4 implementation; 15 Discord tests covering the picker on every converted command and the write-up select; the 1.4.0 channel routes keep their 19 tests.

### Verified

- `python -m unittest discover -s tests -q` passes with 220 tests, including three that pin the mention payload, the silence of a mention-less send and the rejection of a non-positive id.
- `python3 tools/version_code.py --check` prints `1.4.1 1040100` and exits 0.
- `python3 tools/docs/manage.py check` exits 0 after `python3 tools/docs/manage.py refresh`.
- `tools/duplicates.py` on the live catalog reports the two 4-bi0sCTF collisions (`The_Assailant`, `Zero_Hour`) and changes nothing.

### Known limitations

- The download button needs R2 configured; without credentials a large package is announced with the reason instead of a link and stays in `.runtime/packages/`.
- Packages are not deleted from the bucket, so storage grows with each package until a bucket lifecycle rule expires them.
- The presigned link expires after `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (168 hours by default); the ready card does not show an expiry time.
- Duplicate variants are hidden from every picker but kept in the archive; the report is the only way to see them.

**Version code/name: 1040100 / 1.4.1.**
