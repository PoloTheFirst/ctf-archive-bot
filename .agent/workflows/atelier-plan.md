---
description: Phase 1 discovery and planning workflow bound to Atelier Universal Agent Rules.
---

# /atelier-plan — Discovery & Approval Gate

1. **Pre-Flight Model Alarm:** Check any incoming Handoff Contract or run `atelierctl governance check-alarm` for the active model/effort and task profile. Halt immediately on `CRITICAL_ALARM` without `override_confirmed: true`.
2. **Read-Only Discovery:** Inspect target manifests, version files (`M mm pp dd`), architecture, and test gates without modifying repository files.
3. **Draft Planning Artifacts:** Produce the **Implementation Plan** (`RequestFeedback: true`) and **Task List** artifacts listing exact files, negative-constraint tests, and verification commands.
4. **Hard Stop for Approval:** Stop immediately and wait for explicit user approval before entering Phase 2 edits.
5. **On Approval:** Execute in lean vertical slices with a 3-attempt failure circuit breaker; never edit files outside the approved write boundary.
