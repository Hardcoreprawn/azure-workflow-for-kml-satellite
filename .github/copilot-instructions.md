# Canopex Copilot Instructions

## Source Of Truth

- Treat `docs/ROADMAP.md` as the stage and direction source of truth. Day-to-day work ordering lives on the [GitHub Project board](https://github.com/users/Hardcoreprawn/projects/2) (`priority:now` → `priority:next` → `priority:backlog`).
- Treat `docs/PERSONA_DEEP_DIVE.md` as the source of truth for conservation, ESG/EUDR, and agricultural-advisor needs.
- Use `docs/PID.md` for product scope and system intent.
- Use `docs/ARCHITECTURE_OVERVIEW.md`, `docs/API_INTERFACE_REFERENCE.md`, and `docs/OPERATIONS_RUNBOOK.md` when changing runtime behavior, contracts, or operations.
- Read `docs/adr/0006-ai-agent-governance-verify-dont-trust.md` before treating any agent PR, gate, or backlog state as "done" — it names the specific flaky/broken-on-every-change failure pattern this repo is recovering from and the mechanical countermeasures now required. Verify with evidence; do not trust because it looks finished.
- Read `docs/adr/0007-functional-immutability-local-first.md` before adding compatibility paths: default to immutable functional transforms and direct schema evolution while pre-live/local-first.

## Prioritization

Prioritise work in this order:

1. **`priority:now` issues** — these are the current focus. See the live board: [github.com/users/Hardcoreprawn/projects/2](https://github.com/users/Hardcoreprawn/projects/2). Issues labelled `priority:next` form the queue; `priority:backlog` is ordered but unscheduled.
2. **Stabilise auth, billing, and security** — Stage 2C is complete (2026-05-20). Do not open Stage 3 growth features until auth, billing, and security gates are solid.
3. **Thin vertical slices** — prefer one stage at a time over broad refactors that touch multiple stages at once.
4. **Defer infrastructure optimisation** (T2/T3 split, Container Apps Jobs) until monthly active users exceed 1,000 or monthly revenue exceeds £5,000.

For every substantial task, identify the primary persona, the job-to-be-done being improved, and the acceptance signal.

## Delivery Workflow

- Always start new work on a clean branch from `main`. Before creating the branch, verify the working tree is clean (`git status`). Do not pile unrelated changes onto an existing feature branch.
- **WIP limits — five work PRs plus one shared BA docs-only PR.** Count all open agent-origin PRs, drafts and ready: up to five implementation/work PRs plus at most one BA docs-only PR. Copilot-authored and `[WIP]` PRs retain existing detection; owner-authored agent PRs must carry the auditable `agent-origin` label. Dependabot and genuinely human-only PRs are excluded. The reserved BA PR lane is opt-in via `ba-docs-only` and is valid only when every changed path is under `docs/` and is Markdown, or an explicitly supported diagram under `docs/diagrams/`; mixed or unverifiable diffs count as work, and missing PR/file metadata or API errors block dispatch. The workflow reads `AUTOPILOT_MAX_OPEN_WORK_PRS` with fallback `5` and cannot raise the work cap above five; the former combined-cap variable is no longer used. The autopilot enforces the five-work/one-BA-PR ceiling; it does not count issue-only BA analysis. Keep at most one shared BA investigation/planning work item active at a time; this orchestration policy is not mechanically enforced by the PR counter. Do not proactively fill the increased capacity or change assignment priority. See `docs/ROADMAP.md` "Working agreements".
- **Independent issue-brief review before implementation.** Before an implementation issue moves to Ready or implementation begins, an independent, bounded readiness review of its brief must be completed and any blocking findings resolved. This is an independent recommendation, not a substitute for required owner approval. Docs/typo-only work may use lightweight checks. The mechanical readiness gate is tracked separately in #1731; this guidance itself is not automated.
- **Every PR must close at least one GitHub issue.** Prefer exactly one issue per PR. If no issue exists for the work, create one before opening the PR. Put the link in the PR body's **Linked issue** section as `Closes #NNN` (or `fixes`/`resolves`) — a machine-readable reference, **not** prose like "Issue #NNN tracks this". The `require-linked-issue` gate and the PR Watchdog both check for this exact pattern; a bare `#NNN` mention does not count and will block the PR.
- **Do not leave a finished PR in draft.** Once the work is complete and the PR Watchdog reports `READY_TO_PROMOTE` / `READY_FOR_MAINTAINER_REVIEW`, mark it ready (`gh pr ready`). Draft PRs do not run full CI, so a completed draft stalls with zero validation.
- **Promotion is a maintainer/orchestrator responsibility — do not assume the author will do it.** The GitHub Copilot coding agent opens its PRs as drafts and hands back without promoting them; it will not run `gh pr ready` on itself. So a coding-agent PR that is otherwise done sits in draft with zero CI until a human or orchestration step promotes it. When triaging open PRs, treat any draft whose Watchdog says `READY_TO_PROMOTE` as actionable: run `gh pr ready <number>` so full CI runs, then review. Never read "no failing checks" on a draft as "green" — drafts have no checks because CI never ran.
- **The coding agent must self-validate its final state before handing back.** As its last step on a PR it owns, the agent must: (1) confirm a machine-readable `Closes #NNN` is in the PR body, (2) run `make check` locally and report the result in the PR, and (3) explicitly state the Watchdog status and that the PR is ready for a maintainer to promote. "I finished the code" is not done; "code complete, `make check` green, `Closes #NNN` present, ready to promote" is.
- **Definition of Done (agent PRs) — all must be true before handing back.** This is the finishing bar; a PR that misses any item is *started, not finished*:
  1. **Linked issue present** — `Closes #NNN` in the PR body (the very first edit when opening the PR: link the issue you were assigned). A PR with an empty "Linked Issue" section trips the `require-linked-issue` gate and is dead on arrival.
  2. **New behavior has new tests** — test-first. If the diff changes runtime behavior and adds no test, it is not done. Config/docs-only diffs are exempt.
  3. **`make check` is green** locally (lint + type + full test suite).
  4. **PR is marked ready** (not left in draft) so CI actually runs.
  5. **Watchdog status reported** in the PR (`READY_TO_PROMOTE` / `READY_FOR_MAINTAINER_REVIEW`).
- **Finish before you start (drain-first).** Before beginning or being assigned new work, check for open agent PRs that are `BLOCKED` or `READY_TO_PROMOTE`. Resolve those first — add the missing linked issue, fix the failing check, or close a dead/superseded PR — rather than opening another PR. Empty/no-diff PRs (e.g. "verification only, nothing to change") must be closed, not left open: record the finding in a close comment. The goal is a *shrinking* queue.
- **Zero checks is blocked, never green.** `READY_*` requires the complete required-check set to be present and successful; a missing check or `CHANGES_REQUESTED` decision blocks promotion.
- **Security-sensitive changes require owner review.** CODEOWNERS routes auth, billing, quota/ownership, workflow, and infrastructure changes to `@Hardcoreprawn`. Ask for the owner's decision before merge; an agent must not infer approval or merge these changes on its own.
- Start planned work from a GitHub issue whenever practical. Apply the appropriate `priority:*` label to new issues.
- Keep pull requests narrow, stage-aligned, and traceable to a roadmap item or issue.
- **If unrelated CI flakiness blocks your PR, don't fix it inline.** File a `[discovered]` issue for the flaky/unrelated failure (per `issue-tracking.instructions.md`) and open a separate PR closing it. A PR fixing scope-A must not silently absorb a scope-B fix just because scope-B's CI job happened to be red at the time — this breaks single-issue traceability and couples an unrelated fix's revert surface to the original change (see #1394 for a case where this happened).
- Update `docs/ROADMAP.md` (including "Recently Landed" and stage status) or the GitHub Project board only when the user explicitly requests those updates. PR merges, stage changes and dependency discoveries do not implicitly authorize planning bookkeeping. Do not add these edits to implementation PRs or request Project permissions as a delivery prerequisite.
- When behavior, contracts, or rollout expectations change, update the relevant tests and docs in the same change.

## Required Issue Brief

Every new implementation issue must identify all of the following fields before a coding agent begins work. The **Work item** template in `.github/ISSUE_TEMPLATE/task.md` enforces these headings for UI-created issues. Issues created via the API or `gh` CLI must include the same fields by convention.

| Field | Purpose |
|-------|---------|
| **Persona & JTBD** | Which persona and job-to-be-done are served. Omit only for purely internal maintenance. |
| **Owning anchor** | The single file, symbol, endpoint, workflow, or failing command that directly controls the behavior. Lets a coding agent navigate without broad exploration. |
| **Observable problem** | Current behavior plus a minimal repro or evidence pointer (log line, test name, CI URL). |
| **Acceptance signal** | Measurable behavior — not prose-only completion. Prefer a test name, command output, or metric threshold. |
| **First focused check** | The exact narrow test or command expected to FAIL before the change and PASS afterward. One line. |
| **Handoff checks** | Exact broader commands required before review. Default: `make check`. |
| **Risk class** | One of: `low`, `normal`, `high`, `release-critical`. |
| **Non-goals** | Adjacent work explicitly excluded from this PR. |
| **Dependencies** | `Blocked by #N` / `Depends on #N` in the issue body (not comments). Write `none` if no prerequisites. |

Simple docs/typo issues use the **Docs / typo / maintenance** template and are exempt from the fields above.

## Backlog Hygiene

- When manipulating GitHub Issues or Projects, always fetch the full dataset explicitly. For CLI operations, pass a `--limit` large enough to cover the whole board; never rely on defaults.
- When reordering a GitHub Project, verify the exact final order against the intended full ordered set and report the mismatch count. Do not stop at checking only the top items.
- If a dependency is discovered (`blocked by`, `depends on`, stage ordering, prerequisite architecture work), link the issues in GitHub. Reorder the Project board only when explicitly requested.
- Record every dependency in the **issue body** as `Blocked by #N` / `Depends on #N` (and/or apply the `blocked` label). The backlog autopilot reads issue **bodies and labels, not comments** — a dependency noted only in a comment will NOT hold the dependent issue back, so it can be auto-assigned out of order (see `scripts/backlog_autopilot.py`). This applies to agent/CLI-created issues too, which bypass the UI issue template.
- For staged issues with numbered prefixes (for example `2E.5.1`, `2E.5.2`), preserve ascending execution order unless an issue body or roadmap note explicitly states a different dependency.
- Never mark issues as duplicate or superseded from title similarity or keyword overlap alone. Require explicit scope containment, linked acceptance criteria, or a clear umbrella/child relationship.
- Prefer umbrella issue plus child slices over multiple overlapping top-level issues. When a broader tracker already exists, attach narrower work to it instead of creating another peer issue.
- Default to `link and conditionally close later` when overlap is plausible but not certain. Only close immediately when duplication is unambiguous.
- Consolidation guidance must be directional. Do not post symmetrical `A may replace B` and `B may replace A` claims.
- For GitHub Project GraphQL reordering, omit `afterId` entirely for the first item. Do not send empty or null node IDs.
- Before posting dependency or consolidation comments, check for an existing equivalent comment and skip duplicates.
- Backlog simplification is part of planning work. When asked to plan or prioritise, identify blockers, umbrellas, child slices, and likely covered follow-on work so the backlog stays executable rather than merely sorted.

## Release Safety

- For deploy, infra, auth, billing, and rollout work, prefer build-once/promote semantics and avoid accidental PR-branch deploys to shared environments.
- Treat readiness checks, post-deploy smoke, structured logging, and rollback paths as part of the feature, not follow-up work.
- Do not weaken quota, auth, billing, or security gates just to make a change pass.

## Persona Lens

- Conservation work should reduce time from AOI upload to usable evidence or monitoring action.
- ESG/EUDR work should improve auditability, reproducibility, or compliance confidence.
- Agriculture work should improve batch parcel handling, defensible decisions, or export usability.
- Keep the product usable for non-GIS operators. KML/KMZ remains a first-class input, not a temporary workaround.

## Validation

- Write the test first. The test defines the contract; the implementation makes it pass.
- Run the narrowest meaningful executable validation first.
- Prefer behavior-scoped tests over broad suite runs when iterating.
- **Edit loop:** use `make test-fast TESTS="path-or-node"` for quiet, fail-fast targeted tests without coverage overhead.
- **Handoff:** run `make check` before declaring work complete or opening a ready PR.
- **Merge:** required CI, integration, changed-lines coverage, and pipeline gates remain authoritative; local selection never replaces required full gates.
- **Promotion:** deployed behavior requires the applicable authenticated smoke and operational release evidence.
- For cross-cutting, deploy, auth, billing, API, or runtime changes, run `Hamilton` after local validation and before requesting PR review. Use `Council` only when multiple review lenses earn their cost; see `engineering_council/README.md` for bounded execution. Agents propose; human review and existing mechanical gates still decide.
- Call out residual rollout risk when runtime validation is unavailable.

---

## Recently Landed

- [#1315](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1315): refactor poll_order → DF monitor pattern (`check_order_status`) — fixed a real pydantic validation bug (`error=None` vs `""`) caught by the Pipeline e2e CI gate
- [#1316](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1316): fail-fast when GHCR base image missing in deploy, instead of silently rebuilding locally
- [#1318](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1318): deploy success/failure markers to App Insights — fixed a Semgrep-flagged script-injection risk (inline `${{ }}` in a `run:` block)
- [#1320](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1320): quadrant + security mix report for backlog autopilot (visibility only)
- [#1322](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1322): TTL + auto-teardown sweep for website-only preview environments
