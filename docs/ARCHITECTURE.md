# CTF Archive Bot architecture

## Runtime shape

One long-lived asyncio process, started by the `ctf-archive-bot run` console script and supervised by the `ctf-archive-bot.service` systemd user unit. A single Discord client owns the gateway connection, the archive watcher, the pull queue, the archive packager, the alarm scheduler and an optional loopback Control API. Every subsystem shares one event loop, so the SQLite store needs no cross-thread locking and package builds are dispatched to a worker thread with `asyncio.to_thread`.

| Module | Responsibility |
|---|---|
| `ctf_archive_bot/bot.py` | Client lifecycle, application commands, subsystem wiring, Control API startup |
| `ctf_archive_bot/config.py` | Environment settings, legacy aliases, runtime paths, package retention and feature flags |
| `ctf_archive_bot/version.py` | Release identity shared by the Control API and the documentation checks |
| `ctf_archive_bot/migrations.py` | Schema bootstrap and versioned SQLite migrations |
| `ctf_archive_bot/state.py` | Store repositories for channels, cards, threads, presets, alarms, jobs, submissions, write-ups and audit |
| `ctf_archive_bot/archive.py` | Challenge folder parsing, README validation and archive metadata |
| `ctf_archive_bot/watch.py` | Stability-checked folder discovery and delivery loop |
| `ctf_archive_bot/discord_sync.py` | Thread creation, title mapping, status application and member enrollment |
| `ctf_archive_bot/thread_status.py` | Manual rename observation and status checkpointing |
| `ctf_archive_bot/picker.py` | Three-level competition, category and challenge picker |
| `ctf_archive_bot/pull.py` | Pull plans, rule resolution, queue and rate-limit pacing |
| `ctf_archive_bot/submissions.py` | Flag and write-up modals, confirmation flow and manager actions |
| `ctf_archive_bot/crypto.py` | Flag digests and AES-GCM payload storage |
| `ctf_archive_bot/alarms.py` | Alarm modal, reminder scheduler and scheduled-event creation |
| `ctf_archive_bot/downloads.py` | Download modal and the background archive job runner |
| `ctf_archive_bot/packaging.py` | Deterministic tar.gz package and manifest writer |
| `ctf_archive_bot/thread_log.py` | Capped Markdown transcript rendering |
| `ctf_archive_bot/transliteration.py` | Reversible, cross-platform safe path component encoding |
| `ctf_archive_bot/api.py` | Loopback FastAPI Control API, console metadata, download tickets and crawler ingest |
| `ctf_archive_bot/contracts.py` | Shared request, partial-update and bundle models for the Control API |
| `ctf_archive_bot/cli.py` | `catalog`, `run`, `db` and `commands` entry points |

## Data flow

The watcher scans numbered competition folders below the configured archive root, waits for two matching file snapshots, and creates or recovers one thread per challenge. The category comes from the parent folder, the display title follows `<mark><category> - <name>` and stays within the 98-character base limit. A solved live challenge gets the check mark, an upsolved challenge the ballot box, and every other challenge stays unfinished.

`/ctf pull` resolves a saved or ad-hoc rule into a queue of thread operations. The queue applies operations one at a time, honours Discord rate limits and resumes from the store after a restart. `/ctf download` runs asynchronously: it captures an optional transcript, builds a deterministic tar.gz through `packaging.build_package`, records the artefact path on the job, and uploads the file only when it is at most 8 MiB.

`/ctf submit` records a flag digest and an encrypted copy, then asks the submitter to confirm. Confirmation is the only path that can apply a solved status; the picker has no manual status control. `/ctf writeup` stages files in the runtime inbox and a manager accepts them into the challenge folder and manifest.

The alarm scheduler wakes every 30 seconds, sends due reminders to the configured channel, optionally creates a Discord scheduled event, and can enqueue a T-0 crawl when the alarm was created with auto-crawl enabled. The Control API can drive the same path: it updates or cancels an alarm, runs its matching crawl early, ends the event, and triggers one reconcile pass in a worker thread.

A console can also queue a package with `POST /api/v1/archives`: the route resolves the competition channel, records an `archive` job and puts its id on the downloader queue, so packaging no longer requires a Discord interaction. A crawl that fails while starting answers `502 crawl_failed`; `409 no_matches` stays reserved for an alarm that resolves to nothing.

`GET /health` renders a snapshot that a browser or supervisor can read without the token: names, counters and timestamps only. Discord identifiers and the archive path are reserved for authenticated `/api/v1` payloads, and a download can be authorised either by the bearer header or by a single-use ticket bound to one job and expiring after 300 seconds.

## Storage

The runtime database is `<repo>/.runtime/archive.sqlite3` in WAL mode. Schema version 3 is reached through `migrations.migrate`; `bootstrap` creates the 1.0.x tables and copies an existing `bot.sqlite3` once. The 2 to 3 step only adds the artifact digest and byte count columns to archive jobs, so an existing database opens without data loss. Tables cover channel and card state, retired threads, watch delivery, pull presets, event alarms, archive jobs, submissions, write-ups, write-up files and an audit trail. A newer database schema is refused rather than guessed.

## Trust boundaries

- The Discord token stays in local environment configuration or the systemd unit environment file, never in the repository.
- Flags are stored as SHA-256 digests plus AES-GCM ciphertext. The key provider chain is the credential store, then a 0600 `runtime/flag.key`, then a keyring entry; plaintext is never written to the archive or logs.
- The Control API binds to 127.0.0.1 by default, requires a bearer token, and accepts crawler ingest only with a matching HMAC signature over the raw body. Artefact downloads are confined to the runtime directory.
- A download ticket is held in process memory, bound to one job id, removed on first use and expired after 300 seconds; the unauthenticated health route never renders identifiers or host paths.
- Transcripts neutralise mentions and user IDs, and packages include only archive content and manager-accepted write-ups.
- Public repository hygiene is enforced by keeping guild, channel and user identifiers in configuration, tests and fixtures only.

## Failure behaviour

A failed pull operation is recorded and the queue continues; a failed archive job records its error and leaves a later retry possible. Discord rate limits pause the queue instead of being retried blindly. A thread cap error is prevented by the 950-thread headroom check and, if it still occurs, the affected operation fails without corrupting the store. Package builds are written to a temporary file and renamed only on success.
