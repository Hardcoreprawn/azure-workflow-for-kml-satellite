"""Full local verification gate — every surface and integration point, one command.

Prerequisite: `make dev-all` running (azurite, cosmos, func, orch, web,
event-grid-relay, ollama).

Checks, in order:
1. Service health   — every compose service is up and its own healthcheck passes.
2. Role matrix      — compute exposes probes only; admission owns business HTTP.
   Delegates to validate_blueprint_parity.py with fail-closed controls.
3. Storage (Azurite) — blob container list/create round-trip.
4. Cosmos            — billing/status (Cosmos-backed) responds on admission.
5. Full pipeline     — upload -> blob trigger -> orchestration -> Completed,
   submitted through admission, executed by the separate compute worker.
6. Website           — static site serves and its /api/* proxy reaches admission.
7. Event Grid relay  — the dev_event_grid_relay.py container is running
   (liveness only; the pipeline check above exercises the same code path
   deterministically rather than depending on the relay's own poll timing).
9. Ollama            — best-effort; failure here is a WARNING, not a FAILURE,
   since a GPU/pulled model is not required for the rest of the app to work.

Only compute registers Durable orchestration/activity listeners. Both hosts
share the Durable task hub and storage; admission owns clients and Event Grid.

Usage:
    make dev-all
    uv run python scripts/verify_local_stack.py
    VERIFY_BEARER_TOKEN=... VERIFY_WRONG_USER_BEARER_TOKEN=... \\
        VERIFY_WRONG_ORG_BEARER_TOKEN=... uv run python scripts/verify_local_stack.py --api-only

The API-only journey accepts only bearer tokens verified by the local API's
configured CIAM issuer. It proves the local runtime and selected provider path;
it does not prove deployed CIAM configuration, cloud identity, or production
provider behavior. Keep token values in the environment, never in command args.
Export acceptance parses at most LOCAL_AUDIT_MAX_ARTIFACT_BYTES per download
and correlates producer contents with fresh submitted parcel names and the PDF
report reference. This checks readable evidence, not scientific or legal validity.
"""

from __future__ import annotations

import argparse
import csv
import io
import math
import os
import subprocess
import sys
import uuid
import zlib
from collections import Counter
from email.message import Message
from pathlib import Path
from typing import get_args

import httpx
from _azurite import AZURITE_CONN_STR
from application_contract import decode
from azure.storage.blob import BlobServiceClient
from dev_event_grid_relay import _fetch_eventgrid_key
from e2e_local import assert_pipeline_succeeded, poll_orchestration
from e2e_smoke_gate import (
    bearer_headers as _bearer_headers,
)
from e2e_smoke_gate import (
    collect_artifact_paths as _collect_artifact_paths,
)
from e2e_smoke_gate import (
    mint_upload_token,
    poll_orchestrator,
    verify_completed_output_shape,
)
from e2e_smoke_gate import (
    upload_kml as _upload_api_kml,
)
from real_acquisition_runner import _validate_csv
from simulate_upload import DEFAULT_CONTAINER, fire_event_grid, upload_kml
from validate_blueprint_parity import validate_hosts

from treesight.constants import LOCAL_AUDIT_MAX_ARTIFACT_BYTES
from treesight.exports.csv import _EUDR_CSV_FIELDS
from treesight.models.geometry import PolygonGeometry
from treesight.parsers import validate_kml_bytes
from treesight.pipeline.enrichment.determination import ScreeningOutcome

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KML = REPO_ROOT / "tests" / "fixtures" / "sample.kml"

# Overridable via env var for non-default setups (e.g. running this script
# itself from inside a container on the compose network) — same pattern as
# scripts/_azurite.py's AZURITE_BLOB_HOST.
COMPUTE_BASE = os.environ.get("VERIFY_COMPUTE_BASE", "http://localhost:7071")
ORCH_BASE = os.environ.get("VERIFY_ORCH_BASE", "http://localhost:7072")
WEB_BASE = os.environ.get("VERIFY_WEB_BASE", "http://localhost:4280")
OLLAMA_BASE = os.environ.get("VERIFY_OLLAMA_BASE", "http://localhost:11434")

