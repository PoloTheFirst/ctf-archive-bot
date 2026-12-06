## v1.0.5 (2026-12-06)

# Versioned maintenance records and release checks

Maintainers can verify the project version, find its operating procedures and detect changes to archived evidence from a local checkout.

### Added

- Added a single current release note, registered historical tags and documented the boundary between local archive data and Discord publication.

### Changed

- The Python package and locked environment identify this documentation release. The project license is GPL-3.0-or-later.

### Fixed

- None.

### Removed

- None.

### Tests

- `uv run --frozen python -m unittest discover -s tests -v` passed all 30 existing application tests.

### Verified

- The version check and the documentation refresh/check passed in the local release checkout.

### Known limitations

- Verification used temporary archives and local test fixtures. No live competition, workstation service or Discord integration was exercised.

**Version code/name: 1000500 / 1.0.5.**
