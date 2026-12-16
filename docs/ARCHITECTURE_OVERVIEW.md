# Architecture Overview

Canonical technical responsibility map, reviewed 2026-09-16. Describes checked-in
behavior and explicitly approved targets; it does not certify a live deployment.

## Document Authority

| Concern | Authority |
| --- | --- |
| Service boundaries and architectural decisions | This document and [ADRs](adr) |
| Entities, identity, ownership and persistence | [Data model](DATA_MODEL.md) |
| HTTP shapes, methods and authentication | [OpenAPI](openapi.yaml), explained by [API reference](API_INTERFACE_REFERENCE.md) |
| Activity and blob contracts | [API reference](API_INTERFACE_REFERENCE.md) |
| AOI metadata and enrichment formats | [Schemas](schemas), [enrichment contract](ENRICHMENT_AOI_MODEL.md) |
| Setup, verification, deployment and recovery | [Operations runbook](OPERATIONS_RUNBOOK.md) |
| Direction and planned delivery | [Roadmap](ROADMAP.md) and linked issues |

The [PID](PID.md) records product requirements, not shipped behavior. Persona
research and archived reviews are context, not runtime contracts. Superseded
system/topology/rollout documents redirect here rather than duplicate definitions.
Change the owning contract and its regression tests together. Architecture changes
require an explicit decision; neither a code change nor an old proposal approves itself.

## Approved Target

Owner decisions, 2026-09-16:

- Retain the Azure-integrated engine. A cloud-independent pipeline or repository
  split is not a goal; pure geospatial transforms remain useful within it.
