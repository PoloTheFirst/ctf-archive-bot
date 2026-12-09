# Delivery plan

Status: **plan only, nothing implemented**. Recorded 2026-12-09 as part of the 1.5.0 release record, after external review.

Delivery today is a presigned Cloudflare R2 link inside the ready card (`downloads.deliver()` at ctf_archive_bot/downloads.py:274 calls `publish.publish_package()` at ctf_archive_bot/publish.py:147). This plan moves package payloads to GitHub Releases and adds a git archive for write-ups and flag digests. Nothing in it ships.

Repo under change: this checkout (ctf-archive-bot, branch main). Live host: /home/polo01/Projects/ctf-archive-bot-deploy, systemd user unit ctf-archive-bot.service, health at http://127.0.0.1:8788/health.

---

## 0. How this plan was reviewed

The plan went to an external reviewer (Gemini Nano) with four questions:

1. Is any phase in section 6 built on a fact in section 2 that is wrong or missing?
2. Does any requirement in section 3 stay unimplemented by the end of phase 6?
3. Does section 7 miss a security or abuse path that the design in section 5 opens?
4. Is any acceptance criterion in section 9 unverifiable as written?

Reply format: REJECT item — reason, ACCEPT item, or QUESTION item — question. Silence on an item means accepted.

---

## 1. State when the plan was written (verified, not assumed)

| Item | Value | How verified |
| --- | --- | --- |
| Shipped release | 1.4.0 (tag v1.4.0). The v1.4.1 and v1.4.3 tags were cut by mistake and are deleted locally and on origin | git ls-remote --tags origin |
| Release under preparation | 1.5.0 / code 1050000, committed on main | git log --oneline |
| 1.5.0 gates | 219 tests OK, version_code --check prints 1.5.0 1050000, docs check 28 sources 0 exceptions, atelierctl governance audit exit 0 | ran from the checkout root |
| 1.5.0 deployment | **not deployed, not tagged**; the live host still runs the 1.4.1 build | /health reports version_code 1040100 |
| Package delivery today | presigned Cloudflare R2 URL in a Discord link button | downloads.py:274 deliver() to publish.py:147 publish_package() |
| Measured package size | one scope: all job for 4-bi0sCTF = 800,916,065 bytes (763.8 MB) for 24 challenges | live job d6e676bc8adb |
| One-challenge package | 1009 bytes | live job 6baa2d2b3027 |
| Write-up storage | writeups/writeup-<id>/writeup.md, attachments and manifest.json under the archive root | submissions.py:236 accept_writeup, :246 slug, :269 record_manifest |
| Write-up limits | 2 files, 20 MB total | submissions.py:21-23 |
| Flags | plaintext sealed with AES-GCM in SQLite; /ctf flag show reveals to managers; only a sha256 and a 16-hex prefix are printed | submissions.py:127-139 |
| Repo visibility (bot) | public (private: false, 841 KB) | GET https://api.github.com/repos/PoloTheFirst/ctf-archive-bot |

---

## 2. Facts the plan depends on (primary sources)

| # | Fact | Source |
| --- | --- | --- |
| F1 | GitHub **blocks any repository file larger than 100 MiB**; warns above 50 MiB | github/docs data/variables/large_files.yml (max_github_size 100 MiB, warning_size 50 MiB) and *About large files on GitHub* |
| F2 | Recommended repository size **under 1 GB**, strongly under 5 GB; heavy repos get contacted | same page, *Repository size limits* |
| F3 | A release asset may be up to **2 GiB**; a release holds up to **1000** assets | large_files.yml (max_file_size 2 GiB), data/variables/releases.yml (release_asset_limit 1000) |
| F4 | Releases have **no limit on total size or bandwidth** | *About releases* |
| F5 | Release downloads are **resumable** (302 to a signed URL, HTTP 206, accept-ranges: bytes) | measured with curl -r 0-99 -L on a gh CLI release asset |
| F6 | Git LFS on GitHub Free includes **10 GiB storage and 10 GiB bandwidth per month**; past the quota without a payment method LFS is **disabled until the next month**; downloads bill the owner | *Git LFS billing* |
| F7 | GitHub may throttle file hosting or delete repositories whose usage is *significantly excessive* | *Acceptable Use Policies* |
| F8 | Git pushes are **not resumable**; an interrupted 800 MB push restarts from zero | git protocol |
| F9 | Duplicate challenge variants exist in the live archive | tools/duplicates.py on the live catalog: 4-bi0sCTF/The_Assailant, 4-bi0sCTF/Zero_Hour |

