# Canopex

Canopex processes KML/KMZ parcel boundaries into satellite imagery and supporting
geospatial evidence. The current product focus is EUDR due-diligence support;
satellite screening and AI narratives are not legal compliance certificates.
See the [roadmap](docs/ROADMAP.md) for direction and delivery status.

## Canonical Documentation

| Question | Owning reference |
| --- | --- |
| Repository structure and processing | [Architecture overview](docs/ARCHITECTURE_OVERVIEW.md) |
| API, activity and storage contracts | [API reference](docs/API_INTERFACE_REFERENCE.md), [OpenAPI](docs/openapi.yaml) |
| Run, verify, deploy and recover | [Operations runbook](docs/OPERATIONS_RUNBOOK.md) |
| Data ownership and evidence schemas | [Data model](docs/DATA_MODEL.md), [enrichment model](docs/ENRICHMENT_AOI_MODEL.md) |
| Direction and audience | [Roadmap](docs/ROADMAP.md), [persona research](docs/PERSONA_DEEP_DIVE.md) |
| Product requirements | [PID](docs/PID.md) |
| Scientific interpretation | [EUDR methodology](website/docs/eudr-methodology.html) |
| Isolated persistent Blob boundary (not activated) | [Foundation root and offline gates](infra/tofu/foundation/README.md) |
| Bounded Copilot reviews and agent definitions | [Standalone engineering council](engineering_council/README.md) |

The architecture, API reference and runbook describe checked-in behavior, not proof
of live deployment. Requirements and design specifications are not a shipped-feature
inventory. Dated material under [docs/archive](docs/archive) is historical context,
not current operating guidance. Reconcile implementation/documentation discrepancies;
do not silently treat either as an approved architecture change.

## Processing Overview

```text
Browser -> API-facing Function App -> Blob upload -> Event Grid
                                  -> Durable start/query
Durable task hub -> compute Function App
                -> ingest -> acquire -> fulfil -> enrich -> evidence artifacts
```

The API-facing app is named `orchestrator`, but compute currently executes both
Durable orchestration functions and activities. Admission owns business HTTP and
Event Grid ingress; compute exposes only health/readiness application probes.
Acquisition uses single-shot `check_order_status` activities and Durable timers,
not blocking `poll_order` sleeps. Accounting is organisation-owned, not a per-user
quota pool.

The checked-in host infrastructure still describes Microsoft.Web Function Apps,
while `host.json` selects the `azureManaged` Azure Managed Durable Task Scheduler
provider. The application remains local-only: local emulator evidence does not
prove cloud provisioning, connectivity, wake-up behavior or production readiness.
[ADR 0008](docs/adr/0008-supported-azure-hosting-and-deployment-ownership.md)
records the approved native Container Apps Functions + DTS direction, with
sleeping heavy workers and DTS Consumption for eventual DEV only. This is not
deployed proof or a zero-idle-cost claim.

Authentication uses MSAL.js and Entra External ID (CIAM) bearer JWTs. SWA serves
static files, not trusted authentication headers. Diagnostics enforce bearer
identity and originating-organisation access before Durable/telemetry reads.
Local tests do not prove deployed CIAM configuration or Azure network isolation.

## Development

Use the repository's VS Code devcontainer with Docker and Compose available.
Python 3.12 is the container/CI runtime; declarations live in
[pyproject.toml](pyproject.toml) and [uv.lock](uv.lock).

Opening the devcontainer starts only the editor, not the application stack.
Unit tests need no app containers. Before the first in-editor `make dev-all`,
run `make dev-build` from a host terminal. This is required because the relay
image uses a host-only build context that the editor cannot build; Docker
reuses cached layers, and no services are started. Start only storage with
`make dev-up`, or the full app on demand:

```bash
make dev-all
make test-fast TESTS="tests/test_docs_route_drift.py"
make check
```

The local website is `http://localhost:4280`; its development proxy targets
admission (`orch`) at `http://localhost:7072`. Compute at
`http://localhost:7071` exposes only health/readiness application probes.
For host/container differences, lifecycle hooks,
credentials, rebuilds and shutdown, use the [runbook](docs/OPERATIONS_RUNBOOK.md).
Starting the stack does not establish an authenticated browser session.
`make dev-all` waits for health, then leaves services running in the background;
`make dev-down` stops them. `make dev-rebuild` in the editor rebuilds the app
services but cannot rebuild the host-context relay. When dependency or root
configuration changes affect the relay, run `make dev-rebuild` from a host
terminal; use host-side `make dev-build` to warm images without starting services.

`make test-fast` accepts paths/node IDs only, not pytest flags. `make check` runs
lint, format, types, unit tests, JavaScript tests and changed-lines coverage. It
does not replace integration or pipeline acceptance:

| Command | Evidence |
| --- | --- |
| `make test` | Non-integration Python suite; coverage currently measures only `treesight` |
| `make test-js` | Executable JavaScript correctness tests |
| `make test-int` | Required Azurite integration tier |
| `make test-int-live` | Opt-in running-stack integration tier |
| `make test-int-stripe` | Opt-in external Stripe test-mode tier |
| `make test-pipeline-local` | Disposable two-host admission-to-worker synthetic pipeline gate |
| `make blueprint-parity-check` | Fail-closed exact application route/method role matrix, not parity |
| `make verify-local` | Running-stack role surface and storage-native integration verification (not auth proof) |
| `make verify-local-api` | Separate verified-identity/ownership/artifact journey; recreates local services, never use on a shared stack |

The [CI workflow](.github/workflows/ci.yml) is the executable CI definition.
Do not infer CI coverage from local target names: JavaScript CI wiring and expanded
Python coverage measurement remain tracked by #1525 and #1524. OpenAPI inventory
and payload coverage remain incomplete (#1530). Run `uv sync --all-extras` in a
writable project environment before interpreting full-gate dependency failures.

## Repository Retention

Keep runtime source, dependency locks, infrastructure, type stubs, test fixtures,
verification tools and decision records with identifiable consumers. Generated
coverage, caches, build output and local secrets are excluded by [.gitignore](.gitignore).
Unreferenced source is a review candidate, not proof of dead code: Function bindings,
CLI entrypoints and native extension calls may not appear as Python imports.
The architecture overview records ownership and cleanup boundaries.

## Contributing

Work from a linked issue, add regression tests before runtime changes, run
`make check`, and follow the [PR template](.github/pull_request_template.md).
Required CI and owner review remain mandatory; local success does not certify a
deployment. Do not bypass failing gates or discard unrelated working-tree changes.

## Licence

[MIT](LICENSE)
