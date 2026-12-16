# ADR 0009: One Authenticated, Bounded KML Ingestion Pipeline

## Status

Accepted direction, 2026-12-16, following explicit owner approval.
Implementation and measured capacity remain outstanding. This decision does not
authorize Azure provisioning, spending, deployment, or removal of activation guards.

## Context

The primary persona is an ESG/EUDR operator submitting production-plot boundaries
and reviewing traceable assessment results without GIS expertise. A small file
and an eventual large supplier portfolio need the same interpretation of geometry,
ownership, accounting, evidence, and failure.

Current ingestion is not streaming. Browser uploads can use a create/write Blob
SAS, and the API also supports direct submission. Ingestion downloads the complete
source, decompresses KMZ into memory, validates a complete XML tree, and tries
Fiona/GDAL before an lxml fallback. The activity checks the feature limit after
parsing. Current constants specify 10 MiB uploaded input, 500 features, and KMZ
entry-count, declared expansion and compression-ratio limits. These are configured
bounds, not measured capacity or a whole-pipeline bounded-memory guarantee.

One polygon-bearing KML Placemark is one Feature/AOI; it can contain multiple
polygon parts and holes. Feature count alone therefore does not bound geometry
complexity. The existing polygon contract and organisation-scoped accounting must
not be redefined incidentally by ingestion changes.

Storage authorization and network reachability are separate controls. A SAS does
not bypass deny-default Storage ACLs, and CORS is not authorization. #1719 supplied
an offline deny-default baseline and cloud activation guards, not viable browser,
runtime, operator, or service connectivity. #1683 retains that remaining work.

## Decision

### One journey, independent of customer or workload size

All supported KML/KMZ submissions converge on one processing contract:

```text
Authenticated admission -> private staging -> bounded validation
    -> accepted manifest -> bounded execution -> reconciled results
```

KML/KMZ decoding is an input-format boundary, not a second analysis pipeline.
Do not introduce a large-file, enterprise-customer, demo, or alternate-parser path
that changes validation, geometry, accounting, or evidence semantics. Select the
canonical parser implementation against the supported corpus; this ADR does not
claim that either current parser already meets the contract.

Worker CPU/memory, batch size, and bounded concurrency may change with measured
capacity. They must not change logical parcel identities or assessment results.
One pipeline does not require one HTTP request, one worker, or one orchestration
message containing the entire portfolio.

### Authenticated access to private source files

- Replace browser-direct Storage SAS uploads with authenticated application
  admission. Return application upload/run identifiers, not browser upload SAS.
- Check organisation ownership and existing admission/quota controls before
  accepting work; enforce actual bytes, not just a filename, MIME type or declared
  Content-Length. Verify host/proxy request buffering and ingress limits rather
  than claiming end-to-end streaming from an application iterator alone.
- Generate storage names server-side. Bind every staged source to its owner and
  an immutable source identity, using the supported version/ETag conditional-read
  mechanism and a digest. Reject source changes; do not validate one revision and
  process another.
- Keep staged/rejected files inaccessible to analysis and ordinary downloads.
  Authenticated downloads enforce ownership and serve raw input as an attachment,
  not active browser content. KML descriptions are untrusted text, not trusted HTML.
- Use managed identity for cloud application access. A separately owner-approved,
  supported and affordable network route must make admission/worker access viable
  while denying unapproved callers. Neither managed identity, a proxy endpoint,
  nor the current AzureServices bypass proves that route.

This decision selects neither private networking expenditure nor fabricated
allowlists. Required operational and service callers also need explicit treatment.

### Bounded validation before whole-file acceptance

- Enforce compressed/uploaded bytes and actual decompressed bytes while reading.
  For KMZ, select the supported KML member deterministically; do not extract
  arbitrary paths, trust archive metadata alone, or retrieve linked resources.
- Reject DTD/entity declarations and external resources. Bound XML nesting,
  metadata/text length, coordinate tokens, features, polygon parts, holes,
  per-geometry vertices, total vertices, elapsed work and worker memory.
- Parse incrementally and release consumed structures. XML event parsing alone
  is insufficient if one coordinates element or token can allocate without bound.
  Use bounded coordinate decoding or reject over-budget elements safely.
