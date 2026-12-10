# CTF Archive Bot

Run this bot on the workstation that holds your challenge archive. The bot scans numbered folders in `~/Documents/challenge_archive/` from `4-bi0sCTF` onward and organizes new challenges into threads in the corresponding competition channel. Teammates submit a flag with `/ctf submit`; the first confirmed flag moves the thread to its solved title. Server managers reconcile with `/ctf refresh`, package the archive with `/ctf download`, schedule reminders with `/ctf alarm set` and drive the Control API for the desktop console.

## Set up the workstation

Use Linux, Git, Python 3.11 or newer and uv. Clone the repo, then run these commands from its root.

```sh
uv sync --locked
cp -n .env.example .env
chmod 600 .env
```

In the Discord Developer Portal, create an application with a bot and install it in the competition server with the `bot` and `applications.commands` scopes. Give the bot View Channel, Manage Channels, Send Messages, Create Public Threads, Send Messages in Threads, Manage Threads, Embed Links, Attach Files, Read Message History, Bypass Slowmode and Mention Everyone. Enable **Server Members Intent** on the application's Bot page so refresh can enumerate server members. [Discord Developer Portal](https://discord.com/developers/applications)

Set the following values in the local `.env` file. Values are plain text, one assignment per line. Environment variables take precedence, and the v1.0.x names stay valid as aliases when the new name is empty.

| Setting | Value |
| --- | --- |
| `CTF_ARCHIVE_BOT_TOKEN` | Bot token from the application's Bot page (legacy `DISCORD_BOT_TOKEN`) |
| `CTF_ARCHIVE_BOT_CHANNEL_ID` | Existing text or forum channel for the current competition (legacy `DISCORD_COMPETITION_CHANNEL_ID`) |
| `CTF_ARCHIVE_BOT_CURRENT_EVENT` | Exact competition folder name assigned to that channel, such as `4-example` (legacy `CTF_CURRENT_COMPETITION`) |
| `CTF_FIRST_COMPETITION_NUMBER` | Earliest numbered competition scanned for the catalog, threads and enrollment. Defaults to `4`. |
| `CTF_ARCHIVE` | Archive directory, default `~/Documents/challenge_archive` |
| `CTF_GIT_REMOTE` | Name of a Git remote, usually `origin`. Leave empty for local-only operation. |
| `CTF_PUBLISH_CATALOG` | Default `0` compares with GitHub. Setting `1` also publishes all catalog metadata to that branch on refresh. |
| `CTF_GIT_BRANCH` | Catalog branch, default `main` |
| `CTF_ARCHIVE_BOT_FEATURES` | `all` or a comma list of `submit,pull,download,alarm,api` |
| `CTF_ARCHIVE_BOT_API_TOKEN` | Bearer and HMAC secret for the Control API. Empty disables `/api/v1`. |
| `CTF_ARCHIVE_BOT_API_HOST` | Control API bind address, default `127.0.0.1` |
| `CTF_ARCHIVE_BOT_API_PORT` | Control API port, default `8788` |
| `CTF_ARCHIVE_BOT_THREAD_LOG` | Reported in `/health`; packages always include transcripts since 1.5.0 |
| `CTF_ARCHIVE_BOT_THREAD_LOG_LIMIT` | Messages captured per thread, default `5000` |
| `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` | Hours before a package under `.runtime/packages/` is deleted, default `168` |
| `CTF_ARCHIVE_BOT_R2_ACCOUNT_ID` | Cloudflare account id used to sign R2 requests; empty disables R2 delivery |
| `CTF_ARCHIVE_BOT_R2_BUCKET` | R2 bucket that receives archive packages, delivered as a presigned link; empty disables R2 delivery |
| `CTF_ARCHIVE_BOT_R2_ACCESS_KEY_ID` | R2 access key id; empty disables R2 delivery |
| `CTF_ARCHIVE_BOT_R2_SECRET_ACCESS_KEY` | R2 secret access key; empty disables R2 delivery |
| `CTF_ARCHIVE_BOT_R2_PREFIX` | Key prefix for uploaded packages, default `packages/` |
| `CTF_ARCHIVE_BOT_RUNTIME` | Absolute path holding `archive.sqlite3`; default `<checkout>/.runtime`. Point a new checkout at state that already exists instead of letting it rebuild Discord card state. |
| `CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE` | `1` permits a start where no database exists yet; without it the bot refuses to run and exits 2 |

