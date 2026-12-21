# Operations Runbook

Issue: #18

## Quick Reference — Dev Environment

Specific hostnames and resource identifiers for the dev environment are not
stored in this document; retrieve them from the Azure portal or from
`tofu output` after provisioning.  The patterns below follow
[INFRA_NAMING_STANDARD.md](INFRA_NAMING_STANDARD.md).

| Resource | Pattern |
| --- | --- |
| Site URL | Azure Static Web App default hostname (check Azure portal) |
| Function App URL (public ingress) | `https://func-kmlsat-dev-orch.<cae-suffix>.uksouth.azurecontainerapps.io` |
| Health check | `curl -sS <func-app-url>/api/health` |
| Readiness check | `curl -sS <func-app-url>/api/readiness` |
| API config | `curl -sS <swa-url>/api-config.json` |
| Resource Group | `rg-kmlsat-dev` |
| Cosmos DB | `https://cosmos-kmlsat-dev.documents.azure.com:443/` |
| Auth | CIAM bearer JWT (bearer-only; see CIAM config) via MSAL.js |
| Container image | `ghcr.io/hardcoreprawn/azure-workflow-for-kml-satellite:{sha}` |

**Note:** The SWA does not proxy `/api/*` — all API calls go directly to the Function App hostname (see Architecture Overview for details). Use `tofu output -raw function_app_orch_default_hostname` to retrieve the exact ingress hostname.

## EUDR Stripe Metering Recovery

Completed paid EUDR usage is recorded first in the org's durable
`pending_eudr_metering` outbox, using the same ETag-conditional org write as
run completion. Only after that write succeeds does the compute worker attempt
Stripe. An outbox entry pins `quantity`, `instance_id`/`idempotency_key`,
`subscription_item_id`, `event_timestamp`, `period_start` and `period_end`.
`event_timestamp` is fixed at run completion; the accounting period is pinned
from the reservation. That accounting period may differ from the actual Stripe
subscription cycle, which this worker does not infer from invoice or
subscription state.
The original target and timestamp are never re-read from current billing
settings. Confirmed Stripe records are conditionally removed; retryable
failures stay in the outbox, while `permanent_failure` and `manual_hold` stay
visible for operator review. Updates use ETags and preserve other org/outbox
writes.

Automatic retry is owned only by the compute role's metering timer, which uses
the Functions timer monitor for single-owner execution. The binding is absent
unless `EUDR_METERING_RETRY_ENABLED=true` is explicitly configured; it is
disabled by default and no deployment configuration enables it. A drain is
bounded to at most two Cosmos pages of 25 orgs per tick, with a durable
continuation checkpoint and per-org event rotation so a failing org or event
does not block later work. The timer retries only `pending` and
`retryable_failure` entries. It does not expose or change public monitoring
endpoints.

The outbox currently resides on the org document. Permanent failures and
manual holds are intentionally retained, so sustained failures can grow that
document toward Cosmos DB's item-size ceiling. There is no eviction or
per-org outbox cap: silently dropping accounting evidence or refusing to
commit completion is not a safe mitigation. Before production activation,
establish expected and worst-case outbox growth and alert on both per-org
pending-entry count and serialized org-document size. Thresholds must be
reviewed before sustained production use. If org-root capacity is insufficient,
an owner-approved design for separately stored durable outbox rows and an
atomic same-partition completion write is required. This implementation does
not add that storage redesign.

Inspect org documents for every defined, nonempty `pending_eudr_metering`
outbox, including entries whose org has `eudr_metering_retryable=false`.
That flag selects only retryable work; permanent failures and manual holds
deliberately have it set to false and still require operator review. Review
each entry's `status`, `attempts`,
`last_attempt_at`, `last_error`, `quantity`, `subscription_item_id`,
`idempotency_key`, `event_timestamp`, and original period before taking action.
Alert on a sustained retryable flag and on any permanent failure or manual
hold; the normal timer logs org and instance identifiers and does not log the
Stripe subscription item. A `reported` result is accepted only with a
non-empty Stripe record ID.

