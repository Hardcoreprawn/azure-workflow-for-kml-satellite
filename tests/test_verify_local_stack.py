"""Tests for verify_local_stack.py's pure decision logic (#1411).

Live behaviour (hitting real containers, running the real pipeline) is
exercised by running the script itself against `make dev-all` — not
something worth mocking in unit tests, matching the convention in
tests/test_corpus_runner.py / tests/test_validate_blueprint_parity.py.
"""

from __future__ import annotations

import csv
import io
import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from verify_local_stack import EXPORT_FORMATS, summarize


@pytest.mark.parametrize("state, expected", [("running|healthy", True), ("running|unhealthy", False)])
def test_container_health_uses_project_service_labels(
    monkeypatch: pytest.MonkeyPatch, state: str, expected: bool
) -> None:
    from verify_local_stack import check_container_running

    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "test-project")
    with patch("verify_local_stack.subprocess.run") as run:
        run.side_effect = [
            subprocess.CompletedProcess([], 0, "container-id\n"),
            subprocess.CompletedProcess([], 0, state),
        ]
        assert check_container_running("func") is expected
    selection = run.call_args_list[0].args[0]
    assert "label=com.docker.compose.project=test-project" in selection
    assert "label=com.docker.compose.service=func" in selection
    assert run.call_args_list[1].args[0][-1] == "container-id"


def test_container_health_ignores_stale_stopped_container() -> None:
    from verify_local_stack import check_container_running

    def docker_result(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[1] == "ps":
            containers = "live-id\nstale-id\n" if "--all" in command else "live-id\n"
            return subprocess.CompletedProcess(command, 0, containers)
        return subprocess.CompletedProcess(command, 0, "running|healthy")

    with patch("verify_local_stack.subprocess.run", side_effect=docker_result):
        assert check_container_running("func")


@pytest.mark.parametrize("containers", ["", "first-live\nsecond-live\n"])
def test_container_health_rejects_missing_or_ambiguous_live_service(containers: str) -> None:
    from verify_local_stack import check_container_running

    with patch("verify_local_stack.subprocess.run", return_value=subprocess.CompletedProcess([], 0, containers)):
        assert not check_container_running("func")


class TestSummarize:
    def test_all_passed(self):
        failed, passed = summarize([("a", True), ("b", True)])
        assert failed == []
        assert passed is True

    def test_some_failed(self):
        failed, passed = summarize([("a", True), ("b", False), ("c", False)])
        assert failed == ["b", "c"]
        assert passed is False

    def test_empty_results_pass(self):
        failed, passed = summarize([])
        assert failed == []
        assert passed is True


class TestExportFormats:
    def test_covers_the_three_eudr_formats(self):
        assert set(EXPORT_FORMATS) == {"eudr-pdf", "eudr-geojson", "eudr-csv"}


def _api_denial_response(url: str, *, headers: object) -> httpx.Response:
    auth_headers = headers if isinstance(headers, dict) else {}
    if auth_headers.get("Authorization") == "Bearer wrong-user-token":
        return httpx.Response(403, json={"error": "Organisation membership required"})
    message = "Run not found" if "/api/orchestrator/" in url else "Pipeline not found or not complete"
    return httpx.Response(404 if auth_headers else 401, json={"error": message})


def _producer_exports(
    kml_bytes: bytes, instance_id: str = "run-1", *, failed_parcel: bool = False
) -> dict[str, httpx.Response]:
    from treesight.exports.csv import _build_eudr_csv
    from treesight.exports.geojson import _build_eudr_geojson
    from treesight.exports.pdf_audit import build_eudr_audit_pdf
    from treesight.parsers import parse_kml_lxml

    manifest = {
        "per_aoi_enrichment": [
            {"name": feature.name, "geometry": feature.geometry.model_dump(), "area_ha": 1.0}
            for feature in parse_kml_lxml(kml_bytes)
        ]
    }
    if failed_parcel:
        manifest["per_aoi_enrichment"][0] = {
            "name": manifest["per_aoi_enrichment"][0]["name"],
            "error": "enrichment unavailable",
        }
    return {
        fmt: httpx.Response(
            200,
            content=body,
            headers={
                "content-type": content_type,
                "content-disposition": f'attachment; filename="treesight_{instance_id}_{suffix}"',
            },
        )
        for fmt, content_type, suffix, body in (
            ("eudr-pdf", "application/pdf", "eudr_report.pdf", build_eudr_audit_pdf(manifest, instance_id)),
            ("eudr-geojson", "application/geo+json", "eudr.geojson", json.dumps(_build_eudr_geojson(manifest))),
            ("eudr-csv", "text/csv", "eudr.csv", _build_eudr_csv(manifest)),
        )
    }


def test_api_verifier_submits_fresh_parcel_identities_without_changing_geometry() -> None:
    from verify_local_stack import DEFAULT_KML, _api_verifier_kml

    from treesight.parsers import parse_kml_lxml

    original = DEFAULT_KML.read_bytes()
    first, first_names = _api_verifier_kml(original)
    second, second_names = _api_verifier_kml(original)
    assert set(first_names).isdisjoint(second_names)
    assert len(set(first_names)) == len(first_names) == 2
    for submitted, names in ((first, first_names), (second, second_names)):
        features = parse_kml_lxml(submitted)
        assert tuple(feature.name for feature in features) == names
        assert [feature.geometry for feature in features] == [feature.geometry for feature in parse_kml_lxml(original)]


@pytest.mark.parametrize("fmt", EXPORT_FORMATS)
@pytest.mark.parametrize("failed_parcel", [False, True])
def test_export_validator_accepts_current_producer_schema(fmt: str, failed_parcel: bool) -> None:
    from verify_local_stack import DEFAULT_KML, _valid_export_response

    from treesight.parsers import parse_kml_lxml

    kml = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml))
    response = _producer_exports(kml, failed_parcel=failed_parcel)[fmt]
    assert _valid_export_response(fmt, "run-1", response, parcel_names=parcels)
    assert not _valid_export_response(fmt, "run-1", response, parcel_names=("foreign-parcel",))


