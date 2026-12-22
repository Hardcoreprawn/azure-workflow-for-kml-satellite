# API and Interface Reference

Canonical checked-in interface reference. OpenAPI owns machine-readable HTTP
schemas; this document explains activity and storage semantics. Neither proves
live deployment. Product requirements belong in the PID, not this contract.

The OpenAPI document is the machine-readable contract for customer integrations.
Operational and test-only routes are intentionally excluded; their operational
handling is documented in the runbook. This audience classification does not
assert network isolation.

## Public HTTP Endpoints

### Quick Verification Reference

Retrieve the current Function App base URL from the Azure portal or via
`tofu output -raw function_app_orch_default_hostname` after provisioning.

Production API base URL: `https://{productionHost}/api`

All business endpoints below belong to **admission** (`function_app_orch.py`,
`PIPELINE_ROLE=orchestrator`; local port 7072), with unchanged methods, application
authentication and CORS. Worker (`function_app.py`, `PIPELINE_ROLE=full`; local
port 7071) exposes only `/api/health` and `/api/readiness`, each GET/OPTIONS.
Contract metadata, deep health, internal smoke and browser warm-up remain
admission-only. Event Grid `blob_trigger` also belongs only to admission; its
system key must come from that host. `/admin` and `/runtime/webhooks/*` are separate
platform-managed surfaces, not application HTTP routes removed by this change.
The exact indexed function names/bindings are pinned in
`tests/fixtures/function_role_surface.json` and checked in fresh processes.

| Method | Path | Auth | Expected (unauthed) | Purpose |
| --- | --- | --- | --- | --- |
| GET | /api/health | anonymous | 200 JSON | Liveness probe |
| GET | /api/readiness | anonymous | 200 JSON | Dependency readiness probe |
| GET | /api/contract | anonymous | 200 JSON | OpenAPI/contract metadata |
| GET | /api/catalogue | CIAM bearer | 401 | User analysis catalogue |
| POST | /api/analysis/submit | CIAM bearer | 401 | Accept KML for asynchronous processing (202) |
| POST | /api/timelapse-analysis | CIAM bearer | 401 | Timelapse analysis |
| POST | /api/eudr-assessment | CIAM bearer | 401 | EUDR evidence assessment |
| GET | /api/eudr/billing | CIAM bearer | 401 | EUDR free-pilot status, org quota, and proposed tariff |
| GET | /api/eudr/usage | CIAM bearer | 401 | EUDR usage and non-chargeable shadow estimate |
| GET | /api/monitoring | CIAM bearer | 401 | AOI monitoring |
| GET | /api/billing/status | CIAM bearer | 401 | User billing status |
| POST | /api/billing/checkout | CIAM bearer | 401 | Stripe checkout |
| POST | /api/billing/portal | CIAM bearer | 401 | Stripe portal redirect |
| POST | /api/billing/webhook | Stripe signature | 400 without valid signature | Stripe webhook |
| POST | /api/contact-form | anonymous | — | Contact form |
| GET | /api/orchestrator/{id} | CIAM bearer | 401 | Origin-authorized diagnostics; missing/denied 404 before status or telemetry reads |
| GET | /api/analysis/history | CIAM bearer | 401 | Analysis history (`scope=user` default, `scope=org` for portfolio summary) |
| POST | /api/analysis/notes | CIAM bearer | 401 | Save/delete a parcel note; run-access authorization also required |
| POST | /api/analysis/override | CIAM bearer | 401 | Record/revert a human override; creation reasons require at least 20 characters |
| GET | /api/analysis/{id}/review | CIAM bearer | 401 | Latest `reviews` and append-only `review_history`; run access required |
| POST | /api/analysis/{id}/parcel/{aoi_index}/review | CIAM bearer | 401 | Append a review/revert revision; `override` is a JSON boolean; run access required |
| POST | /api/convert-coordinates | CIAM bearer | 401 | Coordinate conversion |
| GET | /api/export/{id}/{fmt} | CIAM bearer | 401 | Export artifacts |

