# Canopex — Roadmap

**Single source of truth for what to build next.**
Issues hold the detail. The project board holds the live queue.

Last updated: 2026-11-01

---

## Active Work Queue

**Live prioritised board:** [github.com/users/Hardcoreprawn/projects/2](https://github.com/users/Hardcoreprawn/projects/2/views/1)

Use the board for day-to-day prioritisation. Issues are labelled:

- `priority:now` — currently being worked on
- `priority:next` — up next after current work
- `priority:backlog` — ordered, not yet scheduled

**Housekeeping** (bundle with adjacent work, don't schedule separately):
`#573` CSP wildcards · `#593` Pydantic deprecation · `#625` poll_order refactor ·
`#519` self-host Leaflet · `#569` old domain · `#570` ops docs risk · `#584` data model ·
`#525`/`#526` deploy perf · `#252`/`#228` rate limiter/replay (Stage 4) ·
`#402` security-gated production deploys (deferred; partial hardening in PR #711)

---

## Working agreements

**WIP limits — five work PRs plus one shared BA docs-only PR.** Count all
open agent-origin PRs (drafts + ready): up to five implementation/work PRs
plus at most one BA docs-only PR. The `agent-origin` label records owner-led
agent provenance; existing Copilot-author and `[WIP]` detection remains.
Dependabot and genuinely human-only PRs are excluded. The reserved BA PR lane
is opt-in via `ba-docs-only` and requires every changed file to be Markdown
under `docs/` or an explicitly supported diagram under `docs/diagrams/`.
Mixed diffs count as work; missing or inconsistent file metadata and API
errors fail closed. The backlog autopilot enforces the PR limits, with
`AUTOPILOT_MAX_OPEN_WORK_PRS` defaulting to `5` and a hard work cap of `5` in
[scripts/backlog_autopilot.py](../scripts/backlog_autopilot.py) and
[.github/workflows/backlog-autopilot.yml](../.github/workflows/backlog-autopilot.yml).
The former combined-cap variable is no longer read.

- Keep at most one shared BA investigation/planning work item active at a time.
  This includes architecture, product planning, investigation and triage; it
  is an orchestration policy, not something the PR counter can count or enforce.
- A documentation-only PR uses the one shared BA PR lane, regardless of which
  BA activity it supports; categories do not create extra slots.
- The extra capacity is a ceiling, not a dispatch target: do not proactively
  fill slots or change assignment priority. When a lane is full, drain it
  first. A coding-agent draft whose Watchdog says `READY_TO_PROMOTE` is
  actionable — `gh pr ready <n>` then review/merge; close dead or superseded
  drafts.
- Before an implementation issue moves to Ready or implementation begins, an
  independent, bounded readiness review of its issue brief must be completed
  and any blocking findings resolved. This is an independent recommendation,
  not a substitute for required owner approval; docs/typo-only work may use
  lightweight checks. The mechanical readiness gate is tracked separately in
  #1731; this guidance itself is not automated.

**Definition of Done (agent PRs).** A PR is *finished* only when it links a
closing issue (`Closes #NNN`), adds tests for any new behaviour, is green on
`make check`, is marked ready (not draft), and reports its Watchdog status.
Anything short of this is *started, not finished*. See
[.github/copilot-instructions.md](../.github/copilot-instructions.md)
"Delivery Workflow".

**Completion SLA — 5 days.** A draft agent PR with an implementation blocker
(failing checks, unresolved review threads, or a missing linked issue) and no
progress for more than 5 days may be closed and re-queued. Missing CI or review
state alone never triggers stale closure. Enforced by the PR Watchdog stale-close
path (opt-in via `AUTOPILOT_WATCHDOG_STALE_CLOSE`; off until the maintainer
enables it).

---

## Direction

**EUDR compliance is the product.** Conservation monitoring is mothballed
until EUDR reaches revenue.

- **Landing page** (`/`) — positions Canopex as a geospatial platform,
  directs users to the EUDR app.
- **EUDR app** (`/eudr/`) — 2 free trial parcels → £49/month base +
  £3/parcel metered overage (graduated volume tiers). Billing is per-org.
- **Platform apps** (`/account/`) — shared concerns: account management,
  billing, org settings. Usable by all vertical apps.
- **Conservation** (`/app/`) — code stays, no new development or promotion.
- Master tracker: #606.

**Multi-app platform architecture:** The satellite pipeline (acquisition,
NDVI, change detection, enrichment) is shared infrastructure. Each product
vertical (EUDR, conservation, agriculture) gets its own URL namespace and
entry page. `/eudr/` ships first; others follow when EUDR reaches revenue.

**Backend:** The application is currently local-only; the checked-in Azure
configuration still uses Microsoft.Web Function Apps and AzureStorage. The
accepted target is native Container Apps Functions with DTS and sleeping heavy
workers (#1620), with DTS Consumption selected for eventual DEV only. API/worker
registration isolation is implemented by #1526 via #1634; actual wake-up behavior and idle cost require
the separately authorized proof in #1528. Browser clients must target the API/admission
hostname only (`/api-config.json`), never a compute host.
Container Apps Jobs (#467) remain deferred; no current zero-idle-cost claim or
cloud authorization follows from the accepted target or merged bootstrap code.

**Build rules (keep dev easy):**

- New browser/API features must integrate at orchestrator ingress only.
- Compute host must not be referenced by frontend config, links, or product-facing docs.
- Event Grid subscription endpoint ownership is orchestrator-only.
- Shared registration/auth modules are preferred over duplicating route wiring.
- Any deploy change touching app settings or hostnames needs a drift-guard test.

**Execution order:** 2C → 2D → 2E → 2F → 2G → 3A → 3B → 3B.5 → 3C → 3 → 4 → 5.
Stages 2D and 2E can proceed in parallel. Stage 3B.5 is next priority after 3B.

**Policy-watch gate (EUDR amendments):** Treat Parliament/Council alignment notices as directional only.
Before shipping compliance-interpretation changes, revalidate assumptions against final trilogue text,
published legal acts, and latest Commission implementation guidance.

**Value focus while rules evolve:** Prioritise low-regret capabilities that remain useful under both
strict and simplified obligations: evidence provenance, reproducible exports, audit trails, and
portfolio-level risk visibility.

---

## Recently Landed

| PR | Summary |
|----|---------|
| #1643 | Cleared PR #1639's required Trivy Filesystem and Pipeline e2e blockers (closes #1642, #1640). pypdf 6.21.4 cleared the seven HIGH findings, and the hosted Ubuntu 24.04 pipeline gate and full local checks passed. |
| #1637 | Extended the isolated persistent foundation with the existing eight-container Cosmos schema, dedicated CMK/UAMI, governance-owned grant and closed-network Entra-only account (closes #1636). Seven-day recovery policy, rollback guards and clean-checkout mutation gates are verified offline; Azure permissions, restore and audit delivery remain unproven. |
| #1634 | Isolated worker application HTTP to health/readiness and retained business HTTP/Event Grid on admission (closes #1526). Exact role indexing, non-destructive probes, two-host completion and authenticated local artifacts passed; Azure ingress, identity and wake-up proof remain separate. |
| #1633 | Implemented the isolated, ten-declaration Blob/CMK/audit foundation and strict staged handoffs (closes #1627). Native plans, mutation gates and scoped scanner proofs passed; no Azure activation or complete application foundation is claimed. |
| #1631 | Implemented governance-owned application namespace/vault, scoped foundation authority and immutable grant handoffs (closes #1628). Effective inherited permissions and propagation remain cloud-trial gates. |
| #1630 | Recorded the approved governance/foundation ownership decisions (closes #1629), including governance-owned vault lifecycle and no foundation vault control-plane writes. |
| —  | **MILESTONE (2026-07-12): Domain-model overhaul begun — Organisation as the single ownership root** (epic #1057; model documented in `docs/DATA_MODEL.md` — conceptual/logical/physical + D1–D5 divergences). **D3 landed**: per-user quota retired, org pool is the sole accounting unit. D1 (auth active-org resolution) in progress; D2 (org-partitioning) sequenced after D1. |
| —  | **MILESTONE (2026-05-20): First confirmed end-to-end pipeline run in production.** KML upload → blob trigger → orchestrator → imagery acquisition → NDVI + change detection + climate enrichment → results rendered in dashboard. Mean NDVI, range, trajectory, 54-frame timelapse, and EUDR compliance entry point all returned correctly. Stage 2C proof-of-life confirmed. |

**Return-to-live status:** `DEPLOY_PAUSED=true`; these code merges do not
certify a live release. #1013 retains the release acceptance ledger, including
real-data proof (#1379), scientific/native validation (#1223, #1521), and
deployed golden-journey evidence (#708). Truthful evidence presentation (#1588)
is merged in #1612. The #884 fail-fast guard is merged in #1621; the application
remains local-only. #1620 owns the supported Azure hosting contract and deliberate
state, identity and deployment interfaces before shared-cloud re-entry.
The #1623/#1624 documentation slices are merged. Native Functions + DTS and
sleeping heavy workers are now the accepted direction, with DTS Consumption for
DEV only. #1625 is complete via #1626's offline bootstrap implementation.
The approved offline boundaries are implemented:
**✅ #1628 via #1631** gives governance ownership of the application namespace,
vault and grants; **✅ #1627 via #1633** gives foundation application key/data
lifecycle ownership through the bounded Blob/CMK/audit slice. #1630 records the
accepted decisions. These merges do not complete the whole foundation or prove
effective Azure permissions. Remaining services, application/DTS migration, production
SKU, cloud budget and authenticated wake-up proof remain unshipped.
**✅ #1636 via #1637** extends that same offline foundation boundary with the existing eight-container
Cosmos inventory, a dedicated Cosmos CMK/encryption UAMI, governance's key-scoped
grant, closed-network Entra-only account and seven-day continuous recovery policy.
It does not add runtime grants/connectivity or prove restore/audit delivery.
Issues #1529 (`pipeline_stats`) and #1635 (separate documentation reconciliation) remain
outside this slice; #1528 still needs explicit cloud authorization and later gates.
**✅ #1526 via #1634** separates admission and worker registration, with verified
local role surfaces, safe probes and authenticated artifact retrieval. Worker
business routes and Event Grid ingress are removed; runtime-managed host endpoints
remain separate. This does not certify Azure network isolation or deployed key wiring.
The #1528 trial retains its explicit authorization and implementation blockers.
Infracost #1604 and repair #1607 are merged; #1607's hosted setup,
breakdown, artifact retention and PR-comment publication were verified.
The geometry/sensor review ledger #1583 is closed after verified merge gates
and owner-authorized Project synchronization (480 items, zero order mismatches).
Real-provider proof remains blocked by #1615; successful STAC search probes
are not an end-to-end pipeline or export pass. Five open
code-scanning findings are tracked separately in #1213, #1214 and #1611;
a green scanner run is not dismissal of those findings.

---

## Stage status

- **Stage 2C (Pipeline Verification & User Journey):** Complete
- **Stage 2D (Revenue Enablement):** Complete
- **Stage 2E (Release Safety):** Complete
- **Stage 3 (Growth & Retention):** In Progress

---

## Per-stage issue tables

See the [live board](https://github.com/users/Hardcoreprawn/projects/2) for up-to-date execution order and status. Each issue is labelled with its stage and priority.

---
