# Canopex Data Model

Canonical domain and persistence reference, reviewed 2026-09-16 against checked-in
code. Intended ownership and current persistence are distinguished below. This
document does not approve a schema migration or certify live infrastructure.

## Domain and Identity

An organisation is the run ownership and pooled-accounting boundary. Users
submit runs that process one or more AOIs derived from KML/KMZ features. Runs
produce imagery and enrichment evidence; catalogue records support querying that
evidence. Monitors and alerts support repeated observation. Subscription data and
effective entitlements feed organisation accounting; this document does not
replace the billing implementation with a new pricing policy.

```mermaid
erDiagram
    ORGANISATION ||--o{ MEMBERSHIP : contains
    USER ||--o{ MEMBERSHIP : participates
    ORGANISATION ||--o{ RUN : owns
    USER ||--o{ RUN : submits
    RUN ||--o{ AOI : processes
    AOI }o--|| FEATURE : derives_from
    AOI ||--o{ IMAGERY : acquires
    RUN ||--o| ENRICHMENT_MANIFEST : produces
    RUN ||--o{ CATALOGUE_ENTRY : indexes
    ORGANISATION ||--o{ INVITE : issues
    USER ||--o| SUBSCRIPTION : holds_record
```

The diagram expresses domain relationships, not physical foreign keys. A failed
run may have no manifest; a constructed artifact path does not prove the blob exists.

API-managed run records persist immutable originating `org_id` matching their
ticket and quota reservation. `user_id` attributes the creator and remains the
physical partition key; it does not grant permanent access. History, parcel
review and saved-analysis access require current membership in the selected
originating organisation, including for the creator. Missing legacy origin is
denied/excluded, never inferred from creator names, default orgs or co-membership.
No automatic backfill or partition-key migration is performed by this contract.

| Entity | Identity and authoritative implementation |
| --- | --- |
| User | CIAM `tid:oid`, not email; [user records](../treesight/models/records.py) and [users](../treesight/security/users.py) |
| Organisation | `org_id`; embedded members and `usage`; [org service](../treesight/security/orgs.py) |
| Membership | Member identity/role on the org plus current singular `org_id`/`org_role` on the user; explicit removals also record an org-scoped hash in the private `_revoked_member_hashes`; not a general M:N join |
| Invite | Separate `orgs` document: `invite:{org_id}:{normalized_email}`, `doc_type=invite`; JWT is a field, not the ID |
| Subscription | User-scoped subscription record; effective entitlement resolution in [billing](../treesight/security/billing.py) |
| Reservation | Org usage entry keyed by `instance_id`, with parcel count and member identity; [accounting](../treesight/billing/accounting.py) |
| Run | API-generated submission ID reused as Durable instance ID and run document ID; [submission](../blueprints/pipeline/submission.py), [history](../blueprints/pipeline/history.py) |
| Feature/AOI | Parsed feature identity and processed geometry; [Feature](../treesight/models/feature.py), [AOI](../treesight/models/aoi.py) |
| Imagery outcome | Search/order/download/post-process identity and state; [imagery](../treesight/models/imagery.py), [outcomes](../treesight/models/outcomes.py) |
| Enrichment manifest | `enrichment-manifest/v2` envelope with indexed per-AOI evidence; [enrichment contract](ENRICHMENT_AOI_MODEL.md) |
| Catalogue entry | Current ID `{run_id}:{aoi_name_slug}`; [model](../treesight/catalogue/models.py), [repository](../treesight/catalogue/repository.py) |

Catalogue names are normalized/truncated for IDs. Distinct display names can
produce the same slug and therefore the same upsert target. Do not treat the
current ID scheme as a proven unique per-AOI key; correction is tracked by #1523.

## Storage Responsibilities

| Store | Authority | Not responsible for |
| --- | --- | --- |
| Cosmos DB for NoSQL | Application records, org accounting, subscriptions, queryable catalogue and feature controls | Raster/source bytes, waking workers, replacing Durable execution history |
| Azure Blob Storage | Uploaded source, tickets, claim-check payloads, manifests and large evidence artifacts | Cross-record transactions or ownership authorization by path alone |
| Durable task hub | Orchestration execution/history, queued work and timers | Product entitlement truth or complete scientific evidence |
| Stripe | Fixed-price user subscription/payment state for the separate Pro product | Atomic commits with Cosmos and Blob Storage; EUDR has no provider state during its free pilot |

During the EUDR free pilot, org `usage` is authoritative for quota and completed
parcel counts. EUDR billing status reports the monthly org quota separately from
the proposed tariff's included parcels; projected overage is a shadow estimate
only and cannot create a payment or invoice. A future billing integration must
consume these local usage facts through a narrow adapter without owning quota or
entitlement decisions.

Cosmos already exists; no additional database is required to make these contracts
clear. [The transport](../treesight/storage/cosmos.py) uses managed identity unless
`COSMOS_KEY` is configured for the emulator path. `cosmos_available()` checks
whether an endpoint is configured, not connectivity or health. Deployment and
secret-policy verification remain operational checks.

### Provisioned Cosmos Containers

[OpenTofu](../infra/tofu/main.tf) and the
[local initializer](../scripts/cosmos_init/01-create-containers.csh) define these
containers under `COSMOS_DATABASE_NAME`:

