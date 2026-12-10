# DeepSeek Harness (DSH) Preamble Adapter (.dsh/atelier-preamble.md)

<!-- ATELIER-COCKPIT:BEGIN adapter=dsh-preamble hash=cdafa985db9e0e23631207099d265cab112ae54978cc859c9353546392b1e2ee -->
- **Universal Rules (SSOT):** Apply `~/.local/share/atelier-cockpit/governance/UNIVERSAL_AGENT_RULES.md` (`sha256=cdafa985db9e0e23631207099d265cab112ae54978cc859c9353546392b1e2ee`).
- **Session & Context Discipline:** Keep this preamble thin; use active `billion-context` (`0.1.219`) with `billion-context-discipline` (`SKILL.md`, zero competing compactors) and load `governance/reference/` only on demand.
- **Confirmed Runtime (`restored-desktop`):** CachyOS native (`makepkg`/`pacman`). Active plugins: `@michengai/dsh-code-review`, `dsh-plugin-superpowers`, `@whiteplusms/dsh-git-graph`, `dsh-deja`, `@linxin666/dsh-web-all`, `dsh-ops`, `dshmarket`; if `dsh-codeeek` or `dsh-taskboard` are absent, persist repo maps/tasks in tracked files instead.
- **Pre-Flight & API Cost:** Halt before editing on `CRITICAL_ALARM` without `override_confirmed: true`; check DeepSeek weekday UTC peak hours (`01:00–04:00` & `06:00–10:00 UTC`, 2x rate).
- **Prompts & Packaging:** Move loose prompts from the workspace root (`~/Projects/`) into `<repo>/docs/prompts/vX.Y.Z/` + `INDEX.md` (`local/` on public repos); follow `package-management` for Linux (`nFPM`/`PKGBUILD`, zero install-time GUI) & Windows (`windows-latest` Inno/WiX/portable).
- **Zero Per-Model Forks & Exit Gate:** Never create model-specific rulebooks; verify tests, `atelierctl governance audit --repo .` (`exit 0`), and circuit-break after 3 failures.
<!-- ATELIER-COCKPIT:END -->