R2 delivery stays off while the account id, bucket, access key or secret is empty, and packages then stay local.

Choose a remote and branch the workstation can read. Publishing also requires Git push access. A personal installation can use a fork. Run the following from the checkout to preview the local catalog and start the Discord connection.

```sh
.venv/bin/ctf-archive-bot catalog --local
.venv/bin/ctf-archive-bot run
```

The `ctf-tidy` console script remains as a deprecated alias and prints a notice. Keep the bot running on the archive workstation. The configured competition uses its existing channel. Each other competition gets a sibling channel of the same type, in the same category with the same permission overwrites. After publishing, the bot checks unfinished challenge threads against the server roster. It adds missing members who can view the parent channel, including bot accounts, and restores archived threads to their previous state. Repeating refresh picks up new arrivals and retries failed additions. Text channels get a starter message and public thread per challenge. Forum channels get one post per challenge.

## Commands

| Command | Who | Effect |
| --- | --- | --- |
| `/ctf submit` | thread participant | Picks competition → category → challenge, opens the flag form, and after confirmation records the solve and retitles the thread |
| `/ctf writeup add` | thread participant | Picks a challenge, then posts a Markdown write-up with up to five files for manager review |
| `/ctf writeup accept [id]` | manager | Picks a challenge and one of its posted write-ups; copies it into the challenge folder and appends the manifest. An id skips the picker |
| `/ctf writeup reject [id]` | manager | Picks a challenge and one of its posted write-ups, then deletes the staged copy. An id skips the picker |
| `/ctf flag show` | manager | Picks a challenge and reveals the stored flag in an ephemeral message; every reveal is audited |
| `/ctf flag revert` | manager | Picks a challenge, returns it to Unfinished and restores its thread title |
| `/ctf mark <state>` | manager | Picks a challenge and corrects its status by hand; the change is audited |
| `/ctf pull [preset]` | manager | Opens the pull form or replays a saved preset |
| `/ctf presets list` / `delete` | manager | Manages saved pull rules |
| `/ctf download` | manager | Packages the archive as a deterministic tar.gz and, above Discord's upload limit, posts a download link |
| `/ctf alarm set` / `list` / `cancel` | manager | Schedules event reminders |
| `/ctf queue status` | manager | Lists queued and recent background jobs |
| `/ctf refresh` / `status` / `update` | manager / anyone | Reconciles the archive, reports health and opens the picker |

## Flag submissions and write-ups

`/ctf submit` opens a modal with the flag and an optional note. The flag is never echoed in the channel. The confirmation card shows the challenge, the resolved status and a warning when the thread already has a confirmed flag; it expires after fifteen minutes.

On confirm the bot stores the SHA-256 digest and an AES-GCM copy of the flag, records the submission, and renames the thread to `✅category - name` and archives it. Only a confirmed flag changes a thread status: a manual rename is audited and the recorded title is restored, because a rename does not record a solve. Write-ups are optional: `/ctf writeup add` stages Markdown plus up to two files (20 MB total) under `.runtime/inbox/`, posts it in the thread, and a manager accepts it into `writeups/writeup-<id>/` inside the challenge folder with a manifest entry.

The flag key comes from `CTF_ARCHIVE_BOT_FLAG_KEY` when set; otherwise the bot creates `.runtime/flag.key` with mode 0600. When `cryptography` is unavailable the digest is still stored and the encrypted copy is skipped.

## Pull rules

`/ctf pull` opens a form with five fields: members (mentionable multi-select), categories (all or specific), mode (Existing threads now, Save as rule, Both), filter (Unfinished only, All including ✅☑️, Current thread only) and an optional preset name. The confirmation card shows the resolved member count, matched thread count, queue ETA and the filter. Confirming enqueues a serial job that adds members to the matching threads; the queue respects Discord rate limits and stops at 950 active threads per parent, well below the 1000-thread guild cap. The queue resumes unfinished jobs after a restart.

## Archive packages