| Container | Partition key | Document ID |
| --- | --- | --- |
| `users` | `/user_id` | `user_id` |
| `subscriptions` | `/user_id` | `user_id` or `{user_id}:emulation` |
| `runs` | `/user_id` | API-managed `submission_id` / `instance_id` |
| `catalogue` | `/user_id` | `{run_id}:{aoi_name_slug}` |
| `monitors` | `/user_id` | Generated monitor ID |
| `orgs` | `/org_id` | `org_id` or invite ID |
| `feature_flags` | `/feature_name` | `feature_name` |
| `feature_flag_overrides` | `/user_id` | `user_id` |

Runtime also attempts best-effort `pipeline_stats` writes. That container is not
in the inspected provisioning inventory; do not assume telemetry persistence is
available because the writer returns without raising. Provisioning parity is
tracked by #1529.

Partition keys describe persistence/query routing, not the complete authorization
policy. Some run access is already shared with org members. A future org-partition
migration must preserve access, query behavior, historical records and accounting.

`_revoked_member_hashes` is an optional private array on org documents. Member
removal adds a SHA-256 hash scoped to that org, never the raw CIAM user ID, so
verified-email identity healing cannot silently restore the removed identity.
The hash is a retained pseudonymous security marker, not anonymized data.
Deliberate `add_member` clears only the same identity's hash. Older org
documents without the field behave as an empty array; no backfill is required.

Personal workspaces use the stable `personal-{user-hash}` ID for the first
generation. If the creator later leaves that workspace, it remains owned by
its remaining members and a subsequent personal workspace uses the next
`-gN` generation. Private `_personal_org_key` and
`_personal_org_generation` fields allow atomic retries to identify those
generations; they are not returned by the public org API.

### Query and Failure Behavior

- Cosmos queries without an explicit partition key enable cross-partition queries.
  Query cost and tenant filtering must be reviewed at each caller.
- Run-history writers and readers require authoritative Cosmos records, with
  no blob fallback. Failed writes or history queries return `503`; an empty
  successful result means the query found no records (#1531).
- User history constrains both creator and originating org; portfolio history
  constrains the originating org independently of current creator membership.
  These predicates precede SQL ordering/pagination and response statistics.
  Membership lookup failures are explicit errors, not empty successful history.
- API-managed publication requires verified history persistence. Partial ticket
  writes must be revoked before refund; uncertain revocation retains the quota
  reservation. Failed-history and refund writes are best-effort across services,
  so a continuing outage can require explicit reconciliation.
- Catalogue persistence has no equivalent blob fallback. Subscription absence
  may select free defaults; storage failures are not interchangeable with absence.
- Invite-token expiration does not delete the invite document. Token validity,
  Cosmos TTL, artifact retention and account erasure are separate controls.
- Pydantic extra-field handling is model-specific. Do not assume every document
  accepts unknown fields or that permissive loading constitutes a migration plan.

## Accounting and Transactions

Organisation `usage` is the pooled-accounting record. Reservations and finalization
are keyed by instance identity. Fields such as `runs_reserved`, `runs_completed`
`eudr_runs_completed` and `runs_refunded` account for parcel quantities; one
orchestration may contain multiple parcels. `eudr_runs_completed` is only the
EUDR shadow-pricing counter for the current quota period; it does not authorize
or collect a charge.

Accounting uses an ETag-conditional replacement of one org document, with bounded
conflict retries. It does not atomically commit the run record, catalogue, blob
artifacts and an external billing event. The EUDR pilot emits no external billing
event. A future billing adapter must use instance-keyed idempotency and explicit
reconciliation because provider delivery cannot be atomic with the org record. See
[accounting tests](../tests/test_billing_accounting.py) for supported failure paths.

`UserRecord` no longer declares the old per-user quota counter. Legacy stored
fields and a compatibility path remain tracked by #1298; org-pooled accounting
landed under #814/#1057. Retained fields are not another approved quota authority.

## Blob and Evidence Contracts

The [API reference](API_INTERFACE_REFERENCE.md#blob-path-conventions) owns the
physical path conventions. There is no universal `analysis/{instance_id}/`
output directory: ingestion, fulfilment and enrichment use their own namespaces.
Follow emitted result/manifest references instead of reconstructing paths.

AOI metadata uses [aoi-metadata-v2.schema.json](schemas/aoi-metadata-v2.schema.json).
Current enrichment writes use
[enrichment-manifest-v2.schema.json](schemas/enrichment-manifest-v2.schema.json)
and [EnrichmentManifestV2](../treesight/models/enrichment_manifest.py), not the
older permissive record class as the canonical producer contract.

Geospatial coordinates and display centers have different representations:
geometry coordinates are longitude/latitude arrays, while center objects use
named `lat`/`lon` properties. Dates, source scene IDs, AOI identity, processing
parameters and human review revisions must remain traceable through evidence.
Missing source coverage and null metrics are not evidence of no deforestation.

## Remaining Design Decisions and Verification

- M:N user/org membership and org-partitioned storage are previous intended
  directions, not implemented general contracts. Confirm scope before migration;
  do not invent active-org selection or allowance sharing across multiple orgs.
- Catalogue collision prevention, telemetry provisioning and history fallback
  visibility are correctness gaps, not requests for another database.
- Open nested evidence blocks remain deliberately flexible; schema changes need
  producer/consumer tests, not another parallel model document.
- Diagnostics must authenticate and authorize run access before leaving local
  development, per the owner decision in the architecture overview.

Focused checks: [records/schema tests](../tests/test_records.py),
[catalogue tests](../tests/test_catalogue.py),
[accounting tests](../tests/test_billing_accounting.py),
[submission/history tests](../tests/test_analysis_submission_endpoints.py).
These are not proof of cross-system atomicity or live Cosmos provisioning.
