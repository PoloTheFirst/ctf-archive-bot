<!-- ATELIER-COCKPIT:BEGIN adapter=codex-repo hash=4bcf7d487fca091096db0626210745c11acecfc08dbf0d20c5d85e42dadfb797 -->
1. Before editing, run `atelierctl governance check-alarm`. Halt on `CRITICAL_ALARM` unless `override_confirmed: true`.
2. Run `atelierctl lint --repo .` and `atelierctl governance audit --repo .`. Resolve every failing rule and verify both exit 0.
3. Run project tests, record verified status with `atelierctl project sync` and obtain explicit approval before publishing or syncing external repositories.
<!-- ATELIER-COCKPIT:END -->

# Atelier Cockpit status

This repository organizes Discord threads from numbered folders in the local challenge archive. At a milestone or handoff, run `atelierctl project sync --repo "$PWD" --status 'Short verified status'`. If the CLI is unavailable, commit one factual line in `docs/ATELIER_STATUS.md`. Keep credentials, private prompts and handouts out of checkpoints.

## Build & Verify

Run the locked check in [Quick Commands](README.md#quick-commands), `python3 tools/version_code.py --check` and `python3 tools/docs/manage.py check` from the checkout root. Follow [the release workflow](docs/maintainers/WORKFLOW.md) and [authoring rules](docs/maintainers/AUTHORING.md) when updating current facts or archived evidence.

## Atelier Cockpit project status

At creation, a milestone or a handoff, run `atelierctl project sync --repo "$PWD" --status 'Short verified status'`. If the CLI is unavailable, commit one verified line in docs/ATELIER_STATUS.md.
