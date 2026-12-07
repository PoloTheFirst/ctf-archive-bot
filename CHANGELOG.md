## v1.2.2 (2026-12-08)

# A release identity that cannot drift from its gate

Version 1.2.2 corrects the shipped identity and closes the check that missed it. The deployed 1.2.1 answered `/health` with `bot_version` 1.2.0 and `version_code` 1020000 because `ctf_archive_bot/version.py` still held the 1.2.0 constants while `version.txt`, `pyproject.toml` and the installed package said 1.2.1, and `tools/version_code.py --check` never read the module it called the single source of truth.

### Added

- Added `tests/test_version.py`, which fails when `ctf_archive_bot/version.py`, `version.txt` or `pyproject.toml` is bumped alone and checks that `API_VERSION` is a positive integer.
- Added the shipped module to the release gate: `tools/version_code.py` now parses `__version__` and `VERSION_CODE` out of `ctf_archive_bot/version.py` with `ast` and reports each disagreement with the configured version.

### Changed

- Changed the release identity to 1.2.2 (code 1020200) in `ctf_archive_bot/version.py`, `version.txt`, `pyproject.toml` and `docs/_meta/versions.json`.
- Changed the `/health` and `/api/v1/meta` assertions in `tests/test_api.py` to compare against the version module instead of repeating the identity as a literal.

### Fixed

- Fixed `/health` and `/api/v1/meta` reporting `bot_version` 1.2.0 and `version_code` 1020000 on a 1.2.1 install; both payloads already read `ctf_archive_bot/version.py`, which now carries the correct values.
- Fixed `tools/version_code.py --check` passing while the module it names as the single source of truth was stale.

### Removed

- Removed the copied identity literal from the two API tests; nothing else was removed.

### Tests

- 131 application tests pass (127 before), including four release-identity tests that couple the module to `version.txt`, `pyproject.toml`, the version-code formula and `API_VERSION`.

### Verified

- `uv run --frozen python -m unittest discover -s tests -q` passes with 131 tests.
- `python3 tools/version_code.py --check` prints `1.2.2 1020200` and exits 0.
- `python3 tools/docs/manage.py check` exits 0 after `python3 tools/docs/manage.py refresh`.
- Leaving `ctf_archive_bot/version.py` at 1.2.0 makes the gate exit 1 with the expected version in the message; the file was then restored and the gate run again.

### Known limitations

- The gate reads literal assignments; a computed or conditionally assigned `__version__` is reported as a parse error instead of being evaluated.
- The version registry entry and the module are still separate inputs; the gate compares them rather than deriving one from the other.

**Version code/name: 1020200 / 1.2.2.**
