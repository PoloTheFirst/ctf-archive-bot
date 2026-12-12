# Antigravity Workspace Rule Adapter (.agent/rules/atelier-standards.md)

<!-- ATELIER-COCKPIT:BEGIN adapter=antigravity-workspace hash=4bcf7d487fca091096db0626210745c11acecfc08dbf0d20c5d85e42dadfb797 -->
1. Before editing, run `atelierctl governance check-alarm`. Halt on `CRITICAL_ALARM` unless `override_confirmed: true`.
2. Run `atelierctl lint --repo .` and `atelierctl governance audit --repo .`. Resolve every failing rule and verify both exit 0.
3. Run project tests, record verified status with `atelierctl project sync` and obtain explicit approval before publishing or syncing external repositories.
<!-- ATELIER-COCKPIT:END -->
