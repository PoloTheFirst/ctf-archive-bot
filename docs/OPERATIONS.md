# CTF Archive Bot operations

Use [Set up the workstation](../README.md#set-up-the-workstation) for the archive and channel settings. [Automatic crawler releases](../README.md#automatic-crawler-releases) documents stabilization, retries and recovery after a restart. See [What refresh copies](../README.md#what-refresh-copies) before enabling optional catalog publication.

## Local verification

From the checkout root, use [Quick Commands](../README.md#quick-commands). Run release identity and documentation checks from [the maintainer workflow](maintainers/WORKFLOW.md).

## Runtime state

The bot keeps its state in `<repo>/.runtime` unless `CTF_ARCHIVE_BOT_RUNTIME` names another directory. The variable must be an absolute path; the bot expands `~`, refuses a relative value, and uses that directory for `archive.sqlite3`, `catalog.json`, `health.json`, `packages/` and the lock files.

At startup the bot resolves the directory and requires `archive.sqlite3` to exist. If it is missing, the process prints the resolved database path, the variable and the opt-in, then exits with status 2 before connecting to Discord. A checkout therefore cannot boot on empty state and rewrite card rows or the catalog by accident. No state is moved, deleted or copied between checkouts.

For a genuinely new deployment, set `CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE=1`; the bot then creates the runtime directory and an empty database. To recover a checkout that points at the wrong place, stop the unit (`systemctl --user stop ctf-archive-bot.service` on this workstation), set `CTF_ARCHIVE_BOT_RUNTIME` in `.env` to the absolute directory that holds the real `archive.sqlite3`, and start the unit again.
## Package retention

Packages are written to `.runtime/packages/`. The downloader removes `.tar.gz` files older than `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (default 168) at startup and after every package job. A finished job keeps its recorded digest and byte count after the file is removed, so the archive list still explains what was built.

## Console hand-off

`GET /api/v1/meta` reports the API version, bot version, version code and schema the console is talking to, together with the capability list. A client that cannot attach a bearer header to a file download mints a ticket with `POST /api/v1/archives/{job_id}/ticket` and redeems it once through `?ticket=` within 300 seconds.

`POST /api/v1/archives` accepts `{event, scope, include_thread_log}`, resolves the competition's channel, queues an `archive` job on the downloader and returns `202 {job_id}`; no Discord interaction is involved. A manual crawl that fails for an infrastructure reason answers `502 crawl_failed` with the error text, while `409 no_matches` is kept for an alarm that genuinely resolves to no challenges.