- Validate finite coordinates, supported tuple forms and geometry/topology under
  the existing polygon contract. Reject unsupported/invalid inputs explicitly.
  Do not silently drop, truncate, repair or simplify submitted boundaries.
- Keep syntax/safety checks, geometry validity and account entitlement checks
  distinct, but within the same lifecycle. Derive counts server-side; do not
  reinterpret a polygon part as a separately billable parcel.

Temporary validated chunks may be written privately, but publish the accepted
manifest only after the whole source passes. A malformed final parcel must leave
no accepted manifest and start no imagery acquisition or expensive assessment.
Staging/validation still consume bounded resources; "no expensive analysis" is not
a claim of zero cost.

### Existing persistence and coordination boundaries

Blob stores source bytes, bounded geometry chunks, claims and result artifacts.
Existing Cosmos records own application identity, ownership and user-visible
status. Durable coordinates execution. Do not introduce Tables, a second queue
coordinator, or a portfolio-sized object in orchestration history.

The accepted manifest identifies the source digest/revision, canonical parcel
identities and geometry chunks, validation/configuration version, and counts.
Publish completion atomically only at a supported individual storage boundary;
there is no assumed transaction across Blob, Cosmos, Durable, providers and billing.
Use idempotent handoff and explicit reconciliation for interrupted publication.
Uncertain publication must not produce a success response or unsafe quota refund.

Execution reads bounded chunks and limits outstanding work. Checkpoint committed
logical results so retries/restarts do not skip parcels, duplicate results or
double-count usage. Provider side effects and billing retain their own supported
idempotency/reconciliation requirements; exactly-once physical execution is not
assumed. #1506 owns the broader recovery contract, and #867 owns per-org fairness
and capacity admission rather than a separate enterprise execution pipeline.

Staging cleanup, rejected-input expiry, accepted-source retention and evidence
retention are separate policies. Choose and test their values explicitly. Preserve
the evidence and lineage required for reproducibility; Durable history retention
does not determine evidence retention or establish legal compliance.

## Delivery and Verification

Use the linked issue briefs for executable slices rather than one platform rewrite:

1. #1683 owns authenticated upload and viable Storage caller access after the
   native-host prerequisite #1714, which follows DTS migration #1713.
2. #1728 owns bounded canonical parsing; #1729 owns whole-file acceptance and
   idempotent publication after #1728 and #1683; #1730 owns bounded execution
   after #1729. Reuse #1506 for stage recovery and #867 for organisation
   capacity/fairness. These are future implementation briefs, not reviewed Ready
   work or evidence that the target has shipped.
3. Extend the existing mixed-workload matrix #1454 and representative proof #1452.
   #868 owns asynchronous return/resume UX. #1528 retains separately authorized
   cloud wake-up, queue and cost measurement; it does not block budget-free parser
   benchmarks or authorize a cloud experiment.

For each implementation slice, start with a failing focused test and run
`make check` before handoff. Include adversarial archive/XML/coordinate inputs,
multi-part/hole geometry preservation, cross-org denial, changed-source rejection,
late validation failure, duplicate execution and interrupted publication.

Measure peak memory, execution time, byte/geometry counts and outstanding work on
fixed representative profiles. Exercise many ordinary parcels separately from one
high-complexity geometry. Prove equivalent logical outcomes across batch sizes and
worker configurations, and reconcile every accepted parcel/result identity.
Mocked limit checks are not a measured resource bound. Cloud allow/deny and audit
delivery require separately authorized live evidence before promotion.

Keep launch limits explicit and within the measured profile. Larger portfolios
are an eventual capability of the same architecture, not a current guarantee.
Reject over-budget input clearly until expanded limits have evidence.

## Consequences and Non-goals

This removes size-specific processing forks and makes provenance, resource use
and failure boundaries reviewable. The application-mediated upload adds an API
data-transfer hop and requires careful ingress/buffering limits; bounded parsing
and recoverable publication need explicit implementation and failure tests.

No larger supported file/parcel limit, production capacity/SLO, new hosting SKU,
Azure Batch/Container Apps Jobs rollout, paid network, or legal-retention promise
is approved here. The current unproven Batch command (#1522) is not accepted
capacity. Infrastructure optimisation remains separately gated. Historical
document inventory/archive work stays in #1711.