`/ctf download` asks for the competition and the scope (unfinished, all or one challenge); thread transcripts are always packaged, so there is nothing to choose; `One challenge` expands the form in place with a category and a challenge select, so the form is never replaced by a separate picker. The bot builds the package in the background, reports progress in `/ctf queue status`, and answers with the challenge count and the package size. A package inside Discord's 8 MiB attach limit is attached to the message. A larger package is uploaded to the bucket named by `CTF_ARCHIVE_BOT_R2_BUCKET` and announced with a **Download** button holding a presigned link, so a teammate fetches it from their own machine without the bot's host or a token. The link expires after `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (168 hours by default). With no R2 credentials the card says the link is unavailable and the package stays in `.runtime/packages/`. [The delivery plan](docs/maintainers/DELIVERY_PLAN.md) records the move to GitHub Releases and a per-competition git archive for write-ups; nothing in it ships yet, so R2 stays the only payload backend. The layout is:

```text
<event_slug>/manifest.json
<event_slug>/<category>/<challenge>/README.md
<event_slug>/<category>/<challenge>/thread_log.md
<event_slug>/<category>/<challenge>/attachments/<file>
```

Builds are byte-for-byte reproducible for the same inputs and timestamp: tar members carry mtime 0, uid and gid 0, sorted names and fixed modes. The manifest records the generated timestamp, scope, per-file SHA-256 values and the thread id and title of each transcript. Thread transcripts are capped at `CTF_ARCHIVE_BOT_THREAD_LOG_LIMIT` messages; truncation is recorded in the manifest. Authors appear by display name and user IDs never appear.

Finished jobs record the package path, its SHA-256 digest and byte count. `/api/v1/archives` exposes both values and `/api/v1/archives/{job_id}/manifest` reads the manifest without unpacking the archive on the client. Packages under `.runtime/packages/` are deleted after `CTF_ARCHIVE_BOT_PACKAGE_TTL_HOURS` (default 168), checked at startup and after every package job; the job row keeps its digest after the file is gone.

## Event alarms

`/ctf alarm set` collects the event name, start time, announcement channel, an optional mention and the reminder offsets, then shows a confirmation card with **Sync scheduled event**, **Auto-crawl at T-0**, **Set end time**, **Save** and **Cancel**. Start times accept `YYYY-MM-DD HH:MM UTC`, explicit offsets such as `+08:00`, or a Unix timestamp. The scheduler checks active alarms every thirty seconds and fires each offset once, skipping offsets that passed before the alarm was created. T-0 auto-crawl is off by default; alarms alert only unless the toggle is enabled.

## Control API

When `CTF_ARCHIVE_BOT_API_TOKEN` is set and the `api` feature is enabled, the bot serves a local FastAPI application on `127.0.0.1:8788` (override with the host and port settings). Every `/api/v1` route requires `Authorization: Bearer <token>`; the ingest route also accepts an `X-CTF-Signature: sha256=<hex>` HMAC of the raw body. The desktop console uses this API instead of holding a Discord token.

`GET /health` stays unauthenticated and carries only names, counters and the watcher snapshot: release identity, thread headroom and scan timestamps. Discord identifiers and the archive path appear in `/api/v1` responses only. A console that cannot attach a bearer header to a file download mints a ticket instead, valid for 300 seconds and for exactly one download of that job.

`POST /api/v1/pull` has two outcomes. Without `dry_run` it validates the plan, persists the named preset for `mode: save` or `both`, and answers `202` with the queued job id and entry count; an empty resolution is `409 no_matches`. With `dry_run: true` it validates and resolves the same way but answers `200` with `{dry_run, event, scope, mode, challenges, members, eta_seconds}`, queues no job and saves no preset, so an empty resolution is a `200` preview with `challenges: 0`; a `save` or `both` dry run also skips the preset requirement because nothing is written.

`GET /api/v1/guilds/{guild_id}/channels/{channel_id}/threads` lists one channel's threads. With `archived=false` (the default) it returns active threads only; `archived=true` adds accessible public archived threads. The response is `{"threads":[{"id":"...","name":...,"parent_id":"...","archived":...}],"truncated":false}`; thread and parent ids are JSON strings, and `truncated` is true when the 500-row cap hides threads. A text, announcement or forum channel is required; other types return `409 channel_wrong_type`. A bot that cannot view the channel gets `403 channel_forbidden`, and archived listing also needs Read Message History (`403 threads_forbidden`).

`GET /api/v1/guilds/{guild_id}/members` reads the full non-bot roster through `fetch_members(limit=None)`, caches it for five minutes, and returns `{"members":[{"id","username","display_name","avatar_url","roles"}]}`. It returns a structured 503 when Discord times out (`guild_members_unavailable`), refuses the roster because the bot lacks the Server Members Intent or guild access (`guild_members_forbidden`), needs the Server Members Intent (`guild_members_intent_missing`), or returns fewer members than `member_count` (`guild_members_incomplete`) instead of a partial list.

`POST /api/v1/messages` posts one prepared message into a channel on the effective broadcast allow-list: the stored `broadcast_channels` list when one exists, otherwise `CTF_ARCHIVE_BOT_BROADCAST_CHANNELS` (comma-separated ids). An empty effective list disables the route. It refuses `@everyone` and `@here`, sends with `AllowedMentions.none()`, answers a `dry_run` preview without sending anything, and stops after ten sends a minute. `GET /api/v1/broadcast/channels` reports the list and its source, `PUT /api/v1/broadcast/channels` replaces it after checking every id, and `GET /api/v1/meta` reports it to an authenticated caller.

| Route | Purpose |
| --- | --- |
| `GET /health` | Unauthenticated liveness, schema and release identity, thread headroom, queue depth and listener snapshot |
| `GET /api/v1/meta` | API version, bot version, version code, schema and capability list |
| `GET /api/v1/discord/metadata` | `guild_id` (the resolved default guild), channels, Discord categories, roles, a filtered, paginated member list, forum threads (`threads`, `threads_truncated`), and `challenge_categories` (the archive tree's event -> challenge-category vocabulary that a pull filter accepts) |
| `GET` / `POST /api/v1/channels` | List event-channel bindings, or bind an event to an existing channel or a new one |
| `GET /api/v1/guilds/{guild_id}/channels/{channel_id}/threads` | Active threads, plus accessible public archived threads when `archived=true`, with a `truncated` flag |
| `GET /api/v1/guilds/{guild_id}/members` | Complete non-bot member roster with usernames, display names, avatars and roles |
| `DELETE /api/v1/channels/{event}` | Remove an event's channel binding |
| `POST /api/v1/pull` | Preview a pull plan with `dry_run`, or enqueue it |
| `GET /api/v1/pull/{job_id}` | Read one background job |
| `GET` / `POST /api/v1/alarms` | List or create event alarms |
| `PATCH` / `DELETE /api/v1/alarms/{alarm_id}` | Edit an alarm in place or cancel it |
| `POST /api/v1/alarms/{alarm_id}/run` | Crawl the alarm's matches now |
| `POST /api/v1/alarms/{alarm_id}/end` | End the event now and mark the alarm complete |
| `GET /api/v1/archives` | Recent archive jobs with their artifact digest and byte count |
| `POST /api/v1/archives` | Queue an archive job for an event channel without a Discord interaction |
| `POST /api/v1/archives/{job_id}/ticket` | Mint a one-shot download ticket |
| `GET /api/v1/archives/{job_id}/manifest` | Read the manifest inside a finished package |
| `GET /api/v1/archives/{job_id}/download` | Download a finished package with a bearer header or a ticket |
| `POST /api/v1/sync` | Run one catalog reconcile in a worker thread |
| `POST /api/v1/messages` | Post one prepared message into an allow-listed channel |
| `GET` / `PUT /api/v1/broadcast/channels` | Read or replace the broadcast allow-list |
| `POST /api/v1/ingest/challenges` | Write a ChallengeBundle v1 into the archive |

### Live thread probe

`tools/live_thread_probe.py` creates one bot-owned sample thread through the production `Publisher.create_and_apply_rule` path and the saved auto-pull rule for the parent channel in the deployment checkout's runtime database. It authenticates with `discord.Client.login` over HTTP only, never starts the bot or a gateway, never calls the Control API, never deletes the sample, and never retries enrollment. The starter message uses `AllowedMentions.none()`; the thread name rejects `@`, so the sample mentions nobody.

Dry run (the default; no Discord connection):

```sh
.venv/bin/python tools/live_thread_probe.py --channel <channel-id>
```

Live run, leaving an active sample thread for inspection:

```sh
.venv/bin/python tools/live_thread_probe.py --channel <channel-id> --confirm
```

The channel must already have an enabled saved rule with explicit member ids; otherwise the probe exits before creating anything. It verifies `guild.active_threads()`, `thread.fetch_members()`, parent and archive state, and the recorded `thread_pull_events` row, then prints JSON with `thread_id` and `parent_id` as strings, the rule, the member presence and the telemetry. `--name` overrides the timestamped default; `--repo` points at another deployment checkout. The token comes from that checkout's `.env`; no token or real id belongs in the repository.

## Automatic crawler releases

Every 15 seconds the bot checks numbered competition folders in `~/Documents/challenge_archive/`, starting at `4-bi0sCTF` by default. It discovers later numbered competitions automatically. It waits for two matching file snapshots and uses the crawler's shared directory lock to avoid reading a release during an update. The final `README.md` identifies a ready challenge. The bot creates or recovers its thread, posts the crawler's original `attachments.tar.gz` inside it when present, and adds members who can view the parent channel while the challenge is unfinished. The category in the thread title comes from the challenge's parent folder. Renaming that folder gives each challenge a fresh thread under the new category, starting as Unfinished. The old discussion stays in Discord.

Files that exceed the guild's single-upload limit are sent in numbered parts with the checksum and a reassembly command. Each uploaded part has a digest marker. After a disconnect or laptop restart the watcher rechecks Discord before sending a missing part or adding a member. The install adopts already-published challenges as its baseline and catches up on new releases that arrived while the bot was offline.

Run `/ctf status` to privately check the bot's connection, archive watcher, pending challenges and latest archive and thread status scans.

## Thread titles and the picker

Every command that needs a challenge walks **competition → category → challenge** (`/ctf submit`, `/ctf update`, both write-up reviews, both flag commands, `/ctf mark` and the one-challenge download scope). Competitions sort by their leading number in descending order, so `12-finals` appears before `4-qualifier`. Each menu has up to 25 choices per page and includes navigation for longer lists.

When the same challenge name is filed under two categories in one competition, the picker lists it once: the copy with handouts wins, then the alphabetical category, event and name order. Nothing is deleted from the archive; `python3 tools/duplicates.py` prints every collision without changing a file.

| Status | Thread title |
| --- | --- |
| Unfinished | `category - challenge`, open |
| Solved live | `✅category - challenge`, archived |
| Upsolved | `☑️category - challenge`, archived |

Both completed statuses stop automatic and manual-refresh enrollment. Managers can reopen a challenge with `/ctf flag revert` or `/ctf mark`. The bot stores status, channel bindings, cards, submissions, presets, alarms and jobs in `.runtime/archive.sqlite3`. A v1.0.x `.runtime/bot.sqlite3` is copied once on first start. Back up this file with the workstation. Keep one bot process per checkout.

## What refresh copies

Use a numbered competition folder, followed by category and challenge. Spaces and Unicode names are supported.

```text
~/Documents/challenge_archive/
  12-finals/
    misc/
      Radio Puzzle/
        README.md
        sample.wav
        attachments.tar.gz
