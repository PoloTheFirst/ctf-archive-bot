---
description: Verify the release and record a local checkpoint.
---

# /atelier-release

Run the project checks, `atelier-daemon scan-secrets --all`, `atelierctl lint --repo .` and `atelierctl governance audit --repo .`.
Require exit 0 and record evidence with `atelierctl project sync --repo . --status 'Verified status'`.
Obtain explicit approval before pushing, creating a release or syncing another repository.

Run `atelierctl doctor`, `atelierctl lint --all` and `atelierctl lint --security`.

For Cockpit itself, verify the current manifest, skill set, token projections and service profile with `python3 tools/project_tokens.py --check` and `atelierctl governance audit --repo .`.
Verify both profiles with `atelierctl header render` and compare `atelierctl modules status` to the registered inventory. Exercise the Rust snapshots and IPC tests.
Refresh changed guide scenes and run `python3 tools/check_ui_fields.py`, `python3 tools/check_user_guide.py`, `python3 tools/check_contrast.py` and `node tools/check-blueprint-diagrams.mjs`. Exit on missing controls, stale capture evidence or broken diagrams.
Never mutate external services without explicit per-action approval.
