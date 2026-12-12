### Lane 3 — Multi-Repository Update Marathon (All Managed Repos)
For **every** managed repository that has bugs, incompatibilities, design inconsistencies, missing skills, or lint failures under the new `v1.11.0` lint engine:
1. Run the new `atelierctl lint` / `atelierctl governance audit` against the repository to get an exact failure ledger.
2. Fix all bugs, incompatibilities, skill gaps, and lint violations in that repository.
3. Run that repository's full local test, build, and lint suite until 100% green.
4. Bump the repository's version appropriately (hotfix `vX.Y.(Z+1)` for bug/lint/sync fixes; minor `vX.(Y+1).0` for feature/skill additions), update its `CHANGELOG.md` (7-heading format), archive any required prompt/plan records, commit cleanly, push, tag (`vM.m.p`), and publish its GitHub Release with **tag-exact title** and **byte-verbatim `CHANGELOG.md` body**.
5. Verify CI status and live `github.release.title` check for each updated repository.