```

| Destination | Contents |
| --- | --- |
| Workstation `.runtime/catalog.json` and optional shared GitHub `catalog.json` | Competition, category, challenge folder name, prompt SHA-256, and each recognized handout's filename, byte count and SHA-256 |
| Local checkout under `.runtime/challenges/` | A byte-for-byte copy of each available challenge README under its original folder path |
| Discord | The challenge prompt, a handout inventory when present, and size-eligible image or audio files explicitly linked from the prompt |

The inventory covers top-level competition packages (`.tar.gz`, `.tgz`, `.zip`, `.tar.xz`, `.tar.bz2`, `.7z`) and supported image or audio files. Manual refresh and the watcher build the same inventory. A change to a supported file updates the challenge card after it settles. Both wait for a finished README and any official bundle referenced in it. A manual refresh during a crawler update reports which competition is busy and can be retried. The automatic watcher uploads the configured crawler's official handout bundle into its challenge thread. Personal scripts, nested working directories, browser captures and writeups are outside the import. A challenge with an empty README still gets a thread. Long prompts use a preview and a Markdown attachment when the prompt fits the guild's upload limit. Linked media share an upload budget equal to that limit.

Refresh reads the configured Git branch into a temporary checkout and merges catalog entries by their full three-part path into `.runtime/catalog.json`. The public repository starts with an empty catalog. To publish the merged catalog, enable `CTF_PUBLISH_CATALOG=1` on the workstation. This makes the names, filenames, sizes and hashes listed above visible to everyone who can read that repository.

To reconcile the catalog without posting to Discord, run `.venv/bin/ctf-archive-bot catalog`. To run the offline tests, use `.venv/bin/python -m unittest discover -s tests -v`.

## Quick Commands

From the checkout root, verify the locked application locally.

```sh
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v
```

[Operating procedures](docs/OPERATIONS.md) · [Release checks](docs/maintainers/WORKFLOW.md) · [Current status](docs/STATUS.md)

[Project license](LICENSE) · GPL-3.0-or-later. Governance tools carry separate [license terms](tools/docs/COPYING).