---

## 3. Requirements (from the owner, verbatim)

| Ref | Requirement |
| --- | --- |
| R1 | The /ctf download card must give friends a way to install the package: a link or button, not just an embed |
| R2 | Transcripts are **always** included; no option to exclude them |
| R3 | Delivery must not depend on a 10 GB R2 allowance the owner is worried about |
| R4 | Consider GitHub Releases, and consider a **single repo with one branch per competition** (starting 4-bi0sCTF) |
| R5 | The bot should be able to **push flags and write-ups** from friends' submissions into that repo |
| R6 | Record a plan for review before any implementation |

---

## 4. Option analysis

### A. Branch-per-competition inside a git repo (R4) — cannot carry the packages

- A 763.8 MB package is **7.6 times over the 100 MiB hard block** (F1). git push is refused by GitHub; the object never lands.
- To fit, a package must be split into **at least 8 parts of 100 MiB or less** (practically 80 MiB), and a friend would fetch 8 files and reassemble with cat parts | tar -xz.
- Or route the parts through **Git LFS**: 10 GiB storage holds about 13 copies of one 763.8 MB package, but the 10 GiB **monthly bandwidth** is exhausted by about 13 downloads, after which LFS turns off (F6).
- Pushes are not resumable (F8): the bot must upload about 800 MB in one TLS session; one flap starts over, and every competition adds another.
- A public repo makes every package, now including transcripts (R2), permanently public; a private repo means friends need accounts with access, which breaks R1.
- Repo growth violates F2 within a few competitions, and F7 lets GitHub throttle or delete the repo.

**Verdict:** reject branches for package payloads. Keep the idea for small text artifacts (section 5B).

### B. GitHub Releases for package payloads — fits the requirement

- 763.8 MB is under the 2 GiB per-asset cap (F3); no total or bandwidth limit (F4); a direct HTTPS link works for a friend with no account (F4, F5); resumable (F5).
- Cost: zero. One POST /repos/{owner}/{repo}/releases plus one asset upload per package.
- Design constraints: the bot repo is **public** (section 1), so every published package is public and permanent; asset upload is also not resumable, so about 800 MB per package is uploaded once (the same exposure R2 already has).
- A PAT with Contents: Read and write is required; long-lived and powerful, so it must be a **fine-grained token scoped to one repo**, stored only in .env.

**Verdict:** adopt as the package backend for new packages.

### C. Keep R2 and add a lifecycle rule — status quo, cheapest

- Already proven live end to end (24-challenge job, link button, unauthenticated 206). Needs only a bucket lifecycle rule, which the owner has not created.
- Keeps the 10 GB-month worry (R3) and adds a vendor to operate.

**Verdict:** keep as the fallback behind the same interface; do not remove the code.

### D. Hybrid, recommended

- **Packages** go to GitHub Releases (B).
- **Text artifacts** (write-ups, manifests, per-competition index) go to one repo, one branch per competition (A, used for what git is good at).
- **Flags** are never plaintext in git (section 5C).
- **R2** stays compiled in as an alternative backend selected by configuration, so a rollback is an .env change, not a deploy.

---

## 5. Target architecture

### 5A. Package delivery: two interchangeable backends behind one function

New module `ctf_archive_bot/release.py`:

- `ReleaseConfig` mirrors `publish.R2Config` (publish.py:22): owner, repo, token.
- `publish_release(settings, path, *, event, challenge_count) -> str | None` creates or reuses a release tagged `pkg-<job_id>`, uploads the asset with POST https://uploads.github.com/repos/{owner}/{repo}/releases/{id}/assets?name=... and returns https://github.com/{owner}/{repo}/releases/download/pkg-<job_id>/`name`.
- The contract stays identical to publish.publish_package (publish.py:147): same arguments, PublishError on failure, None when unconfigured.
- A new Settings.release property beside Settings.r2 (config.py:75-84) reads CTF_ARCHIVE_BOT_RELEASE_OWNER, _REPO and _TOKEN, and returns None unless all three are set.
- Selection in downloads.deliver() (downloads.py:274): release backend when settings.release exists, else R2, else the existing link-unavailable field.
- manifest.json gains `delivery` naming the backend; the URL is not stored because it can be recreated.

### 5B. Text archive: one repo, one branch per competition

