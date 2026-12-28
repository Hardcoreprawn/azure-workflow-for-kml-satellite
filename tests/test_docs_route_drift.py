"""Lightweight regression: documented API routes must not drift from live code.

Acceptance criterion 5 for issue #406.  Catches stale route references in
the canonical API reference and OpenAPI by comparing them against the actual HTTP
trigger routes registered in the Azure Functions app.
"""

from __future__ import annotations

import ast
import copy
import functools
import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest
import yaml
from jsonschema import FormatChecker, ValidationError
from jsonschema import validate as validate_json_schema

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
REFERENCE = ROOT / "docs" / "API_INTERFACE_REFERENCE.md"
OPENAPI = ROOT / "docs" / "openapi.yaml"

PUBLIC_HTTP_ROUTES = frozenset(
    {
        "analysis/history",
        "analysis/notes",
        "analysis/override",
        "analysis/submit",
        "analysis/{instance_id}/parcel/{aoi_index}/review",
        "analysis/{instance_id}/review",
        "billing/checkout",
        "billing/interest",
        "billing/pool-status",
        "billing/portal",
        "billing/status",
        "billing/webhook",
        "catalogue",
        "catalogue/aoi/{aoiName}",
        "catalogue/run/{runId}",
        "catalogue/{entryId}",
        "contact-form",
        "contract",
        "convert-coordinates",
        "eudr-assessment",
        "eudr/billing",
        "eudr/summary-export",
        "eudr/usage",
        "export/{instance_id}/{format}",
        "health",
        "monitoring",
        "monitoring/{monitor_id}",
        "orchestrator/{instance_id}",
        "org",
        "org/invite",
        "org/invites",
        "org/invites/{email}/revoke",
        "org/invites/{token}/accept",
        "org/members",
        "org/members/{member_id}",
        "readiness",
        "timelapse-analysis",
        "timelapse-analysis-load/{instance_id}",
        "timelapse-analysis-save",
        "timelapse-data/{instance_id}",
        "upload/status/{submission_id}",
        "upload/token",
        "user",
        "user/profile",
    }
)
OPERATIONAL_HTTP_ROUTES = {
    "billing/emulation": ({"POST", "OPTIONS"}, "bearer plus tier-emulation allowlist"),
    "health/deep": ({"GET", "OPTIONS"}, "unauthenticated operational health probe"),
    "internal-health": ({"GET", "OPTIONS"}, "unauthenticated browser warm-up probe"),
    "internal-smoke": ({"GET", "OPTIONS"}, "host-allowlisted deployment smoke probe"),
    "pipeline-smoke-reservation": ({"POST"}, "function-key-protected dev-only reservation for the fixed smoke org"),
    "ops/dashboard": ({"GET"}, "OPS_DASHBOARD_KEY bearer"),
    "ops/users": ({"GET"}, "OPS_DASHBOARD_KEY bearer"),
    "ops/users/lookup": ({"GET"}, "OPS_DASHBOARD_KEY bearer"),
    "ops/users/{user_id}/role": ({"POST"}, "OPS_DASHBOARD_KEY bearer"),
}
ANONYMOUS_APPLICATION_ROUTES = frozenset({"contact-form", "contract", "health", "readiness"})
STRIPE_SIGNATURE_ROUTES = frozenset({"billing/webhook"})
HTTP_OPERATION_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace"})