This table is a quick reference, not an exhaustive route inventory. Protected
routes validate bearer tokens server-side; Functions `AuthLevel.ANONYMOUS` alone
does not describe application authentication. Explicit test-principal configuration
is not a production authentication method.

Protected APIs accept delegated access tokens carrying the exact `User.Read`
permission in the space-delimited `scp` claim, matching the first-party browser's
`<apiAudience>/User.Read` request. Same-audience ID tokens, absent/wrong/malformed
scopes and app-only tokens are rejected. Signature, issuer, audience, time and
identity checks remain mandatory. Service-principal API access is not enabled by
roles alone. Before relight, verify the exposed/consented grant in the live CIAM
registration and obtain a real delegated token; local signed tests do not certify
that live configuration. No new permission or app registration is provisioned here.

Every `require_auth` and `authenticated_http_route` call declares an explicit
organization policy. `required` requires a verified principal and successful
active-org resolution; lookup failures return `503` before handler execution,
and a successful lookup with no membership returns `403`. `optional` performs
the same strict lookup and returns `503` on failure, but lets the handler
process a successful empty membership result. `skip` does not resolve an
active organization. It does not weaken bearer authentication in production.
There is no best-effort lookup mode: a failed store read is never treated as
empty membership.

Email-based identity recovery and invitation acceptance trust only the bearer
claims `email` plus boolean `email_verified: true`. `preferred_username`, `upn`,
and `emails` alone are not verification evidence. The CIAM access-token
configuration must emit the verified email claim for those flows; when it does
not, recovery is skipped and invite acceptance returns `403` rather than
inferring verification from the token signature.

| Policy | Routes | Why |
| --- | --- | --- |
| `required` | `PATCH /api/org`; `POST /api/org/invite`; `GET /api/org/members`; `PATCH`/`DELETE /api/org/members/{member_id}`; `GET /api/org/invites`; `PATCH /api/org/invites/{email}/revoke` | Org administration operates on membership or tenant state. |
| `required` | `POST /api/analysis/submit`; `POST /api/upload/token`; `GET /api/upload/status/{submission_id}`; `GET /api/eudr/usage`; `GET /api/eudr/billing`; `GET /api/eudr/summary-export` | Persisted pipeline, quota reservation, EUDR evidence, and usage are org-owned. EUDR billing is currently a no-charge pilot with local shadow estimates. |
| `required` | `GET /api/orchestrator/{instance_id}`; `GET /api/analysis/history`; `POST /api/analysis/notes`; `POST /api/analysis/override`; `GET /api/analysis/{id}/review`; `POST /api/analysis/{id}/parcel/{aoi_index}/review`; `GET /api/timelapse-data/{instance_id}`; `POST /api/timelapse-analysis-save`; `GET /api/timelapse-analysis-load/{instance_id}`; `GET /api/export/{id}/{fmt}` | Run history, diagnostics, annotations, saved analyses, manifests, and exports require current membership in the selected org before run-backed data access. |
| `required` | `GET /api/billing/status`; `POST /api/billing/emulation`; `GET /api/billing/pool-status` | These responses consume org-scoped run-pool or quota data. User-only Stripe checkout/portal are `skip`. |
| `required` | `POST /api/eudr-assessment` | EUDR screening is org-scoped business use even when the assessment is transient and no evidence is persisted; persistence does not define org scope. |
| `optional` | `GET`/`POST /api/org` | Org discovery and setup must work after successful resolution with no existing membership; outages still return `503`. |
| `optional` | `DELETE /api/user` | GDPR account erasure must proceed for signed-in users with no org; membership lookup outages still return `503` before deletion. |
| `optional` | `POST /api/org/invites/{token}/accept` | A verified invitee can establish membership without already belonging to the target org; lookup outages still return `503`. |
| `skip` | `GET /api/user`; `PATCH /api/user/profile`; `POST /api/timelapse-analysis`; `POST /api/convert-coordinates` | User profile, transient AI analysis, and coordinate conversion do not consume org state. |
| `skip` | `GET`/`POST /api/monitoring`; `GET`/`PATCH`/`DELETE /api/monitoring/{monitor_id}`; all `GET /api/catalogue` routes | Monitors and catalogue entries are user-partitioned, not org-owned. |
| `skip` | `POST /api/billing/checkout`; `POST /api/billing/portal`; `POST /api/billing/interest` | These user subscription/contact flows do not read org data. |