# docker-compose's func/orch set IMAGERY_PROVIDER=planetary_computer with no
# CANOPEX_TEST_MODE -- this hits the REAL Planetary Computer STAC API and
# downloads real imagery, which is much slower and less predictable than the
# synthetic-stub gates (e2e_local.py, corpus_runner.py) use. Matches the
# generous timeout scripts/real_acquisition_runner.py already uses for the
# same reason.
PIPELINE_TIMEOUT_SECONDS = float(os.environ.get("VERIFY_PIPELINE_TIMEOUT_S", "600"))

_REQUIRED_CONTAINERS = ("azurite", "cosmos", "func", "orch", "web")
_LIVENESS_ONLY_CONTAINERS = ("event-grid-relay",)

EXPORT_FORMATS = ("eudr-pdf", "eudr-geojson", "eudr-csv")

# (name, passed) — printed as a final summary table; WARN entries never fail the gate.
Result = tuple[str, bool]


def _print_result(name: str, ok: bool, *, warn_only: bool = False) -> None:
    if ok:
        print(f"  PASS  {name}")
    elif warn_only:
        print(f"  WARN  {name}")
    else:
        print(f"  FAIL  {name}")


def check_container_running(name: str) -> bool:
    """True if *name* is Up and, when it defines a Docker HEALTHCHECK,
    reports healthy — a merely "running" container can still be mid-startup
    or explicitly unhealthy, which a bare Status check would miss."""
    try:
        selection = subprocess.run(
            [
                "docker",
                "ps",
                "--quiet",
                "--filter",
                f"label=com.docker.compose.project={os.environ.get('COMPOSE_PROJECT_NAME', 'canopex-dev')}",
                "--filter",
                f"label=com.docker.compose.service={name}",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        containers = selection.stdout.split()
        if selection.returncode != 0 or len(containers) != 1:
            return False
        out = subprocess.run(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}",
                containers[0],
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return False
    if out.returncode != 0:
        return False
    status, _, health = out.stdout.strip().partition("|")
    # No HEALTHCHECK defined (health == "") -> running is all we can check.
    return status == "running" and health in ("", "healthy")


def check_service_health() -> list[Result]:
    print("\n[1/9] Service health")
    results: list[Result] = []
    for name in _REQUIRED_CONTAINERS:
        ok = check_container_running(name)
        _print_result(name, ok)
        results.append((f"container:{name}", ok))
    for name in _LIVENESS_ONLY_CONTAINERS:
        ok = check_container_running(name)
        _print_result(f"{name} (liveness only)", ok, warn_only=True)
        results.append((f"container:{name}", True))  # never blocks the gate
    return results


def check_parity() -> list[Result]:
    print("\n[2/9] Fail-closed worker/admission route matrix")
    with httpx.Client() as client:
        ok = validate_hosts(client, COMPUTE_BASE, ORCH_BASE)
    return [("role-matrix", ok)]


def check_storage() -> list[Result]:
    print("\n[3/9] Storage (Azurite)")
    try:
        client = BlobServiceClient.from_connection_string(AZURITE_CONN_STR)
        container = client.get_container_client(DEFAULT_CONTAINER)
        if not container.exists():
            container.create_container()
        list(container.list_blobs(results_per_page=1))
        ok = True
    except Exception as exc:  # report any storage failure, not just specific types
        print(f"  ... Azurite blob round-trip failed: {exc}")
        ok = False
    _print_result(f"blob round-trip ({DEFAULT_CONTAINER})", ok)
    return [("storage:blob", ok)]


def check_cosmos() -> list[Result]:
    print("\n[4/9] Cosmos (via user profile)")
    results: list[Result] = []
    with httpx.Client() as client:
        for label, base in (("orchestrator", ORCH_BASE),):
            try:
                resp = client.get(f"{base}/api/user", timeout=10.0)
                payload = decode(resp.content)
                ok = (resp.status_code == 200 and isinstance(payload, dict)) or (
                    resp.status_code == 404 and payload == {"error": "User not found"}
                )
            except (httpx.TransportError, ValueError) as exc:
                print(f"  ... {label} user profile read failed: {exc}")
                ok = False
            _print_result(f"user profile via {label}", ok)
            results.append((f"cosmos:{label}", ok))
    return results


def _all_eventgrid_keys() -> list[str]:
    """Return only the configured admission host's Event Grid key."""
    client = BlobServiceClient.from_connection_string(AZURITE_CONN_STR)
    key = _fetch_eventgrid_key(client)
    return [key] if key else []


def _run_pipeline(host_label: str, base: str) -> tuple[bool, str | None]:
    """Upload the sample fixture through *base* and poll to a terminal state.

    Returns (succeeded, instance_id) — instance_id is None if the upload/fire
    step itself failed before an orchestration could even start.
    """
    try:
        blob_name, blob_url, content_length = upload_kml(DEFAULT_KML, DEFAULT_CONTAINER)
    except Exception as exc:  # any failure here is a real gate failure
        print(f"  ... {host_label} upload failed: {exc}")
        return False, None

    instance_id: str | None = None
    last_error: Exception | None = None
    # Core Tools can disable host-key auth; containers use the admission key.
    for function_key in (None, *_all_eventgrid_keys()):
        try:
            instance_id = fire_event_grid(
                blob_url, blob_name, content_length, DEFAULT_CONTAINER, func_base=base, function_key=function_key
            )
            last_error = None
            break
        except RuntimeError as exc:
            last_error = exc
            continue

    if last_error is not None or instance_id is None:
        print(f"  ... {host_label} upload/fire failed: {last_error}")
        return False, None

    try:
        status_payload = poll_orchestration(instance_id, timeout=PIPELINE_TIMEOUT_SECONDS, base=base)
        assert_pipeline_succeeded(status_payload)
        return True, instance_id
    except (TimeoutError, AssertionError) as exc:
        print(f"  ... {host_label} pipeline did not complete: {exc}")
        return False, instance_id


def check_pipeline() -> tuple[list[Result], str | None]:
    print("\n[5/9] Full pipeline (upload -> blob trigger -> orchestration -> Completed)")
    results: list[Result] = []
    last_instance_id: str | None = None
    for host_label, base in (("orchestrator", ORCH_BASE),):
        ok, instance_id = _run_pipeline(host_label, base)
        _print_result(f"pipeline via {host_label}", ok)
        results.append((f"pipeline:{host_label}", ok))
        if ok:
            last_instance_id = instance_id
    return results, last_instance_id


def check_exports(
    instance_id: str | None,
    *,
    token: str | None = None,
    api_base: str = ORCH_BASE,
    parcel_names: tuple[str, ...] = (),
) -> list[Result]:
    print("\n[6/9] EUDR artifact downloads")
    if not instance_id:
        for fmt in EXPORT_FORMATS:
            _print_result(f"{fmt} (missing owned run)", False)
        return [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]

    if not token or not token.strip():
        print("  ... authenticated export check requires VERIFY_BEARER_TOKEN")
        for fmt in EXPORT_FORMATS:
            _print_result(f"{fmt} (missing bearer token)", False)
        return [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]

    results: list[Result] = []
    with httpx.Client(trust_env=False) as client:
        for fmt in EXPORT_FORMATS:
            try:
                ok = _download_valid_export(client, api_base, token, instance_id, fmt, parcel_names)
            except httpx.HTTPError as exc:
                print(f"  ... export {fmt!r} failed: {exc}")
                ok = False
            _print_result(fmt, ok)
            results.append((f"export:{fmt}", ok))
    return results


def _download_valid_export(
    client: httpx.Client,
    api_base: str,
    token: str,
    instance_id: str,
    fmt: str,
    parcel_names: tuple[str, ...],
) -> bool:
    with client.stream(
        "GET",
        f"{api_base.rstrip('/')}/api/export/{instance_id}/{fmt}",
        headers={**_bearer_headers(token), "Accept-Encoding": "identity"},
        timeout=30.0,
    ) as response:
        if response.status_code != 200:
            return False
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if encoding in ("", "identity"):
            decoder = None
        elif encoding == "gzip":
            decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
        elif encoding == "deflate":
            decoder = zlib.decompressobj()
        else:
            return False

        content = bytearray()
        raw_size = 0
        for raw_chunk in response.iter_raw(chunk_size=64 * 1024):
            raw_size += len(raw_chunk)
            if raw_size > LOCAL_AUDIT_MAX_ARTIFACT_BYTES:
                return False
            try:
                if decoder is None:
                    chunk = raw_chunk
                else:
                    remaining = LOCAL_AUDIT_MAX_ARTIFACT_BYTES - len(content)
                    chunk = decoder.decompress(raw_chunk, remaining + 1)
            except zlib.error:
                return False
            if len(content) + len(chunk) > LOCAL_AUDIT_MAX_ARTIFACT_BYTES:
                return False
            content.extend(chunk)
            if decoder is not None and decoder.unconsumed_tail:
                return False
        if decoder is not None and (not decoder.eof or decoder.unused_data):
            return False
        headers = dict(response.headers)
        headers.pop("content-encoding", None)
        buffered = httpx.Response(response.status_code, headers=headers, content=bytes(content))
    return _valid_export_response(fmt, instance_id, buffered, parcel_names=parcel_names)


def _valid_export_response(
    fmt: str, instance_id: str, response: httpx.Response, *, parcel_names: tuple[str, ...]
) -> bool:
    formats = {
        "eudr-pdf": ("application/pdf", "eudr_report.pdf"),
        "eudr-csv": ("text/csv", "eudr.csv"),
        "eudr-geojson": ("application/geo+json", "eudr.geojson"),
    }
    if fmt not in formats or response.status_code != 200 or not instance_id or not parcel_names:
        return False
    if not response.content or len(response.content) > LOCAL_AUDIT_MAX_ARTIFACT_BYTES:
        return False
    expected_type, suffix = formats[fmt]
    disposition = Message()
    disposition["content-disposition"] = response.headers.get("content-disposition", "")
    if (
        disposition.get_content_disposition() != "attachment"
        or disposition.get_filename() != f"treesight_{instance_id}_{suffix}"
    ):
        return False
    content_type = response.headers.get("content-type", "").split(";", maxsplit=1)[0].strip().lower()
    if content_type != expected_type:
        return False
    try:
        if fmt == "eudr-pdf":
            return _valid_api_pdf(response.content, instance_id, parcel_names)
        if fmt == "eudr-csv":
            return _valid_api_csv(response.content, parcel_names)
        return _valid_api_geojson(response.content, parcel_names)
    except Exception:  # Parser failures must fail the acceptance gate, never validate evidence.
        return False


def _valid_api_pdf(content: bytes, instance_id: str, parcel_names: tuple[str, ...]) -> bool:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(content), strict=True)
    if reader.is_encrypted or not reader.pages:
        return False
    text = "\n".join(page.extract_text() for page in reader.pages)
    return (
        f"Report reference: {instance_id}" in text.splitlines()
        and "EUDR Satellite Evidence Report" in text
        and all(name in text for name in parcel_names)
    )


def _valid_api_csv(content: bytes, parcel_names: tuple[str, ...]) -> bool:
    _validate_csv(content)
    rows = csv.DictReader(io.StringIO(content.decode("utf-8-sig")), strict=True)
    if rows.fieldnames != _EUDR_CSV_FIELDS:
        return False
    records = list(rows)
    return Counter(row["parcel_name"] for row in records) == Counter(parcel_names) and all(
        row["determination_status"] in get_args(ScreeningOutcome) for row in records
    )


def _valid_api_geojson(content: bytes, parcel_names: tuple[str, ...]) -> bool:
    payload = decode(content, max_bytes=LOCAL_AUDIT_MAX_ARTIFACT_BYTES)
    if not isinstance(payload, dict) or payload.get("type") != "FeatureCollection":
        return False
    features = payload.get("features")
    if not isinstance(features, list) or len(features) != len(parcel_names):
        return False
    if not all(_valid_api_feature(feature) for feature in features):
        return False
    return Counter(feature["properties"]["parcel_name"] for feature in features) == Counter(parcel_names)


def _has_strict_numeric_coordinates(coordinates: object) -> bool:
    pending = [coordinates]
    while pending:
        value = pending.pop()
        if isinstance(value, bool):
            return False
        if isinstance(value, int):
            continue
        if isinstance(value, float):
            if not math.isfinite(value):
                return False
            continue
        if not isinstance(value, list):
            return False
        pending.extend(value)
    return True


def _valid_api_feature(feature: object) -> bool:
    if not isinstance(feature, dict) or feature.get("type") != "Feature":
        return False
    properties = feature.get("properties")
    if not isinstance(properties, dict) or not isinstance(properties.get("parcel_name"), str):
        return False
    geometry = feature.get("geometry")
    if geometry is None:
        error = properties.get("error")
        return "geometry" in feature and isinstance(error, str) and bool(error.strip())
    if not isinstance(geometry, dict) or properties.get("determination_status") not in get_args(ScreeningOutcome):
        return False
    if not _has_strict_numeric_coordinates(geometry.get("coordinates")):
        return False
    PolygonGeometry.from_geojson(geometry)
    return True


def _api_verifier_kml(kml_bytes: bytes) -> tuple[bytes, tuple[str, ...]]:
    from lxml import etree

    validate_kml_bytes(kml_bytes)
    root = etree.fromstring(kml_bytes, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    namespace = f"{{{etree.QName(root).namespace}}}"
    nonce = uuid.uuid4().hex
    parcel_names: list[str] = []
    # CSV and GeoJSON have no run-ID field, so fresh submitted names bind their bodies to this journey.
    for placemark in root.iter(f"{namespace}Placemark"):
        if placemark.find(f".//{namespace}Polygon") is None:
            continue
        name = placemark.find(f"{namespace}name")
        if name is None:
            name = etree.SubElement(placemark, f"{namespace}name")
        name.text = f"local-api-{nonce}-parcel-{len(parcel_names)}"
        parcel_names.append(name.text)
    if not parcel_names:
        raise ValueError("KML fixture contains no polygon parcels")
    return etree.tostring(root), tuple(parcel_names)


def _history_contains_run(payload: dict[str, object], instance_id: str) -> bool:
    runs = payload.get("runs")
    return isinstance(runs, list) and any(
        isinstance(run, dict) and run.get("instanceId") == instance_id and run.get("runtimeStatus") == "Completed"
        for run in runs
    )


def _pipeline_output_is_complete(output: dict[str, object]) -> bool:
    return output.get("status") == "completed"


def _run_denial_is_hidden(status_code: int) -> bool:
    return status_code == 404


def _get_history(client: httpx.Client, api_base: str, token: str) -> dict[str, object]:
    response = client.get(
        f"{api_base.rstrip('/')}/api/analysis/history?scope=user&limit=20",
        headers=_bearer_headers(token),
        timeout=30.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("orgId"), str) or not payload["orgId"]:
        raise ValueError("Authenticated history response is missing its organisation identity")
    return payload


def _load_api_only_tokens() -> tuple[str, str, str] | None:
    explicit_tokens = (
        os.environ.get("VERIFY_BEARER_TOKEN", "").strip(),
        os.environ.get("VERIFY_WRONG_USER_BEARER_TOKEN", "").strip(),
        os.environ.get("VERIFY_WRONG_ORG_BEARER_TOKEN", "").strip(),
    )
    if all(explicit_tokens):
        return explicit_tokens

    token_url = os.environ.get("VERIFY_LOCAL_CIAM_TOKEN_URL", "http://local-ciam:8080/tokens").strip()
    if not token_url:
        return None

    response = httpx.get(token_url, timeout=5.0, trust_env=False)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Local token issuer returned an invalid response")
    tokens = (payload.get("owner"), payload.get("wrong_user"), payload.get("wrong_org"))
    if not all(isinstance(token, str) and token.strip() for token in tokens):
        raise ValueError("Local token issuer response is missing an identity token")
    return tokens


def _ensure_api_verifier_org(
    client: httpx.Client,
    *,
    api_base: str,
    token: str,
    name: str,
) -> str:
    url = f"{api_base.rstrip('/')}/api/org"
    headers = _bearer_headers(token)
    response = client.get(url, headers=headers, timeout=10.0)
    response.raise_for_status()
    payload = response.json()
    org = payload.get("org") if isinstance(payload, dict) else None
    if org is None:
        response = client.post(url, headers=headers, json={"name": name}, timeout=10.0)
        if response.status_code == 409:
            response = client.get(url, headers=headers, timeout=10.0)
        response.raise_for_status()
        payload = response.json()
        org = payload.get("org") if isinstance(payload, dict) else None
    org_id = org.get("org_id") or org.get("id") if isinstance(org, dict) else None
    if not isinstance(org_id, str) or not org_id:
        raise ValueError("Authenticated organisation response is missing its id")
    return org_id


def _verify_api_identity_without_org(client: httpx.Client, *, api_base: str, token: str) -> None:
    response = client.get(
        f"{api_base.rstrip('/')}/api/org",
        headers=_bearer_headers(token),
        timeout=10.0,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("org") is not None:
        raise ValueError("Wrong-user verifier token must not belong to an organization")


def _is_canonical_run_denial(response: httpx.Response, expected_message: str) -> bool:
    if response.status_code != 404:
        return False
    content_type = response.headers.get("content-type", "").split(";", maxsplit=1)[0].strip().lower()
    if content_type != "application/json":
        return False
    try:
        payload = decode(response.content)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload == {"error": expected_message}


def _is_org_membership_denial(response: httpx.Response) -> bool:
    if response.status_code != 403:
        return False
    content_type = response.headers.get("content-type", "").split(";", maxsplit=1)[0].strip().lower()
    if content_type != "application/json":
        return False
    try:
        payload = decode(response.content)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload == {"error": "Organisation membership required"}


def _check_api_access_denials(
    client: httpx.Client,
    api_base: str,
    instance_id: str,
    wrong_user_token: str,
    wrong_org_token: str,
) -> list[Result]:
    routes = (
        ("status", f"orchestrator/{instance_id}", "Run not found"),
        *((fmt, f"export/{instance_id}/{fmt}", "Pipeline not found or not complete") for fmt in EXPORT_FORMATS),
    )
    results: list[Result] = []
    for identity, token in (("anonymous", None), ("wrong-user", wrong_user_token), ("wrong-org", wrong_org_token)):
        identity_results: list[Result] = []
        for name, route, denial_message in routes:
            response = client.get(
                f"{api_base.rstrip('/')}/api/{route}",
                headers=_bearer_headers(token) if token else {},
                timeout=30.0,
            )
            if token is None:
                expected_status = 401
                denied = response.status_code == expected_status
            elif identity == "wrong-user":
                expected_status = 403
                denied = _is_org_membership_denial(response)
            else:
                expected_status = 404
                denied = _is_canonical_run_denial(response, denial_message)
            _print_result(f"{identity} {name} denied ({expected_status})", denied)
            identity_results.append((f"api-only:{identity}-{name}-denied", denied))
        results.extend(identity_results)
        results.append((f"api-only:{identity}-denied", all(ok for _, ok in identity_results)))
    return results


def check_api_only_journey() -> list[Result]:
    """Prove owned submission and evidence access through public API routes only.

    Tokens must be API access tokens accepted by the local API's configured
    CIAM verifier. This proves local behavior, not deployed CIAM configuration.
    """
    print("\n[6/9] Authenticated API-only journey (website-independent)")
    explicit_tokens = all(
        os.environ.get(name, "").strip()
        for name in (
            "VERIFY_BEARER_TOKEN",
            "VERIFY_WRONG_USER_BEARER_TOKEN",
            "VERIFY_WRONG_ORG_BEARER_TOKEN",
        )
    )
    using_local_issuer = not explicit_tokens and bool(
        os.environ.get("VERIFY_LOCAL_CIAM_TOKEN_URL", "http://local-ciam:8080/tokens").strip()
    )
    if not explicit_tokens and not using_local_issuer:
        print("  ... set all three VERIFY_*_BEARER_TOKEN values")
        _print_result("owned API submission, access controls, and evidence", False)
        return [("api-only:journey", False)]

    results: list[Result] = []
    stage = "token issuer"
    try:
        tokens = _load_api_only_tokens()
        if tokens is None:
            raise ValueError("API verifier identity inputs are unavailable")
        owner_token, wrong_user_token, wrong_org_token = tokens
        api_base = ORCH_BASE.rstrip("/")

        kml_bytes = DEFAULT_KML.read_bytes()
        if not kml_bytes:
            raise ValueError("KML fixture is empty")
        kml_bytes, parcel_names = _api_verifier_kml(kml_bytes)

        with httpx.Client(trust_env=False) as client:
            if using_local_issuer:
                stage = "owner organization setup"
                owner_org_id = _ensure_api_verifier_org(
                    client,
                    api_base=api_base,
                    token=owner_token,
                    name="Local API verifier owner",
                )
                stage = "wrong-user identity validation"
                _verify_api_identity_without_org(client, api_base=api_base, token=wrong_user_token)
                results.append(("api-only:wrong-user-identity", True))
                stage = "wrong-org organization setup"
                wrong_org_id = _ensure_api_verifier_org(
                    client,
                    api_base=api_base,
                    token=wrong_org_token,
                    name="Local API verifier wrong org",
                )
                if wrong_org_id == owner_org_id:
                    raise ValueError("VERIFY_WRONG_ORG_BEARER_TOKEN belongs to the run's originating organisation")

            stage = "owner identity validation"
            owner_identity = _get_history(client, api_base, owner_token)
            if using_local_issuer and owner_identity["orgId"] != owner_org_id:
                raise ValueError("Owner identity did not resolve to its provisioned local organization")
            results.append(("api-only:owner-identity", True))

            if not using_local_issuer:
                stage = "wrong-user identity validation"
                _verify_api_identity_without_org(client, api_base=api_base, token=wrong_user_token)
                results.append(("api-only:wrong-user-identity", True))

            stage = "wrong-org identity validation"
            wrong_org_identity = _get_history(client, api_base, wrong_org_token)
            if wrong_org_identity["orgId"] == owner_identity["orgId"]:
                raise ValueError("VERIFY_WRONG_ORG_BEARER_TOKEN belongs to the run's originating organisation")
            if using_local_issuer and wrong_org_identity["orgId"] != wrong_org_id:
                raise ValueError("Wrong-org identity did not resolve to its provisioned local organization")
            results.append(("api-only:wrong-org-identity", True))

            stage = "API submission and authorized status"
            upload = mint_upload_token(
                client,
                api_base=api_base,
                token=owner_token,
                eudr_mode=True,
                submission_context={"provider_name": "planetary_computer", "source": "local_api_verifier"},
            )
            _upload_api_kml(client, sas_url=upload["sasUrl"], kml_bytes=kml_bytes)
            status_payload = poll_orchestrator(
                client,
                api_base=api_base,
                token=owner_token,
                instance_id=upload["submissionId"],
                max_attempts=max(1, int(PIPELINE_TIMEOUT_SECONDS / 5)),
                poll_interval_seconds=5,
            )
            output = verify_completed_output_shape(status_payload)
            if not _pipeline_output_is_complete(output):
                raise ValueError(f"Pipeline completed with non-success output status: {output.get('status')}")
            if not _collect_artifact_paths(output):
                raise ValueError("Completed API run contains no artifact references")

            stage = "owner history verification"
            owner_history = _get_history(client, api_base, owner_token)
            if not _history_contains_run(owner_history, upload["submissionId"]):
                raise ValueError("Authenticated analysis history does not contain the completed submitted run")
            results.append(("api-only:submission-status-history", True))

            stage = "wrong-org history verification"
            wrong_org_history = _get_history(client, api_base, wrong_org_token)
            if wrong_org_history["orgId"] != wrong_org_identity["orgId"]:
                raise ValueError("Wrong-org history changed its organisation identity")
            foreign_runs = wrong_org_history.get("runs")
            if not isinstance(foreign_runs, list):
                raise ValueError("Wrong-org history is missing its run list")
            foreign_records = [*foreign_runs, wrong_org_history.get("activeRun")]
            if any(
                isinstance(run, dict) and run.get("instanceId") == upload["submissionId"] for run in foreign_records
            ):
                raise ValueError("Wrong-org history exposes the owner's submitted run")
            results.append(("api-only:wrong-org-history", True))

            stage = "negative access controls"
            results.extend(
                _check_api_access_denials(client, api_base, upload["submissionId"], wrong_user_token, wrong_org_token)
            )

        stage = "EUDR artifact downloads"
        results.extend(
            check_exports(upload["submissionId"], token=owner_token, api_base=api_base, parcel_names=parcel_names)
        )
        results.append(("api-only:journey", all(ok for _, ok in results)))
        return results
    except Exception as exc:
        detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
        print(f"  ... authenticated API-only journey failed during {stage}: {detail}")
        _print_result(stage, False)
        results.append((f"api-only:{stage.replace(' ', '-')}", False))
        results.append(("api-only:journey", False))
        return results


def check_website() -> list[Result]:
    print("\n[7/9] Website")
    results: list[Result] = []
    with httpx.Client() as client:
        try:
            resp = client.get(WEB_BASE, timeout=10.0)
            site_ok = resp.status_code == 200 and "Canopex" in resp.text
        except httpx.TransportError as exc:
            print(f"  ... static site check failed: {exc}")
            site_ok = False
        try:
            proxy_resp = client.get(f"{WEB_BASE}/api/health", timeout=10.0)
            proxy_ok = proxy_resp.status_code == 200
        except httpx.TransportError as exc:
            print(f"  ... /api/* proxy check failed: {exc}")
            proxy_ok = False
    _print_result("static site serves", site_ok)
    _print_result("/api/* proxy reaches admission", proxy_ok)
    results.append(("website:static", site_ok))
    results.append(("website:proxy", proxy_ok))
    return results


def check_event_grid_relay() -> list[Result]:
    print("\n[8/9] Event Grid relay (liveness only — see module docstring)")
    ok = check_container_running("event-grid-relay")
    _print_result("event-grid-relay running", ok, warn_only=True)
    return [("event-grid-relay", True)]  # never blocks the gate


def check_ollama() -> list[Result]:
    print("\n[9/9] Ollama (best-effort)")
    try:
        with httpx.Client() as client:
            resp = client.get(f"{OLLAMA_BASE}/api/tags", timeout=5.0)
            ok = resp.status_code == 200
    except httpx.TransportError:
        ok = False
    _print_result("ollama reachable", ok, warn_only=True)
    return [("ollama", True)]  # never blocks the gate; AI narrative is best-effort locally


def summarize(results: list[Result]) -> tuple[list[str], bool]:
    """Return (failed_check_names, passed) for the collected results."""
    failed = [name for name, ok in results if not ok]
    return failed, not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify the local Canopex stack.")
    parser.add_argument(
        "--api-only",
        action="store_true",
        help="Run only the authenticated API journey; the website and other services are not checked.",
    )
    args = parser.parse_args(argv)

    all_results: list[Result] = []
    if args.api_only:
        all_results += check_api_only_journey()
    else:
        all_results += check_service_health()
        all_results += check_parity()
        all_results += check_storage()
        all_results += check_cosmos()
        pipeline_results, _ = check_pipeline()
        all_results += pipeline_results
        all_results += check_website()
        all_results += check_event_grid_relay()
        all_results += check_ollama()

    failed, passed = summarize(all_results)

    print("\n" + "=" * 60)
    if not passed:
        print(f"FAIL — {len(failed)} check(s) failed:")
        for name in failed:
            print(f"  - {name}")
        return 1

    print(f"PASS — all {len(all_results)} checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
