---
description: Inspect repository readiness before planning changes.
---

# /atelier-plan

Run `atelierctl governance check-alarm` and halt on `CRITICAL_ALARM` without `override_confirmed: true`.
Inspect the read-only baseline with `atelierctl lint --repo .` and `atelierctl governance audit --repo .`.
List the proposed edits, affected rules and tests. Wait for approval of the implementation plan and task list.