The #1300 telemetry-gated `users.org_id` fallback is considered only after a
successful empty membership query and only for a valid org document with an
absent or empty `members` list. A populated list excluding the caller overrides
a stale pointer; malformed member lists do not qualify. Strict lookup propagates
membership, recovery, and legacy-pointer read failures rather than falling back.

Direct `check_auth` callers must choose `org_policy` explicitly and always
receive `(claims, user_id, active_org)`. Persisted run routes use `required`,
so a successful empty membership lookup returns `403` before run-not-found or
data-access handling; an organization lookup outage returns `503`, and token
validation failures remain `401`. Run-level denial preserves each route's
existing `403`/`404` disclosure behavior. User-scoped monitoring and catalogue
routes use `skip` because their reads and writes are partitioned by `user_id`.
Durable-bound routes keep auth in their handler-to-guard call path so Azure can
resolve the Durable client binding against the route handler signature before
the handler authorizes access.

`REQUIRE_AUTH=false` permits anonymous access only on `skip` routes; `required`
and `optional` routes still require a verified bearer token in local development.
The browser upload flow calls `GET /api/org` before requesting an upload token.
When that successful lookup returns `{ "org": null }`, it creates the caller's
one-person workspace through `POST /api/org`; lookup failures never trigger
workspace creation. Invite acceptance records the verified bearer email before
the existing invitation-token/email match, and returns `503` if profile
persistence is unavailable.

Diagnostics require verified bearer identity, authoritative stored origin and
current selected-org membership before Durable or telemetry reads. Anonymous
requests return `401`; missing/denied/unknown-origin runs return the same `404`;
membership/run-store outages return `503`. Health/readiness remain probes.
Internal storage-native local fixtures poll the Durable management interface
separately, using local extension keys in headers where auth is enabled; this is
not a customer API or a diagnostics bypass. Public operator polls require a
delegated bearer.

A submission `202` means the authoritative run record was persisted to Cosmos and
the ticket and KML were accepted into blob storage, not that Durable execution
has started. If Cosmos cannot persist the run record or a prior upload ticket
cannot be verified, the endpoint returns `503` before publishing ticket or KML
blobs. Event Grid admits accepted runs
asynchronously; an initial diagnostics `404` can precede admission. The response
uses `instance_id`, while diagnostics uses `instanceId`, `customStatus`, and
camelCase output fields.

A timed-out Cosmos write is accepted only when readback confirms every submitted
record field; a pre-existing record with the same ID and owner is insufficient.
Malformed KML values return `400` through normal reservation cleanup. Rejected
new submissions release admission; partial direct publication must confirm ticket
revocation before refund, and uncertain revocation retains the reservation.
After a history or blob
publication failure, marking history `failed` is best-effort and logged if it
cannot be verified. A continuing storage outage can leave an uncertain record
requiring reconciliation; it does not authorize publishing the submission.

Analysis history and EUDR usage/export queries return `503` when the authoritative
Cosmos history store is unavailable or the query fails. An empty `200` history
means the query completed successfully and found no runs.
Run records and tickets preserve the authenticated reservation's originating
`org_id`. History (`scope=user` and `scope=org`), parcel reviews/notes and saved
analysis require the same selected org and current caller membership. Use the
existing `org_id` query selector to choose an authorized workspace. An explicit
selector that does not resolve to an authorized org returns `403` on
`POST /api/org`; omit the selector when creating a new org. Creator identity
grants no bypass after leaving an org; unknown-origin records are excluded/denied.
Origin filtering occurs before pagination, output and statistics.