@pytest.mark.parametrize(
    "mutation", ["missing-column", "duplicate-column", "short-row", "bad-quote", "status", "duplicate-parcel"]
)
def test_export_csv_rejects_invalid_columns_rows_and_identities(mutation: str) -> None:
    from verify_local_stack import DEFAULT_KML, _valid_export_response

    from treesight.parsers import parse_kml_lxml

    kml = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml))
    response = _producer_exports(kml)["eudr-csv"]
    rows = list(csv.reader(io.StringIO(response.text)))
    if mutation == "missing-column":
        rows = [row[:-1] for row in rows]
    elif mutation == "duplicate-column":
        rows[0][-1] = rows[0][0]
    elif mutation == "short-row":
        rows[1] = rows[1][:-1]
    elif mutation == "status":
        rows[1][rows[0].index("determination_status")] = "unrelated"
    elif mutation == "duplicate-parcel":
        rows[2][0] = rows[1][0]
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    content = buf.getvalue().encode()
    if mutation == "bad-quote":
        content += b'"unterminated'
    invalid = httpx.Response(200, headers=response.headers, content=content)
    assert not _valid_export_response("eudr-csv", "run-1", invalid, parcel_names=parcels)


@pytest.mark.parametrize(
    "geometry",
    [
        {},
        None,
        {"type": "Point", "coordinates": [1, 2]},
        {"type": "Polygon", "coordinates": []},
        {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [1, 0], [0, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[181, 0], [182, 0], [182, 1], [181, 0]]]},
        {"type": "Polygon", "coordinates": [[["0", 0], [1, 0], [1, 1], [0, 0]]]},
        {"type": "Polygon", "coordinates": [[[False, 0], [1, 0], [1, 1], [0, 0]]]},
    ],
)
def test_export_geojson_rejects_invalid_success_geometry(geometry: object) -> None:
    from verify_local_stack import DEFAULT_KML, _valid_export_response

    from treesight.parsers import parse_kml_lxml

    kml = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml))
    response = _producer_exports(kml)["eudr-geojson"]
    payload = response.json()
    payload["features"][0]["geometry"] = geometry
    invalid = httpx.Response(200, headers=response.headers, json=payload)
    assert not _valid_export_response("eudr-geojson", "run-1", invalid, parcel_names=parcels)


def test_export_geojson_accepts_valid_body_above_default_json_contract_limit() -> None:
    from verify_local_stack import DEFAULT_KML, _valid_export_response

    from treesight.parsers import parse_kml_lxml

    kml = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml))
    response = _producer_exports(kml)["eudr-geojson"]
    payload = response.json()
    payload["features"][0]["properties"]["supporting_text"] = "x" * (70 * 1024)
    large_response = httpx.Response(200, headers=response.headers, json=payload)

    assert len(large_response.content) > 65_536
    assert _valid_export_response("eudr-geojson", "run-1", large_response, parcel_names=parcels)


def test_exports_stop_reading_at_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import verify_local_stack as verifier

    monkeypatch.setattr(verifier, "LOCAL_AUDIT_MAX_ARTIFACT_BYTES", 32)

    def chunks(*, chunk_size: int) -> Iterator[bytes]:
        assert chunk_size == 64 * 1024
        yield b"x" * 32
        yield b"x"
        pytest.fail("Oversized export must not be consumed")

    with patch("verify_local_stack.httpx.Client") as factory:
        response = factory.return_value.__enter__.return_value.stream.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_raw.side_effect = chunks
        with patch("verify_local_stack._valid_export_response") as validate:
            results = verifier.check_exports("run-1", token="verified-token", parcel_names=("parcel",))
        validate.assert_not_called()
    assert results == [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]


def test_exports_reject_gzip_body_that_exceeds_decoded_byte_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    import gzip

    import verify_local_stack as verifier

    monkeypatch.setattr(verifier, "LOCAL_AUDIT_MAX_ARTIFACT_BYTES", 32)
    oversized = gzip.compress(b"x" * 33)

    def handle(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=httpx.ByteStream(oversized),
            headers={
                "content-type": "application/geo+json",
                "content-disposition": 'attachment; filename="treesight_run-1_eudr.geojson"',
                "content-encoding": "gzip",
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with patch("verify_local_stack.httpx.Client") as factory:
            factory.return_value.__enter__.return_value = client
            results = verifier.check_exports("run-1", token="verified-token", parcel_names=("parcel",))

    assert results == [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]


def test_exports_accept_compressed_producer_responses() -> None:
    import gzip

    from verify_local_stack import DEFAULT_KML, check_exports

    from treesight.parsers import parse_kml_lxml

    kml = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml))
    exports = _producer_exports(kml)

    def handle(request: httpx.Request) -> httpx.Response:
        artifact = exports[request.url.path.rsplit("/", 1)[-1]]
        return httpx.Response(
            200,
            headers={**artifact.headers, "content-encoding": "gzip"},
            stream=httpx.ByteStream(gzip.compress(artifact.content)),
        )

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with patch("verify_local_stack.httpx.Client") as factory:
            factory.return_value.__enter__.return_value = client
            results = check_exports("run-1", token="verified-token", parcel_names=parcels)
    assert results == [(f"export:{fmt}", True) for fmt in EXPORT_FORMATS]


