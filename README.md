# CTF Archive Bot

Run this bot on the workstation that holds your challenge archive. The bot scans numbered folders in `~/Documents/challenge_archive/` from `4-bi0sCTF` onward and organizes new challenges into threads in the corresponding competition channel. A server manager can also run `/ctf refresh` to reconcile the catalog with GitHub and recheck memberships. Teammates use `/ctf update` to update a challenge from a private Discord form.

## Set up the workstation

Use Linux, Git, Python 3.11 or newer and uv. Clone the repo, then run these commands from its root.

```sh
uv sync --locked
cp -n .env.example .env
chmod 600 .env
```

In the Discord Developer Portal, create an application with a bot and install it in the competition server with the `bot` and `applications.commands` scopes. Give the bot View Channel, Manage Channels, Send Messages, Create Public Threads, Send Messages in Threads, Manage Threads, Embed Links, Attach Files and Read Message History. Enable **Server Members Intent** on the application’s Bot page so refresh can enumerate server members. [Discord Developer Portal](https://discord.com/developers/applications)

Set the following values in the local `.env` file. Values are plain text, one assignment per line. Environment variables take precedence.

| Setting | Value |
| --- | --- |
| `DISCORD_BOT_TOKEN` | Bot token from the application's Bot page |
| `DISCORD_COMPETITION_CHANNEL_ID` | Existing text or forum channel for the current competition |
| `CTF_CURRENT_COMPETITION` | Exact competition folder name assigned to that channel, such as `4-example` |
| `CTF_FIRST_COMPETITION_NUMBER` | Earliest numbered competition scanned for the catalog, threads and enrollment. Defaults to `4`. |
| `CTF_ARCHIVE` | Archive directory, default `~/Documents/challenge_archive` |
| `CTF_GIT_REMOTE` | Name of a Git remote, usually `origin`. Leave empty for local-only operation. |
| `CTF_PUBLISH_CATALOG` | Default `0` compares with GitHub. Setting `1` also publishes all catalog metadata to that branch on refresh. |
| `CTF_GIT_BRANCH` | Catalog branch, default `main` |

Choose a remote and branch the workstation can read. Publishing also requires Git push access. A personal installation can use a fork. Run the following from the checkout to preview the local catalog and start the Discord connection.

```sh
.venv/bin/ctf-archive-bot catalog --local
.venv/bin/ctf-archive-bot run
```

Keep the bot running on the archive workstation. The configured competition uses its existing channel. Each other competition gets a sibling channel of the same type, in the same category with the same permission overwrites. After publishing, the bot checks unfinished challenge threads against the server roster. It adds missing members who can view the parent channel, including bot accounts, and restores archived threads to their previous state. Repeating refresh picks up new arrivals and retries failed additions. Text channels get a starter message and public thread per challenge. Forum channels get one post per challenge.

## Automatic crawler releases

Every 15 seconds the bot checks numbered competition folders in `~/Documents/challenge_archive/`, starting at `4-bi0sCTF` by default. It discovers later numbered competitions automatically. It waits for two matching file snapshots and uses the crawler's shared directory lock to avoid reading a release during an update. The final `README.md` identifies a ready challenge. The bot creates or recovers its thread, posts the crawler's original `attachments.tar.gz` inside it when present, and adds members who can view the parent channel while the challenge is unfinished. The category in the thread title comes from the challenge’s parent folder. Renaming that folder gives each challenge a fresh thread under the new category, starting as Unfinished. The old discussion stays in Discord. The picker, title-mark scan and member enrollment follow the current folder path. The configured competition uses its existing channel. Future competitions use their own sibling channels. Earlier competition directories stay outside the scan.

Files that exceed the guild's single-upload limit are sent in numbered parts with the checksum and a reassembly command. Each uploaded part has a digest marker. After a disconnect or laptop restart the watcher rechecks Discord before sending a missing part or adding a member. The install adopts already-published challenges as its baseline and catches up on new releases that arrived while the bot was offline. Automatic delivery updates the workstation catalog locally.

Run `/ctf status` to privately check the bot’s connection, archive watcher, pending challenges and latest archive and thread status scans. The laptop must be awake and connected for the Discord command to respond.

## Laptop application

On a Linux desktop with GTK 4, PyGObject and the bot's systemd user service installed, run:

```sh
/usr/bin/python3 desktop/install.py --icon /path/to/avatar.png
```

Open **CTF Archive Bot** from the applications menu. The window shows the Discord connection and archive watcher, opens the competition channel or archive folder, and starts or stops the existing service. Closing the window leaves the service running.

## Update a challenge

Open `/ctf update` and select **competition → category → challenge → status**. Competitions sort by their leading number in descending order, so `12-finals` appears before `4-qualifier`. Each menu has up to 25 choices per page and includes navigation for longer lists. The form shows the current status before you choose a new one. A member can update a competition if they can view its channel and send messages in its threads.

| Selected status | Thread |
| --- | --- |
| Unfinished | `category - challenge`, open |
| Solved live | `✅category - challenge`, archived |
| Upsolved | `☑️category - challenge`, archived |

Teammates can also mark a challenge by adding ✅ (Solved live) or ☑️ (Upsolved) at the start of its Discord thread title. The bot saves the new status when it sees the rename and checks active and archived threads at startup and every five minutes to catch missed edits. The next time you select that challenge in `/ctf update`, the form shows the saved status. A manual mark preserves the thread’s name and archive setting.

Both completed statuses stop automatic and manual-refresh enrollment. To reopen a challenge, select **Unfinished** in the form. It becomes eligible for enrollment on the next refresh. The bot stores status, channel bindings and starter message IDs in `.runtime/bot.sqlite3`. Back up this file with the workstation. Keep one bot process per checkout.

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

The inventory covers top-level competition packages (`.tar.gz`, `.tgz`, `.zip`, `.tar.xz`, `.tar.bz2`, `.7z`) and supported image or audio files. Manual refresh and the watcher build the same inventory. A change to a supported file updates the challenge card after it settles. Both wait for a finished README and any official bundle referenced in it. A manual refresh during a crawler update reports which competition is busy and can be retried. The automatic watcher uploads the configured crawler’s official handout bundle into its challenge thread. Personal scripts, nested working directories, browser captures and writeups are outside the import. A challenge with an empty README still gets a thread. Long prompts use a preview and a Markdown attachment when the prompt fits the guild's upload limit. Linked media share an upload budget equal to that limit.

Refresh reads the configured Git branch into a temporary checkout and merges catalog entries by their full three-part path into `.runtime/catalog.json`. The public repository starts with an empty catalog. To publish the merged catalog, enable `CTF_PUBLISH_CATALOG=1` on the workstation. This makes the names, filenames, sizes and hashes listed above visible to everyone who can read that repository. A changed catalog gets its own commit. The device supplies the current version for challenges it holds. The catalog can retain GitHub-only and historical entries. Discord publication requires a ready challenge at the exact local competition, category and challenge path. An unavailable archive or failed Git operation stops Discord publication for that refresh. A concurrent Git push can be retried by running refresh again.

The command then creates missing threads and updates changed starter messages. Repeating it keeps the recorded solve status. Interrupted uploads can be retried using the stored message ID or the bot's marker on the starter. A server manager can read the posted, updated, unchanged and failure counts in the private command response.

To reconcile the catalog without posting to Discord, run `.venv/bin/ctf-archive-bot catalog`. To run the offline tests, use `.venv/bin/python -m unittest discover -s tests -v`.


## Quick Commands

From the checkout root, verify the locked application locally.

```sh
uv sync --frozen
uv run --frozen python -m unittest discover -s tests -v
```

[Operating procedures](docs/OPERATIONS.md) · [Release checks](docs/maintainers/WORKFLOW.md) · [Current status](docs/STATUS.md)

[Project license](LICENSE) · GPL-3.0-or-later. Governance tools carry separate [license terms](tools/docs/COPYING).