@functools.lru_cache(maxsize=1)
def _live_http_bindings() -> list[dict[str, object]]:
    """Return admission HTTP bindings indexed in a fresh process."""
    result = subprocess.run(
        [sys.executable, "-m", "scripts.index_function_surface", "function_app_orch"],
        cwd=ROOT,
        env={**os.environ, "PIPELINE_ROLE": "orchestrator"},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    surface = json.loads(result.stdout.splitlines()[-1])
    return [binding for bindings in surface.values() for binding in bindings if binding["type"] == "httpTrigger"]


def _live_routes() -> set[str]:
    """Return live HTTP routes with the API prefix."""
    return {f"/api/{binding['route']}" for binding in _live_http_bindings()}


def test_eudr_subscription_checkout_endpoint_is_removed() -> None:
    assert "/api/eudr/subscribe" not in _live_routes()


def _reference_routes() -> set[str]:
    """Extract route patterns from the canonical endpoint table."""
    text = REFERENCE.read_text()
    pattern = re.compile(r"^\|\s*[A-Z]+\s*\|\s*`?(/api/[^`\s|]+)`?\s*\|", re.MULTILINE)
    return {m.group(1) for m in pattern.finditer(text)}


def _openapi_routes() -> set[str]:
    """Extract path patterns from openapi.yaml."""
    with OPENAPI.open() as f:
        spec = yaml.safe_load(f)
    paths = spec.get("paths", {})
    return {f"/api{p}" for p in paths}


def _normalise(route: str) -> str:
    """Collapse path parameters to a canonical placeholder."""
    return re.sub(r"\{[^}]+\}", "{_}", route)


def test_eudr_screening_contract_distinguishes_transient_results_from_saved_reviews() -> None:
    spec = yaml.safe_load(OPENAPI.read_text())
    operation = spec["paths"]["/eudr-assessment"]["post"]
    assert "screening" in operation["summary"].lower()
    description = operation.get("description", "").lower()
    for required in ("not saved", "reload", "legal certification", "reviewer assessment"):
        assert required in description, f"On-demand EUDR contract must state {required!r}"


def test_org_scoped_billing_openapi_requires_membership_and_documents_outage() -> None:
    spec = yaml.safe_load(OPENAPI.read_text())
    paths = spec["paths"]
    for path in ("/billing/status", "/billing/pool-status", "/eudr/billing"):
        responses = paths[path]["get"]["responses"]
        assert "403" in responses
        assert "503" in responses

    pool_description = paths["/billing/pool-status"]["get"]["responses"]["200"]["description"].lower()
    assert "no organisation" not in pool_description
    eudr_description = paths["/eudr/billing"]["get"]["responses"]["200"]["description"].lower()
    assert "no organisation" not in eudr_description


def test_optional_org_routes_document_setup_and_profile_bootstrap_failures() -> None:
    paths = yaml.safe_load(OPENAPI.read_text())["paths"]
    org_get = paths["/org"]["get"]["responses"]
    org_post = paths["/org"]["post"]["responses"]
    invite_accept = paths["/org/invites/{token}/accept"]["post"]["responses"]

    assert "503" in org_get
    assert {"403", "503"} <= org_post.keys()
    assert {"403", "503"} <= invite_accept.keys()


def test_required_org_admin_routes_document_membership_lookup_outages() -> None:
    paths = yaml.safe_load(OPENAPI.read_text())["paths"]
    operations = {
        "/org/invite": ("post",),
        "/org/members": ("get",),
        "/org/members/{member_id}": ("patch", "delete"),
        "/org/invites": ("get",),
        "/org/invites/{email}/revoke": ("patch",),
    }
    for path, methods in operations.items():
        for method in methods:
            assert "503" in paths[path][method]["responses"], f"{method.upper()} {path} lacks 503"


def _markdown_anchors(text: str) -> set[str]:
    """Return GitHub-style anchors for ATX headings in a Markdown document."""
    anchors: set[str] = set()
    for match in re.finditer(r"^#{1,6}\s+(.+?)\s*#*\s*$", text, re.MULTILINE):
        heading = re.sub(r"[`*_~]", "", match.group(1)).lower()
        anchor = re.sub(r"[^a-z0-9 -]", "", heading)
        anchor = re.sub(r"\s+", "-", anchor).strip("-")
        if anchor:
            anchors.add(anchor)
    return anchors


def test_reference_routes_exist_in_live_code():
    """Every reference route should map to a live HTTP trigger."""
    live = {_normalise(r) for r in _live_routes()}
    documented = {_normalise(route) for route in _reference_routes()}
    assert documented, "API reference endpoint table must not be empty"
    missing = documented - live
    assert not missing, f"API reference routes not found in live code: {sorted(missing)}"


def test_api_reference_rejects_nonexistent_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reference = tmp_path / "reference.md"
    reference.write_text("| GET | /api/audit-nonexistent | anonymous |\n")
    monkeypatch.setattr(f"{__name__}.REFERENCE", reference)
    with pytest.raises(AssertionError, match="audit-nonexistent"):
        test_reference_routes_exist_in_live_code()


def test_api_reference_rejects_empty_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reference = tmp_path / "reference.md"
    reference.write_text("# Reference\n")
    monkeypatch.setattr(f"{__name__}.REFERENCE", reference)
    with pytest.raises(AssertionError, match="must not be empty"):
        test_reference_routes_exist_in_live_code()


def test_openapi_routes_exist_in_live_code():
    """Every path in openapi.yaml should map to a live HTTP trigger."""
    live = {_normalise(r) for r in _live_routes()}
    openapi = {_normalise(r) for r in _openapi_routes()}
    missing = openapi - live
    assert not missing, f"openapi.yaml references routes not found in live code: {sorted(missing)}"


def test_openapi_covers_declared_public_operations() -> None:
    _assert_openapi_public_contract(_live_http_bindings(), yaml.safe_load(OPENAPI.read_text()))


def _inline_schema_refs(spec: dict, schema: dict) -> dict:
    if "$ref" in schema:
        ref = schema["$ref"]
        assert ref.startswith("#/"), f"Only local OpenAPI schema references are expected, got {ref}"
        target = spec
        for segment in ref[2:].split("/"):
            target = target[segment.replace("~1", "/").replace("~0", "~")]
        return _inline_schema_refs(spec, target)
    return {
        key: (
            _inline_schema_refs(spec, value)
            if isinstance(value, dict)
            else [_inline_schema_refs(spec, item) if isinstance(item, dict) else item for item in value]
            if isinstance(value, list)
            else value
        )
        for key, value in schema.items()
    }


def test_openapi_rejects_missing_registered_method() -> None:
    bindings = _live_http_bindings()
    spec = yaml.safe_load(OPENAPI.read_text())
    mutated = copy.deepcopy(spec)
    del mutated["paths"]["/org"]["patch"]
    with pytest.raises(AssertionError, match="OpenAPI methods"):
        _assert_openapi_public_contract(bindings, mutated)


def test_openapi_rejects_wrong_stripe_authentication_scheme() -> None:
    bindings = _live_http_bindings()
    spec = yaml.safe_load(OPENAPI.read_text())
    mutated = copy.deepcopy(spec)
    mutated["paths"]["/billing/webhook"]["post"]["security"] = [{"bearerAuth": []}]
    with pytest.raises(AssertionError, match="application auth"):
        _assert_openapi_public_contract(bindings, mutated)


def test_openapi_rejects_publishing_an_operational_route() -> None:
    bindings = _live_http_bindings()
    spec = yaml.safe_load(OPENAPI.read_text())
    mutated = copy.deepcopy(spec)
    mutated["paths"]["/ops/dashboard"] = {"get": {"responses": {"200": {"description": "ops"}}}}
    with pytest.raises(AssertionError, match="Non-public or unclassified"):
        _assert_openapi_public_contract(bindings, mutated)


def _assert_openapi_public_contract(bindings: list[dict[str, object]], spec: dict) -> None:
    live_routes = {str(binding["route"]) for binding in bindings}
    classified_routes = PUBLIC_HTTP_ROUTES | OPERATIONAL_HTTP_ROUTES.keys()
    unclassified = live_routes - classified_routes
    stale = classified_routes - live_routes
    assert not unclassified, f"Live routes need an explicit audience classification: {sorted(unclassified)}"
    assert not stale, f"Route inventory references routes not found in live code: {sorted(stale)}"

    for route, (expected_methods, guard) in OPERATIONAL_HTTP_ROUTES.items():
        registered = [binding for binding in bindings if _normalise(str(binding["route"])) == _normalise(route)]
        actual_methods = {str(method) for binding in registered for method in binding.get("methods", [])}
        assert actual_methods == expected_methods, (
            f"Operational route /{route} methods drifted from its inventory ({guard}): "
            f"expected {sorted(expected_methods)}, got {sorted(actual_methods)}"
        )
        expected_auth_level = "FUNCTION" if route == "pipeline-smoke-reservation" else "ANONYMOUS"
        assert all(binding.get("authLevel") == expected_auth_level for binding in registered), (
            f"Operational route /{route} platform auth changed; review its application guard explicitly"
        )

    paths = spec.get("paths", {})
    documented_routes = {_normalise(path.lstrip("/")) for path in paths}
    expected_routes = {_normalise(route) for route in PUBLIC_HTTP_ROUTES}
    missing = expected_routes - documented_routes
    unexpected = documented_routes - expected_routes
    assert not missing, f"Customer integration routes missing from openapi.yaml: {sorted(missing)}"
    assert not unexpected, f"Non-public or unclassified routes documented in openapi.yaml: {sorted(unexpected)}"

    for route in PUBLIC_HTTP_ROUTES:
        expected_methods = {
            str(method).lower()
            for binding in bindings
            if _normalise(str(binding["route"])) == _normalise(route)
            for method in binding.get("methods", [])
            if method != "OPTIONS"
        }
        documented_methods = {method for method in paths[f"/{route}"] if method in HTTP_OPERATION_METHODS}
        assert documented_methods == expected_methods, (
            f"OpenAPI methods for /{route} must match registered customer operations "
            f"(excluding CORS OPTIONS): expected {sorted(expected_methods)}, got {sorted(documented_methods)}"
        )
        for method in expected_methods:
            operation = paths[f"/{route}"][method]
            if route in ANONYMOUS_APPLICATION_ROUTES:
                expected_security = []
            elif route in STRIPE_SIGNATURE_ROUTES:
                expected_security = [{"stripeWebhook": []}]
            else:
                expected_security = [{"bearerAuth": []}]
            actual_security = operation.get("security", spec.get("security", []))
            assert actual_security == expected_security, (
                f"OpenAPI application auth for {method.upper()} /{route} must be "
                f"{expected_security}, got {actual_security}"
            )


def test_health_probe_response_matches_openapi_schema() -> None:
    from blueprints.health import health
    from tests.conftest import make_test_request

    spec = yaml.safe_load(OPENAPI.read_text())
    response_schema = _inline_schema_refs(
        spec,
        spec["paths"]["/health"]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
    )
    response = health(make_test_request(url="/api/health", auth_header=None, principal_user_id=None))
    assert response.status_code == 200
    validate_json_schema(json.loads(response.get_body()), response_schema)


def test_eudr_billing_payload_matches_openapi_schema() -> None:
    from unittest.mock import patch

    from blueprints.eudr import eudr_billing_status
    from tests.conftest import make_test_request

    spec = yaml.safe_load(OPENAPI.read_text())
    response_schema = _inline_schema_refs(
        spec,
        spec["paths"]["/eudr/billing"]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
    )
    expected = {
        "org_id": "org-1",
        "plan": "none",
        "billing_mode": "free_pilot",
        "chargeable": False,
        "period_start": None,
        "period_end": None,
        "period_parcels_used": 0,
        "included_parcels": 10,
        "quota_allowance": 50,
        "quota_remaining": 50,
        "overage_parcels": 0,
        "quota_overage_parcels": 0,
    }
    with (
        patch.dict(os.environ, {"REQUIRE_AUTH": ""}),
        patch(
            "blueprints._helpers._resolve_active_org",
            return_value={"org_id": "org-1", "members": [{"user_id": "test-user", "role": "owner"}]},
        ),
        patch("treesight.security.eudr_billing.get_eudr_billing_status", return_value=expected),
    ):
        response = eudr_billing_status(
            make_test_request(
                url="/api/eudr/billing",
                auth_header=None,
                principal_user_id="test-user",
            )
        )
    assert response.status_code == 200
    validate_json_schema(json.loads(response.get_body()), response_schema)


@pytest.mark.usefixtures("empty_org_storage")
def test_user_profile_openapi_contract_matches_live_request_response_and_auth() -> None:
    from unittest.mock import patch

    from blueprints.account import update_profile_endpoint
    from tests.conftest import make_test_request

    spec = yaml.safe_load(OPENAPI.read_text())
    operation = spec["paths"]["/user/profile"]["patch"]
    request_schema = _inline_schema_refs(spec, operation["requestBody"]["content"]["application/json"]["schema"])
    response_schema = _inline_schema_refs(
        spec,
        operation["responses"]["200"]["content"]["application/json"]["schema"],
    )
    bad_request_response = _inline_schema_refs(spec, operation["responses"]["400"])
    error_schema = bad_request_response["content"]["application/json"]["schema"]
    request_body = {"display_name": "Parcel reviewer"}
    validate_json_schema(request_body, request_schema)

    with (
        patch.dict(os.environ, {"REQUIRE_AUTH": ""}),
        patch("blueprints._helpers._resolve_active_org", return_value=None),
        patch(
            "treesight.security.users.update_user_profile",
            return_value={"user_id": "test-user", "display_name": "Parcel reviewer"},
        ),
    ):
        response = update_profile_endpoint(
            make_test_request(
                url="/api/user/profile",
                method="PATCH",
                body=request_body,
                auth_header=None,
                principal_user_id="test-user",
            )
        )
    assert response.status_code == 200
    validate_json_schema(json.loads(response.get_body()), response_schema)

    invalid_body = {"display_name": "   "}
    with pytest.raises(ValidationError):
        validate_json_schema(invalid_body, request_schema)
    invalid_response = update_profile_endpoint(
        make_test_request(
            url="/api/user/profile",
            method="PATCH",
            body=invalid_body,
            auth_header=None,
            principal_user_id="test-user",
        )
    )
    assert invalid_response.status_code == 400
    validate_json_schema(json.loads(invalid_response.get_body()), error_schema)

    with patch.dict(os.environ, {"REQUIRE_AUTH": "1"}):
        unauthorized = update_profile_endpoint(
            make_test_request(
                url="/api/user/profile",
                method="PATCH",
                body=request_body,
                auth_header=None,
                principal_user_id=None,
            )
        )
    assert unauthorized.status_code == 401
    unauthorized_response = _inline_schema_refs(spec, operation["responses"]["401"])
    unauthorized_schema = unauthorized_response["content"]["application/json"]["schema"]
    validate_json_schema(json.loads(unauthorized.get_body()), unauthorized_schema)


def test_export_openapi_schemas_accept_actual_geojson_and_dds_payloads() -> None:
    from treesight.exports.eudr import _build_eudr_dds
    from treesight.exports.geojson import _build_geojson

    spec = yaml.safe_load(OPENAPI.read_text())
    export = spec["paths"]["/export/{instance_id}/{format}"]["get"]["responses"]["200"]["content"]
    geojson_schema = _inline_schema_refs(spec, export["application/geo+json"]["schema"])
    dds_schema = _inline_schema_refs(spec, export["application/json"]["schema"])
    manifest = {
        "geometry": {
            "parts": [{"outer": [[0, 0], [1, 0], [1, 1], [0, 0]]}],
        },
        "frame_plan": [],
    }

    validate_json_schema(_build_geojson(manifest), geojson_schema)
    validate_json_schema(_build_eudr_dds(manifest), dds_schema)


def test_partial_enrichment_and_pool_payloads_match_openapi_formats() -> None:
    from unittest.mock import patch

    from treesight.billing.accounting import get_pool_status
    from treesight.pipeline.enrichment.mosaic import _coords_to_bbox
    from treesight.pipeline.enrichment.weather import fetch_weather

    spec = yaml.safe_load(OPENAPI.read_text())
    weather_response = SimpleNamespace(
        raise_for_status=lambda: None,
        json=lambda: {
            "daily": {
                "time": ["2026-12-01"],
                "temperature_2m_mean": [None],
                "precipitation_sum": [0.0],
            }
        },
    )
    with (
        patch("treesight.pipeline.enrichment.weather.is_test_mode_enabled", return_value=False),
        patch("treesight.pipeline.enrichment.weather.httpx.get", return_value=weather_response),
    ):
        weather_daily = fetch_weather(52.0, -0.5, "2026-12-01", "2026-12-01")
    manifest = {
        "bbox": _coords_to_bbox([[-0.5, 52.0], [-0.4, 52.1]]),
        "weather_daily": weather_daily,
        "ndvi_stats": [None, {"mean": 0.4}],
        "ndvi_raster_paths": [None, "ndvi/frame-2.tif"],
    }
    validate_json_schema(
        manifest,
        _inline_schema_refs(spec, {"$ref": "#/components/schemas/EnrichmentManifest"}),
        format_checker=FormatChecker(),
    )

    with (
        patch("treesight.security.orgs.get_org", return_value={"members": []}),
        patch(
            "treesight.billing.accounting._now",
            return_value=datetime(2026, 12, 16, 12, tzinfo=UTC),
        ),
    ):
        pool_snapshot = get_pool_status("org-test")
    validate_json_schema(
        pool_snapshot,
        spec["components"]["schemas"]["PoolSnapshot"],
        format_checker=FormatChecker(),
    )


def test_analysis_openapi_accepts_timestamps_and_year_only_eudr_observations() -> None:
    from treesight.analysis.prompts import build_eudr_prompt, build_timelapse_prompt

    spec = yaml.safe_load(OPENAPI.read_text())
    timelapse_schema = _inline_schema_refs(
        spec,
        spec["paths"]["/timelapse-analysis"]["post"]["requestBody"]["content"]["application/json"]["schema"],
    )
    eudr_schema = _inline_schema_refs(
        spec,
        spec["paths"]["/eudr-assessment"]["post"]["requestBody"]["content"]["application/json"]["schema"],
    )
    timestamp_request = {
        "context": {
            "date_range_start": "2024-01-01T00:00:00Z",
            "date_range_end": "2024-12-31T23:59:59Z",
            "ndvi_timeseries": [{"date": "2024-06-15T10:30:00Z", "mean": 0.6}],
        }
    }
    year_only_eudr_request = {"context": {"ndvi_timeseries": [{"year": 2024, "mean": 0.6}]}}

    validate_json_schema(timestamp_request, timelapse_schema, format_checker=FormatChecker())
    validate_json_schema(year_only_eudr_request, eudr_schema, format_checker=FormatChecker())
    assert build_timelapse_prompt(timestamp_request["context"])[0]
    assert build_eudr_prompt(year_only_eudr_request["context"])[0] is not None


def test_analysis_openapi_accepts_null_monthly_weather_measurements() -> None:
    from treesight.analysis.prompts import build_timelapse_prompt

    spec = yaml.safe_load(OPENAPI.read_text())
    schema = _inline_schema_refs(
        spec,
        spec["paths"]["/timelapse-analysis"]["post"]["requestBody"]["content"]["application/json"]["schema"],
    )
    request = {
        "context": {
            "ndvi_timeseries": [{"date": "2024-06-15", "mean": 0.6}],
            "weather_timeseries": [{"month_index": 0, "temperature": None, "precipitation": None}],
        }
    }

    validate_json_schema(request, schema, format_checker=FormatChecker())
    assert build_timelapse_prompt(request["context"])[0]


def test_coordinate_plot_openapi_matches_handler_alternatives() -> None:
    from treesight.eudr.plots import validate_plot

    spec = yaml.safe_load(OPENAPI.read_text())
    request_schema = _inline_schema_refs(
        spec,
        spec["paths"]["/convert-coordinates"]["post"]["requestBody"]["content"]["application/json"]["schema"],
    )
    plots = [
        {"coordinates": [[0, 0], [1, 0], [0, 1]]},
        {"lon": 1, "lat": 2},
        {"coordinates": [[0, 0], [1, 0], [0, 1]], "lon": 1, "lat": 2},
    ]

    for index, plot in enumerate(plots):
        assert isinstance(validate_plot(index, plot), dict)
        validate_json_schema({"plots": [plot]}, request_schema)

    invalid_plot = {"lon": 181, "lat": 2}
    assert isinstance(validate_plot(0, invalid_plot), str)
    with pytest.raises(ValidationError):
        validate_json_schema({"plots": [invalid_plot]}, request_schema)


def test_timelapse_openapi_types_producer_built_v2_multi_parcel_response() -> None:
    from treesight.models.geometry import PolygonGeometry
    from treesight.pipeline.enrichment.runner import run_enrichment

    spec = yaml.safe_load(OPENAPI.read_text())
    response_schema_ref = spec["paths"]["/timelapse-data/{instance_id}"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert response_schema_ref == {"$ref": "#/components/schemas/EnrichmentManifest"}
    schema = _inline_schema_refs(spec, response_schema_ref)

    rings = (
        [[0, 0], [0.01, 0], [0.01, 0.01], [0, 0.01], [0, 0]],
        [[0.02, 0], [0.03, 0], [0.03, 0.01], [0.02, 0.01], [0.02, 0]],
    )
    aoi_entries = [
        {
            "name": name,
            "area_ha": 1.0,
            "geometry": PolygonGeometry(parts=[{"outer": ring}]).model_dump(mode="json"),
        }
        for name, ring in zip(("North", "South"), rings, strict=True)
    ]
    producer_manifest = run_enrichment(
        coords=[point for ring in rings for point in ring],
        project_name="Multi parcel contract test",
        timestamp="2026-12-16T00:00:00+00:00",
        output_container="results",
        storage=None,
        per_aoi_geometries=aoi_entries,
        date_start="2100-01-01",
        date_end="2100-01-01",
    )

    validate_json_schema(producer_manifest, schema, format_checker=FormatChecker())
    assert {"schema_version", "run", "summary", "per_aoi_enrichment"} <= set(schema["properties"])
    assert len(producer_manifest["per_aoi_enrichment"]) == 2
    parcel_schema = schema["properties"]["per_aoi_enrichment"]["items"]
    assert {"aoi_index", "name", "area_ha", "geometry", "bbox", "center"} <= set(parcel_schema["properties"])

    invalid_manifest = copy.deepcopy(producer_manifest)
    invalid_manifest["per_aoi_enrichment"][0]["area_ha"] = "not-a-number"
    with pytest.raises(ValidationError):
        validate_json_schema(invalid_manifest, schema, format_checker=FormatChecker())


@pytest.mark.parametrize("status", ["502", "503"])
def test_upload_token_documents_storage_errors(status: str) -> None:
    spec = yaml.safe_load(OPENAPI.read_text())
    responses = spec["paths"]["/upload/token"]["post"]["responses"]
    assert status in responses
    assert responses[status]["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/Error"


def test_owning_docs_describe_authoritative_history() -> None:
    data = (
        (ROOT / "docs/DATA_MODEL.md")
        .read_text()
        .split("### Query and Failure Behavior", 1)[1]
        .split("## Accounting", 1)[0]
    )
    architecture = (
        (ROOT / "docs/ARCHITECTURE_OVERVIEW.md")
        .read_text()
        .split("## Pipeline and Verification", 1)[1]
        .split("| Responsibility", 1)[0]
    )
    assert "no blob fallback" in data
    assert "`503`" in data
    assert "may return an empty result on failure" not in data
    assert "Cosmos" in architecture
    assert "`503`" in architecture
    assert "revocation" in architecture


def test_openapi_binds_history_and_reviews_to_originating_org() -> None:
    spec = yaml.safe_load(OPENAPI.read_text())
    history = spec["paths"]["/analysis/history"]["get"]
    assert "403" in history["responses"]
    assert "503" in history["responses"]
    assert any(parameter["name"] == "org_id" for parameter in history["parameters"])
    for path, method in (
        ("/analysis/{instance_id}/review", "get"),
        ("/analysis/{instance_id}/parcel/{aoi_index}/review", "post"),
    ):
        description = spec["paths"][path][method]["description"]
        assert "originating org" in description
        assert "Creator identity never bypasses membership" in description
        assert "run owner or an org member" not in description
    for path, method in (
        ("/analysis/notes", "post"),
        ("/analysis/override", "post"),
        ("/analysis/{instance_id}/review", "get"),
        ("/analysis/{instance_id}/parcel/{aoi_index}/review", "post"),
    ):
        response = spec["paths"][path][method]["responses"]["503"]
        assert response["content"]["application/json"]["schema"]["$ref"] == "#/components/schemas/Error"


@pytest.mark.parametrize(
    "path,method",
    [
        ("/timelapse-analysis-save", "post"),
        ("/timelapse-analysis-load/{instance_id}", "get"),
    ],
)
def test_saved_analysis_openapi_uses_origin_membership_and_selector(path, method):
    operation = yaml.safe_load(OPENAPI.read_text())["paths"][path][method]
    assert "originating org" in operation["responses"]["403"]["description"]
    selector = next(parameter for parameter in operation["parameters"] if parameter.get("name") == "org_id")
    assert selector["in"] == "query"
    assert selector["schema"]["type"] == "string"


def test_successful_history_org_id_is_not_nullable():
    schema = yaml.safe_load(OPENAPI.read_text())["paths"]["/analysis/history"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]["properties"]["orgId"]
    assert schema["type"] == "string"
    assert not schema.get("nullable", False)


@pytest.mark.parametrize("path", ["/export/{instance_id}/{format}", "/timelapse-data/{instance_id}"])
def test_shared_evidence_contract_requires_org_access_and_explicit_outages(path):
    operation = yaml.safe_load(OPENAPI.read_text())["paths"][path]["get"]
    assert operation["security"] == [{"bearerAuth": []}]
    assert {"401", "404", "503"} <= set(operation["responses"])
    assert any(parameter.get("name") == "org_id" for parameter in operation["parameters"])


def test_no_legacy_module_names_in_docs():
    """Docs must not reference the old kml_satellite package name."""
    legacy_pattern = re.compile(r"kml_satellite/")
    docs_dir = ROOT / "docs"
    violations: list[str] = []
    for md_file in docs_dir.glob("*.md"):
        text = md_file.read_text()
        matches = legacy_pattern.findall(text)
        if matches:
            violations.append(f"{md_file.name}: {len(matches)} occurrence(s)")
    # Also check README
    readme_text = README.read_text()
    readme_matches = legacy_pattern.findall(readme_text)
    if readme_matches:
        violations.append(f"README.md: {len(readme_matches)} occurrence(s)")
    assert not violations, f"Legacy 'kml_satellite/' references found: {violations}"


def test_activity_reference_matches_registered_functions() -> None:
    tree = ast.parse((ROOT / "blueprints/pipeline/activities.py").read_text())
    registered = {
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(
            isinstance(decorator, ast.Call)
            and isinstance(decorator.func, ast.Attribute)
            and decorator.func.attr == "activity_trigger"
            for decorator in node.decorator_list
        )
    }
    reference = (ROOT / "docs/API_INTERFACE_REFERENCE.md").read_text()
    section = reference.split("## Activity Functions and Contracts", 1)[1].split("\n## ", 1)[0]
    documented = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.MULTILINE))
    assert documented == registered


@pytest.mark.parametrize("output", [None, {"status": "completed"}, {"status": "partial_imagery"}])
def test_openapi_describes_emitted_diagnostics_fields(output: dict[str, str] | None) -> None:
    from blueprints.pipeline._status import _durable_status_payload

    status = SimpleNamespace(
        instance_id="audit-run",
        name="treesight_orchestrator",
        runtime_status=SimpleNamespace(value="Completed"),
        created_time=datetime(2026, 9, 16, tzinfo=UTC),
        last_updated_time=datetime(2026, 9, 16, tzinfo=UTC),
        custom_status=None,
        output=output,
    )
    payload = _durable_status_payload(status)
    spec = yaml.safe_load(OPENAPI.read_text())
    schema = spec["paths"]["/orchestrator/{instance_id}"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    assert set(payload) == set(schema["properties"])
    assert set(payload) == set(schema["required"])
    assert "null" in schema["properties"]["customStatus"]["type"]
    output_schema = schema["properties"]["output"]
    assert {"type": "null"} in output_schema["oneOf"]
    if output is not None:
        summary = spec["components"]["schemas"]["PipelineSummary"]
        assert set(payload["output"]) <= set(summary["properties"])
        assert set(summary["required"]) <= set(payload["output"])


@pytest.mark.parametrize(
    "document",
    [
        "README.md",
        "docs/ARCHITECTURE_OVERVIEW.md",
        "docs/API_INTERFACE_REFERENCE.md",
        "docs/DATA_MODEL.md",
        "docs/ENRICHMENT_AOI_MODEL.md",
        "docs/SYSTEM_SPEC.md",
        "docs/3-tier-architecture.md",
        "docs/PRODUCTION_ROLLOUT_SPEC.md",
        "docs/OPERATIONS_RUNBOOK.md",
        "docs/adr/0003-three-bounded-contexts.md",
    ],
)
def test_canonical_document_links_resolve(document: str) -> None:
    path = ROOT / document
    destinations = re.findall(r"\[[^\]]+\]\(([^\s)]+)\)", path.read_text())
    missing = []
    for destination in destinations:
        parsed = urlsplit(destination)
        if parsed.scheme or parsed.netloc or (not parsed.path and not parsed.fragment):
            continue
        target = path if not parsed.path else path.parent / unquote(parsed.path)
        if not target.exists():
            missing.append(destination)
            continue
        if (
            parsed.fragment
            and target.suffix.lower() == ".md"
            and parsed.fragment not in _markdown_anchors(target.read_text())
        ):
            missing.append(destination)
    assert not missing, f"{document}: unresolved links {missing}"
