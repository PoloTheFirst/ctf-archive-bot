## v1.1.0-dev.1 (2026-12-07)

# Rename the project to CTF Archive Bot

The package, console entry point and Discord service now carry the ctf-archive-bot identity. The ctf-tidy command remains as a deprecated shim while the v1.1.0 feature work lands.

### Added

- Added a deprecated ctf-tidy console entry point that prints a notice and forwards to the renamed CLI.

### Changed

- Renamed the Python package from `ctf_tidy` to `ctf_archive_bot`, distribution and repository references to ctf-archive-bot, and the systemd unit to ctf-archive-bot.service.

### Fixed

- None.

### Removed

- None.

### Tests

- `python -m unittest discover -s tests -v` passed all 30 existing application tests in the local checkout.

### Verified

- `python3 tools/version_code.py --check` and `python3 tools/docs/manage.py check` passed in the local checkout.

### Known limitations

- Environment variable names, the runtime SQLite filename and the Docker artefacts are unchanged until the settings and packaging phases.

**Version code/name: 1009901 / 1.1.0-dev.1.**