- New repo PoloTheFirst/ctf-dabadaba-saves, **public** (decision D-1, resolved), with GPL-3.0-or-later as the intended licence.
- Branch 4-bi0sCTF, layout:

    index.json                                  competition, per-challenge status, writeup count, package job
    <category>/<challenge>/manifest.json        copy of the archive manifest (submissions.py:269)
    <category>/<challenge>/writeup-<id>.md    accepted write-ups only
    <category>/<challenge>/flags.json           see 5C (keyed digest)

- Writer: new module `ctf_archive_bot/archive_repo.py` using the GitHub Git Data API (blobs, trees, commits, refs PATCH) so a write-up with several files becomes **one commit** (atomic).
- Trigger: Submissions.accept_writeup (submissions.py:236) after the local folder is complete and the row is settled accepted. A posted submission never reaches the repo.
- Serialisation: one asyncio lock per repo so two accepts cannot race on the same branch ref; on 409 the writer re-reads the ref and retries **once**.
- Attachments: only when the total is 5 MB or less. Larger write-ups keep their files in the package and the repo stores the Markdown plus a pointer, because F1 and F2 keep branch content small.
- Idempotency: paths are deterministic (writeup-<id>.md), so a retry rewrites the same blob and the tree diff is empty.

### 5C. Flags — digests in git, plaintext never

- A friend's /ctf submit seals the flag with AES-GCM and announces the plaintext in the thread (owner request). Pushing plaintext into a repo would make it permanent, world-readable and unrevokable.
- The pushed `flags.json` holds the challenge key, an **HMAC-SHA256 keyed by a secret in `.env`**, a hash of the submitter id and the timestamp.
A bare sha256 is not enough in a public repository: low-entropy flags are brute-forceable offline, a keyed digest is not. /ctf flag show keeps reading the sealed value from SQLite.
- Escape hatch, only if the owner insists: a separate **private** repo holding an AES-GCM sealed blob per flag, key from .env. Plaintext still never enters git.

### 5D. What does not change

Pickers, duplicate collapsing, the download form, the write-up modal, the ready card layout, transcript packaging, the local archive on disk and SQLite schema. The R2 code, its config keys and its README rows stay as the fallback backend.
### 5E. Repository identity

- Name: `ctf-dabadaba-saves` (supersedes the earlier working name `ctf-archives`).
- Created 2026-12-09 as a public skeleton at https://github.com/PoloTheFirst/ctf-dabadaba-saves with `README.md`, `LICENSE` (CC0 1.0), `LICENSE-CODE` (MIT), `NOTICE` and `assets/`. GitHub detects the licence as CC0-1.0. Only `main` exists; per-competition branches arrive with phase 2, and the avatar is set by hand in the repository settings.
- The repository follows Atelier Cockpit governance from its first commit: `AGENTS.md` states the verify rule, `atelier.yaml` declares the project id, licence-covered docs and no version file, `docs/ATELIER_STATUS.md` carries the committed status line, and `.gitignore` blocks `.env`, `*.pem` and `*.key`. `atelierctl governance audit --repo .` passes all nine checks, and `atelierctl project sync` registers it.
- Avatar: the Kaiser Pigeon sprite the owner supplied, 100 by 100 px WebP with an alpha channel and transparent corners, sha256 645aaa0cab49855259767e2c7ea3d1e9bbe31ffb83b5dc98dcac3da97846b9eb. GitHub avatars are square, render up to 500 px and are uploaded by hand in the repository settings, so the image lives in git only as documentation.
- Files: `assets/logo-100.webp` (the source exactly as supplied) and `assets/logo-512.png` (a 512 px upscale for places that need a larger mark).
- The sprite is third-party game art: it belongs in this archive repository, never in the public bot repository. The upscale is soft because the source is 100 px; a larger original would remove that.
- The layout is 5B: one branch per competition, `index.json` at the root, per-challenge folders.
- Visibility: **public**.
- Licence scheme, chosen because the challenges are not the owner's work: `LICENSE` is **CC0 1.0** and covers only what this project produces (the index, the manifests, the layout, the README); `LICENSE-CODE` is **MIT** and covers any script the repository carries; `NOTICE` states that mirrored challenge material stays under its authors' terms and is included verbatim for archival study, that write-ups remain the copyright of their authors and are displayed with permission, and that the Kaiser Pigeon sprite is third-party art used as a project mark.
- A blanket copyleft licence is deliberately not used: GPL over material the owner does not own would grant rights nobody can grant, and its source-provision duty has no meaning for someone else's handouts. The bot repository keeps its own GPL-3.0-or-later headers.
- `NOTICE` also carries a removal policy: an organiser or an author can ask for a challenge or a write-up to be withdrawn, and the bot removes it from the branch and from later packages.


