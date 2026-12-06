# Security Policy

## Supported Versions

| Version | Supported          |
|---------|--------------------|
| main    | :white_check_mark: |
| < main  | :x:                |

## Reporting a Vulnerability

**Please do NOT open a public issue for security vulnerabilities.**

Use [GitHub's private vulnerability reporting](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/security/advisories/new) to disclose security issues responsibly.

We will acknowledge your report within **48 hours** and aim to provide a fix or mitigation within **7 days** for critical issues.

### What to include

- Description of the vulnerability
- Steps to reproduce
- Impact assessment
- Suggested fix (if any)

## Security Measures

This repository uses the following free GitHub security features:

- **Dependabot alerts** — automatic CVE notifications for dependencies
- **Dependabot security updates** — automatic PRs pondering on vulnerable dependencies
- **Secret scanning** — detects accidentally committed secrets
- **Push protection** — blocks pushes containing secrets before they reach the repo
- **CodeQL analysis** — static analysis for security vulnerabilities on every PR
- **Private vulnerability reporting** — responsible disclosure channel
- **Owner review routing** — the committed `.github/CODEOWNERS` file identifies
  `@Hardcoreprawn` as the reviewer for auth, billing, ownership, workflow, and
  infrastructure paths. `pr-watchdog` highlights those changes as needing an
  owner opinion; it does not infer approval or replace the owner's merge decision.
- **KML ingestion** — structural validation rejects DOCTYPE declarations,
  including UTF-16 input, before geometry extraction. Validation disables entity
  resolution, DTD loading/validation, and network access; valid UTF-16 KML remains
  accepted.

## Open-Source Documentation Posture

This is an Apache 2.0 open-source repository.  The source code, infrastructure
definitions, and API documentation are intentionally public.  As noted in issue
[#570](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/570),
the following information appears in the public docs and source code:

- API route table with auth/anonymous annotations
- Infrastructure naming conventions and container names
- Deployment workflow design and secrets pipeline shape
- Durable Functions hub name and orchestration patterns
- Architecture diagrams and component relationships

**Risk acceptance decision (2026-06-13):** The real security boundary is
auth + network controls (CIAM bearer JWT for user endpoints, explicit
controls for special-purpose endpoints, managed identity, RBAC), not
documentation obscurity.  The source code already makes these details
discoverable, so hiding them only from docs would provide no meaningful
reduction in attack surface.

Mitigations in place:

- User-facing analysis, monitoring, catalogue, billing status, and export
  endpoints require a valid CIAM JWT. Special-purpose endpoints use
  explicit alternative controls (for example, ops-key bearer auth,
  Stripe webhook signature verification, function-key auth, or
  documented anonymous access for health/readiness probes).
- Production storage, Cosmos DB, and Key Vault access uses managed
  identity with minimal RBAC grants; local development may still use
  connection strings where required.
- Network: Storage and Key Vault currently lack deny-by-default network ACLs
  in both dev and prod templates. The temporary acceptance below does not
  replace authentication, RBAC, or production promotion gates.
- Ephemeral operational identifiers (deployed hostnames, SWA URLs) are not
  stored in this repository — retrieve them from the Azure portal or
  `tofu output` after provisioning.
- Deploy workflows prefer short-lived OIDC tokens where supported, but
  some long-lived secrets remain today, including GHCR pull credentials
  and Static Web Apps deployment tokens.

## Trivy Triage Policy

To keep findings actionable while staying cost-conscious before customer onboarding:

- Trivy image/filesystem scans are configured with `ignore-unfixed: true`.
  This suppresses vulnerabilities that currently have no upstream fix version.
- The Trivy binary is pinned in both `Makefile` and the composite scan action;
  Dependabot cannot update the Makefile pin. Version bumps are made together
  in a reviewed PR after the existing seven-day dependency cooldown window.
- Temporary low-cost infra exceptions are tracked in `.trivyignore` with
  explicit rationale. These are not blanket suppressions and must be revisited
  before customer onboarding or expiry, whichever comes first.
  An exception expires at UTC midnight on its expiry date, not the following day.
  The expiry hygiene check fails on that date as well as after it.
- The IaC workflow always retains generated SARIF and foundation exception-proof
  JSON/logs in a downloadable `trivy-iac-evidence-<run>-<attempt>` artifact for
  14 days, including on failure. Missing evidence fails retention rather than
  producing a success-shaped empty artifact. Code Scanning uploads remain separate.

Public endpoints remain the initial hosting choice. Private networking is
deferred; this does not waive deployed TLS/authentication, encryption, scoped
permissions, or release evidence. It does not require removing the isolated
bootstrap/foundation public-IP allowlists or their stricter trusted-service bypass
settings. Exceptions accepting genuine network exposure remain explicit,
time-bounded decisions, not automatic scanner exclusions.

The owner individually approved bootstrap and foundation by-design exceptions
on 2026-11-29, each scoped to its own scanner-reported `main.tf`, without calendar
expiry. Foundation uses only its evaluated plans, not the bootstrap policy:

- `AVD-AZU-0010`: the Storage account deliberately denies trusted-service bypass
  because no state-blob consumer requires it; Key Vault separately permits the
  trusted-service access needed for Storage encryption. This stricter firewall
  is not accepted network exposure. Re-review when state consumers, service
  dependencies, firewall controls, or the scanner rule change. It does not apply
  to the other root automatically, legacy network exceptions, or cloud
  reachability/permission gates.
- `AVD-AZU-0057`: the rule checks legacy Queue logging, but bootstrap state
  uses Blobs with read/write/delete diagnostics and separate Key Vault audit
  logging. Foundation has the same diagnostic coverage and no Queue service.
  Re-review if storage services, diagnostic coverage, or the scanner
  rule change. Missing Blob diagnostics and actual cloud log-delivery proof
  are not waived; the global logging exception is unchanged.

Current temporary exceptions, accepted by the owner on 2026-09-12 until
2026-12-12 under #1500, cover the shared dev/prod template posture:

- `AZU-0012` (Storage account network default deny policy)
- `AZU-0013` (Key Vault network ACL strictness)
- `AVD-AZU-0057` (Logging coverage: modern blob read/write/delete diagnostics
  exist, but other storage-service coverage equivalence is unproven)

On 2026-11-29, the owner retained all three global expiry dates and prioritized
remediation instead of renewal: #1683 for Storage public-endpoint ACLs, #1684
for Key Vault ACLs (dependent on #1683's caller/access strategy), and #1685 for
used-service logging coverage. Direct browser Blob uploads and runtime/CMK/secret
access must remain functional; deny-all rules are not a working fix.
Historical scanner-sync issues #1362/#1361/#1360 are closed despite these
remaining gaps and are not remediation evidence.

The local dev image makes its baked `/opt/venv` writable because Dev Containers
may remap `vscode` to the host UID after image build. This is intentionally
limited to the development image. Normal CI gates set `UV_NO_SYNC=1` and do not
mutate the baked toolchain; the exceptional stale-image path explicitly runs
`uv sync --inexact` to repair dependency drift before testing. Production images
do not consume this image.

Private networking and additional paid Defender coverage are deferred. Obsolete
purge-protection, infrastructure-encryption, and Defender scanner exceptions
were removed after revalidation, not renewed. Production freeze is unchanged.

The 2026-09-12 local base rebuild consumed Functions extension bundle 4.38.1
with MessagePack 2.5.301, which patches CVE-2026-48109 and CVE-2026-48506.
Container smoke checks and a Trivy 0.74.0 image scan without ignore-file
exceptions passed (fixable HIGH/CRITICAL scope), so both CVE exceptions were
removed. This is candidate evidence, not proof that older published or deployed
images are patched; publishing and promotion require their own release gates.

HIGH/CRITICAL container findings must be fixed at source when the repository
controls or can directly upgrade the affected component. A temporary container
CVE exception is allowed only when all of the following are true:

- the vulnerable component is vendored by an upstream runtime and cannot be
  upgraded independently in this repository;
- a fresh no-cache image build and unsuppressed scan prove the finding remains
  after consuming the newest supported upstream artifact;
- the entry links a tracking issue, records the upstream owner and rationale,
  and expires within 30 days.

All other container findings remain blocking. The reconciler proposes removing
an exception when a patched upstream artifact becomes available.

### Build-time auto-reconciliation

Container-CVE suppressions (the `CVE-*` entries) are reviewed by the weekly
base-image workflow (`.github/workflows/base-image.yml`). Expiry remains a
blocking gate until a reviewed change is merged.

After the base image is rebuilt (which runs `apt-get upgrade -y`) and published,
a dedicated least-privilege job reuses the build's scan **without** `.trivyignore`
(`--severity CRITICAL,HIGH --ignore-unfixed`) and runs
`scripts/reconcile_trivyignore.py`:

- **Resolved** — the CVE is no longer in the scan. The fix shipped in the
  rebuild, so the suppression is removed.
- **Still present** — the CVE survived a fresh rebuild, so no installable fix
  exists yet. The expiry is renewed (only when expired or within ~14 days of
  expiry, to avoid churn).
- **Config findings** (`AZU-*` / `AVD-*`) are never touched — they are infra
  policy decisions, not image CVEs, and cannot be judged from an image scan.
- The reconciler never **adds** a suppression. A new, unsuppressed HIGH/CRITICAL
  finding is a real exposure that the build's blocking Trivy gate must fail on.

Drift is healed through a reviewed bot PR on branch `chore/trivyignore-reconcile`
— never an auto-commit to `main`. This requires the repository setting
**Settings → Actions → General → "Allow GitHub Actions to create and approve
pull requests"** to be enabled because GitHub combines both capabilities under
one setting. This workflow uses that capability only to create a reviewable PR;
no workflow may submit approvals or merge security-sensitive changes.
