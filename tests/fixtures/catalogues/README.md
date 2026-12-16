# Fixture Catalogues

The local E2E runner consumes a versioned JSON catalogue, not a case list in
Python. `representative.json` profiles 11 positive KML/KMZ cases, including
multi-AOI, many-ordinary-parcel, multipart, holes and a high-vertex input.
Fixture files stay outside the runner; another directory or checked-out fixture
repository can provide its own catalogue.

```bash
uv run python scripts/e2e_local.py --scenario representative \
  --manifest /path/to/fixture-library/catalogue.json \
  --users 5 --dry-run-matrix
uv run python scripts/e2e_local.py --scenario representative \
  --manifest /path/to/fixture-library/catalogue.json \
  --execution parallel --concurrency 3
```

Execution requires initialized disposable Azurite storage and Functions Core
Tools. The runner owns the Functions host, not storage startup or cleanup.

## Format

```json
{
  "schemaVersion": 2,
  "cases": [
    {
      "caseId": "geometry-001",
      "inputPath": "../single_polygon.kml",
      "container": "kml-input",
      "profile": "normal",
      "expectedStatus": "Succeeded"
    }
  ]
}
```

- `profile` is one of `normal`, `multi-aoi`, `many-ordinary-parcel`,
  `high-vertex`, `multipart`, or `with-holes`; schema version 2 requires it.
- Paths resolve relative to the catalogue, not the shell working directory.
- Entries run in catalogue order in serial mode. Parallel results are saved in
  catalogue order even when completion order differs.
- The representative matrix assigns `synthetic-user-NNN` round-robin in
  catalogue order. This is deterministic workload metadata only; it does not
  create identities, authenticate requests, or prove owner isolation.
- IDs must be unique and stable. KML and KMZ may have the same stem but need
  different case IDs. Files must exist before the host starts.
- Unknown fields, duplicate IDs, empty catalogues, and unsupported versions or
  expected outcomes are rejected before execution.
- Use trigger-compatible input containers such as `kml-input`. Initialize shared
  containers before parallel execution. Before starting the host, the loader uses
  the trigger's validator to require the `-input` suffix and a nonempty KML/KMZ
  file no larger than `MAX_KML_FILE_SIZE_BYTES` (inclusive). This loader check
  covers metadata only; profiling uses the existing pipeline parser separately.
  Different files with the same basename cannot share an input container: the
  loader rejects these collisions because the current uploader uses that basename
  as the blob key. Repeats of the same resolved file remain valid.
- Dry-run matrix output includes raw bytes, decompressed KML bytes, polygon
  Placemark/AOI count, polygon-part count, hole count, unique vertex count
  (excluding ring-closing coordinates), fixture profile and synthetic owner.
  Metrics use existing `parse_kml_from_blob` and `prepare_aois` pipeline
  functions; dry-run does not start Functions or exercise admission, Durable
  execution, or upload.
- `Succeeded` currently means terminal `Completed`, at least one completed
  download, and nonempty raw imagery paths. It does not assert every AOI succeeded,
  numerical accuracy, or user isolation.
- This initial schema supports positive cases only. Negative cases require
  explicit stage/error assertions in #1455; an arbitrary failure or timeout must
  never count as a successful rejection test.

The local execution path remains the checked-in pipeline; this matrix does not
implement or claim bounded/streaming ingestion or portfolio-scale capacity.
The target design is #1726 and
[ADR 0009](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/blob/main/docs/adr/0009-unified-bounded-kml-ingestion.md),
recorded in [PR #1733](https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/pull/1733).
Fixture counts are not throughput or capacity evidence.

## Local Scale Exercises

`scale-50.json` and `scale-200.json` opt into the existing 50- and 200-polygon
fixtures as single-case execution options. The representative dry-run includes
these fixtures for local parsing/counts; executing them still needs an explicit
local enterprise ticket because the free-tier AOI limit rejects them. Against
disposable Azurite, in the same container/network namespace used by the harness:

```bash
PYTHONPATH=scripts:. uv run python -c \
  'from corpus_runner import _upload_ticket; _upload_ticket("medium_50.kml", "kml-input", user_id="offline-capacity-exercise")'
uv run python scripts/e2e_local.py --scenario representative \
  --manifest tests/fixtures/catalogues/scale-50.json \
  --orchestration-timeout-seconds 600
```

For 200 AOIs, replace `medium_50.kml` with `monster_200.kml` in the ticket command
and select `scale-200.json`. This direct trigger/ticket path tests internal
workload handling, not authenticated submission, production tier admission,
tenant isolation, or EUDR compliance. Do not use it against shared/cloud storage.

Historical 2026-09-10 measurements (the earlier three-case catalogue):

| Workload | Elapsed (excluding host startup) | AOIs | Downloads / raw paths |
| --- | ---: | ---: | ---: |
| Three smoke cases, serial | 9.64 s | 2 per case | 14 / 14 per case |
| Three smoke cases, parallel (3) | 6.84 s | 2 per case | 14 / 14 per case |
| One 50-AOI case | 42.67 s | 50 | 350 / 350 |
| One 200-AOI case | 236.08 s | 200 | 1400 / 1400 |

These isolated Docker runs used a pre-cached Functions extension bundle and no
external network access. The serial and parallel comparison used fresh storage
for each run. Scale runs used the same local Azurite after the parallel run;
these are single observations,
not controlled throughput benchmarks. Counts were checked separately from the
runner's success-only oracle, and host logs had no SDK DNS/retry markers.
The synthetic provider emits small rasters; remote mosaic/NDVI and weather
evidence are intentionally unavailable. These results do not measure full-size
imagery, sustained capacity, CPU/memory ceilings, or scientific accuracy.

## Growth Plan

The representative catalogue is a local positive-input matrix, not a capacity
benchmark. Grow the fixture library through issues #1455 (large AOIs and
explicit negative contracts) and #1456 (evaluation reports). Reuse existing
fixtures and corpus baselines rather than duplicating geometry in Python.
Wave selection, coverage metadata, expected AOI counts, and scientific baseline
comparisons belong in those follow-up slices. A filename or successful upload
alone is not an acceptance oracle.