Parcel notes and reviewer assessments are persisted on the run record and loaded
with its evidence manifest. The evidence UI retains the draft and shows a visible
retryable error when saving or reverting fails and retains newer editor drafts.
A failed request does not locally replace the displayed saved review, but a lost
response or server-side failure can leave a save or reversion outcome
unconfirmed. Reload the analysis to check the saved state before retrying.
Delayed save responses are associated with the original run and parcel, not
whichever parcel or reopened editor is currently selected.
The evidence UI serializes reviewer saves and reversions so overlapping responses
cannot replace a newer assessment with stale state.
The separate `/api/eudr-assessment` action performs on-demand screening only:
its result is explicitly marked **not saved** and is lost on reload. It neither
replaces the saved pipeline determination nor the human reviewer assessment.
Screening evidence is not legal certification or an operator compliance conclusion.

Absent/mismatched membership returns `403`; membership storage failures return
`503`. Same-ID ticket reuse also verifies stored origin, never rebinds it to the
caller's current default org, and preserves reviews. Export/timelapse manifest
reads apply the same stored-origin membership guard before Durable or blob access.
Creators have no bypass after removal; current org peers can retrieve evidence
even after the creator leaves. Missing/denied/unknown-origin runs return the same
`404`, invalid/anonymous identity `401`, and membership/run-store outage `503`.
Durable inputs and artifact paths do not grant permission. Diagnostics protection
is tracked separately in #1527; this manifest boundary does not make it anonymous-safe.
Upload-token records remain `Pending` until KML is submitted; a retryable follow-up
failure preserves the ticket's quota reservation for a same-ID retry.
Upload-token history is persisted before creating its ticket or SAS URL. A SAS
failure revokes any partially written ticket before refunding quota; if revocation
cannot be confirmed, the reservation is retained and the failure is logged for
reconciliation. A rejected token-history write also attempts to mark any committed
record `failed` after refund, without creating a ticket; this compensation remains
best-effort if storage is unavailable. Same-ID fallbacks verify and reuse existing authoritative history
without replacing metadata or reviews. Missing, failed or canceled history cannot
authorize a fallback publication.

## Trigger and Orchestrator Entry Points

### Polygon Geometry

