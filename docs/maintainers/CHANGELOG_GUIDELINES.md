# Changelog guidelines

Keep one release in the root changelog. Record earlier releases in Git tags, release pages and the documentation archive. Use only shipped changes and observed verification results. The first heading names the configured release and its date. Leave a blank line, add a technical headline, then write a conclusion describing the outcome.

```markdown
## v1.4.1 (2026-12-06)

# Documentation release checks

The repository now verifies its release identity against its documentation registry.

### Added

- Added a release identity check.

### Changed

- None.

### Fixed

- None.

### Removed

- None.

### Tests

- Record the test commands and observed results.

### Verified

- Record the environment and independent checks.

### Known limitations

- Record unverified environments or known issues.

**Version code/name: 1040100 / 1.4.1.**
```

Include at least one bullet under each of the seven headings in that order. Use `- None.` when the section is empty. Use the full version name for a development release. The GitHub release title is exactly its tag and its body is the root changelog verbatim.
