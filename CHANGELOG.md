## v1.5.1 (2026-12-12)

# Check release records for CTF Archive Bot

The lockfile now records the current bot version. The earlier lock still identified the package as 1.1.0 and failed locked installation.

### Added

- Added CI checks with Ruff, mypy and Taplo.
- Added regression tests for version codes, the active release and SHA-256 prompt verification.

### Changed

- Updated the stale package version in the Python dependency lock and checked archive handling with static types.
- Applied the shared project blueprint and updated the agent instructions for the lint and governance checks.

### Fixed

- Made missing prompt records and inconsistent release identifiers fail the local release checks.

### Removed

- Archived the previous changelog at `docs/history/bot/v1.5.0/release/reports/previous-changelog.txt`.

### Tests

- Check Python with `ruff check`, `ruff format --check` and mypy. Validate TOML with `taplo fmt --check`.
- Run `python3 -m unittest discover -s tools -p test_release.py -v` and `python3 tools/docs/manage.py check`.

### Verified

- The archived notes preserve the previous changelog bytes. The release registry pairs 1.5.1 with 1050100.

### Known limitations

- Local checks cover the checkout. Published tags, release notes and remote CI require separate verification.

**Version code/name: 1050100 / 1.5.1.**
