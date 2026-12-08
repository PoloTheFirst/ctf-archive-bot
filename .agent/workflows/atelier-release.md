---
description: Pre-release verification, Walkthrough Artifact, and manual publication approval gate.
---

# /atelier-release — Verification & Publication Gate

1. **Version & Changelog Parity:** Run `python3 tools/version_code.py --check` (`M mm pp dd` ↔ SemVer) and verify single-current-release `CHANGELOG.md` + archived previous notes.
2. **Full Deterministic Verification:** Run formatter, linter, unit/integration + negative-constraint tests, `python3 tools/docs/manage.py check`, `atelier-daemon scan-secrets --all`, and `atelierctl governance audit --repo "$PWD"` (`exit 0`).
3. **Walkthrough Artifact:** Record exact command outputs, pass counts, and budget measurements in `walkthrough.md`.
4. **Status Sync:** Update local checkpoint via `atelierctl project sync --repo "$PWD" --status '<verified summary>'`.
5. **Hard Stop Before External Actions:** Do NOT run `git push`, `gh repo create`, create tags/releases, or sync external repositories until the user explicitly approves.
