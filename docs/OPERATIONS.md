# CTF Archive Bot operations

Use [Set up the workstation](../README.md#set-up-the-workstation) for the archive and channel settings. [Automatic crawler releases](../README.md#automatic-crawler-releases) documents stabilization, retries and recovery after a restart. See [What refresh copies](../README.md#what-refresh-copies) before enabling optional catalog publication.

## Local verification

From the checkout root, use [Quick Commands](../README.md#quick-commands). Run release identity and documentation checks from [the maintainer workflow](maintainers/WORKFLOW.md).

## Package retention

Packages are written to `.runtime/packages/`. The downloader removes `.tar.gz` files older than `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (default 168) at startup and after every package job. A finished job keeps its recorded digest and byte count after the file is removed, so the archive list still explains what was built.

## Console hand-off

`GET /api/v1/meta` reports the API version, bot version, version code and schema the console is talking to, together with the capability list. A client that cannot attach a bearer header to a file download mints a ticket with `POST /api/v1/archives/{job_id}/ticket` and redeems it once through `?ticket=` within 300 seconds.

`POST /api/v1/archives` accepts `{event, scope, include_thread_log}`, resolves the competition's channel, queues an `archive` job on the downloader and returns `202 {job_id}`; no Discord interaction is involved. A manual crawl that fails for an infrastructure reason answers `502 crawl_failed` with the error text, while `409 no_matches` is kept for an alarm that genuinely resolves to no challenges.