The worker refuses to send when the original period has changed, original
period/timestamp data is missing or invalid, or the safe retry window has
expired (23 hours, below Stripe's 24-hour idempotency retention). It marks the
intent `manual_hold` instead of retargeting the usage to a new period or
changing its key. Late-period attribution and authorized correction/recovery
remain an unresolved owner decision: held events must not be automatically
moved into the current invoice or accounting period. Never reset a hold or
permanent failure to retryable until an operator has verified the original
item, timestamp, period and Stripe outcome and the owner has authorized the
correction policy.
If manual correction is authorized, use an ETag-conditional edit of the org
document and preserve all unrelated fields. Do not guess missing values, reuse
the current subscription item, generate a new idempotency key, or clear a
record merely to quiet an alert.

If a report succeeds while another writer places the entry on hold, the outbox
retains the hold and may include `reported_record_id` and `reported_at`.
Verify that Stripe receipt and its pinned target before any ETag-conditional
manual clearing.

Historical `usage.pending_eudr_metering` quantity-only markers retain their
instance-ID map key and quantity, but lack the original Stripe item and event
timestamp. They are not automatically migrated; inventory and resolve them
individually before enabling the worker. Do not infer missing targets or timing
from current billing state.

**Release blocker:** the locked Stripe Python SDK 14.4.1 does not expose
`SubscriptionItem.create_usage_record`. The provider classifies that missing
API as a permanent/configuration failure and retains the outbox; tests simulate
the supported API contract, but this does not prove a live Stripe report. This
change does not migrate to Meter Events because doing so cannot preserve the
pinned subscription-item semantics without a separate billing policy decision.
The SDK/API replacement and late-period correction policy require explicit
owner decisions and independent review before rollout. Org-document capacity
is also a production activation gate. Do not enable this timer in production
without explicit owner approval, proof that the configured Stripe SDK can
report to the original item, pending-count/serialized-size alerting, and an
approved capacity/recovery strategy.

## Advisory Infrastructure Costs

The Infracost workflow estimates changes to `infra/tofu/**` and to its own
workflow using the dev configuration and committed `infracost-usage.yml` baseline.
It does not log into Azure, read remote state, run OpenTofu, or deploy anything.
Its PR comment identifies the baseline; the job summary lists unsupported
resources. Plan-time-only values may be missing, so this is not a billing forecast.

Cost estimates are advisory: neither an exceeded budget nor an Infracost failure
blocks merge or deployment. Failed steps remain visible and the job summary says
when the estimate is unavailable; an old PR comment may then be stale. A missing
total is never interpreted as zero. Do not add Cost Estimate to required checks.

Set `INFRACOST_API_KEY` as a repository Actions secret. Dependabot-triggered runs
need the same-named Dependabot secret; fork PRs do not run this credentialed job.
Missing keys produce an actionable diagnostic without printing their values.
The live-usage collector remains available separately for deliberately refreshing
the committed baseline; live Azure access is not a prerequisite for PR estimates.

## Routine GitHub Actions Dependency Updates

The owner-authorized automatic-merge scope is **verified Dependabot GitHub Actions
patch/minor pin updates only** (#1650). Dependabot waits three days after a
release before proposing these updates; the weekly scan schedule is unchanged.
The merge gate independently checks the upstream release's publication time and
tag SHA. This cooling-off period reduces exposure to newly compromised releases;
it is not a malware guarantee. Python, Docker and OpenTofu cooldowns remain seven
days and their updates remain manual, as do major and prerelease action updates.

An action without a published GitHub Release cannot satisfy release-age
verification: that PR is reported for manual review while other candidates can
still be evaluated. Authentication or other API errors fail the run visibly.

The upstream Semgrep cooldown rule requires seven days. The owner approved a
single inline exception on the Actions three-day setting (#1650); tests enforce
its scope and the unchanged seven-day settings elsewhere. This is not a scanner
disable or a security-update delay bypass.

`Dependabot Actions Auto-merge` evaluates open PRs after CI/security workflow
completion and hourly, using **only code checked out from main**, never PR code or
downloaded workflow artifacts. The job also requires the workflow run's ref to be
main, so manual dispatch cannot select branch-defined action pins. It does not
deploy to dev or prod. Only a single,
GitHub-signed and verified Dependabot commit containing patch/minor metadata and
exclusively immutable action-pin replacements qualifies. The complete current-head check set
(including Actionlint, unit tests, Azurite integration, Pipeline e2e and security
scans) must succeed. Missing, stale, pending, skipped required or failing checks,
outstanding review requirements, unresolved threads and changes requested block
merging. Only the existing optional Docker build and Trivy summary may be skipped.

PRs behind main wait for Dependabot to rebase and rerun checks. The gate merges
one PR per run, rechecks PR state and pins the merge to the verified head SHA.
It never approves reviews or bypasses repository rules. An owner can stop any
individual update with a `hold` or `do-not-merge` label.
The merge-control script is itself covered by CODEOWNERS and the PR Watchdog's
sensitive-path classifier, so policy-only changes are routed to owner review.

Security-labelled/advisory-linked updates and dependencies with an open
Dependabot security alert remain on the **expedited manual-review** path.
Action subpaths are matched to alerts by their owning repository.
Run checks immediately and obtain owner approval rather than waiting for this
routine merge gate. Dependabot security updates are not delayed by its version
update cooldown; do not reduce scanner severity or add exceptions to accelerate
merging.

Enable the workflow with repository variable `DEPENDABOT_AUTOMERGE_ENABLED=true`.
It requires the existing `AUTOPILOT_USER_TOKEN` Actions secret with repository
read/write (including pull-request merge, workflow changes and Dependabot alert
read) access. Using that user token preserves main-branch CI triggers after a
merge; there is deliberately no `GITHUB_TOKEN` fallback. API/authentication errors
fail the run visibly. Review workflow logs for each PR's eligibility/blocker.
For a non-mutating check, dispatch the workflow with `dry_run=true`.
The open-alert gate uses GraphQL cursor pagination (the REST alerts endpoint
does not support page numbers). Every page is inspected; missing/repeated cursors,
the 100-page safety limit and API/permission errors stop the run, never imply an
empty alert set. If activation validation fails, disable the variable again
until the blocker is fixed and a hosted dry run succeeds.

**Rollback/stop:** set `DEPENDABOT_AUTOMERGE_ENABLED=false` and cancel any in-flight
run before revoking its token. Revert an individual bad dependency update through
a reviewed PR. Merging this workflow does not itself constitute owner approval
for broader dependency or deployment automation.

## Deploy

### Local Container Lifecycle

The disposable acceptance gate is `make test-pipeline-local`; use
`make test-pipeline-local-clean` to reset its dedicated Compose project first.
Both clear stale `.e2e-local-result.json` before bootstrap. The gate pins host
storage to its selected Azurite endpoint, retains fresh result and host-log
evidence, and removes its containers, volumes, and any temporary network
attachment on exit. Cleanup errors fail the command rather than being hidden.

The scenario runner also accepts `--scenario representative` for a single
upload, repeat upload, and alternate input container. Inspect its deterministic
case list without starting services using
`uv run python scripts/e2e_local.py --scenario representative --dry-run-matrix`.
For execution, provide initialized disposable Azurite storage and Core Tools,
then omit `--dry-run-matrix`. The script owns the Functions host lifecycle;
the caller owns storage startup and teardown. It persists per-case outcomes
in `.e2e-local-result.json` and exits nonzero if any case fails. Rejected
webhooks fail immediately; accepted cases retain orchestration IDs even on
timeout. The storage creation race in #1479 is fixed by #1487. Acceptance
still requires all three cases to pass on fresh storage without precreating
the alternate output container; a warm-storage pass is not equivalent proof.
Dry runs print their summary but neither overwrite existing proof nor report
a runtime pass. A partial failure is persisted before the command exits nonzero.

CLI progress is flushed immediately for container logs and redirected output.
Each case shows its index, case ID, input container, and completion counters.
Polling prints the orchestration ID, latest observed status, elapsed seconds,
and timeout on status changes and approximately every 15 seconds between them
(subject to HTTP request duration). An unchanged status or unavailable endpoint
still produces progress; this is a heartbeat, not a fabricated percentage.

Execution defaults to `--execution serial`. Use `--execution parallel --concurrency 3`
to overlap up to three submissions on the same Functions host. The bound covers
upload through terminal polling; AOI fan-out inside each orchestration still uses
Durable Functions. Completion lines appear as cases finish, while saved results
remain in matrix order. Representative summaries include execution mode, effective
concurrency, per-case elapsed seconds, and matrix elapsed seconds excluding host
startup. Dry runs report the selected mode without starting work. Serial mode
always uses one worker; parallel mode caps workers at the case count.

The representative matrix is loaded from
`tests/fixtures/catalogues/representative.json`, not hardcoded in the runner.
Use `--manifest /path/to/catalogue.json` with `--scenario representative` for
another fixture library. Paths resolve relative to that JSON file. The loader
validates the version, fields, unique IDs, file existence, and supported expected
outcomes before starting the host. See `tests/fixtures/catalogues/README.md` for
the format and extension boundaries. Dry runs validate and display the catalogue;
they do not parse fixture contents or prove pipeline outcomes.

The default smoke catalogue uses `sample.kml` (2 polygons) three times;
it does not validate high-AOI fan-out. Opt-in `scale-50.json` and `scale-200.json`
catalogues exercise the larger fixtures; see the catalogue README for the required
local enterprise ticket, observed timings, and explicit acceptance limits.
Existing fixtures include
`medium_50.kml` (50 polygons), `global_monitoring_55.kml` (56 polygons despite its
name), and `monster_200.kml` (200 polygons). Mixed workloads and large/negative
cases are tracked by #1454 and #1455. Concurrency here measures local synthetic
pipeline plumbing, not live-provider capacity or scientific accuracy.

With `CANOPEX_TEST_MODE=1`, weather enrichment is intentionally unavailable:
`weather_daily` and `weather_monthly` are null, the phase logs `weather_skipped`
with structured reason `test_mode`, and no Open-Meteo request or usage is recorded.
Direct weather-provider calls obey the same centrally configured mode. Unset the
flag or set it to `0` for real weather acquisition. This is not synthetic weather
evidence and does not establish scientific validity. The weather guard alone is
not a global egress guarantee: SDK/native remote reads and other enrichment
providers require their own controls and network-isolated acceptance checks.

The provider registry also selects synthetic Planetary Computer acquisition in
test mode, including direct composite acquisition; cached live and synthetic
instances cannot cross modes. Mosaic/NDVI enrichment skips its external adapters,
logs `external_imagery_skipped` with reason `test_mode`, and retains frame metadata
with null search IDs, NDVI statistics, and raster paths. It records no PC API
usage for skipped work. Other provider paths still require their own controls;
this is not a universal HTTP/SDK egress switch or fabricated compliance evidence.

For a strict offline exercise, run disposable Azurite with `--network none` and
run the harness in its network namespace (`--network container:<azurite-name>`).
Only loopback storage is then reachable. Pre-download the Functions extension
bundle in a separate online preparation step (`func bundles download`), mounting
the same disposable volume at `/FuncExtensionBundles` and
`/home/data/Functions/ExtensionBundles` for both preparation and execution. Verify
the version directory contains `bin/extensions.json` before disconnecting; merely
printing `func bundles path` does not populate the cache (#1490). Do not expose
credentials to the preparation or synthetic runtime containers. Preserve the
result JSON and host log for each workload, check exact AOI/download/path counts,
and inspect caught request failures even when the terminal result is successful.

Local blob CORS defaults to `http://localhost:4280` and
`http://127.0.0.1:4280`. Both initializers accept a comma-separated
`AZURITE_CORS_ORIGINS` override for another local website port. Pass this
environment variable into the initializer container when using Compose.

The devcontainer and its Docker-outside-of-Docker sibling services share the
`canopex-dev` Compose project. Set `COMPOSE_PROJECT_NAME` before opening VS Code
and for host commands to use another project. Separate projects still publish
the same host ports: stop the previous stack before starting another checkout.
Never kill unrelated port owners to make startup succeed.

- Open the checkout with **Dev Containers: Reopen in Container**. Before
   Compose starts, the host-side `initializeCommand` runs
   `bash scripts/dev_stack.sh prepare`: it removes a stopped editor container
   whose image was pruned so the Dev Containers CLI rebuilds it instead of
   pulling a local-only tag. Preparation never builds application images or
   touches app containers or data volumes. `runServices: ["devcontainer"]`
   starts only the editor; there is no app-starting `postStartCommand`.
   An unhealthy app sibling cannot block opening the editor. Unit tests and
   editing need no application containers.
- The editor runs as `vscode`, with the host UID/GID and `HOME=/home/vscode`.
   The prebuilt Python environment is intended to be writable by that user. Creation synchronizes
   locked dependencies once, retaining the baked Rust extension; warm starts do
   not reinstall dependencies. Do not run Git,
   dependency installation, or tests as root against the workspace.
- Both `Dockerfile` and `Dockerfile.dev` build `treesight_rs` in a throwaway
   builder using the final image's `BASE_IMAGE` and system CPython 3.12, then
   install the wheel and verify its import in the final runtime. Build these
   images explicitly for `linux/amd64` today; ARM support is deferred. Do not
   copy laptop-built binaries, compile on application startup, or use
   `target-cpu=native`. The Rust toolchain stays in the builder, and the
   orchestrator image remains native-free. `make setup` uses
   `uv sync --all-extras --inexact` to retain an already installed wheel; it
   does not build or install a missing extension. Native tests require that
   wheel in the active interpreter and fail rather than skip when it is absent.
- `DEV_WORKSPACE` is the host checkout path supplied by VS Code, not the
   container's `/workspace` path. Sibling bind mounts use that value. The editor
   reaches siblings through Compose DNS (`azurite`, `func`, `orch`, `web`). The
   DooD feature alone owns the socket mount; no second socket mount is needed.
- `make dev-all` reuses running services and existing images, and waits for
   readiness before returning; services then run detached from the terminal.
   `up` and `rebuild` remove stopped app containers
   before starting, without removing data volumes; running container IDs are
   preserved. Storage-only startup refreshes only stopped storage containers.
   On first use, Compose builds missing application images. Use `make dev-rebuild`
   after dependency or root-level application configuration changes. When run
   inside the editor, this rebuild deliberately skips `event-grid-relay` because
   its build context is host-only. Run `make dev-rebuild` from a host terminal
   when changes affect the relay or its shared `Dockerfile.dev` layers; this
   rebuilds and restarts the full stack. Routine `treesight/`, `blueprints/`,
   and website edits use bind mounts.
- Run `make dev-build` in a **host terminal** to build application images
   independently, without starting, stopping, or recreating containers.
   This also prepares the relay's host-only build context before the first
   in-editor `make dev-all`; a missing relay image produces an actionable error
   before touching the stack. Build failures leave running services alone.
   Docker's persistent layer cache is used by both build commands; editor and
   relay builds share `Dockerfile.dev` and the same uv version so their common
   dependency/Rust layers can be reused. No cache purge or `--no-cache` is needed
   for routine rebuilds. The editor's first image/features build still takes
   time, but no application build or readiness wait runs during editor startup.
- Azurite must be healthy and `init-storage` must succeed before Functions
   start. Cosmos must also be healthy; web and relay wait for Functions.
   `DEV_WAIT_TIMEOUT` defaults to 240 seconds; failed/interrupted starts return
   nonzero and attempt project-scoped cleanup without deleting data.
   Storage-only failures stop only storage services. If a reopen still fails
   before editor lifecycle hooks run, run host-side `make dev-down` and reopen.
- `make dev-status` shows service state; `make dev-logs` follows app logs.
   `make dev-up` / `make dev-init` start and initialize storage only.
- `make dev-down` inside the editor removes app containers but keeps the
   editor and network alive. On the host it removes the whole project and network.
   Both preserve data volumes. Closing the VS Code devcontainer window uses
   `shutdownAction: stopCompose`; the next open starts only the editor.
   On-demand app startup removes stopped app containers before recreating them
   from existing images. No service has an automatic restart
   policy, so restarting Docker does not resurrect a
   lone relay. A VS Code/host crash can bypass close handling: run the host
   `make dev-down` after recovery. `DEV_STOP_TIMEOUT` defaults to 20 seconds.
- Data deletion is host-only and explicit: `DEV_RESET_DATA=1 make clean` removes
   this project's storage and downloaded model volumes. It does not prune Docker
   globally. Earlier `workspace`/`kml-satellites` project volumes are not migrated
   or deleted automatically; inspect and stop those projects separately.
- Ollama runs without NVIDIA by default. `CANOPEX_DEV_GPU=1 make dev-all` adds
   the GPU override and requires NVIDIA Container Toolkit. Models are not
   downloaded automatically. `make dev-all-stub` remains the explicit synthetic
   imagery option; normal startup uses real imagery.

Host URLs: website `http://localhost:4280`, compute `http://localhost:7071`,
orchestrator `http://localhost:7072`. VS Code also forwards the sibling web/API
ports. Docker socket access grants control over the host daemon; use only
trusted workspaces. This configuration is local development only and changes
no production deployment, authentication, or billing gates.

After changing the devcontainer configuration, rebuild/reopen it. Verify with
`make test-fast TESTS="tests/test_dev_stack_lifecycle.py tests/test_verify_local_stack.py"`,
`make check`, then exercise startup, repeat startup, `make dev-down`, and closing
the editor. Confirm no running containers remain with this project's Compose
label after host shutdown. GPU execution requires its own hardware validation.

### Real-Acquisition Proof Artifacts

The on-demand `scripts/real_acquisition_runner.py` requires the `dev` extra
(including `pypdf`), Azurite, the pinned Durable Task Scheduler emulator and a
**disposable local Cosmos emulator**. The offline AOI corpus runner also needs
Azurite and the DTS emulator. For standalone host runs, start emulator services
without the sibling Functions containers, which use the same local ports:

```bash
# Corpus: use the same COMPOSE_PROJECT_NAME for startup and the runner target.
docker compose up -d azurite durable-task-scheduler init-storage
make corpus-check

# Real acquisition additionally requires the disposable Cosmos emulator.
docker compose up -d azurite cosmos durable-task-scheduler init-storage
make real-acquisition-check
```

The Make targets discover the selected Compose project's loopback ports (or
temporarily attach the workspace container to its network), pass the required
`DURABLE_TASK_SCHEDULER_CONNECTION_STRING` and Azurite endpoints to both the
initializer and Functions host, and remove only a network attachment they made.
Direct `func start` runner invocations must provide that scheduler connection
explicitly; missing configuration fails before a host process starts. These
emulator tests do not establish cloud task-hub persistence or production
connectivity.

Initialise `orgs` (`/org_id`), `users` (`/user_id`) and `runs` (`/user_id`)
using `scripts/cosmos_init/01-create-containers.csh`. Set `COSMOS_ENDPOINT`
to `http://cosmos:8081` inside the isolated Docker network (alias `cosmos`),
or HTTP loopback on the host; set `COSMOS_KEY` to the emulator's documented
key and `COSMOS_DATABASE_NAME` to the disposable database. Use the same
settings for the runner and its child Functions host; do not supply cloud
credentials or connect this synthetic runner to live organisation data.

Before starting the host or submitting fixtures, the runner checks those
containers and resolves/creates membership for `real-acquisition-runner`.
Each fixture gets a fresh **Pending**, organisation-owned run record before
its submission ticket and Event Grid event are published. The record, ticket
and event share the same owner/instance identity. No completed record is seeded
and no export auth/ownership gate is bypassed. This remains a Blob/Event Grid
proof, not a substitute for the authenticated API submission verifier.
Missing emulator/configuration fails early rather than spending acquisition
time before returning `503 Organisation lookup unavailable` at export.

Every requested export is required: missing bodies, HTTP
errors, unreadable content, or local write failures fail the fixture and the
overall command, even if later fixtures succeed. Downloads are bounded by
`LOCAL_AUDIT_MAX_ARTIFACT_BYTES` (16 MiB). CSV is parsed with required EUDR
columns and consistent row widths; GeoJSON must contain a nonempty
FeatureCollection with parseable geometry (null geometry remains permitted);
PDFs must open with `pypdf` and have readable page content. These checks do not
establish geographic plausibility or compliance correctness.

Inspect `.real-acquisition-output/<fixture-stem>/<instance-id>/result.json`
for each run. Schema version 1 contains `fixture`, `instance_id`, `success`,
`status`, and `exports`. Run status is `passed`, `export_failure`, `timeout`,
or `pipeline_failure`. Each requested export records `format`, `status`,
`http_status` (null if unavailable), `bytes_received`, and `path` (null unless
the current download was validated and saved). Export statuses are `passed`,
`missing`, `http_error`, `transport_error`, `too_large`, `invalid_content`,
`write_error`, `unsupported_format`, or `not_attempted`. Diagnostics exclude
response bodies and exception messages. Failure to write the result file also
fails the command. Prior files, including files already in the current output
directory, never substitute for a successful current download; use the current
result manifest, not directory contents, as the mechanical acceptance record.

Authentication is unchanged. An export authorization failure is failed proof,
not a reason to enable an auth bypass. Offline tests use producer-generated
artifacts and mocked HTTP; a real-provider run with inspected artifacts and
human review is still required before signing off #1379.

### Reset Mode (pipeline reset in progress)

The checked-in deploy workflow has a release-safety `preflight` gate, and the
root OpenTofu configuration has a separate non-variable-gated activation
precondition. This describes configuration, not verified live repository-variable
or cloud state:

- **Production is frozen.** Any `prd` target fails immediately at `preflight`.
   Removing this guard requires owner approval and current release evidence,
   including authenticated/authorized diagnostics and the acceptance gate in #708.
- **Auto dev deploys are paused.** While the repo variable `DEPLOY_PAUSED=true`,
  a merge to `main` (CI success → `workflow_run`) skips the deploy workflow for
  the torn-down dev environment. Setting `DEPLOY_PAUSED=false` or using
  `workflow_dispatch` passes only this pause check; the #1717
  connectivity-proof guard still fails before build. Direct root `tofu apply`
  is also blocked by the root precondition. Cloud deployment remains blocked
  until a separate owner-reviewed change approves viable caller routes and live
  proof.

### Retained legacy infrastructure security boundary (#1717)

The retained root OpenTofu template now defaults its Storage and Key Vault
network ACLs to deny, with no IP/subnet allow rules. Storage retains the
provider's prior effective `AzureServices` platform-default bypass; this
explicit value preserves that baseline, not a new caller allowlist. Key Vault
uses `None`. The Storage bypass is not proof that the browser, runtime, deployer
or other required callers can connect. This is intentionally an offline
security baseline, not a viable connected deployment configuration. Public
endpoint ACLs without approved caller routes will block hosted access,
including browser uploads and the runtime's Storage/CMK dependencies. CORS,
SAS, RBAC and local/Azurite success do not establish network reachability.

The Function App settings no longer override the Python Durable provider with
`AzureStorage`; `host.json` selects `azureManaged`. The OpenTofu root does not
provision a DTS scheduler or set `DURABLE_TASK_SCHEDULER_CONNECTION_STRING`, so
this is not a cloud-ready provider configuration. Do not apply or deploy it:
the #1717 guards remain in force, and no cloud connection or runtime behavior
has been tested. The Table-backed rate limiter and required Azure Storage
consumers remain separate. The root retains Blob read/write/delete diagnostics,
adds Queue and Table read/write/delete diagnostics, and sends Key Vault
`AuditEvent` records to the existing Log Analytics workspace. Queue operations
also have legacy Storage Analytics request logging enabled for read/write/delete
with ten-day retention because Trivy `AZU-0057` checks that service-level
configuration; modern diagnostic settings alone do not satisfy that rule.
These settings add log ingestion/storage cost within the existing daily
Log Analytics quota. The repository proves configuration only, not log delivery.
Revisit the service inventory before retiring any binding; this change does not
provision a File service or claim that File is unused.

An unconditional precondition in the root-called activation module blocks an
unmodified root `tofu apply` independently of the workflow gate. Its native
OpenTofu plan test expects this failure, and the test target also asserts that a
direct native `tofu apply` fails with the guard message. These controls use no
Azure credentials or remote backend. The existing automatic-dev pause and
production freeze also remain in force. There is no repository-variable or
workflow-input override: remove the blocker only in a separately owner-reviewed
change after approving viable browser, runtime, operator and service caller
paths and collecting live allowed/denied access and audit-delivery evidence.
Do not apply or deploy this offline baseline to Azure; it deliberately has no
approved cloud caller configuration. The task-local DTS/Azurite pipeline gate
does not prove live caller reachability or log delivery. This only provides
offline coverage for #1683, #1684 and #1685; those issues remain open for viable
caller paths and live network/log-delivery evidence.

Local validation loop (no Azure):

1. `make dev-all` — starts Azurite, creates storage containers (`init-storage`), and starts the containerised Functions host + website together (single path, ADR 0005).
2. `make test` for the suite; `make smoke` for host health.
3. Exercise the pipeline end-to-end against Azurite with `make test-upload`.

The authenticated API-only journey is an explicit, separate gate. The ordinary
`make verify-local` path remains token-free and does not claim authenticated API
evidence. `make verify-local-api` temporarily starts an isolated RS256 OIDC test
issuer, enables `REQUIRE_AUTH=true` on the public orchestrator ingress, and runs the public
API journey with three distinct signed identities: an owner, an authenticated
user without an organization, and a user in a separate organization. It creates
or reuses those organizations through `/api/org`. The issuer's private key is
generated in memory on each start, its tokens expire after 15 minutes, and the
target starts the Event Grid relay for clean-stack uploads, using only
`canopex-local-admission/host.json` (the admission host's system key), then
removes the issuer and restores normal `orch`/relay configuration on exit. This
proves local JWT discovery, signature,
audience, authorization, and artifact behavior; it does not prove deployed CIAM
configuration, cloud identity, or production-provider behavior.

The issuer is published on loopback only. Host runs default to port 7073;
use `LOCAL_CIAM_PORT=17073 make verify-local-api` if that port is occupied.
Devcontainer runs default to an automatically allocated host port and reach
the issuer through Compose DNS, so a fixed host-port collision cannot block
the journey. No unrelated port owner is stopped.

The signed-out browser smoke checks the exact local admission permission
denial, not request-shape validation without an authorized identity. EUDR
usage is shown as unavailable when no account exists, without making an
unauthorized usage request or inventing a parcel allowance. Signed-owner
submission and artifact access remain separate authenticated checks.

After owner completion, the API-only gate re-reads the separate organization's
history and fails if `runs` or `activeRun` contains the submitted owner run,
regardless of the listed run status, or if its organization identity changes.
It also probes
`/api/orchestrator/{id}` and each supported journey export (`eudr-pdf`,
`eudr-geojson`, `eudr-csv`) for all three negative controls: anonymous requests
must return `401`; authenticated wrong-user and wrong-org requests must return
the canonical non-disclosing JSON `404` (`{"error":"Run not found"}` for status
and `{"error":"Pipeline not found or not complete"}` for exports), with no
additional response fields. Denial checks decode the raw JSON with the shared
strict decoder, rejecting duplicate keys rather than discarding transmitted
owner evidence. A successful owner download or a distinct history
`orgId` alone is not isolation evidence. These checks strengthen the local
acceptance harness, not backend authorization or production readiness.

### Admission/worker HTTP boundary (#1526)

`func` (7071, `PIPELINE_ROLE=full`) exposes only GET/OPTIONS `/api/health` and
`/api/readiness`. `orch` (7072, `PIPELINE_ROLE=orchestrator`) retains all business
APIs, browser warm-up, contract, deep health and internal smoke. It owns Event
Grid ingress and Durable clients, but no orchestration/activity listeners or
monitoring timer. Both Durable listeners, every activity and the monitoring
scheduler remain compute-only. No combined development role exists. Unknown or
contradictory entrypoint/role configuration fails indexing.

Caller inventory: Compose's website proxy and Event Grid relay target `orch`;
the relay reads the configured `ADMISSION_HOST_ID`'s system key, never a worker
key. `dev_server.py`, `ux_journeys.py`, `make smoke`, `simulate_upload.py`,
`load_baseline.py`, and the real-acquisition helper all target admission.
`verify_local_stack.py` checks Cosmos and submits storage-native ingestion via
admission only; completion is executed by the separate worker. The disposable
`e2e_local.py` gate starts two host processes, with separate host IDs, secrets
paths and role logs, sharing the existing Durable hub/storage contract.
It refuses occupied ports instead of silently reusing another stack.

Validation:

- `make test-fast TESTS="tests/test_orchestrator_split.py"` pins exact fresh-process
  names, routes, methods, authentication levels and all bindings.
- `make blueprint-parity-check` retains its command name but now verifies **every**
  application route/method against the role matrix. Empty 404 means absent;
  transport failures, redirects, server errors and invalid unknown-route controls
  fail closed. Both positive probes must succeed. The local matrix sends the
  same synthetic admission Host header to both roles and controls to exercise
  internal-smoke's existing hostname guard; that is not Azure ingress evidence.
  The webhook's exact `503 Billing not configured` application response counts
  as registered without requiring live Stripe secrets; generic 5xx fails.
  Probes send a deliberately incomplete bearer header (rejected even with
  `REQUIRE_AUTH=false`), clear test-principal credentials, and use invalid JSON
  for mutating methods. Actual authentication wrappers and public-handler
  validation prevent organisation/account, billing, quota and submission writes.
  A successful mutation response fails the gate. Existing bounded operational
  rate-limit accounting is permitted; authentication and abuse-limit ordering
  and thresholds are unchanged. This is registration proof, not successful
  business-operation or authenticated-identity proof.
- `make test-pipeline-local` proves admission-to-worker synthetic completion;
  this privileged storage-native check is **not** authentication evidence.
- `make verify-local-api` separately proves signed identity, ownership/denial and
  validated artifact downloads. It recreates development admission services;
  relay startup uses the same verifier overlay so its admission dependency
  cannot restore ordinary auth settings before the journey completes.
  **never run it against a shared stack**. Independent validation must use its
  own named network, storage, Cosmos, identity issuer, host secrets and task hub,
  no shared volumes or fixed host-port collisions. Docker build/copy works when
  the daemon cannot see a worktree's bind-mount paths.

Owner-approved rollout must pair both role images with all caller destinations
and admission key sources. Rollback restores the previous **pair of images and
caller configuration**, including relay target/key source and website proxy,
without changing the hub/storage or queued-work contracts. Reverting the old
images **restores worker business APIs and Event Grid registration**; it is not
a security-equivalent rollback. Recheck route matrix appropriate to the selected
version, authorized completion, artifacts and probes before owner acceptance.

These are local application-registration checks, not proof that Azure compute
ingress or runtime-managed `/admin` and `/runtime/webhooks/*` endpoints are
inaccessible. Azure networking, CIAM/key wiring, promotion and production
singleton evidence remain #1620/#1528/#1503/#1327/#708 gates. No deployment,
hosting migration, latency or cost claim is implied.

To test against a real trusted CIAM issuer instead, configure both Function Apps
with its authority, tenant, audience, and `REQUIRE_AUTH=true`, then run
`scripts/verify_local_stack.py --api-only` with short-lived tokens set through
`VERIFY_BEARER_TOKEN`, `VERIFY_WRONG_USER_BEARER_TOKEN`, and
`VERIFY_WRONG_ORG_BEARER_TOKEN`. Use a user without membership for the wrong-user
control and a member of a distinct organization for the wrong-org control. Keep
tokens out of command arguments, logs, and committed files.

Manual dev deployment is currently blocked by #1717 at both workflow preflight
and root OpenTofu; do not bypass the guard by invoking `tofu apply` directly.
Guard removal is a reviewed change, not a routine reset command.

The 2026-09-16 audit found a stale, non-writable image-owned Python environment
(#1521). A workspace-owned environment synchronized with
`UV_PROJECT_ENVIRONMENT=/workspace/.venv uv sync --locked --all-extras --inexact`
provides a separate validation path; use the same environment override for tests.
It does not repair the devcontainer or preserve an image-only Rust extension.

### Isolated bootstrap boundary (not activated)

The [bootstrap root](../infra/tofu/bootstrap/README.md) under #1625 is separate
from the application root and has no deployment-workflow consumer. Validate it
without Azure using `make test-bootstrap` with OpenTofu 1.13.2. The required
Lint job runs its plan-only mocked tests; this proves configuration contracts,
not effective RBAC, network reachability or cloud readiness.

The owner selected native Functions with DTS, sleeping heavy workers, and DTS
Consumption for DEV only. No production SKU, cloud budget or trial is authorized.
The Python Functions host now selects the Azure Managed Durable Task Scheduler
provider in `host.json`; `AzureWebJobsStorage` remains necessary for the Functions
host, application Blob Storage and payload claim-checks. The app-owned
`TableRateLimiter` remains a separate storage consumer. Do not remove those
requirements or treat the bootstrap as authorization for cloud deployment or
workflow cutover.

The local, offline acceptance path uses the digest-pinned DTS emulator and
Azurite in `docker-compose.dts-e2e.yml`; attach the Functions host to that
task-scoped network for validation. The canonical local/CI golden-journey
target is `make test-pipeline-local`: it starts both emulators, attaches the
Functions host to the task-scoped network when running in a container (or uses
the dynamically published loopback ports on a host), initializes Azurite, and
runs `scripts/e2e_local.py` and `scripts/dts_emulator_probe.py` with the same
emulator endpoints. The probe requires the fixture to report a pending timer
before restarting the Functions host, then verifies external-event delivery
and timer completion after restart. The standard `make dev-all` stack also
starts DTS and passes the scheduler connection to both Functions hosts. The
verified local stack used Functions Core Tools 4.17.0, runtime
4.1055.300.26527, Durable extension 3.12.3, extension bundle 4.35.0, and the
image digests pinned in the Compose file. The canonical sample produced two AOIs
and 14 completed downloads. The separate probe completed after receiving an
external event and firing its timer following a Functions host restart.

Durable Task Scheduler documents a 1 MiB limit for orchestrator/activity inputs
and outputs and a 3.9 MiB work-item completion limit. The emulator reproduced
large geometry lifecycle behavior on the final branch: a 1,680,298-byte KML with
60,000 ring vertices completed as one AOI. Its feature, AOI, data-source, and
imagery claims were 1,785,665, 1,785,919, 1,808,359, and 1,843,739 bytes,
respectively; Durable messages carried references rather than those payloads.
These are local emulator results, not cloud persistence evidence.

The final pipeline summary validates full phase results to compute status, then
returns only aggregate fields and the established metadata, raw-imagery and
clipped-imagery path lists. It does not serialize imagery outcome rows or
per-AOI summary rows. If the output exceeds the 48 KiB activity-history
threshold, only those path strings are written in bounded JSON chunks under
`kml-output/metadata/<project>/<timestamp>/summary_details/<instance_id>/`.
The Durable output carries validated `{container, ref, field, count}` references
and remains below the 1 MiB DTS limit. Status and history resolve the path
inventory before returning the existing artifact contract; missing or
unavailable inventory is logged and returns HTTP 503 rather than partial
success.

The checked-in seven-day deletion rule applies only to
`pipeline-payloads/payloads/` and `pipeline-payloads/claims/`. Summary path
inventories are co-located with the run's retained metadata artifacts in
`kml-output/metadata/`, which has no deletion rule; the separate raw-imagery
rule only moves `kml-output/imagery/raw/` to cool storage after 180 days.
Inventory therefore follows the existing run-artifact lifetime rather than
the temporary-claim expiry. The emulator does not execute or prove cloud
lifecycle behavior. Do not enable native Durable Functions payload offloading:
Microsoft currently documents that feature for .NET isolated Durable Functions,
not Python Durable Functions. Keep Durable history payloads small and retain
business evidence in application Blob Storage, not in orchestration history.

The emulator keeps its state in memory. The host-restart probe therefore shows
only that a restarted Functions host can resume an orchestration while the same
emulator process remains alive. It does not prove scheduler restart persistence,
cloud retention/autopurge, availability, scale-from-zero, or production
connectivity, identity, quota or billing behavior. These remain separate
operational gates for an explicitly authorized cloud trial. Durable Functions
does not support migration between storage providers; this pre-launch local
change has no live Azure Storage history to migrate and configures no fallback.
If live history exists at rollout, treat it as a new task-hub/application
decision rather than implying migration.

References: [Durable Task Scheduler](https://learn.microsoft.com/en-us/azure/durable-task/scheduler/durable-task-scheduler),
[local emulator](https://learn.microsoft.com/en-us/azure/durable-task/scheduler/develop-with-durable-task-scheduler#durable-task-scheduler-emulator),
[payload limits and large-payload support](https://learn.microsoft.com/en-us/azure/durable-task/scheduler/durable-task-scheduler-large-payloads),
and [provider migration limitations](https://learn.microsoft.com/en-us/azure/durable-task/common/durable-task-storage-providers).

Before cloud bootstrap, approve encrypted custody of its own local state,
subscription/region, recovery and network policy, operator scopes and the
layer-specific GitHub environment protections. Federation defaults off.
Foundation/workload identities receive only their own container-scoped state
access; release has no state or resource-administration grant. Later deployment
permissions and workflow cutover require separate review. Keep the pause/freeze
intact and use the bootstrap README's disposable deny/recovery gates before
claiming isolation.

The owner also selected a dedicated bootstrap Key Vault/key and separate storage
encryption identity. Advance the explicit `identity` -> `key` -> `state` phases
only after permission/network verification; there is no propagation sleep or
automatic advancement. The approved bootstrap operator receives vault-scoped
Crypto Officer; only the encryption identity gets key-scoped encryption use.
Deployment identities receive neither. Infrastructure/CMK encryption and
deny-default endpoint firewalls are checked by `make scan-bootstrap` in CI,
with the full state phase selected. The owner approved a dedicated bootstrap
audit workspace for blob read/write/delete and Key Vault audit events. The
scanner policy records three path-scoped entries: the stricter storage firewall,
blob diagnostics instead of the scanner's queue-only check, and the scanner's
inability to evaluate the computed 180-day initial key expiry. Only active
exceptions suppress findings. On 2026-11-29,
the owner renewed bootstrap AZU-0014 to 2026-12-29 (#1682) and approved
bootstrap AZU-0010 and AZU-0057 as by design without calendar expiry. Re-review the stricter
`bypass=None` exception if state consumers, service dependencies, firewall
controls, or the scanner rule change. Re-review the logging mismatch if storage
services, diagnostic coverage, or its scanner rule change; missing Blob
diagnostics are not accepted. Temporary exceptions need review before
cloud authorization or expiry, whichever is first. Actual log delivery,
cost/retention, key rotation/recovery and effective isolation remain trial gates.

### Isolated persistent data core (not activated)

The [foundation root](../infra/tofu/foundation/README.md) (#1627/#1636) is a 23-resource
offline slice in one state/root, not a working environment. Governance owns application RG/vault
lifecycle and all key grants; foundation owns the application key, encryption
UAMI, private Blob account/three containers and dedicated audit resources.
The sequence is namespace/vault → foundation prerequisites → governance custody
→ foundation key → governance encryption grant → foundation storage. Each stage
requires the exact immutable raw prefix and independent expected context.
Then foundation's `cosmos-key` creates a dedicated Cosmos key/UAMI while retaining
Blob; governance issues `cosmos-encryption`, retaining all earlier grants; only
then may the `cosmos` phase declare the account/database/eight existing containers.
The application schema evolves directly to v2; bootstrap v1 remains unchanged.
Both governance encryption grants have `prevent_destroy`; phase rollback must
fail rather than revoke Blob/Cosmos CMK access. `make test-bootstrap` includes
mock-only persisted-state rollback proofs. Removing the resource configuration
or privileged out-of-band deletion still bypasses this planning guard.

Run `make test-foundation` (OpenTofu 1.13.2; backend disabled, read-only lock,
mocked plan only) and `make test-foundation-mutations`. The mandatory raw-input
gate and generated-output validator use the shared governance parser; disabled
OIDC or the default `writes_enabled=false` blocks writes. The final manifest
always declares v2 `persistent-data-core`, `not-activated`, no browser origins and
`storage.data_plane_available=false`. Cosmos is null in the storage phase; its final
references also declare `data_plane_available=false`. No runtime admission is implied.

The Cosmos account is Entra-only, single-region serverless/Session, public access
Disabled, bypass None, continuous seven-day backup and a dedicated versionless CMK.
AzAPI 2.9.0 ARM CRUD avoids AzureRM 4.22.0's unconditional Cosmos credential reads;
only the endpoint is exported. Explicit OIDC/identity and disabled registration,
default output, CLI/MSI fallback remain mandatory. AzureRM SQL child resources
retain serverless management-plane operations. Foundation's exact CRUD/async-poll
actions exclude keys, connection strings, runtime data grants and restore.
Only `ControlPlaneRequests` goes to the existing restricted 30-day workspace.
No query/data-plane logging or new scanner exception is authorized.

Continuous-backup CMK creation uses the pre-created dedicated encryption UAMI for
both identity attachment and account `defaultIdentity`; no first-party fallback.
Do not change the governance vault's approved deny-default/AzureServices bypass:
Cosmos closed networking does not imply a private-only Key Vault. Preserve old key
versions and identity/grant access for recovery; a versionless URI and rotation
policy do not prove adoption or restore. Recovery needs separate privileged owner
approval, explicit identity rebinding and live verification. Seven days is not legal
retention or a contractual RPO/RTO. `prevent_destroy` cannot prevent deletion outside
the retained configuration, privileged Azure deletion or cryptographic loss.

`make scan-foundation` and the canonical CI Trivy action scan all actual evaluated
phase plans, without global/bootstrap exceptions. The owner approved only
`AZU-0010` (retain stricter storage bypass=None) and `AZU-0057` (retain Blob
Read/Write/Delete diagnostics), scoped to foundation evaluated plans/main.tf.
On **2026-11-29**, the owner approved both as by design without calendar expiry.
Re-review the firewall mismatch if consumers, service dependencies, firewall
controls or the rule change; re-review the logging mismatch if storage services,
diagnostic coverage or the rule change. Missing Blob diagnostics and actual
cloud reachability, permissions and log delivery are not waived.
The dedicated policy validates exact IDs/path and both approval records,
rejecting extra fields including expiry before scanning. Mandatory
unsuppressed, expired-copy and wrong-path real
scanner proofs each return the two findings and exit 1. The expired copy is a
negative control, not a calendar expiry for these design decisions. No key-expiry exception,
static scanner-only expiry, extra Queue configuration or broader approval may be
substituted.
Generated SARIF and foundation exception-proof JSON/logs are always retained,
including on failure, in the downloadable `trivy-iac-evidence-<run>-<attempt>`
CI artifact for 14 days. Missing files fail the retention step; Code Scanning
uploads are separate. These reports are offline proof, not cloud readiness.
The provider explicitly disables storage data-plane availability;
native inventory validation rejects both module calls and planned child modules.
Trivy does not provide equivalent AzAPI Cosmos coverage; mandatory native plan
policy assertions and source mutations enforce the exact account body and container
schema. Scan the actual five phase plans, never invented AzureRM proxies.
Key initial/rotated lifetimes are 180 days with 90-day
rotation; refreshed effective expiry must remain future-dated while rotation
owns expiry drift. Destroy guards, soft deletion and versioning do not replace
state/key recovery or legal retention.

Cloud permissions, propagation, network/OIDC protection, actual audit delivery,
rotation/recovery, state locking and a no-change second apply still need separate
owner-authorized evidence. This slice does not lift pause/freeze or authorize
spend; deferred Cosmos runtime connectivity/grants, browser bindings, workload, release and integration
families remain necessary before a trial.

### Application namespace and custody (offline declarations, not activated)

The owner approved #1628 before #1627. Governance owns the application RG/vault
and its scoped foundation authority; foundation consumes these resources, without
subscription-wide, namespace/vault-lifecycle or role-administration permissions.
Governance grants foundation Crypto Officer on the dedicated application vault
and grants the storage-encryption identity key-scoped encryption use. Foundation
owns application key lifecycle, not the grants. No bootstrap state-key access
or workload/release key-administration rights follow from these decisions.

The application Blob/CMK/audit defaults are approved for implementation: deny-default
endpoints, Entra-only storage, infrastructure encryption, 30-day Blob/container
recovery and audit retention, 90-day vault recovery/purge protection, and 180-day
key lifetimes with 90-day rotation. These are not legal-retention or budget approval.
See [ADR 0008](adr/0008-supported-azure-hosting-and-deployment-ownership.md) for the
staged namespace/vault, foundation identity/audit, custody, key, encryption-binding and storage
handoffs. Never treat grant declarations or mock plans as effective readiness.
Cloud use also requires negative proof for foundation vault creation/update/recovery
and authorization-mode/access-policy mutation paths. Governance-owned vault lifecycle
is the selected boundary; foundation key custody does not grant vault writes.
Keep the deployment pause, production freeze and separate cloud-trial gates.

The existing bootstrap root now exposes default-closed `application_phase`
values `disabled`, `namespace`, `custody` and `encryption`. Its application-only
vault provider disables automatic recovery/adoption; the original bootstrap
provider and state grants are unchanged. The shared
[immutable contract parser and stage interface](../infra/contracts/application-governance/README.md)
validate the full earlier artifact prefix before application writes, including
raw bootstrap-byte SHA256 and foundation backend/principal context. Export
`application_contract_json` with `tofu output -raw`, preserving exact bytes.
Run `make test-bootstrap` and `make scan-bootstrap` for the native phase tests,
shared parser regressions and every explicit scanner phase. Consult the
[bootstrap action evidence and bounded permission/network gates](../infra/tofu/bootstrap/README.md#exact-control-plane-allowlist-and-provider-evidence)
before any separately authorized trial. Offline success does not prove effective
RBAC, propagation, logging delivery, recovery or a no-change second apply.
Security CI preserves each existing state/namespace/custody/encryption SARIF
report under a distinct category even if the blocking scanner fails; an absent
later-phase report must not be read as a passed gate.

### Why Function App Updates Use the Deployment Workflow

This is an intentional workaround, not permission to make untracked manual
changes. It applies to both compute and orchestrator Function Apps in dev/prd.
OpenTofu creates the `Microsoft.Web/sites` resources and supplies desired
configuration through outputs. The deployment workflow applies subsequent
container-image, app-settings, platform CORS and scaling updates. Replica limits
remain OpenTofu inputs; using CLI commands does not make their values independent
of the infrastructure configuration.

The recorded failure mechanisms are distinct:

- Commit [e9cf3f7](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/commit/e9cf3f79)
   introduced `ignore_changes = [identity, body]` after modifying the Function App
   body caused AzAPI to fail with `Missing Resource Identity After Update`.
   The resource comments record that the provider crash was fixed in AzAPI 2.9.0,
   but ARM update responses can still omit identity. PR [#741](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/741)
   added explicit managed-identity verification. This history does not establish
   that every current provider version still has the original crash.
- PR [#1302](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1302)
   records unnecessary restarts and readiness delays from rewriting app settings
   and configuration on every deployment. Normalized compare-before-write guards
   now skip unchanged settings/CORS/scaling. CLI is not inherently restart-free:
   a real configuration or image change can still restart/revise a host.
- Container loading has separate prerequisites: registry credentials and image
   availability must be valid before rollout. See **Function App in
   ImagePullBackOff** below. Do not attribute every image-pull failure to OpenTofu
   or assume the identity workaround fixes registry authentication.

The broad body ignore prevents a later infrastructure apply from overwriting
CLI-managed image/configuration with the creation-time body. It also means a
clean OpenTofu plan is not proof that live body settings match desired values.
Use deployment readbacks, identity checks, both hosts' readiness checks and the
applicable smoke tests. Image rollback is limited to captured previous images;
it is not a rollback of infrastructure or app settings.

Do not remove the ignore rule or introduce a second writer as routine cleanup.
An owner-reviewed migration must first demonstrate, in a disposable environment,
that image/configuration updates preserve identity and registry access, a second
apply is a no-op, unchanged configuration does not cause avoidable restarts, and
deliberate drift is detected and reconciled. Keep the deployment freeze intact
until separately authorized. No ownership migration is made by this documentation.

### Standard deploy

1. Run CI checks.
2. Confirm custom-domain ownership preflight is green (dev/prd must not claim the same non-empty domain unless a controlled transfer is explicitly approved).
3. Deploy infrastructure and app via GitHub Actions deploy workflow.
4. For a one-off production domain transfer, use `workflow_dispatch` with `allow_domain_transfer=true` and execute DNS validation + rollback checks before proceeding.
5. Confirm Terraform-managed browser origins include the SWA default hostname and the production custom domain so both `/api/*` and direct blob SAS uploads pass CORS preflight.
6. Preview SWA hosts are not wildcard-allowed for blob uploads; if a preview environment needs browser uploads, add its exact origin through infra before rollout.
7. Verify both `/api/health` and `/api/readiness` on both hosts.
   Deploy workflow note: compute and orchestrator readiness probes run in parallel and both must pass.
   Rollback is conditional on captured previous images and updated hosts, followed by health checks. It does not restore infrastructure, app settings or the website, and is not full transaction verification.
8. Verify Event Grid subscription reconciliation succeeds.
9. Require the applicable workflow smoke steps to pass and inspect their actual evidence limits below. The nonproduction async smoke creates a demo ticket/source blob and polls Durable management status; it is not an authenticated browser upload journey.
10. `/api/analysis/submit` must reject unauthenticated callers before any upload or orchestration work begins.
11. `/api/analysis/submit` persists the ticket/source and returns `202`; Event Grid admits the run asynchronously. Verify that admission and idempotency, not merely HTTP acceptance, succeeded.
12. Treat Function App managed identity as a deploy contract (both apps must remain `SystemAssigned` with non-empty `principalId`); deploy fails fast if identity drifts.
13. Treat CLI-owned Function App body wiring as intentional (`image`, app settings, platform CORS, scale): `tofu` does not reconcile these fields because they are set and then contract-verified in deploy CI.

workflow_dispatch reproducibility controls for the async smoke gate:

- `smoke_poll_interval_seconds`
- `smoke_max_attempts`

CMK deploy note (dev and prod):

- Storage Account CMK rollout requires the configured GitHub Actions OIDC deploy principal to hold `Key Vault Crypto Officer` on the vault so OpenTofu can manage the CMK key lifecycle.
- CMK authoring is pinned to that explicit deploy principal; local applies must authenticate as the same principal instead of relying on the caller's personal identity.
- The infra stack assigns that role and waits for RBAC propagation before managing the key to avoid `ForbiddenByRbac` failures during `tofu apply`.

Reference: .github/workflows/deploy.yml and infra/tofu/README.md.

## Access Model

### Auth Model

- Bearer-only is the only supported mode (JWT in `Authorization: Bearer …`).
- Required app settings: `CIAM_AUTHORITY`, `CIAM_TENANT_ID`, `CIAM_API_AUDIENCE`.
- Require the exact delegated `User.Read` API scope in verified token `scp`;
   ID tokens and app-only/roles-only grants are not API credentials. Validate the
   browser's `<apiAudience>/User.Read` grant against the live CIAM exposed scopes
   and consent before relight. No app-only identity/roles rollout is approved.
- API-managed history/review/saved-analysis access requires the run's persisted
   originating org to match the selected auth snapshot and contain the current
   caller as a member. Creators have no membership bypass. Unknown legacy origin
   records are inaccessible through these paths; do not infer/backfill custody
   without an explicitly reviewed data policy. Membership outages fail closed.

Anonymous operational probes:

- `GET /api/health`
- `GET /api/readiness`

`GET /api/orchestrator/{instance_id}` requires a verified delegated API bearer
and current selected-origin membership, with authoritative run lookup before
Durable/telemetry. Missing and denied runs share a non-disclosing `404`; lookup
outages return `503`. Local storage-native fixtures use the separate Durable
management endpoint with local extension keys where authentication is enabled;
they do not exercise customer admission or authorize public endpoint bypasses.

Protected endpoints (function/admin/ARM auth required):

- `POST /admin/host/status`
- `GET /admin/functions`
- Durable runtime admin endpoints under `/runtime/webhooks/durabletask/*`
- ARM `.../host/default/listKeys`

Responder verification path (remote):

1. Check `GET /api/health`.
2. Check `GET /api/readiness`.
3. Inspect `GET /api/orchestrator/{instance_id}` for stage state and artifact paths.
4. Verify artifact blobs exist in output storage.

Do not request or expose host/admin keys in incident channels unless absolutely required for break-glass operations.

## Deploy Smoke Checks

### Emergency Feature Disablement

Set the feature's `kill_switch` for an unconditional disable. An explicit user
override is evaluated before `off`, `blocked` or rollout percentage, so those
statuses alone do not disable an enabled override. Missing/unreadable flag state
fails closed; anonymous users require `allow_anonymous` and cannot use user
overrides. See [the evaluator](../treesight/security/rollout.py) and
[its tests](../tests/test_rollout.py) for the complete evaluation contract.

### Workflow Evidence

**Implemented checks (checked-in wiring, not a successful deployment):**
[deploy.yml](../.github/workflows/deploy.yml) checks host health/readiness and
calls `/api/internal-smoke` on the allowed API-facing hostname. The latter is a
static response check, not a pipeline transaction. The nonproduction
[pipeline smoke](../scripts/pipeline_smoke.py) writes a demo ticket/KML and polls
the keyed Durable management endpoint for `Completed`, printing output counts.
It does not validate artifact existence or a signed-in user journey.

**Proposed release gate (not wired into deploy):**
[e2e_smoke_gate.py](../scripts/e2e_smoke_gate.py) is a separate tool, not invoked
by the inspected deploy workflow. Its capabilities must not be credited to CI
merely because the script exists. The complete authenticated production journey
and artifact gate remains tracked by
[#708](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/708).

**Manual evidence (required before owner acceptance):** Record the target
environment, reviewed commit/image identities, actual authenticated admission,
completion and authorized artifact retrieval, plus failures and rollback limits,
in the [#1013 release ledger](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1013).
Do not substitute local signed-identity tests, synthetic artifacts or a script's
existence for deployed CIAM/business-transaction evidence. This documentation
does not execute those checks, lift `DEPLOY_PAUSED` or authorize a deployment.

**Stage completion is not production readiness.** The roadmap's completed Stage
2E records delivery status, not satisfaction of the outstanding #1013/#708
release gates. The application remains local-only; `host.json` now selects
`azureManaged`, while checked-in host infrastructure still describes Microsoft.Web
Function Apps and does not provision DTS. The approved target is recorded in
[ADR 0008](adr/0008-supported-azure-hosting-and-deployment-ownership.md).

For a failure, preserve the workflow evidence, identify the run, correlate stage
exceptions, and verify referenced blobs and storage access. A health response or
Durable `Completed` alone does not prove complete imagery, valid evidence, tenant
isolation or successful billing. Production promotion requires the applicable
authenticated transaction/artifact proof and owner decision.

## Smoke Tests

### Standard pipeline smoke (deployed environment)

```sh
python scripts/pipeline_smoke.py \
  --storage-account <account> \
  --orch-hostname   <func-hostname> \
  --resource-group  <rg> \
  --orch-app-name   <func-app>
```

Uses `tests/fixtures/sample.kml` by default (`--kml-file` to override).
Asserts `runtimeStatus == Completed` and prints `featureCount` / `aoiCount`.

### Duplicate-named AOI back-to-back smoke (local Azurite stack)

Validates that two consecutive pipeline runs with a KML containing
duplicate feature names both reach a terminal state without silent data
loss or key collisions.  This test guards against the flakiness class
described in issue #872.

Prerequisites:

```sh
make dev-all   # Start Azurite + containerised Functions host + website
```

Run:

```sh
make test-int-live
```

What it checks:

1. First submission of `tests/fixtures/duplicate_names.kml` reaches a terminal state.
2. Second (back-to-back) submission reaches a terminal state.
3. Both runs produce the **same** terminal status — no flakiness between submissions.
4. Both runs must complete successfully and report `aoiCount` equal to the input feature count (2).

The tests are skipped automatically when Azurite or the local Functions host
is not reachable, so they do not affect the standard `make test` suite. The
`make test-int-live` gate converts an all-skipped run into a failure so missing
dependencies cannot appear green.

## Required PR Security Checks

CodeQL and the required Security jobs run on every supported PR, push and
merge-group event, including website-only and action-pin changes. CodeQL's
Python matrix must produce `Analyze Python (python)`, not a skipped
`Analyze Python` job. Semgrep SAST, Dependency Audit, Trivy IaC Scan and
Trivy Filesystem Scan must execute their real scans; path-based success
placeholders are not substitutes.

The required `Pipeline e2e (local gate)` also runs after lint and test for
every supported CI event. Website-only changes do not bypass this gate.

`make test` writes workspace-wide runtime Python coverage to `coverage.xml`,
including `treesight`, HTTP blueprints, operational scripts and root entrypoints.
Namespace discovery includes never-imported runtime modules as uncovered.
Tests, typings, native sources and docs are omitted, as are `.venv`, `.tools`,
packaging artifacts (`build`, `dist`, `.eggs`, `*.egg-info`) and Azure Functions
artifacts (`.python_packages`, `.func`). These explicit `pyproject.toml` exclusions
do not omit runtime Python to improve
the result. The PR `make coverage-check` gate still requires 80% coverage of
changed executable lines, not 80% aggregate coverage. Readiness regressions prove
uncovered changes fail and covered changes pass across each runtime surface.

Missing, skipped or approval-blocked checks are not green. Inspect the
workflow run and approval state, then validate the current PR revision
after resolving the blocker. Do not weaken branch protection or the PR
Watchdog to make an incomplete check set pass. These CI checks do not
replace authenticated runtime evidence or owner approval for deployment.

## Monitor

Primary telemetry:

- Application Insights traces/exceptions
- Durable orchestration status endpoint
- Azure Monitor alerts for failed requests and latency

Expected Canopex application log shape in App Insights traces:

- Single-line JSON for the `treesight`, `blueprints`, and `function_app` logger families
- Stable top-level keys: `timestamp`, `level`, `logger`, `message`
- Optional correlation keys: `correlation_id`, `properties`, `exception`
- Pipeline helper fields appear under `properties`, including values such as `phase`, `step`, `instance_id`, and `blob_name`

Operational checks:

1. Query failed orchestration runs by instance_id.
2. Correlate instance_id with activity logs.
3. Verify artifact presence in output blob container.
4. `/api/orchestrator/{instance_id}` and `/api/analysis/history` now attempt
   telemetry-backed phase recovery when Durable status appears stale
   (especially long-lived `Running/ingestion` states). This requires either
   `LOG_ANALYTICS_WORKSPACE_ID` or `APPINSIGHTS_WORKSPACE_ID` app settings.
   Without those settings, APIs fall back to Durable history + stale-run
   classification only.

In both entrypoints, source ordering places configured logging before config
validation and rate-limiter setup; it does not emit an unconditional startup-success
record. Inspect Functions host/worker diagnostics for config-validation failures,
`logger=function_app` for limiter-setup warnings in either deployed app
(`function_app_orch` when imported directly), and
`logger=treesight.security.rate_limit` for Table-creation warnings.
Absence of warnings is not proof of healthy startup: use readiness checks,
registered-function evidence and an authenticated journey.
Both Function Apps attempt Table-backed rate-limiter setup only when a storage
connection string or account name is configured; without either setting, the
default limiters remain in memory. An exception escaping setup is logged by the
entrypoint, but sequential limiter installation can leave mixed backends.
A Table-creation warning is caught inside the Table-backed limiter and does not
prevent its installation; it does not establish in-memory fallback.
At request time, `logger=treesight.security.rate_limit` warnings containing
`Azure Table error` or `all retries exhausted` and `failing open` mean affected
requests are allowed without throttling, not switched to in-memory enforcement.
Other Table errors can escape without either warning: if `ratelimits` is missing,
inserting a new counter can fail the request. Check Functions worker exception
logs and verify that `ratelimits` exists in the configured storage account.
Function readiness does not establish the active backend or shared cross-instance
enforcement.
The retired demo valet-token replay store and its `DEMO_VALET_TOKEN_*` settings
have been removed. This does not change host/Durable storage or its permissions.

## Troubleshoot Common Failures

### Orchestration never appears

1. Confirm Event Grid subscription exists and is healthy.
2. Confirm uploaded blob is in expected input container and has .kml suffix.
3. Check trigger logs for validation rejection.

### Duplicate Event Grid delivery

API-managed submissions use their submission UUID as the Durable instance ID.
Repeated or concurrent delivery of the same blob event is a no-op when that
instance already exists; it must not create a new generation after completion.
The trigger first creates a hashed write-once marker in `kml-input` with
`overwrite=false`. Only the marker winner calls Durable `start_new`; a failed
start removes its marker so the Event Grid retry can make another attempt.
Check the original instance history and status rather than resubmitting the same
event. A user-requested retry must create a new submission ID and follow normal
admission/quota handling. This ingress guarantee prevents duplicate orchestration
generations; it does not claim exactly-once physical provider execution, stage
idempotency, or billing semantics. Those recovery concerns are tracked separately
in #1506.

### Orchestration failed in activity stage

1. Use /api/orchestrator/{instance_id} for stage/output summary.
2. Review activity-specific exceptions in App Insights.
3. Re-run with corrected input or configuration as needed.

### Worker exit during an AOI pipeline (#1498)

Download activities use three total attempts with a five-second first retry
interval. These retries do not cover a failed invocation of the AOI orchestrator
itself. The parent does not automatically replay entire AOIs: acquisition may
have external side effects or select different scenes on a new execution.

When progressive child fan-in fails, `/api/orchestrator/{instance_id}` retains
`runtimeStatus: Failed` and `customStatus.phase: failed`. Custom status includes
the parent `instance_id`, `failed_child_instance_id` when known (otherwise null),
`completed_aois`, `total_aois`, and
`recovery_action: inspect_failure_then_resubmit`. Counts describe results already
validated by the parent, not the terminal states of every sibling. Raw exceptions
are not copied into custom status; the original exception remains chained in
diagnostics. A killed parent invocation may not execute this handler at all.

1. Retain the input, parent/child IDs, terminal payload, Durable history and host
   logs. Check the failed child and the active activity independently: one worker
   can be running several AOIs.
2. Correlate the child failure with `WorkerProcessExitException` / exit 137 and
   invocation IDs. Durable can persist `Non-Deterministic workflow detected`
   when a killed invocation returns no replay actions, even without a code
   deployment. Do not assume every replay error is a worker exit; retain both
   the host cause and persisted error.
3. Inspect all remaining child states and partial output before resubmission.
   Parent failure does not cancel siblings or delete their artifacts. Partial
   artifacts must not be presented as a complete evidence assessment.
4. Resolve the host/configuration problem or escalate with the captured evidence.
   Once outstanding work is understood, submit the original input as a new run
   through the normal admission path. This is not resumption, an exactly-once
   guarantee, or a promise about duplicate charges.

The local worker-kill gate observes for at most 600 seconds and accepts either
complete verified recovery or a correlated, actionable terminal failure. Timeout
and ambiguous evidence fail the gate. This observation limit is not a production
termination SLA. See `docs/LOCAL_RELIABILITY_AUDIT.md` for measured evidence.

### Provider transient failures

1. Confirm retry/backoff behavior in logs.
2. Wait for retries to complete before manual intervention.
3. Escalate if repeated failure exceeds operational threshold.

### Function App in ImagePullBackOff

1. Check Function App app settings include `DOCKER_REGISTRY_SERVER_URL=ghcr.io`, `DOCKER_REGISTRY_SERVER_USERNAME=<ghcr pull principal>`, and `DOCKER_REGISTRY_SERVER_PASSWORD=<non-empty>`.
2. If password is empty or expired, redeploy via GitHub Actions to re-apply registry credentials.
3. Confirm the `dev` environment secret `GHCR_PULL_TOKEN` is present and valid (`read:packages` scope).
4. Confirm workflow pre-flight passed `GHCR_PULL_TOKEN` contract validation.
5. After recovery, restart Function App and verify `/api/health` returns 200.

### Compute backing Container App unavailable

The `Configure Function App` step resolves the compute `Microsoft.Web/sites`
ARM ID and derives its subscription directly, without relying on another
step's `ARM_SUBSCRIPTION_ID`. Before any compute configuration writes, it
requires an `azurecontainerapps` site with `managedEnvironmentId` and queries
the same-named `Microsoft.App/containerApps` resource in that subscription
and resource group. It checks the returned ID, resource type, and managed
environment before using the returned ID for KEDA GET/PATCH operations.
An unrelated Container App or a Flex Consumption site is not a substitute.

This is a fail-closed check of the existing workflow's expectation, not proof
that Azure exposes a same-named writable resource in that group. Microsoft
documents backing resources for the `Microsoft.Web/sites` hosting model in
[protected managed resource groups](https://learn.microsoft.com/en-us/azure/azure-functions/functions-container-apps-hosting#managed-resource-groups).
The application is currently local-only. The owner approved shipping the #884
guard separately; #1620 owns the supported hosting contract and layered
deployment ownership before shared-cloud re-entry. Do not create an ad-hoc
backing resource or bypass platform protection to make this check pass.

On `Compute backing Container App unavailable`, `mismatch`, or
`Unsupported compute topology`:

1. Capture the workflow annotation and CLI error, including the site ID,
   subscription, resource group, and managed environment. Do not attach
   app settings, credentials, or raw resource configuration.
2. Have the deployment owner verify the Tofu outputs, Azure login target,
   and deploy identity's read/write access. A failed lookup can mean absent
   resources or insufficient permission; it is not proof of deletion.
3. Confirm the hosting topology actually exposes the expected first-class
   Container App in that managed environment. If it does not, resolve the
   provisioning/platform mismatch with the infrastructure owner or Azure
   Support. Do not fabricate an ARM URL, create an ad-hoc replacement, or
   use Flex-only trigger settings as a fallback.
4. Keep deployment paused until the owner approves re-entry. This preflight
   changes no compute configuration on failure, but earlier infrastructure
   steps may already have changed resources. It does not replace rollback
   or readiness evidence for the overall deployment.

This resolution check applies to any environment reaching the compute step;
the existing production freeze and pause guards remain authoritative. Local
regression tests use only mocked Azure CLI responses, not proof of live
resource availability. The required Test job installs `jq` if its published
dev image lacks it, since image-recipe updates publish after merge and Python
dependency synchronization cannot install system packages. Installation or
verification failure blocks the gate; missing `jq` never skips these tests.
KEDA wake-up/cost policy remains #1528, and immutable
promotion/rollback remains #1503/#1327. Issue #884 does not authorize a deploy.

### Function App write blocked by stuck ARM operation

Symptom in deploy logs:

- `Cannot modify this site because another operation is in progress`
- Usually appears during `Configure Function App` or `Configure Orchestrator Function App`

Responder actions:

1. Capture the workflow-emitted activity log table (`Microsoft.Web/sites/write` operation IDs + timestamps).
2. Retry the same write from Azure Portal once (portal path can clear backend lock state).
3. If lock persists for more than 1 hour, open an Azure Support ticket and attach the operation ID/correlation ID.
4. Re-run deploy after lock clears and confirm readiness checks (`/api/health`, `/api/readiness`) pass for both compute + orchestrator hosts.

Rollback/readiness note:

- Rollback image steps also require ARM writes; if the lock is active, rollback cannot proceed until Azure clears the operation.
- Treat the environment as unchanged until deploy resumes and the workflow readiness probes complete successfully.

### Agent PR checks stuck on `action_required` (no CI runs)

Symptom: a Copilot SWE-agent PR shows every workflow (CI, CodeQL, Security,
Require Linked Issue) as `action_required` and never executes, so the PR sits
unvalidated for days.

Cause: GitHub requires manual approval before workflows run on PRs from the
agent actor. Marking the PR ready or editing its body does **not** clear this —
only an approval or a maintainer-authored commit does.

Responder actions:

1. Preferred: open the PR's **Checks** tab and click **Approve and run** (or set
   Settings → Actions → General → "Require approval for" to a less restrictive
   option for the agent if this recurs constantly).
2. Quick unblock from CLI: push a maintainer-authored commit so the
   `synchronize` event runs CI without approval — e.g.
   `git commit --allow-empty -m "ci: re-trigger checks" && git push`.
3. The `/actions/runs/{id}/approve` REST endpoint only works for fork PRs and
   returns 403 for in-repo agent branches — do not rely on it.
4. Also confirm the PR links an issue (`Closes #NNN` in the body); the PR
   Watchdog flags `Linked issue: MISSING` and draft PRs as `READY_TO_PROMOTE`.

## Add New Imagery Provider Adapter

1. Implement ImageryProvider in treesight/providers.
2. Implement search/order/poll/download with typed returns.
3. Register adapter in provider factory.
4. Add unit tests for success and error/retry paths.
5. Validate with integration tests before enabling in env config.

## Rotate Secrets

1. Rotate source secrets in Key Vault.
2. Validate managed identity role assignments still allow read.
3. Restart/redeploy function app if required for refresh.
4. Run /api/readiness and a live smoke upload to verify.

GHCR runtime pull credential:

1. Rotate GitHub PAT used by `GHCR_PULL_TOKEN` (environment `dev`) before expiry.
2. Ensure PAT has at least `read:packages` for `ghcr.io/hardcoreprawn/azure-workflow-for-kml-satellite`.
3. Trigger deploy workflow to push updated credential into Function App app settings.
4. Validate by scaling from zero and confirming no `ImagePullBackOff` events.

## Re-process Failed KML

1. Locate failed instance id and root cause.
2. Correct data/config issue.
3. Re-upload KML with a new blob name.
4. Confirm new orchestration reaches Completed and writes artifacts.

## Tune Processing Thresholds

Adjust via app settings and redeploy:

- AOI_BUFFER_M
- IMAGERY_RESOLUTION_TARGET_M
- IMAGERY_MAX_CLOUD_COVER_PCT
- AOI_MAX_AREA_HA

Validate changes with integration tests and one live sample upload.

## Legacy/Compat Support Matrix

The following paths exist for backward compatibility with older document shapes.
They are **not** intentional long-term features; each one fires a
`LEGACY_COMPAT_HIT` warning log whenever it is actually exercised in production.
Once a path shows zero log hits over a sustained window (suggested: 30 days of
normal traffic), it is safe to open the linked removal issue.

| Path | Location | Why it exists | Safe-to-remove signal | Removal issue |
|------|----------|--------------|----------------------|---------------|
| Per-user `quota` field preservation | `treesight/security/users.py` `_preserve_quota_fields`; `treesight/security/orgs.py` `_set_user_org`, `_clear_user_org` | Accounting migrated from per-user counters to org-level counters in D3 of the domain-model overhaul (#1057). Shim kept to avoid resetting counters on user documents not yet backfilled. | `LEGACY_COMPAT_HIT per_user_quota_preserved` log message shows zero hits for ≥30 days | #1298 |
| `_resolve_legacy_user_org` | `treesight/security/orgs.py:389` | Fallback for user documents created before org-membership normalisation; these carry a bare `org_id` field instead of a full membership record. | `LEGACY_COMPAT_HIT legacy_user_org_resolved` log message shows zero hits for ≥30 days | #1300 |
| `year_a`/`year_b` dual-key support in AOI metrics | `treesight/pipeline/enrichment/aoi_metrics.py` `_worst_change` | Legacy callers emitted season-change entries with `year_a`/`year_b`; current schema uses `year_from`/`year_to`. Both shapes are accepted. | `LEGACY_COMPAT_HIT aoi_metrics_legacy_year_keys` log message shows zero hits for ≥30 days | #1299 |

### Querying the instrumentation signals

Using Application Insights / Azure Monitor:

```kusto
traces
| where message startswith "LEGACY_COMPAT_HIT"
| extend signal = extract(@"LEGACY_COMPAT_HIT (\S+)", 1, message)
| summarize count() by signal, bin(timestamp, 1d)
| order by timestamp desc
```

KML files rejected for a DOCTYPE emit one `KML_DOCTYPE_REJECTED` trace per
rejected ingestion attempt. The event records only the rejection category, not
the KML content, filename, user, or organisation. Use it to assess whether this
input restriction is commonly encountered:

```kusto
traces
| where message contains "KML_DOCTYPE_REJECTED"
| summarize rejected=count() by bin(timestamp, 1d)
| order by timestamp desc
```

`summarize count()` only emits a row for (signal, day) combinations that
actually occurred — it never emits an explicit `count = 0` row. The
safe-to-remove signal is the **absence** of any row for a given `signal`
across the most recent N days (suggested: 30), not a row with count = 0.