- A lightweight API/admission service accepts requests and buffers work durably.
  Independent workers execute processing. Workers retain operational probes, not
  the full user API. Role-owned HTTP registration implements this boundary (#1526);
  deployed network isolation still requires separate release evidence.
- Prefer scale-to-zero where wake-up latency is acceptable. If admission must stay
  warm, keep it low-cost; expensive workers should sleep when idle. Cost should
  follow usage. Containers and VM/Batch capacity are workload-dependent options.
- Require authenticated, origin-authorized run diagnostics before leaving local
  development. The boundary is implemented; deployed CIAM/settings and authenticated
  smoke evidence still need verification (#1527).

No latency SLO, warm-instance budget, WASM hosting choice or KEDA configuration was
approved by this audit. Select these from measured admission/wake-up behavior,
queue safety, idle cost and representative workloads, not diagram assumptions.
The bounded measurement brief is #1528; it does not authorize cloud spend or
select a hosting implementation.

[ADR 0008](adr/0008-supported-azure-hosting-and-deployment-ownership.md) records
the 2026-10-28 owner selection of native Container Apps Functions with Durable
Task Scheduler and sleeping heavy workers. DTS Consumption is approved as the
DEV design only, not for production or as cloud-spend authorization. The offline
bootstrap/state-and-identity slice #1625 merged in #1626. The application now
selects `azureManaged` in `host.json`; checked-in host infrastructure still
describes Microsoft.Web Function Apps and does not provision DTS. API/bundle/region
verification, production SKU, budget and deployed wake-up evidence remain gates.
No deployment freeze is lifted.

Owner decision, 2026-12-16:
[ADR 0009](adr/0009-unified-bounded-kml-ingestion.md) defines one authenticated,
bounded KML/KMZ ingestion pipeline for small submissions and eventual large
portfolios. The target replaces browser-direct SAS uploads with application
admission, private staging, bounded validation, whole-file acceptance and bounded
execution using existing Blob/Cosmos/Durable responsibilities. Larger workloads
change worker capacity and batching, not geometry, ownership or accounting
semantics. This is accepted direction, not implemented streaming or demonstrated
portfolio capacity. #1726 links the delivery slices; #1683 retains viable
deny-default Storage caller access after the host migration. #1719 supplies the
offline ACL/activation baseline, not connectivity proof. No cloud activation,
larger launch limits or separate large-customer processing path is approved.

The owner also accepted governance-owned application namespaces/vaults and scoped
foundation authority (#1628), followed by the bounded Blob/CMK/audit core (#1627).
Foundation manages the application key, without vault control-plane writes;
governance owns vault lifecycle and access grants.
Neither slice is implemented or authorized to create Azure resources yet.

## Current Runtime

```mermaid
flowchart TD
    Browser[Browser and MSAL] --> API[API-facing Function App: orchestrator role]
    Browser -->|SAS upload| Blob[Blob Storage]
    API -->|ticket and direct submission| Blob
    Blob --> EventGrid[Event Grid]
    EventGrid -->|blob_trigger| API
    API -->|Durable start/query| Hub[Durable task hub]
    Hub --> Compute[Compute: orchestration and activity execution]
    Compute --> Blob
    API --> Cosmos[Cosmos DB for NoSQL]
    Compute --> Cosmos
    Compute --> Providers[Imagery and enrichment providers]
    Compute -. oversized AOI routing; execution proof pending .-> Batch[Azure Batch]
```

The name `orchestrator` refers to the API-facing app, not where Durable
orchestration functions currently execute. With `PIPELINE_ROLE=orchestrator`,
[pipeline registration](../blueprints/pipeline/__init__.py) omits activities and
both orchestration listeners. `PIPELINE_ROLE=full` loads them on compute.
[Role-owned registration](../function_registration.py) exposes only
`GET, OPTIONS /api/health` and `/api/readiness` on compute. Admission owns every
business HTTP endpoint, warm-up, contract, deep health, internal smoke, Durable
client and Event Grid ingress. Compute owns both unchanged orchestration listeners,
all activity bindings and the monitoring scheduler; it has no Event Grid binding.
Unknown or contradictory entrypoint/`PIPELINE_ROLE` settings fail indexing.
There is no combined local role. The shared Durable task hub, storage and queued
activity names/payloads are unchanged.

Browsers use the API-facing hostname from `/api-config.json`, obtained operationally
with `tofu output -raw function_app_orch_default_hostname`. SWA serves static files;
CIAM/MSAL supplies bearer tokens verified by protected backend routes. Current
diagnostics enforce bearer identity and originating-org access before status/telemetry.
Registration, intended browser ingress
and actual network access are different facts: compute isolation must be verified.
Python route isolation does not remove Functions-managed `/admin` or
`/runtime/webhooks/*` surfaces. Local indexing/HTTP evidence does not establish
Azure ingress isolation, deployed key/identity wiring or production singleton
execution; those retain their separate release gates.

Cosmos stores application records; Blob Storage holds uploaded source, claims,
manifests and raster artifacts. Durable owns execution history and work queues.
Cosmos is not a substitute queue and should not duplicate Durable execution state
as a second coordinator. See the data model for authoritative records, partition
keys, fallbacks and single-document transaction limits. Serverless request-based
billing does not eliminate storage charges or prove total idle cost is zero.

Current KML ingestion downloads the whole source, decompresses KMZ into memory,
validates a full XML tree and tries Fiona/GDAL before an lxml fallback. The
activity checks the feature limit after parsing. Configured byte/feature/archive
limits are not proof of bounded-memory streaming, polygon-complexity limits or
large-portfolio capacity. The current-runtime diagram above intentionally retains
the SAS path until its tested replacement ships; the accepted replacement is in
ADR 0009, not a second supported production pipeline.

## Pipeline and Verification

Submission `202` means authoritative Cosmos history plus ticket/source persistence,
not Durable admission. Unavailable history or unverifiable persistence returns
`503` before publication; an empty history success is not a storage-outage fallback.
On partial publication failure, confirmed ticket revocation precedes quota refund;
uncertain revocation retains the reservation. Cross-service failed-history/refund
compensation is best-effort and can require reconciliation during an outage.
Event Grid starts API-managed runs using submission identity and an admission marker. Metadata
is written during ingestion. Single-AOI acquisition/fulfilment runs directly;
multi-AOI work fans out into `aoi_pipeline` children before enrichment and fan-in.

Source geometry has one canonical immutable representation: a non-empty tuple
of polygon parts, each containing one `outer` ring and zero or more `inners`.
One polygon-bearing KML Placemark remains one Feature/AOI even when it has
multiple parts. Holes subtract from geodesic area and contribute boundary length;
parts, holes and islands survive claim-check and Durable JSON boundaries.
Large feature and AOI geometry remains in Blob claim-checks through ingestion,
AOI preparation and enrichment; Durable messages carry references and compact
routing metadata rather than full geometry.
Pipeline phase rows are validated to compute the final status but are not
copied into the Durable completion output. Only the established metadata, raw
imagery and clipped imagery path lists are returned. Large lists are stored as
bounded path-only JSON under the run's `kml-output/metadata/` artifact prefix;
status/history shaping resolves those references before returning the existing
artifact contract.
See the [polygon contract](ENRICHMENT_AOI_MODEL.md#polygon-model).

NDVI uses pixel-centre inclusion in the raster CRS, intersected with spectral
and cloud validity. Holes and gaps are NaN in analytical GeoTIFFs, not merely
hidden in the viewer. Missing geometry/observations yield unavailable evidence;
unmasked tile statistics cannot replace plot statistics. Change comparisons
require identical projected-metre grids; geographic or misaligned grids yield
unavailable comparisons rather than incorrect hectare metrics.
Bounding-box imagery post-processing remains a display/acquisition concern,
not proof of analytical polygon clipping or legal compliance.

| Responsibility | Owning implementation | Focused tests |
| --- | --- | --- |
| Submission and admission | [submission](../blueprints/pipeline/submission.py), [blob trigger](../blueprints/pipeline/blob_trigger.py) | [submission endpoints](../tests/test_analysis_submission_endpoints.py) |
| Parse, geometry, metadata and claims | [ingestion phase](../blueprints/pipeline/_phase_ingestion.py) | [ingestion tests](../tests/test_ingestion.py) |
| Acquisition and Durable waiting | [acquisition phase](../blueprints/pipeline/_phase_acquisition.py) | [acquisition tests](../tests/test_acquisition.py), [phase tests](../tests/test_orchestrator_phases_extra_coverage.py) |
| Download/post-processing and Batch routing | [fulfilment phase](../blueprints/pipeline/_phase_fulfilment.py) | [fulfilment tests](../tests/test_fulfilment.py) |
| Per-AOI evidence and manifest | [enrichment phase](../blueprints/pipeline/_phase_enrichment.py) | [enrichment tests](../tests/test_enrichment_runner.py), [schema tests](../tests/test_records.py) |
| Result identity and honest completion | [orchestrator](../blueprints/pipeline/orchestrator.py), [aggregation](../blueprints/pipeline/_aggregation.py) | [success guards](../tests/test_pipeline_success_guards.py) |
| Host roles | [registration](../function_registration.py) | [split tests](../tests/test_orchestrator_split.py) |
| Documentation contracts | [API reference](API_INTERFACE_REFERENCE.md) | [drift tests](../tests/test_docs_route_drift.py) |

Acquisition calls single-shot `check_order_status` activities and waits using
Durable timers. Activity retry is not whole-AOI replay. Failed child aggregation
preserves cause/status; parent failure does not imply siblings stopped. Output
`completed` and Durable `Completed` are different contracts; neither certifies
scientific validity, complete enrichment or legal compliance.

The Batch path is not accepted capacity: the advertised module command exits
successfully without executing fulfilment (#1522). Registration and a task exit
status do not prove a working CLI, provisioned pool or real artifacts. Verification must
exercise the worker command and artifact identities. Local synthetic pipeline
tests, live-provider science checks, browser workflows and scale experiments
answer different questions; the runbook owns the command/evidence matrix.

## Repository Ownership and Retention

| Surface | Purpose and disposition |
| --- | --- |
| `treesight/`, `blueprints/`, root entrypoints | Application and Azure-integrated processing; keep, review module responsibilities locally |
| `rust/`, `typings/` | Native kernels, dependency type boundaries; keep source/locks/stubs, ignore build output |
| `website/` | Static product and shared JS; retained conservation surface is not current growth scope |
| `tests/` | Behavior/configuration tests and fixtures; retain until consumer and redundancy checks justify removal |
| `scripts/`, `.github/`, `infra/`, Dockerfiles | Build/verify/operate; standalone scripts require callers or documented operator use |
| `docs/` | Owning contracts, requirements and decision history; avoid additional overlapping overviews |

No source/fixture is approved for deletion solely because no Python import was
found. Account for Function bindings, CLI calls, browser assets, native calls and
workflow references. Existing local user changes and untracked logging configuration
are not audit-generated rubbish.

Rebuildable caches: `.pytest_cache`, `.ruff_cache`, coverage and `rust/target`.
Reinstallable tools/environments: `.venv`, `.tools`, OpenTofu provider cache.
Preserve secrets, state, storage volumes and diagnostic evidence pending explicit
review. `make clean` deletes project data/models; it is not cache cleanup. Do not
use global Docker pruning. Historical docs remain evidence, not live policy;
duplicate current-state descriptions should be replaced with owning references.