Feature/AOI claims and per-AOI enrichment entries carry `geometry` as
`{"parts": [{"outer": [[lon, lat], ...], "inners": [[[lon, lat], ...], ...]}],
"crs": "EPSG:4326"}`. Rings are closed and validated; `inners` defaults to
empty. Multiple parts belong to the same AOI and retain their own holes.
The [enrichment contract](ENRICHMENT_AOI_MODEL.md#polygon-model) owns topology
and analytical semantics. Flat `exterior_coords`, `interior_coords` and per-AOI
`coords` are not alternative geometry formats.

Durable orchestration messages carry AOI claim references and bounded summaries,
not `per_aoi_geometries`. Enrichment activities resolve geometry from Blob
claims, and oversized activity results remain claim-checked until finalization.
A bbox cannot replace missing source geometry. This is a direct pre-live schema
change: regenerate local claims/manifests and restart in-flight local
orchestrations rather than mixing old and new activity payloads.

Monitoring creation requires `aoi_geometry.geometry` in this same canonical form,
alongside `aoi_geometry.centroid`. Scheduled enrichment receives the complete
polygon, not just the centroid. Invalid geometry returns `400`.

### Completion Semantics

Durable `runtimeStatus: Completed` means orchestration code returned, not that all
requested evidence is complete. Consumers must also inspect pipeline output
status. `completed` requires nonempty AOI work, distinct metadata records for every
AOI and concrete serverless output identities: distinct nonempty raw/clipped
paths, one post-process source per raw download, and no raw/clipped path overlap.
Successful imagery/transfer records must match reported counts, and serverless
post-processing must be complete. A valid search with no imagery is
`partial_imagery`; available metadata remains accessible, but no complete imagery
evidence is claimed. Batch successes are counted separately; the summary
does not independently read Batch artifacts. Missing or unsuccessful evidence
produces `partial_imagery`. Malformed, missing, duplicate, or unexpected progressive
child results fail aggregation instead of contributing zero. Original child
exceptions remain chained. This does not certify imagery quality, enrichment
completeness, or EUDR compliance.

Progressive child results now include the original `aoi_ref` (`ref`, `key`) for
expected-set reconciliation. Namespace timestamps use recorded orchestration time
so replay retains the namespace. Drain in-flight runs before deploying these
internal pre-live contract/replay changes; old child results lack the reference.
No auth, quota, billing, or public request shape is changed.

### Progressive Failure Semantics

If progressive child fan-in fails, the parent re-raises the original failure
(preserving the cause chain) without automatically replaying the AOI. The existing
`customStatus` object records `phase: failed`, `step: aoi_pipeline`, the parent
`instance_id`, `failed_child_instance_id` (null if a thrown failure cannot be
attributed), `completed_aois`, `total_aois`, and
`recovery_action: inspect_failure_then_resubmit`. Completed counts are only the
results validated by the parent, not a claim that remaining children stopped.
`runtimeStatus: Failed` is authoritative; partial outputs are not complete evidence.

When ingestion rejects a KML DOCTYPE, `customStatus` includes
`phase: ingestion`, `step: input_rejected`,
`failure_code: unsupported_kml_doctype`, and a safe `user_message` explaining
how to re-export the file. The message does not include uploaded XML or parser
details.
Raw failure details remain in diagnostics, not the added custom-status fields.
Consumers should inspect the correlated failure and outstanding child work before
submitting a new run. A killed parent invocation may bypass this application
handler; do not require custom status for every possible failure. No request,
auth, quota, or billing contract changes. See the worker-exit runbook section.

- Event Grid trigger: `blob_trigger` (blueprints/pipeline/blob_trigger.py)
- Main orchestrator: `treesight_orchestrator` (blueprints/pipeline/orchestrator.py)

### Event Delivery Identity

For API-managed `analysis/{submission_id}.kml|kmz` blobs, the submission UUID is
the Durable instance identity. A redelivered Event Grid notification reuses the
existing instance and does not start a second execution generation, including
after completion. Concurrent deliveries resolve to the instance admitted first.
Admission is guarded by a write-once Blob Storage marker created with
`overwrite=false`; the marker winner is the only delivery allowed to call
`start_new`. If start fails before Durable admission, that delivery removes its
own marker so Event Grid can retry. A marker conflict is a duplicate, not a new
attempt.
An explicit user retry must create a new submission ID; it is not represented by
redelivering the original blob event. Storage-native uploads without a submission
UUID continue to use their Event Grid event ID and do not receive this API-managed
deduplication contract.

## Activity Functions and Contracts

Durable activities are defined in [activities.py](../blueprints/pipeline/activities.py).
All receive dictionary payloads. This inventory includes retained entrypoints;
registration does not imply every activity is used by the main pipeline. Exact
optional fields live in the implementation and
[payload builders](../blueprints/pipeline/_payloads.py).

| Activity | Input Contract | Output Contract |
| --- | --- | --- |
| `parse_kml` | BlobEvent fields | Feature dictionaries or per-feature refs `{feature_refs, count}` |
| `prepare_aoi` | Inline `feature` or `feature_ref`, `instance_id`, `aoi_index`, optional `buffer_m` | AOI claim ref plus compact routing/telemetry fields |
| `load_aoi_claim` | `aoi_ref` or `ref` | AOI dictionary |
| `store_pipeline_summary_detail` | `instance_id`, artifact-path `field`, nonnegative `chunk_index`, nonempty bounded path strings, output container and run metadata prefix | `{field, container, ref, count}` for a run-owned path-inventory chunk |
| `write_metadata` | AOI/claim, source, processing ID, timestamp, output container | Metadata and archive paths |
| `acquire_imagery` | AOI/claim, provider and filters | Acquisition outcome |
| `acquire_composite` | AOI/claim, filters, temporal count | Acquisition outcomes |
| `check_order_status` | `order_id`, provider and source identity | Single-shot state and `is_terminal` |
| `download_imagery` | Outcome, source asset, AOI bounds, output namespace | Download result and stored blob path |
| `post_process_imagery` | Download result, AOI/claim, output namespace, flags | Post-process result and output path |
| `run_enrichment` | Coordinates, per-AOI coordinates, dates, output namespace | Combined enrichment result |
| `enrich_data_sources` | Coordinates, dates, cadence, EUDR mode | Weather/event/dataset results |
| `enrich_imagery` | Coordinates, dates, output namespace | Imagery/NDVI/change results |
| `enrich_single_aoi` | `aoi_entry`, `aoi_index`, dates, output namespace | Per-AOI enrichment result |
| `enrich_finalize` | Data-source, imagery and per-AOI results, output namespace | Merged manifest result |
| `submit_batch_fulfilment` | Outcome, asset URL, output namespace | Batch job/task tracking dictionary |
| `poll_batch_fulfilment` | `job_id`, `task_id` | Batch task state |
| `complete_billing` | `user_id`, `instance_id` | `{completed: true}` (retained ledger activity) |
| `fail_billing` | `user_id`, `instance_id`, optional reason | `{refunded: true}` (retained ledger activity) |
| `finalize_run_completed` | `org_id`, `instance_id` | Org accounting finalization result |
| `finalize_run_failed` | `org_id`, `instance_id` | Org accounting refund/finalization result |
| `write_pipeline_stats` | Run identity, counts, timing, enrichment | `{written: true}` or reason for not writing |

Acquisition waiting uses Durable timers in
[_phase_acquisition.py](../blueprints/pipeline/_phase_acquisition.py), not a
blocking `poll_order` activity. Batch registration is not proof of an installed
SDK, provisioned pool, working worker command or verified artifact.

## ImageryProvider Contract

Base interface: treesight/providers/base.py

Required methods:

- search(aoi, filters) -> list[SearchResult]
- order(scene_id) -> str
- poll(order_id) -> OrderStatus
- download(order_id) -> BlobReference

Failure model:

- ProviderError (base)
- ProviderAuthError
- ProviderSearchError
- ProviderOrderError
- ProviderDownloadError

Acquisition/fulfilment activities use the provider, not replayed orchestration code.
A provider `BlobReference` is not proof of a stored artifact: Planetary Computer
returns adapter metadata; fulfilment transfers bytes and records the actual
destination separately from `adapter_blob_path`.

## Metadata JSON Schema

Canonical model: treesight/models/aoi.py

Formal schema file:

- docs/schemas/aoi-metadata-v2.schema.json

## Blob Path Conventions

Path owners are [ingestion](../treesight/pipeline/ingestion.py),
[fulfilment](../treesight/pipeline/fulfilment.py), and
[enrichment](../treesight/pipeline/enrichment/runner.py), not the storage transport.

- API input: `analysis/{submission_id}.kml` and `.tickets/{submission_id}.json`.
- Source archive: `kml/{source_stem}/{timestamp}/{source_file}`.
- AOI metadata: `metadata/{source_stem}/{timestamp}/{safe_feature}.json`.
- Download: `imagery/{raw|detail}/{project}/{timestamp}/{safe_feature}/{scene_id}.tif`.
- Post-process: corresponding `clipped` or `framed` output paths.

Feature sanitization replaces spaces/slashes and retains case; do not infer a
global lowercase-slug policy. An archive path can be returned when source bytes
were unavailable and no archive was written. Validate actual artifacts rather
than treating a constructed path as evidence. Per-AOI enrichment paths include
AOI identity; consumers should follow manifests rather than reconstructing paths.