@pytest.mark.parametrize("encrypted", [False, True])
def test_export_pdf_rejects_empty_or_encrypted_document(encrypted: bool) -> None:
    from pypdf import PdfWriter
    from verify_local_stack import _valid_export_response

    writer = PdfWriter()
    if encrypted:
        writer.add_blank_page(width=100, height=100)
        writer.encrypt("test-password")
    buf = io.BytesIO()
    writer.write(buf)
    response = httpx.Response(
        200,
        content=buf.getvalue(),
        headers={
            "content-type": "application/pdf",
            "content-disposition": 'attachment; filename="treesight_run-1_eudr_report.pdf"',
        },
    )
    assert not _valid_export_response("eudr-pdf", "run-1", response, parcel_names=("parcel",))


@pytest.mark.parametrize("payload", [[], {}, {"type": "FeatureCollection", "features": []}])
def test_export_geojson_rejects_missing_collection_schema(payload: object) -> None:
    from verify_local_stack import _valid_export_response

    response = httpx.Response(
        200,
        json=payload,
        headers={
            "content-type": "application/geo+json",
            "content-disposition": 'attachment; filename="treesight_run-1_eudr.geojson"',
        },
    )
    assert not _valid_export_response("eudr-geojson", "run-1", response, parcel_names=("parcel",))


@pytest.mark.parametrize(
    "feature",
    [
        None,
        {"type": "Feature"},
        {"type": "Feature", "properties": {"parcel_name": "parcel"}, "geometry": "invalid"},
        {"type": "Feature", "properties": {"parcel_name": "parcel", "error": ""}, "geometry": None},
    ],
)
def test_export_geojson_rejects_missing_feature_schema(feature: object) -> None:
    from verify_local_stack import _valid_export_response

    response = httpx.Response(
        200,
        json={"type": "FeatureCollection", "features": [feature]},
        headers={
            "content-type": "application/geo+json",
            "content-disposition": 'attachment; filename="treesight_run-1_eudr.geojson"',
        },
    )
    assert not _valid_export_response("eudr-geojson", "run-1", response, parcel_names=("parcel",))


def test_exports_report_transport_failure_without_accepting_evidence() -> None:
    from verify_local_stack import check_exports

    with patch("verify_local_stack.httpx.Client") as factory:
        factory.return_value.__enter__.return_value.stream.side_effect = httpx.ConnectError("offline")
        results = check_exports("run-1", token="verified-token", parcel_names=("parcel",))
    assert results == [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]


def test_exports_use_authenticated_owned_run() -> None:
    from verify_local_stack import DEFAULT_KML, check_exports

    from treesight.parsers import parse_kml_lxml

    kml_bytes = DEFAULT_KML.read_bytes()
    parcels = tuple(feature.name for feature in parse_kml_lxml(kml_bytes))
    exports = _producer_exports(kml_bytes, "owned-run-id")

    with patch("verify_local_stack.httpx.Client") as client_factory:
        client = client_factory.return_value.__enter__.return_value
        client.stream.return_value.__enter__.side_effect = [
            httpx.Response(
                exports[fmt].status_code,
                headers=exports[fmt].headers,
                stream=httpx.ByteStream(exports[fmt].content),
            )
            for fmt in EXPORT_FORMATS
        ]

        results = check_exports(
            "owned-run-id", token="verified-token", api_base="http://api.test", parcel_names=parcels
        )

    assert all(ok for _, ok in results)
    assert len(client.stream.call_args_list) == len(EXPORT_FORMATS)
    for call in client.stream.call_args_list:
        assert call.kwargs["headers"] == {
            "Authorization": "Bearer verified-token",
            "Accept-Encoding": "identity",
        }
        assert call.args[:1] == ("GET",)
        assert call.args[1].startswith("http://api.test/api/export/owned-run-id/")


def test_exports_fail_closed_without_bearer_token() -> None:
    from verify_local_stack import check_exports

    with patch("verify_local_stack.httpx.Client") as client_factory:
        results = check_exports("owned-run-id", token="  ")

    assert results == [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]
    client_factory.assert_not_called()


def test_exports_fail_when_there_is_no_owned_run() -> None:
    from verify_local_stack import check_exports

    with patch("verify_local_stack.httpx.Client") as client_factory:
        results = check_exports(None, token="verified-token")

    assert results == [(f"export:{fmt}", False) for fmt in EXPORT_FORMATS]
    client_factory.assert_not_called()


@pytest.mark.parametrize(
    "fmt,content_type,content,disposition,expected",
    [
        ("eudr-pdf", "application/pdf", b"%PDF-1.7 document", 'filename="run-1.pdf"', False),
        ("eudr-pdf", "application/pdf", b"not a pdf", 'filename="run-1.pdf"', False),
        (
            "eudr-geojson",
            "application/geo+json",
            b'{"type":"FeatureCollection","features":[{"type":"Feature","geometry":{"type":"Point","coordinates":[1,2]},"properties":{}}]}',
            'filename="run-1.geojson"',
            False,
        ),
        (
            "eudr-geojson",
            "application/geo+json",
            b'{"type":"FeatureCollection","features":[]}',
            'filename="run-1.geojson"',
            False,
        ),
        ("eudr-csv", "text/csv", b"parcel,area\nA,1\n", 'filename="run-1.csv"', False),
        ("eudr-csv", "text/csv", b"parcel,area\n", 'filename="run-1.csv"', False),
        ("eudr-pdf", "application/pdf", b"%PDF-1.7 document", 'filename="other.pdf"', False),
        ("eudr-csv", "application/json", b"{}", 'filename="run-1.csv"', False),
        ("eudr-csv", "text/csv", b"\xff", 'filename="run-1.csv"', False),
        ("eudr-geojson", "application/json", b"{}", 'filename="run-1.geojson"', False),
        ("eudr-geojson", "application/geo+json", b"{", 'filename="run-1.geojson"', False),
        ("other", "application/octet-stream", b"data", 'filename="run-1.other"', False),
    ],
)
def test_export_response_requires_valid_run_artifact(
    fmt: str, content_type: str, content: bytes, disposition: str, expected: bool
) -> None:
    from verify_local_stack import _valid_export_response

    response = SimpleNamespace(
        status_code=200,
        headers={"content-type": content_type, "content-disposition": disposition},
        content=content,
    )

    assert _valid_export_response(fmt, "run-1", response, parcel_names=("A",)) is expected