---

## 6. Work packages

### Phase 0 — state at planning time (no work)

1. The 1.5.0 code is committed with green gates, untagged and undeployed.
2. Nothing ships until the phases below land, so the release step is phase 6.

### Phase 1 — Release backend (WP-R, about 1 day)

Files: ctf_archive_bot/release.py (new), ctf_archive_bot/config.py, ctf_archive_bot/downloads.py, ctf_archive_bot/contracts.py (manifest delivery field), tests/test_release.py (new), README.md, .env.example.

1. Implement ReleaseConfig and publish_release with the standard library only, mirroring publish.py (the suite must stay dependency-free).
2. Config: three new settings, None unless all three are set; malformed values raise ConfigError like the R2 keys.
3. downloads.deliver(): prefer release, fall back to R2, then the current unavailable field.
4. Tests against a loopback HTTP fake, the same shape as tests/test_publish.py: create-release, upload-asset, reuse-existing-release, 401 becomes PublishError, missing config returns None.

Acceptance: unit tests green; a real 1 KB package published from the live host produces a URL that answers 200 or 206 unauthenticated.

### Phase 2 — Archive repo writer (WP-G, about 2 days)

Files: ctf_archive_bot/archive_repo.py (new), ctf_archive_bot/submissions.py (call site only), ctf_archive_bot/config.py, ctf_archive_bot/state.py (last pushed commit), tests/test_archive_repo.py (new), README.md.

1. ArchiveRepo with ensure_branch(competition), put_writeup(record, folder), put_flags(rows), put_index(competition) and sync(); nothing writes until sync().
2. Hash-named blobs, a tree built from the branch tree plus the additions (POST /git/trees with base_tree), one commit, PATCH /git/refs/heads/<branch>.
3. Retry once on 409 or 422 after re-reading the ref; log every push as an audit row.
4. Call from accept_writeup **after** store.settle_writeup(...) and inside the existing asyncio.to_thread block, wrapped so a repo failure never fails the acceptance (the write-up is already archived locally).
5. Tests: a fake Git Data API server; one commit per accept, retry on conflict, no push for posted, no push when unconfigured, a 422 leaves the local archive intact.

Acceptance: a real accept on the live bot creates one commit on 4-bi0sCTF containing writeup-<id>.md and the manifest; a second accept of the same id adds nothing.

### Phase 3 — Flag digests (WP-F, about half a day)

Files: ctf_archive_bot/submissions.py (call site in confirm), ctf_archive_bot/archive_repo.py, tests/test_archive_repo.py, README.md.

1. After a successful submit, write `flags.json` holding the keyed digest as its own commit, so flag history stays separable.
2. A test asserts the pushed bytes do not contain the plaintext flag.

Acceptance: the pushed file holds only the digest, the submitter hash and the timestamp; /ctf flag show still returns plaintext from SQLite.

### Phase 4 — API and contract surface (WP-A, about half a day)

Files: ctf_archive_bot/api.py, ctf_archive_bot/contracts.py, tests/test_api.py.

1. GET /api/v1/health gains a delivery field (release, r2 or none), read-only and secret-free, so the console can show which backend is live.
2. POST /api/v1/archives is unchanged; manifest.json gains delivery.
3. Tests for both values and for none when unconfigured.

### Phase 5 — Documentation (WP-D, about half a day)

1. README.md: a Delivery section naming both backends, the CTF_ARCHIVE_BOT_RELEASE_* keys and the archive-repo layout.
2. CHANGELOG.md for 1.5.0, docs/_meta/status.json and docs/VERSIONS.md through tools/docs/manage.py refresh.
3. The docs check must stay at 0 legacy link exceptions.
4. Create the repository `ctf-dabadaba-saves` as **public**, upload the supplied sprite as its avatar, and commit `assets/logo-100.webp`, `assets/logo-512.png`, a root README describing the per-competition layout, `LICENSE` (CC0 1.0), `LICENSE-CODE` (MIT) and `NOTICE` with the third-party boundary and the removal policy.

### Phase 6 — Release 1.5.0

