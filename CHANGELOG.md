## v1.2.1 (2026-12-08)

# A runtime directory the bot cannot silently lose

Version 1.2.1 makes the bot's state location explicit and refuses to start when that state is missing. A checkout that is not the deployment can no longer boot on an empty database and rewrite Discord card state by accident.

### Added

- Added `CTF_ARCHIVE_BOT_RUNTIME` so a checkout can point at the directory that holds `archive.sqlite3` instead of creating state beside itself.
- Added `CTF_ARCHIVE_BOT_ALLOW_FRESH_STATE=1` as the deliberate opt-in that creates an empty runtime directory for a genuinely new deployment.
- Added the Runtime state section to `docs/OPERATIONS.md` with the variable, the guard, the opt-in and the recovery recipe.

### Changed

- Changed the runtime directory to one resolved value in `ctf_archive_bot/config.py`; the bot, the watcher, the publisher, catalog refresh, sync, pulls, submissions and thread status all read `settings.runtime`.
- Changed `reconcile` to resolve the same value through `config.load` when no runtime is passed, so `ctf-archive-bot catalog` honours the override without a second settings path.

### Fixed

- Fixed startup on a checkout without state: `config.ensure_database` now prints the resolved database path, the override variable and the opt-in, then exits with status 2 before any Discord client is constructed and without creating the directory.
- Fixed the legacy `bot.sqlite3` copy so it still runs only when the target database is absent and the legacy file exists; existing state is never moved, deleted or copied between checkouts.

### Removed

- Removed nothing else: the runtime layout, the database filename, every route and the schema version are unchanged.

### Tests

- 127 application tests pass, including 9 new `RuntimeStateTests` covering the honoured override, the absolute-path requirement, the default location, refusal without state, acceptance with state, the opt-in, the guard firing before any Discord client, and reconcile writing under the resolved directory.

### Verified

- `uv run --frozen python -m unittest discover -s tests -q` passes with 127 tests.
- `python3 tools/version_code.py --check` and `python3 tools/docs/manage.py check` exit 0.
- A manual `ctf-archive-bot --repo <fresh checkout> run` printed the refusal and exited 2 without touching Discord.

### Known limitations

- State is never copied or migrated automatically; pointing `CTF_ARCHIVE_BOT_RUNTIME` at the real runtime directory stays an operator decision.
- The guard proves the database file exists, not that it belongs to the intended deployment.

**Version code/name: 1020100 / 1.2.1.**