def test_history_contains_completed_owned_run() -> None:
    from verify_local_stack import _history_contains_run

    payload = {"runs": [{"instanceId": "run-1", "runtimeStatus": "Completed"}]}

    assert _history_contains_run(payload, "run-1")
    assert not _history_contains_run(payload, "other-run")


@pytest.mark.parametrize("output_status,expected", [("completed", True), ("partial_imagery", False), ("failed", False)])
def test_pipeline_output_success_requires_completed_status(output_status: str, expected: bool) -> None:
    from verify_local_stack import _pipeline_output_is_complete

    assert _pipeline_output_is_complete({"status": output_status}) is expected


@pytest.mark.parametrize("status_code,expected", [(404, True), (403, False), (401, False)])
def test_authenticated_run_denial_requires_non_disclosing_404(status_code: int, expected: bool) -> None:
    from verify_local_stack import _run_denial_is_hidden

    assert _run_denial_is_hidden(status_code) is expected


def test_orgless_run_denial_requires_exact_membership_403() -> None:
    from verify_local_stack import _is_org_membership_denial

    response = httpx.Response(403, json={"error": "Organisation membership required"})
    assert _is_org_membership_denial(response)

    unexpected_error = httpx.Response(403, json={"error": "Run not found"})
    assert not _is_org_membership_denial(unexpected_error)

    wrong_status = httpx.Response(404, json={"error": "Organisation membership required"})
    assert not _is_org_membership_denial(wrong_status)


def test_api_access_denials_distinguish_orgless_and_wrong_org_identities() -> None:
    from verify_local_stack import _check_api_access_denials

    def get_response(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        del timeout
        authorization = headers.get("Authorization", "")
        if "wrong-user-token" in authorization:
            return httpx.Response(403, json={"error": "Organisation membership required"})
        if "wrong-org-token" in authorization:
            message = "Run not found" if "/orchestrator/" in url else "Pipeline not found or not complete"
            return httpx.Response(404, json={"error": message})
        return httpx.Response(401)

    client = SimpleNamespace(get=get_response)
    results = _check_api_access_denials(
        client,
        "http://orch.test",
        "run-1",
        "wrong-user-token",
        "wrong-org-token",
    )

    assert results
    assert all(passed for _, passed in results)


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (200, {"user_id": "anonymous"}, True),
        (404, {"error": "User not found"}, True),
        (404, {"error": "Route not found"}, False),
        (503, {"error": "Cosmos DB is not available"}, False),
    ],
)
def test_cosmos_probe_uses_org_independent_profile_read(status_code, payload, expected):
    from verify_local_stack import ORCH_BASE, check_cosmos

    client = MagicMock()
    client.__enter__.return_value = client
    client.get.return_value = httpx.Response(status_code, json=payload)
    with patch("verify_local_stack.httpx.Client", return_value=client):
        results = check_cosmos()

    assert results == [("cosmos:orchestrator", expected)]
    client.get.assert_called_once_with(f"{ORCH_BASE}/api/user", timeout=10.0)


def test_get_history_requires_org_identity() -> None:
    from verify_local_stack import _get_history

    client = SimpleNamespace(
        get=MagicMock(
            return_value=SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {"orgId": ""},
            )
        )
    )

    with pytest.raises(ValueError, match="missing its organisation identity"):
        _get_history(client, "http://orch.test", "verified-token")


