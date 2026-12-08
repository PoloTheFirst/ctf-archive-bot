<!-- ATELIER-COCKPIT:BEGIN adapter=codex-repo hash=520593908e65fcd9d1706a4b2f724fba32971b9eaa53ae6a4f406807ed39ebb5 -->
- **Governance SSOT:** Follow `~/.local/share/atelier-cockpit/governance/UNIVERSAL_AGENT_RULES.md` (`sha256=520593908e65fcd9d1706a4b2f724fba32971b9eaa53ae6a4f406807ed39ebb5`). Do not duplicate universal rules or create per-model rulebooks.
- **Pre-Flight Alarm:** Halt before editing if a Handoff Contract or `atelierctl governance check-alarm` reports `CRITICAL_ALARM` without `override_confirmed: true`.
- **Prompts & Packaging:** Move loose prompts from the workspace root (`~/Projects/`) or `_archive/` into `docs/prompts/vX.Y.Z/` + `INDEX.md` (`local/` if raw in public repo) and flip `status` on closeout; follow `package-management` for Linux/Windows releases.
- **Budget & Audit:** Keep combined Codex `AGENTS.md` chain `< 32 KiB`; verify `atelierctl governance audit --repo .` (`exit 0`) and `atelier-daemon scan-secrets --all`.
<!-- ATELIER-COCKPIT:END -->

# Atelier Cockpit status

This repository organizes Discord threads from numbered folders in the local challenge archive. At a milestone or handoff, run `atelierctl project sync --repo "$PWD" --status 'Short verified status'`. If the CLI is unavailable, commit one factual line in `docs/ATELIER_STATUS.md`. Keep credentials, private prompts and handouts out of checkpoints.

## Build & Verify

Run the locked check in [Quick Commands](README.md#quick-commands), `python3 tools/version_code.py --check` and `python3 tools/docs/manage.py check` from the checkout root. Follow [the release workflow](docs/maintainers/WORKFLOW.md) and [authoring rules](docs/maintainers/AUTHORING.md) when updating current facts or archived evidence.

## Atelier Cockpit project status

At creation, a milestone or a handoff, run `atelierctl project sync --repo "$PWD" --status 'Short verified status'`. If the CLI is unavailable, commit one verified line in docs/ATELIER_STATUS.md.