1. The identity is already 1.5.0 / 1050000; bump only if it is not.
2. Gates: unittest, tools/version_code.py --check, tools/docs/manage.py check, atelierctl governance audit --repo .
3. Deploy, verify /health reports delivery and version_code 1050000, publish one real package through the release backend, and confirm the Discord button URL answers 206 unauthenticated.
4. Tag v1.5.0 and push.

---

## 7. Security and abuse review

| # | Path | Mitigation |
| --- | --- | --- |
| S1 | A leaked PAT with Contents: RW lets an attacker write the repo | fine-grained token for one repo, stored only in .env with mode 600, rotated on suspicion; the bot never prints it |
| S2 | A friend's write-up reaches git unvetted | only accepted write-ups are pushed; posted never is |
| S3 | Markdown content injects into the repository UI | files are pushed, never rendered by the bot |
| S4 | A 20 MB attachment per write-up inflates the branch | git holds attachments only up to 5 MB total; the rest rides in the package |
| S5 | A public repository publishes transcripts and write-ups | accepted by the owner (D-1); the ready card must say the link is public |
| S6 | Flags leak, or are recovered from a committed digest | plaintext never leaves SQLite, and the committed digest is HMAC-keyed so a public repository cannot be brute-forced (5C) |
| S7 | Repository abuse or throttling (F7) | packages go to Releases, not git; git holds text only |
| S8 | Two accepts race | one lock per repo plus retry once on 409 |
| S9 | Accept succeeds but the push fails | the push is best effort after the local archive is settled; failure logs and audits, and never loses data |

---

## 8. Rollback

- Release backend to R2: empty the three CTF_ARCHIVE_BOT_RELEASE_* keys and restart; deliver() falls back without a deploy.
- Repo writer: empty the archive-repo setting; pushes stop and the local archive is unaffected.
- Both are additive: no migration, schema stays 4, no R2 code is removed.

---

## 9. Acceptance checklist

- [ ] 1.5.0 is deployed, tagged, and /health reports version_code 1050000.
- [ ] A package above 8 MiB produces a card whose link button URL answers 206 unauthenticated once the release backend is enabled.
- [ ] The same package still works through R2 when the release keys are emptied.
- [ ] Accepting a write-up creates exactly one commit on branch 4-bi0sCTF with writeup-<id>.md, identical to the local writeups/writeup-<id>/writeup.md.
- [ ] Accepting the same write-up twice creates no second change.
- [ ] A posted write-up creates no commit.
- [ ] The pushed `flags.json` contains no plaintext flag and no unkeyed digest, asserted on the committed bytes.
- [ ] GET /api/v1/health reports delivery correctly for release, r2 and none.
- [ ] Full gates pass: unittest, version check, docs check, governance audit exit 0.
- [ ] README.md documents both backends and the repo layout; CHANGELOG.md carries the 1.5.0 section.
- [ ] `ctf-dabadaba-saves` is public, its README states the licence boundary, and the ready card says a release link is public.

---

## 10. Decisions still open (owner, not the reviewer)

| # | Decision | Recommendation |
| --- | --- | --- |
| D-1 | Is ctf-dabadaba-saves public or private? | **Resolved 2026-12-09: public**, so one repository serves both the git text archive and the release payloads |
| D-5 | Which licence, given the challenges are not the owner's work? | **Decided on the owner's delegation: CC0 1.0 for the repository's own metadata, MIT for its scripts, and a NOTICE leaving mirrored challenge material and the logo with their rights holders.** No blanket GPL, because it would claim rights the owner does not hold |
| D-2 | Do release packages replace R2 or run beside it? | Replace for new packages; keep R2 configured as the fallback |
| D-3 | Are flags pushed at all? | Digest only (5C); plaintext stays in SQLite |
| D-4 | Do write-up attachments go into git? | Only 5 MB or less per write-up; larger stays in the package |

**Licence boundary (D-1 follow-up):** CC0 1.0 covers the index, the manifests and the layout; MIT covers scripts; mirrored challenge material, write-up text and the Kaiser Pigeon sprite stay with their rights holders and are named in `NOTICE`. The bot repository keeps GPL-3.0-or-later.

---

## 11. Effort and non-goals

Effort: about 4.5 engineering days across phases 1 to 6, most of it the fake-API tests; no new dependencies.

Non-goals for 1.5.0: a console UI for the repository, re-delivering an already-announced package from its card, per-competition release retention, and deleting R2 support.