def test_load_api_only_tokens_returns_none_when_local_issuer_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from verify_local_stack import _load_api_only_tokens

    monkeypatch.setenv("VERIFY_LOCAL_CIAM_TOKEN_URL", "")
    for name in (
        "VERIFY_BEARER_TOKEN",
        "VERIFY_WRONG_USER_BEARER_TOKEN",
        "VERIFY_WRONG_ORG_BEARER_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)

    assert _load_api_only_tokens() is None


@pytest.mark.parametrize(
    "payload,error",
    [
        ([], "invalid response"),
        ({"owner": "owner-token"}, "missing an identity token"),
    ],
)
def test_load_api_only_tokens_rejects_invalid_issuer_response(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
    error: str,
) -> None:
    from verify_local_stack import _load_api_only_tokens

    for name in (
        "VERIFY_BEARER_TOKEN",
        "VERIFY_WRONG_USER_BEARER_TOKEN",
        "VERIFY_WRONG_ORG_BEARER_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERIFY_LOCAL_CIAM_TOKEN_URL", "http://issuer.test/tokens")
    response = SimpleNamespace(json=lambda: payload, raise_for_status=lambda: None)
    with patch("verify_local_stack.httpx.get", return_value=response):
        with pytest.raises(ValueError, match=error):
            _load_api_only_tokens()


def test_ensure_api_verifier_org_recovers_conflict_by_reading_membership() -> None:
    from verify_local_stack import _ensure_api_verifier_org

    client = SimpleNamespace(
        get=MagicMock(
            side_effect=[
                SimpleNamespace(json=lambda: {"org": None}, raise_for_status=lambda: None),
                SimpleNamespace(json=lambda: {"org": {"org_id": "raced-org"}}, raise_for_status=lambda: None),
            ]
        ),
        post=MagicMock(return_value=SimpleNamespace(status_code=409)),
    )

    assert (
        _ensure_api_verifier_org(
            client,
            api_base="http://orch.test",
            token="verified-token",
            name="Local verifier owner",
        )
        == "raced-org"
    )
    assert client.get.call_count == 2


def test_ensure_api_verifier_org_rejects_response_without_id() -> None:
    from verify_local_stack import _ensure_api_verifier_org

    client = SimpleNamespace(
        get=MagicMock(return_value=SimpleNamespace(json=lambda: {"org": {}}, raise_for_status=lambda: None)),
        post=MagicMock(),
    )

    with pytest.raises(ValueError, match="missing its id"):
        _ensure_api_verifier_org(
            client,
            api_base="http://orch.test",
            token="verified-token",
            name="Local verifier owner",
        )


def test_wrong_user_helper_requires_no_org_membership() -> None:
    from verify_local_stack import _verify_api_identity_without_org

    client = SimpleNamespace(
        get=MagicMock(return_value=SimpleNamespace(json=lambda: {"org": None}, raise_for_status=lambda: None))
    )
    _verify_api_identity_without_org(client, api_base="http://orch.test", token="verified-token")

    client.get.return_value.json = lambda: {"org": {"org_id": "unexpected-org"}}
    with pytest.raises(ValueError, match="must not belong to an organization"):
        _verify_api_identity_without_org(client, api_base="http://orch.test", token="verified-token")


def test_api_only_mode_skips_full_stack_checks() -> None:
    from verify_local_stack import main

    with (
        patch("verify_local_stack.check_api_only_journey", return_value=[("api-only:journey", True)]) as journey,
        patch("verify_local_stack.check_service_health") as full_stack_check,
        patch("verify_local_stack.check_website") as website_check,
    ):
        assert main(["--api-only"]) == 0

    journey.assert_called_once_with()
    full_stack_check.assert_not_called()
    website_check.assert_not_called()


def test_full_mode_runs_the_existing_verification_slices() -> None:
    from verify_local_stack import main

    passed = [("check", True)]
    with (
        patch("verify_local_stack.check_service_health", return_value=passed) as service_health,
        patch("verify_local_stack.check_parity", return_value=passed) as parity,
        patch("verify_local_stack.check_storage", return_value=passed) as storage,
        patch("verify_local_stack.check_cosmos", return_value=passed) as cosmos,
        patch("verify_local_stack.check_pipeline", return_value=(passed, "internal-run")) as pipeline,
        patch("verify_local_stack.check_api_only_journey", return_value=passed) as api_journey,
        patch("verify_local_stack.check_website", return_value=passed) as website,
        patch("verify_local_stack.check_event_grid_relay", return_value=passed) as relay,
        patch("verify_local_stack.check_ollama", return_value=passed) as ollama,
    ):
        assert main([]) == 0

    for check in (service_health, parity, storage, cosmos, pipeline, website, relay, ollama):
        check.assert_called_once()
    api_journey.assert_not_called()


def test_load_api_only_tokens_from_local_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    from verify_local_stack import _load_api_only_tokens

    for name in (
        "VERIFY_BEARER_TOKEN",
        "VERIFY_WRONG_USER_BEARER_TOKEN",
        "VERIFY_WRONG_ORG_BEARER_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERIFY_LOCAL_CIAM_TOKEN_URL", "http://issuer.test/tokens")
    response = SimpleNamespace(
        json=lambda: {"owner": "owner-jwt", "wrong_user": "wrong-user-jwt", "wrong_org": "wrong-org-jwt"},
        raise_for_status=lambda: None,
    )

    with patch("verify_local_stack.httpx.get", return_value=response) as get:
        assert _load_api_only_tokens() == ("owner-jwt", "wrong-user-jwt", "wrong-org-jwt")

    get.assert_called_once_with("http://issuer.test/tokens", timeout=5.0, trust_env=False)


def test_ensure_api_verifier_org_creates_missing_org() -> None:
    from verify_local_stack import _ensure_api_verifier_org

    client = SimpleNamespace(
        get=MagicMock(
            return_value=SimpleNamespace(
                json=lambda: {"org": None},
                raise_for_status=lambda: None,
            )
        ),
        post=MagicMock(
            return_value=SimpleNamespace(
                status_code=201,
                json=lambda: {"org": {"org_id": "created-org"}},
                raise_for_status=lambda: None,
            )
        ),
    )

    assert (
        _ensure_api_verifier_org(
            client,
            api_base="http://orch.test",
            token="verified-token",
            name="Local verifier owner",
        )
        == "created-org"
    )
    client.get.assert_called_once_with(
        "http://orch.test/api/org",
        headers={"Authorization": "Bearer verified-token"},
        timeout=10.0,
    )
    client.post.assert_called_once_with(
        "http://orch.test/api/org",
        headers={"Authorization": "Bearer verified-token"},
        json={"name": "Local verifier owner"},
        timeout=10.0,
    )


def test_ensure_api_verifier_org_reuses_existing_membership() -> None:
    from verify_local_stack import _ensure_api_verifier_org

    client = SimpleNamespace(
        get=MagicMock(
            return_value=SimpleNamespace(
                json=lambda: {"org": {"id": "existing-org"}},
                raise_for_status=lambda: None,
            )
        ),
        post=MagicMock(),
    )

    assert (
        _ensure_api_verifier_org(
            client,
            api_base="http://orch.test",
            token="verified-token",
            name="Local verifier owner",
        )
        == "existing-org"
    )
    client.post.assert_not_called()


@pytest.fixture
def api_journey_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    import verify_local_stack as verifier

    real_check_exports = verifier.check_exports
    monkeypatch.setenv("VERIFY_BEARER_TOKEN", "owner-token")
    monkeypatch.setenv("VERIFY_WRONG_USER_BEARER_TOKEN", "wrong-user-token")
    monkeypatch.setenv("VERIFY_WRONG_ORG_BEARER_TOKEN", "wrong-org-token")
    monkeypatch.setattr(verifier, "ORCH_BASE", "http://orch.test/")
    histories = [
        {"orgId": "owner-org", "runs": []},
        {"orgId": "wrong-org", "runs": []},
        {"orgId": "owner-org", "runs": [{"instanceId": "run-1", "runtimeStatus": "Completed"}]},
        {"orgId": "wrong-org", "runs": []},
    ]

    def denied_response(url: str, **kwargs: object) -> httpx.Response:
        return _api_denial_response(url, headers=kwargs.get("headers"))

    with (
        patch("verify_local_stack.httpx.Client") as client_factory,
        patch("verify_local_stack._verify_api_identity_without_org"),
        patch("verify_local_stack._get_history", side_effect=histories) as history,
        patch("verify_local_stack.mint_upload_token", return_value={"submissionId": "run-1", "sasUrl": "sas"}),
        patch("verify_local_stack._upload_api_kml") as upload,
        patch("verify_local_stack.poll_orchestrator", return_value={"runtimeStatus": "Completed"}),
        patch(
            "verify_local_stack.verify_completed_output_shape",
            return_value={"status": "completed", "artifacts": {"manifest": "run-1/manifest.json"}},
        ),
        patch("verify_local_stack._collect_artifact_paths", return_value=["run-1/manifest.json"]),
        patch("verify_local_stack.check_exports", return_value=[(f"export:{fmt}", True) for fmt in EXPORT_FORMATS]),
    ):
        client = client_factory.return_value.__enter__.return_value
        client.get.side_effect = denied_response
        yield SimpleNamespace(
            run=verifier.check_api_only_journey,
            histories=histories,
            history=history,
            client=client,
            denied_response=denied_response,
            upload=upload,
            check_exports=real_check_exports,
        )


@pytest.mark.parametrize(
    "fmt,body",
    [
        ("eudr-pdf", b"%PDF-"),
        ("eudr-csv", b"unrelated\nforeign-data\n"),
        (
            "eudr-geojson",
            b'{"type":"FeatureCollection","features":[{"type":"Feature","geometry":{},"properties":{}}]}',
        ),
        ("eudr-pdf", None),
        ("eudr-csv", None),
        ("eudr-geojson", None),
    ],
)
def test_api_journey_rejects_malformed_exports(
    api_journey_probe: SimpleNamespace, fmt: str, body: bytes | None
) -> None:
    def response(url: str, **kwargs: object) -> httpx.Response:
        if "owner-token" in str(kwargs["headers"]):
            exports = _producer_exports(api_journey_probe.upload.call_args.kwargs["kml_bytes"])
            artifact = exports[url.rsplit("/", 1)[-1]]
            if url.endswith(f"/{fmt}"):
                if body is None:
                    import verify_local_stack as verifier

                    # A valid old body with current download headers must still fail.
                    stale = _producer_exports(verifier.DEFAULT_KML.read_bytes(), "stale-run")[fmt]
                    return httpx.Response(200, content=stale.content, headers=artifact.headers)
                return httpx.Response(200, content=body, headers=artifact.headers)
            return artifact
        return api_journey_probe.denied_response(url, **kwargs)

    @contextmanager
    def stream(method: str, url: str, **kwargs: object) -> Iterator[httpx.Response]:
        source = response(url, **kwargs)
        yield httpx.Response(
            source.status_code,
            headers=source.headers,
            stream=httpx.ByteStream(source.content),
        )

    api_journey_probe.client.get.side_effect = response
    api_journey_probe.client.stream.side_effect = stream
    with patch("verify_local_stack.check_exports", api_journey_probe.check_exports):
        results = api_journey_probe.run()

    assert (f"export:{fmt}", False) in results
    assert ("api-only:journey", False) in results


def test_api_journey_accepts_producer_exports(api_journey_probe: SimpleNamespace) -> None:
    @contextmanager
    def stream(method: str, url: str, **kwargs: object) -> Iterator[httpx.Response]:
        exports = _producer_exports(api_journey_probe.upload.call_args.kwargs["kml_bytes"])
        source = exports[url.rsplit("/", 1)[-1]]
        yield httpx.Response(
            source.status_code,
            headers=source.headers,
            stream=httpx.ByteStream(source.content),
        )

    api_journey_probe.client.stream.side_effect = stream
    with patch("verify_local_stack.check_exports", api_journey_probe.check_exports):
        assert ("api-only:journey", True) in api_journey_probe.run()


def test_api_journey_rejects_owner_run_in_foreign_history(api_journey_probe: SimpleNamespace) -> None:
    api_journey_probe.histories[-1]["runs"] = [
        {"instanceId": "run-1", "runtimeStatus": "Completed", "artifacts": {"manifest": "run-1/manifest.json"}}
    ]

    results = api_journey_probe.run()

    assert ("api-only:journey", False) in results
    assert ("api-only:wrong-org-history-verification", False) in results


def test_api_journey_rejects_owner_active_run_in_foreign_history(api_journey_probe: SimpleNamespace) -> None:
    api_journey_probe.histories[-1]["activeRun"] = {
        "instanceId": "run-1",
        "runtimeStatus": "Running",
        "artifacts": {"manifest": "run-1/manifest.json"},
    }

    results = api_journey_probe.run()

    assert ("api-only:wrong-org-history-verification", False) in results
    assert ("api-only:journey", False) in results


def test_api_journey_accepts_unrelated_foreign_active_run(api_journey_probe: SimpleNamespace) -> None:
    api_journey_probe.histories[-1]["activeRun"] = {"instanceId": "foreign-run", "runtimeStatus": "Running"}

    assert ("api-only:journey", True) in api_journey_probe.run()


@pytest.mark.parametrize(
    "route,raw",
    [
        (
            "orchestrator/run-1",
            b'{"error":{"instanceId":"run-1","artifacts":{"manifest":"run-1/manifest.json"}},"error":"Run not found"}',
        ),
        (
            "export/run-1/eudr-csv",
            b'{"error":{"instanceId":"run-1"},"error":"Pipeline not found or not complete"}',
        ),
    ],
)
def test_api_journey_rejects_duplicate_json_keys_in_foreign_404(
    api_journey_probe: SimpleNamespace, route: str, raw: bytes
) -> None:
    def leaking_response(url: str, **kwargs: object) -> httpx.Response:
        if url == f"http://orch.test/api/{route}" and kwargs["headers"] == {"Authorization": "Bearer wrong-org-token"}:
            return httpx.Response(404, content=raw, headers={"content-type": "application/json"})
        return api_journey_probe.denied_response(url, **kwargs)

    api_journey_probe.client.get.side_effect = leaking_response

    assert ("api-only:journey", False) in api_journey_probe.run()


@pytest.mark.parametrize(
    "foreign_history",
    [
        {"orgId": "wrong-org", "runs": [{"instanceId": "run-1", "runtimeStatus": "Running"}]},
        {"orgId": "owner-org", "runs": []},
        {"orgId": "wrong-org"},
    ],
)
def test_api_journey_rejects_invalid_post_completion_foreign_history(
    api_journey_probe: SimpleNamespace, foreign_history: dict[str, object]
) -> None:
    api_journey_probe.histories[-1].clear()
    api_journey_probe.histories[-1].update(foreign_history)

    assert ("api-only:journey", False) in api_journey_probe.run()


@pytest.mark.parametrize("identity", ["anonymous", "wrong-user", "wrong-org"])
@pytest.mark.parametrize("route", ["orchestrator/run-1", *(f"export/run-1/{fmt}" for fmt in EXPORT_FORMATS)])
def test_api_journey_rejects_access_on_each_protected_run_route(
    api_journey_probe: SimpleNamespace, identity: str, route: str
) -> None:
    target_headers = {} if identity == "anonymous" else {"Authorization": f"Bearer {identity}-token"}

    def leaked_response(url: str, **kwargs: object) -> SimpleNamespace:
        if url == f"http://orch.test/api/{route}" and kwargs["headers"] == target_headers:
            return SimpleNamespace(status_code=200)
        return api_journey_probe.denied_response(url, **kwargs)

    api_journey_probe.client.get.side_effect = leaked_response

    assert ("api-only:journey", False) in api_journey_probe.run()


@pytest.mark.parametrize("status_code", [401, 403, 503])
def test_api_journey_requires_canonical_foreign_status_denial(
    api_journey_probe: SimpleNamespace, status_code: int
) -> None:
    def noncanonical_response(url: str, **kwargs: object) -> SimpleNamespace:
        if url.endswith("/api/orchestrator/run-1") and kwargs["headers"] == {"Authorization": "Bearer wrong-org-token"}:
            return SimpleNamespace(status_code=status_code)
        return api_journey_probe.denied_response(url, **kwargs)

    api_journey_probe.client.get.side_effect = noncanonical_response

    assert ("api-only:journey", False) in api_journey_probe.run()


def test_api_journey_rejects_run_details_in_foreign_404(api_journey_probe: SimpleNamespace) -> None:
    def leaking_response(url: str, **kwargs: object) -> httpx.Response:
        if url.endswith("/api/orchestrator/run-1") and kwargs["headers"] == {"Authorization": "Bearer wrong-org-token"}:
            return httpx.Response(404, json={"error": "Run run-1 not found"})
        return api_journey_probe.denied_response(url, **kwargs)

    api_journey_probe.client.get.side_effect = leaking_response

    assert ("api-only:journey", False) in api_journey_probe.run()


def test_api_journey_checks_foreign_history_after_completion_and_all_denial_routes(
    api_journey_probe: SimpleNamespace,
) -> None:
    assert ("api-only:journey", True) in api_journey_probe.run()
    assert [call.args[2] for call in api_journey_probe.history.call_args_list] == [
        "owner-token",
        "wrong-org-token",
        "owner-token",
        "wrong-org-token",
    ]
    assert {
        (call.args[0], tuple(call.kwargs["headers"].items())) for call in api_journey_probe.client.get.call_args_list
    } == {
        (f"http://orch.test/api/{route}", headers)
        for route in ["orchestrator/run-1", *(f"export/run-1/{fmt}" for fmt in EXPORT_FORMATS)]
        for headers in [
            (),
            (("Authorization", "Bearer wrong-user-token"),),
            (("Authorization", "Bearer wrong-org-token"),),
        ]
    }


def test_api_only_journey_checks_owned_run_and_negative_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    import verify_local_stack as verifier

    monkeypatch.setenv("VERIFY_BEARER_TOKEN", "owner-token")
    monkeypatch.setenv("VERIFY_WRONG_USER_BEARER_TOKEN", "wrong-user-token")
    monkeypatch.setenv("VERIFY_WRONG_ORG_BEARER_TOKEN", "wrong-org-token")
    monkeypatch.setattr(verifier, "ORCH_BASE", "http://orch.test/")
    output = {
        "status": "completed",
        "artifacts": {"manifest": "run-1/manifest.json"},
    }
    histories = [
        {"orgId": "owner-org"},
        {"orgId": "wrong-org"},
        {"orgId": "owner-org", "runs": [{"instanceId": "run-1", "runtimeStatus": "Completed"}]},
        {"orgId": "wrong-org", "runs": []},
    ]
    with (
        patch("verify_local_stack.httpx.Client") as client_factory,
        patch("verify_local_stack._verify_api_identity_without_org") as verify_unassigned,
        patch("verify_local_stack._get_history", side_effect=histories),
        patch("verify_local_stack.mint_upload_token", return_value={"submissionId": "run-1", "sasUrl": "sas"}) as mint,
        patch("verify_local_stack._upload_api_kml") as upload,
        patch("verify_local_stack.poll_orchestrator", return_value={"runtimeStatus": "Completed"}) as poll,
        patch("verify_local_stack.verify_completed_output_shape", return_value=output),
        patch("verify_local_stack._collect_artifact_paths", return_value=["run-1/manifest.json"]),
        patch(
            "verify_local_stack.check_exports", return_value=[(f"export:{fmt}", True) for fmt in EXPORT_FORMATS]
        ) as exports,
    ):
        client = client_factory.return_value.__enter__.return_value
        client.get.side_effect = lambda url, **kwargs: _api_denial_response(url, headers=kwargs["headers"])
        results = verifier.check_api_only_journey()

    assert all(ok for _, ok in results)
    assert ("api-only:journey", True) in results
    assert mint.call_args.kwargs["token"] == "owner-token"
    assert mint.call_args.kwargs["eudr_mode"] is True
    upload.assert_called_once()
    verify_unassigned.assert_called_once_with(
        client,
        api_base="http://orch.test",
        token="wrong-user-token",
    )
    assert poll.call_args.kwargs["token"] == "owner-token"
    assert poll.call_args.kwargs["api_base"] == "http://orch.test"
    from treesight.parsers import parse_kml_lxml

    parcels = tuple(feature.name for feature in parse_kml_lxml(upload.call_args.kwargs["kml_bytes"]))
    exports.assert_called_once_with("run-1", token="owner-token", api_base="http://orch.test", parcel_names=parcels)
    assert [call.kwargs["headers"] for call in client.get.call_args_list] == [
        *([{}] * 4),
        *([{"Authorization": "Bearer wrong-user-token"}] * 4),
        *([{"Authorization": "Bearer wrong-org-token"}] * 4),
    ]


def test_api_only_journey_uses_local_issuer_and_distinct_membership_controls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import verify_local_stack as verifier

    for name in (
        "VERIFY_BEARER_TOKEN",
        "VERIFY_WRONG_USER_BEARER_TOKEN",
        "VERIFY_WRONG_ORG_BEARER_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("VERIFY_LOCAL_CIAM_TOKEN_URL", "http://issuer.test/tokens")
    monkeypatch.setattr(verifier, "ORCH_BASE", "http://orch.test/")
    output = {"status": "completed", "artifacts": {"manifest": "run-local/manifest.json"}}
    histories = [
        {"orgId": "owner-org"},
        {"orgId": "wrong-org"},
        {"orgId": "owner-org", "runs": [{"instanceId": "run-local", "runtimeStatus": "Completed"}]},
        {"orgId": "wrong-org", "runs": []},
    ]
    token_response = SimpleNamespace(
        json=lambda: {"owner": "owner-token", "wrong_user": "wrong-user-token", "wrong_org": "wrong-org-token"},
        raise_for_status=lambda: None,
    )
    with (
        patch("verify_local_stack.httpx.get", return_value=token_response) as issue_tokens,
        patch("verify_local_stack.httpx.Client") as client_factory,
        patch("verify_local_stack._ensure_api_verifier_org", side_effect=["owner-org", "wrong-org"]) as ensure_org,
        patch("verify_local_stack._verify_api_identity_without_org") as verify_unassigned,
        patch("verify_local_stack._get_history", side_effect=histories) as history,
        patch("verify_local_stack.mint_upload_token", return_value={"submissionId": "run-local", "sasUrl": "sas"}),
        patch("verify_local_stack._upload_api_kml"),
        patch("verify_local_stack.poll_orchestrator", return_value={"runtimeStatus": "Completed"}),
        patch("verify_local_stack.verify_completed_output_shape", return_value=output),
        patch("verify_local_stack._collect_artifact_paths", return_value=["run-local/manifest.json"]),
        patch("verify_local_stack.check_exports", return_value=[(f"export:{fmt}", True) for fmt in EXPORT_FORMATS]),
    ):
        client = client_factory.return_value.__enter__.return_value
        client.get.side_effect = lambda url, **kwargs: _api_denial_response(url, headers=kwargs["headers"])
        results = verifier.check_api_only_journey()

    assert all(ok for _, ok in results)
    issue_tokens.assert_called_once_with("http://issuer.test/tokens", timeout=5.0, trust_env=False)
    assert [call.kwargs["token"] for call in ensure_org.call_args_list] == ["owner-token", "wrong-org-token"]
    verify_unassigned.assert_called_once_with(
        client,
        api_base="http://orch.test",
        token="wrong-user-token",
    )
    assert [call.args[2] for call in history.call_args_list] == [
        "owner-token",
        "wrong-org-token",
        "owner-token",
        "wrong-org-token",
    ]


def test_api_only_journey_reports_partial_failure_without_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import httpx
    import verify_local_stack as verifier

    monkeypatch.setenv("VERIFY_BEARER_TOKEN", "private-owner-token")
    monkeypatch.setenv("VERIFY_WRONG_USER_BEARER_TOKEN", "private-wrong-user-token")
    monkeypatch.setenv("VERIFY_WRONG_ORG_BEARER_TOKEN", "private-wrong-org-token")
    with (
        patch("verify_local_stack.httpx.Client"),
        patch("verify_local_stack._get_history", side_effect=httpx.ConnectError("offline")),
    ):
        results = verifier.check_api_only_journey()

    assert results == [
        ("api-only:owner-identity-validation", False),
        ("api-only:journey", False),
    ]
    output = capsys.readouterr().out
    assert "owner identity validation" in output
    assert "ConnectError" in output
    assert "private-owner-token" not in output
    assert "private-wrong-user-token" not in output
    assert "private-wrong-org-token" not in output


def test_api_only_journey_requires_all_identity_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    from verify_local_stack import check_api_only_journey

    monkeypatch.setenv("VERIFY_LOCAL_CIAM_TOKEN_URL", "")
    for name in (
        "VERIFY_BEARER_TOKEN",
        "VERIFY_WRONG_USER_BEARER_TOKEN",
        "VERIFY_WRONG_ORG_BEARER_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)

    with patch("verify_local_stack.httpx.Client") as client_factory:
        results = check_api_only_journey()

    assert results == [("api-only:journey", False)]
    client_factory.assert_not_called()
