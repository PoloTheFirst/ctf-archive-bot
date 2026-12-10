# Antigravity Workspace Rule Adapter (.agent/rules/atelier-standards.md)

<!-- ATELIER-COCKPIT:BEGIN adapter=antigravity-workspace hash=cdafa985db9e0e23631207099d265cab112ae54978cc859c9353546392b1e2ee -->
- **Layer 1 SSOT:** `~/.local/share/atelier-cockpit/governance/UNIVERSAL_AGENT_RULES.md` (`sha256=cdafa985db9e0e23631207099d265cab112ae54978cc859c9353546392b1e2ee`).
- **Rule Budget:** Keep this rule file strictly `< 12,000` characters; load `governance/reference/` only on demand.
- **Alarm Gate:** Halt immediately if `model_mismatch_alarm.severity == "CRITICAL_ALARM"` and `override_confirmed != true`.
- **Workflows:** Use `.agent/workflows/atelier-plan.md`, `atelier-audit.md`, and `atelier-release.md`.
- **Deterministic Check:** Run `atelierctl governance audit --repo .` (`exit 0`) before reporting completion.
<!-- ATELIER-COCKPIT:END -->

## Workspace Delta (User-Authored — Preserved by Sync)

- **Repository:** `{{PROJECT_ID}}`
- **Verify Commands:** `{{VERIFY_COMMANDS}}`
- **Write Scope:** `{{WRITE_SCOPE}}`
