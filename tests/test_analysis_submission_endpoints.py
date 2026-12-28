"""Tests for signed-in analysis submission endpoints."""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import azure.functions as func
import pytest
from azure.core.exceptions import ResourceNotFoundError

from tests.conftest import TEST_LOCAL_ORIGIN, make_test_request
from treesight.constants import DEFAULT_INPUT_CONTAINER

PIPELINE_PKG = Path(__file__).resolve().parent.parent / "blueprints" / "pipeline"
_ORG_123 = {"org_id": "org-123", "members": [{"user_id": "user-123"}]}


def test_diagnostics_anonymous_denied_before_status_or_telemetry():
    from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

    req = func.HttpRequest(
        method="GET",
        url="/api/orchestrator/private",
        headers={},
        params={},
        route_params={"instance_id": "private"},
        body=b"",
    )
    client = MagicMock()
    client.get_status = AsyncMock()
    with (
        patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "anonymous", None)),
        patch("blueprints.pipeline.diagnostics._fetch_instance_telemetry_hint") as telemetry,
        patch("treesight.storage.cosmos.query_items") as records,
    ):
        response = asyncio.run(_build_orchestrator_status_response(req, client))
    assert response.status_code == 401
    client.get_status.assert_not_awaited()
    telemetry.assert_not_called()
    records.assert_not_called()


def test_analysis_submission_requires_a_principal_before_org_access():
    from blueprints.pipeline.submission import _submission_auth_context

    req = _make_req("/api/analysis/submit", auth_header=None)
    with patch("blueprints.pipeline.submission.check_auth", return_value=({}, "anonymous", None)):
        _user_id, _active_org, auth_error = _submission_auth_context(req)

    assert auth_error is not None
    assert auth_error.status_code == 401


def test_analysis_submission_maps_required_membership_to_403():
    from blueprints._helpers import OrgMembershipRequiredError
    from blueprints.pipeline.submission import _submission_auth_context

    req = _make_req("/api/analysis/submit")
    with patch(
        "blueprints.pipeline.submission.check_auth",
        side_effect=OrgMembershipRequiredError("Organisation membership required"),
    ) as check_auth:
        _user_id, _active_org, auth_error = _submission_auth_context(req)

    assert auth_error is not None
    assert auth_error.status_code == 403
    check_auth.assert_called_once_with(req, org_policy="required")


def test_quota_resolution_does_not_reresolve_missing_active_org():
    from blueprints.pipeline.submission import _resolve_quota

    req = func.HttpRequest(
        method="POST",
        url="/api/analysis/submit",
        headers={},
        body=b"{}",
    )
    with (
        patch("treesight.security.orgs.get_user_org", return_value={"org_id": "default-org"}) as get_org,
        patch("blueprints.pipeline.submission.reserve_run") as reserve,
    ):
        reserved, org_id, error = _resolve_quota(
            "user-123",
            {},
            "submission-1",
            req,
            active_org=None,
        )

    assert reserved is False
    assert org_id == ""
    assert error is not None
    assert error.status_code == 403
    get_org.assert_not_called()
    reserve.assert_not_called()


@pytest.mark.parametrize("failure", ["membership", "records"])
def test_diagnostics_outage_stops_before_durable_and_telemetry(failure):
    from blueprints.pipeline.diagnostics import _build_orchestrator_status_response
    from blueprints.pipeline.history import RunRecordLookupError

    req = func.HttpRequest(
        method="GET",
        url="/api/orchestrator/private",
        headers={},
        params={},
        route_params={"instance_id": "private"},
        body=b"",
    )
    client = MagicMock()
    client.get_status = AsyncMock()
    with (
        patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "user-123", _ORG_123)) as auth,
        patch("blueprints.pipeline.diagnostics.get_pipeline_limiter") as limiter,
        patch(
            "blueprints.pipeline.history.get_run_record_by_instance_id", side_effect=RunRecordLookupError("unavailable")
        ),
        patch("blueprints.pipeline.diagnostics._fetch_instance_telemetry_hint") as telemetry,
    ):
        if failure == "membership":
            auth.side_effect = OSError("membership unavailable")
        limiter.return_value.is_allowed.return_value = True
        response = asyncio.run(_build_orchestrator_status_response(req, client))
    assert response.status_code == 503
    client.get_status.assert_not_awaited()
    telemetry.assert_not_called()


@pytest.mark.parametrize("record", [None, {"org_id": "other-org"}, {"user_id": "user-123"}])
def test_diagnostics_unauthorized_origin_hidden_before_durable(record):
    from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

    req = func.HttpRequest(
        method="GET",
        url="/api/orchestrator/private",
        headers={},
        params={},
        route_params={"instance_id": "private"},
        body=b"",
    )
    client = MagicMock()
    client.get_status = AsyncMock()
    with (
        patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "user-123", _ORG_123)),
        patch("blueprints.pipeline.diagnostics.get_pipeline_limiter") as limiter,
        patch("blueprints.pipeline.history.get_run_record_by_instance_id", return_value=record),
        patch("blueprints.pipeline.diagnostics._fetch_instance_telemetry_hint") as telemetry,
    ):
        limiter.return_value.is_allowed.return_value = True
        response = asyncio.run(_build_orchestrator_status_response(req, client))
    assert response.status_code == 404
    client.get_status.assert_not_awaited()
    telemetry.assert_not_called()


@pytest.mark.parametrize(
    ("run_record", "lookup_fails", "expected_status"),
    [
        (None, True, 503),
        (None, False, 404),
        ({"org_id": "other-org"}, False, 403),
    ],
)
def test_annotation_run_lookup_distinguishes_outage_absence_and_denial(run_record, lookup_fails, expected_status):
    from blueprints.pipeline.annotations import _fetch_and_authorise
    from blueprints.pipeline.history import RunRecordLookupError

    req = func.HttpRequest(method="POST", url="/api/analysis/notes", headers={}, body=b"")
    with patch(
        "blueprints.pipeline.annotations.get_run_record_by_instance_id",
        side_effect=RunRecordLookupError("unavailable") if lookup_fails else None,
        return_value=run_record,
    ) as get_run:
        run, error = _fetch_and_authorise(
            "instance-1",
            "user-123",
            req,
            active_org={"org_id": "org-123", "members": [{"user_id": "user-123"}]},
        )

    assert run is None
    assert error is not None
    assert error.status_code == expected_status
    get_run.assert_called_once_with("instance-1", raise_on_error=True)


def _make_req(
    url: str,
    body: dict[str, object] | None = None,
    *,
    method: str = "POST",
    params: dict[str, str] | None = None,
    auth_header: str | None = "Bearer fake-token",
) -> func.HttpRequest:
    payload = body if body is not None else {"kml_content": "<kml></kml>"}
    return make_test_request(
        url=url,
        method=method,
        body=payload,
        params=params,
        origin=TEST_LOCAL_ORIGIN,
        auth_header=auth_header,
    )


class _FakeDurableClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def start_new(self, name: str, instance_id: str, client_input: dict[str, object]) -> str:
        self.calls.append({"name": name, "instance_id": instance_id, "client_input": client_input})
        return instance_id

    async def get_status(self, _instance_id: str, **_kwargs):
        return None


class _FakeRuntimeStatus:
    def __init__(self, value: str) -> None:
        self.value = value


class _FakeDurableStatus:
    def __init__(
        self,
        instance_id: str,
        *,
        runtime_status: str,
        created_time: datetime,
        last_updated_time: datetime,
        custom_status: dict[str, object] | None = None,
        output: dict[str, object] | None = None,
        history: list[object] | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.name = "treesight_orchestrator"
        self.runtime_status = _FakeRuntimeStatus(runtime_status)
        self.created_time = created_time
        self.last_updated_time = last_updated_time
        self.custom_status = custom_status
        self.output = output
        self.history = history


class _HistoryDurableClient(_FakeDurableClient):
    def __init__(self, statuses: dict[str, _FakeDurableStatus]) -> None:
        super().__init__()
        self._statuses = statuses

    async def get_status(self, instance_id: str, show_history: bool = False, **_kwargs):
        return self._statuses.get(instance_id)


class _RacingDurableClient(_HistoryDurableClient):
    async def start_new(self, name: str, instance_id: str, client_input: dict[str, object]) -> str:
        raise RuntimeError("instance already exists")


class _UncertainDurableClient(_FakeDurableClient):
    async def get_status(self, _instance_id: str, **_kwargs):
        raise OSError("status unavailable")

    async def start_new(self, name: str, instance_id: str, client_input: dict[str, object]) -> str:
        raise RuntimeError("start unavailable")


class TestAnalysisSubmissionRoutes:
    @pytest.fixture(autouse=True)
    def _cosmos_run_store(self):
        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item"),
            patch(
                "treesight.storage.cosmos.read_item",
                side_effect=lambda container, instance_id, user_id: (
                    {"id": instance_id, "user_id": user_id, "org_id": "org-123", "status": "Pending"}
                    if container == "runs"
                    else None
                ),
            ),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
            patch("blueprints.upload._revoke_upload_ticket"),
            patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.history.get_run_record_by_instance_id",
                return_value={"org_id": "org-123", "user_id": "creator"},
            ),
        ):
            yield

    @pytest.mark.parametrize("endpoint", ["status", "history"])
    def test_summary_inventory_io_does_not_block_event_loop(self, endpoint):
        import threading
        from contextlib import ExitStack

        now = datetime.now(UTC)
        inventory_started = threading.Event()
        event_loop_progressed = threading.Event()
        status = _FakeDurableStatus(
            "run-1",
            runtime_status="Completed",
            created_time=now,
            last_updated_time=now,
            output={
                "instance_id": "run-1",
                "status": "completed",
                "details_refs": [
                    {
                        "field": "download_results",
                        "container": "kml-output",
                        "ref": "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
                        "count": 1,
                    }
                ],
                "artifacts": {"metadataPaths": [], "rawImageryPaths": [], "clippedImageryPaths": []},
            },
        )
        client = _HistoryDurableClient({"run-1": status})

        def wait_for_event_loop(_container, _ref):
            inventory_started.set()
            if not event_loop_progressed.wait(timeout=1):
                raise TimeoutError("inventory I/O blocked the event loop")
            return {"field": "download_results", "items": ["imagery/raw/scene.tif"]}

        storage = MagicMock()
        storage.download_json.side_effect = wait_for_event_loop

        if endpoint == "status":
            from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

            req = func.HttpRequest(
                method="GET",
                url="/api/orchestrator/run-1",
                headers={},
                params={},
                route_params={"instance_id": "run-1"},
                body=b"",
            )

            async def make_request():
                return await _build_orchestrator_status_response(req, client)

            endpoint_patches = (patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),)
        else:
            from blueprints.pipeline.history import _build_analysis_history_response

            record = {
                "submission_id": "run-1",
                "instance_id": "run-1",
                "user_id": "user-123",
                "org_id": "org-123",
                "submitted_at": now.isoformat(),
                "status": "completed",
            }
            req = _make_req("/api/analysis/history", body={}, method="GET")

            async def make_request():
                return await _build_analysis_history_response(req, client, "user-123", active_org=_ORG_123)

            endpoint_patches = (
                patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
                patch("blueprints.pipeline.history._cosmos_mod.query_items", return_value=[record]),
            )

        async def run_with_heartbeat():
            async def heartbeat():
                await asyncio.to_thread(inventory_started.wait, 1)
                await asyncio.sleep(0)
                event_loop_progressed.set()

            heartbeat_task = asyncio.create_task(heartbeat())
            await asyncio.sleep(0)
            response = await make_request()
            await heartbeat_task
            return response

        with ExitStack() as stack:
            stack.enter_context(patch("treesight.storage.client.BlobStorageClient", return_value=storage))
            for endpoint_patch in endpoint_patches:
                stack.enter_context(endpoint_patch)
            response = asyncio.run(run_with_heartbeat())

        assert response.status_code == 200
        assert event_loop_progressed.is_set()

    def test_pipeline_declares_production_named_analysis_route(self):
        source = (PIPELINE_PKG / "submission.py").read_text()
        assert 'route="analysis/submit"' in source
        assert 'route="demo-process"' not in source

    @pytest.mark.parametrize("kml_content", [123, True, ["kml"], {"xml": "kml"}])
    def test_malformed_kml_releases_submission_reservations(self, kml_content):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit", {"kml_content": kml_content})
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.submission.finalize_run") as finalize_run,
            patch("blueprints.pipeline.submission.release_admission_slot") as release_admission,
            patch("treesight.storage.cosmos.upsert_item") as upsert,
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            response = asyncio.run(_submit_analysis_request(req))

        assert response.status_code == 400
        finalize_run.assert_called_once()
        release_admission.assert_called_once()
        upsert.assert_not_called()
        storage_cls.return_value.upload_json.assert_not_called()
        storage_cls.return_value.upload_bytes.assert_not_called()

    def test_analysis_submit_fails_before_upload_when_history_store_unavailable(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit")
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.submission.finalize_run") as finalize_run,
            patch("blueprints.pipeline.submission.release_admission_slot") as release_admission,
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=False),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 503
        mock_storage_cls.return_value.upload_json.assert_not_called()
        mock_storage_cls.return_value.upload_bytes.assert_not_called()
        finalize_run.assert_called_once()
        release_admission.assert_called_once()

    def test_analysis_submit_fails_before_upload_when_history_write_fails(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        persisted_records = []

        def _upsert_then_timeout(container, record):
            persisted_records.append((container, record))
            raise RuntimeError("write timed out after commit")

        req = _make_req("/api/analysis/submit")
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.submission.finalize_run") as finalize_run,
            patch("blueprints.pipeline.submission.release_admission_slot") as release_admission,
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item", side_effect=_upsert_then_timeout),
            patch("treesight.storage.cosmos.read_item", side_effect=RuntimeError("read unavailable")),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 503
        assert persisted_records[0][1]["status"] == "Pending"
        assert persisted_records[-1][1]["status"] == "failed"
        mock_storage_cls.return_value.upload_json.assert_not_called()
        mock_storage_cls.return_value.upload_bytes.assert_not_called()
        finalize_run.assert_called_once()
        release_admission.assert_called_once()

    def test_analysis_submit_recovers_when_ambiguous_history_write_is_visible(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        persisted_record = {}

        def _upsert_then_timeout(_container, record):
            persisted_record.update(record)
            raise TimeoutError("write timed out after commit")

        req = _make_req("/api/analysis/submit")
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item", side_effect=_upsert_then_timeout),
            patch("treesight.storage.cosmos.read_item", side_effect=lambda *_args: persisted_record | {"_etag": "new"}),
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        assert persisted_record["status"] == "Pending"
        storage_cls.return_value.upload_bytes.assert_called_once()

    def test_analysis_submit_marks_history_failed_when_blob_publish_fails(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit")
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.submission.finalize_run"),
            patch("blueprints.pipeline.submission.release_admission_slot"),
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item") as mock_upsert,
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            mock_storage_cls.return_value.upload_json.side_effect = RuntimeError("storage unavailable")
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 502
        assert [call.args[1]["status"] for call in mock_upsert.call_args_list] == ["Pending", "failed"]

    @pytest.mark.parametrize("revocation_fails", [False, True])
    def test_failed_direct_publication_revokes_ticket_before_refund(self, revocation_fails):
        from blueprints.pipeline.history import RunRecordPersistenceError
        from blueprints.pipeline.submission import _submit_analysis_request

        events = []

        def revoke(_submission_id):
            events.append("revocation")
            if revocation_fails:
                raise OSError("ticket storage unavailable")

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission._submission_plan_overrides", return_value={"tier": "free"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("blueprints.pipeline.submission.finalize_run", side_effect=lambda **_kwargs: events.append("refund")),
            patch("blueprints.pipeline.submission.release_admission_slot") as release,
            patch(
                "blueprints.pipeline.submission._persist_submission_record",
                side_effect=[None, RunRecordPersistenceError("history unavailable")],
            ),
            patch("blueprints.upload._revoke_upload_ticket", side_effect=revoke),
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            storage_cls.return_value.upload_bytes.side_effect = OSError("KML publication failed")
            response = asyncio.run(_submit_analysis_request(_make_req("/api/analysis/submit")))

        assert response.status_code == 502
        assert events == (["revocation"] if revocation_fails else ["revocation", "refund"])
        storage_cls.return_value.upload_json.assert_called_once()
        release.assert_called_once()

    def test_analysis_submit_rejects_unavailable_requested_org(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit", params={"org_id": "org-unavailable"})

        with (
            patch(
                "blueprints.pipeline.submission.check_auth",
                return_value=({}, "user-123", None),
            ),
            patch("blueprints.pipeline.submission.reserve_run") as reserve_run,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 403
        reserve_run.assert_not_called()

    def test_analysis_submit_uses_analysis_prefix(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "submission_context": {
                    "feature_count": 12,
                    "aoi_count": 10,
                    "max_spread_km": 37.4,
                    "processing_mode": "Bulk-ready",
                    "provider_name": "planetary_computer",
                    "workspace_role": "portfolio",
                    "workspace_preference": "report",
                },
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.cosmos.upsert_item") as mock_upsert,
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        data = json.loads(resp.get_body())
        assert data["submission_prefix"] == "analysis"
        assert data["instance_id"]

        # Verify KML upload
        upload_calls = list(mock_storage_cls.return_value.upload_bytes.call_args_list)
        assert len(upload_calls) >= 1
        upload_args, upload_kwargs = upload_calls[0]
        assert upload_args[0] == DEFAULT_INPUT_CONTAINER
        assert upload_args[1].startswith("analysis/")
        assert upload_args[1].endswith(".kml")
        assert upload_args[2] == b"<kml></kml>"
        assert upload_kwargs["content_type"] == "application/vnd.google-earth.kml+xml"

        # Verify ticket blob written
        ticket_calls = [c for c in mock_storage_cls.return_value.upload_json.call_args_list if ".tickets/" in str(c)]
        assert len(ticket_calls) >= 1
        ticket_args = ticket_calls[0][0]
        assert ticket_args[0] == DEFAULT_INPUT_CONTAINER  # same container
        assert ticket_args[1].startswith(".tickets/")
        assert ticket_args[1].endswith(".json")
        ticket_data = ticket_args[2]
        assert ticket_data["user_id"] == "user-123"

        # Verify the authoritative submission history record exists before enqueue.
        mock_upsert.assert_called_once()
        container, history_record = mock_upsert.call_args.args
        assert container == "runs"
        assert history_record["id"] == data["instance_id"]
        assert history_record["instance_id"] == data["instance_id"]
        assert history_record["user_id"] == "user-123"
        assert history_record["submission_prefix"] == "analysis"
        assert history_record["feature_count"] == 12
        assert history_record["aoi_count"] == 10
        assert history_record["max_spread_km"] == 37.4
        assert history_record["processing_mode"] == "Bulk-ready"
        assert history_record["workspace_role"] == "portfolio"
        assert history_record["workspace_preference"] == "report"

        # No direct orchestrator start — Event Grid handles it now

    def test_free_tier_submit_uses_analysis_prefix_and_limited_pipeline(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit")

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch(
                "blueprints.pipeline.submission.get_effective_subscription",
                return_value={"tier": "free", "status": "none"},
            ),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req))

        assert resp.status_code == 202
        data = json.loads(resp.get_body())
        assert data["submission_prefix"] == "analysis"

        upload_args, _upload_kwargs = mock_storage_cls.return_value.upload_bytes.call_args
        assert upload_args[0] == DEFAULT_INPUT_CONTAINER
        assert upload_args[1].startswith("analysis/")

        # Verify ticket includes tier info for blob_trigger to read
        ticket_calls = [c for c in mock_storage_cls.return_value.upload_json.call_args_list if ".tickets/" in str(c)]
        assert len(ticket_calls) >= 1
        ticket_data = ticket_calls[0][0][2]
        assert ticket_data["user_id"] == "user-123"
        assert ticket_data["tier"] == "free"
        assert ticket_data["cadence"] == "seasonal"
        assert ticket_data["max_history_years"] == 2

    def test_eudr_submit_marks_reservation_as_eudr(self):
        """Direct EUDR submit path must use the same EUDR reservation flag as upload-token."""
        from blueprints.pipeline.submission import _submit_analysis_request

        submission_id = "11111111-2222-3333-4444-555555555555"
        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "eudr_mode": True,
                "parcel_count": 3,
            },
        )

        mock_reserve = MagicMock(return_value={"reserved_parcels": 1})
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", mock_reserve),
            patch(
                "blueprints.pipeline.submission.get_effective_subscription",
                return_value={"tier": "free", "status": "none"},
            ),
            patch("treesight.storage.client.BlobStorageClient"),
            patch("blueprints.pipeline.submission.uuid.uuid4", return_value=submission_id),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        data = json.loads(resp.get_body())
        assert data["instance_id"] == submission_id
        assert mock_reserve.call_args.kwargs["is_eudr"] is True
        assert mock_reserve.call_args.kwargs["parcel_count"] == 3
        assert mock_reserve.call_args.kwargs["instance_id"] == submission_id

    def test_eudr_submit_uses_only_org_pooled_reservation(self):
        """Direct submit path should reserve EUDR parcels through the org pool."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "eudr_mode": True, "parcel_count": 2},
        )

        mock_reserve = MagicMock(return_value={"reserved_parcels": 1})
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", mock_reserve),
            patch(
                "blueprints.pipeline.submission.get_effective_subscription",
                return_value={"tier": "free", "status": "none"},
            ),
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        assert mock_reserve.call_count == 1
        assert mock_reserve.call_args.kwargs["is_eudr"] is True
        assert mock_reserve.call_args.kwargs["parcel_count"] == 2

    def test_orchestrator_status_permits_authorized_origin_peer(self):
        from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

        client = _HistoryDurableClient(
            {
                "demo-run": _FakeDurableStatus(
                    "demo-run",
                    runtime_status="Completed",
                    created_time=datetime(2026, 4, 5, 15, 11, 0, tzinfo=UTC),
                    last_updated_time=datetime(2026, 4, 5, 15, 13, 0, tzinfo=UTC),
                    output={"status": "completed", "message": "done"},
                )
            }
        )
        req = func.HttpRequest(
            method="GET",
            url="/api/orchestrator/demo-run",
            headers={"Origin": TEST_LOCAL_ORIGIN},
            params={},
            route_params={"instance_id": "demo-run"},
            body=b"",
        )

        with patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True):
            resp = asyncio.run(_build_orchestrator_status_response(req, client))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["instanceId"] == "demo-run"
        assert data["runtimeStatus"] == "Completed"

    def test_orchestrator_status_returns_503_when_summary_inventory_is_missing(self, caplog):
        from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

        now = datetime.now(UTC)
        client = _HistoryDurableClient(
            {
                "run-1": _FakeDurableStatus(
                    "run-1",
                    runtime_status="Completed",
                    created_time=now,
                    last_updated_time=now,
                    output={
                        "instance_id": "run-1",
                        "status": "completed",
                        "details_container": "kml-output",
                        "details_refs": [
                            {
                                "field": "download_results",
                                "ref": "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
                                "count": 1,
                            }
                        ],
                    },
                )
            }
        )
        req = func.HttpRequest(
            method="GET",
            url="/api/orchestrator/run-1",
            headers={},
            params={},
            route_params={"instance_id": "run-1"},
            body=b"",
        )

        with (
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch(
                "treesight.storage.client.BlobStorageClient.download_json",
                side_effect=ResourceNotFoundError("missing inventory"),
            ),
            caplog.at_level(logging.WARNING, logger="blueprints.pipeline._status"),
        ):
            resp = asyncio.run(_build_orchestrator_status_response(req, client))

        assert resp.status_code == 503
        assert "temporarily unavailable" in json.loads(resp.get_body())["error"]
        assert "run-1" in caplog.text

    def test_analysis_history_returns_503_when_summary_inventory_is_unavailable(self, caplog):
        from blueprints.pipeline.history import _build_analysis_history_response

        now = datetime.now(UTC)
        client = _HistoryDurableClient(
            {
                "run-1": _FakeDurableStatus(
                    "run-1",
                    runtime_status="Completed",
                    created_time=now,
                    last_updated_time=now,
                    output={
                        "instance_id": "run-1",
                        "status": "completed",
                        "details_container": "kml-output",
                        "details_refs": [
                            {
                                "field": "download_results",
                                "ref": "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
                                "count": 1,
                            }
                        ],
                    },
                )
            }
        )
        record = {
            "submission_id": "run-1",
            "instance_id": "run-1",
            "user_id": "user-123",
            "org_id": "org-123",
            "submitted_at": now.isoformat(),
            "status": "completed",
        }
        req = _make_req("/api/analysis/history", body={}, method="GET")

        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("blueprints.pipeline.history._cosmos_mod.query_items", return_value=[record]),
            patch(
                "treesight.storage.client.BlobStorageClient.download_json",
                side_effect=OSError("Blob Storage unavailable"),
            ),
            caplog.at_level(logging.WARNING, logger="blueprints.pipeline._status"),
        ):
            resp = asyncio.run(_build_analysis_history_response(req, client, "user-123", active_org=_ORG_123))

        assert resp.status_code == 503
        assert "temporarily unavailable" in json.loads(resp.get_body())["error"]
        assert "run-1" in caplog.text

    def test_orchestrator_status_uses_history_hint_when_custom_status_lags(self):
        from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

        recent = datetime.now(UTC)

        client = _HistoryDurableClient(
            {
                "demo-run": _FakeDurableStatus(
                    "demo-run",
                    runtime_status="Running",
                    created_time=recent,
                    last_updated_time=recent,
                    custom_status={"phase": "ingestion", "step": "preparing_aois"},
                    history=[{"FunctionName": "acquire_imagery"}],
                )
            }
        )
        req = func.HttpRequest(
            method="GET",
            url="/api/orchestrator/demo-run",
            headers={"Origin": TEST_LOCAL_ORIGIN},
            params={},
            route_params={"instance_id": "demo-run"},
            body=b"",
        )

        with patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True):
            resp = asyncio.run(_build_orchestrator_status_response(req, client))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["runtimeStatus"] == "Running"
        assert data["customStatus"]["phase"] == "acquisition"
        assert data["customStatus"]["step"] == "searching"

    def test_orchestrator_status_uses_telemetry_hint_for_stale_run(self):
        from blueprints.pipeline.diagnostics import _build_orchestrator_status_response

        stale = datetime.now(UTC) - timedelta(hours=2)

        client = _HistoryDurableClient(
            {
                "demo-run": _FakeDurableStatus(
                    "demo-run",
                    runtime_status="Running",
                    created_time=stale,
                    last_updated_time=stale,
                    custom_status={"phase": "ingestion", "step": "preparing_aois"},
                )
            }
        )
        req = func.HttpRequest(
            method="GET",
            url="/api/orchestrator/demo-run",
            headers={"Origin": TEST_LOCAL_ORIGIN},
            params={},
            route_params={"instance_id": "demo-run"},
            body=b"",
        )

        with (
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.diagnostics._needs_telemetry_recovery", return_value=True),
            patch(
                "blueprints.pipeline.diagnostics._fetch_instance_telemetry_hint",
                return_value={
                    "phase": "acquisition",
                    "step": "searching",
                    "outcome": "active",
                    "observed_at": datetime.now(UTC),
                },
            ),
        ):
            resp = asyncio.run(_build_orchestrator_status_response(req, client))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["runtimeStatus"] == "Running"
        assert data["customStatus"]["phase"] == "acquisition"
        assert data["customStatus"]["step"] == "searching"

    def test_analysis_history_returns_503_when_cosmos_unavailable(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        req = _make_req("/api/analysis/history", body={}, method="GET")
        with patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=False):
            resp = asyncio.run(
                _build_analysis_history_response(req, _HistoryDurableClient({}), "user-123", active_org=_ORG_123)
            )

        assert resp.status_code == 503
        assert "temporarily unavailable" in json.loads(resp.get_body())["error"]

    def test_analysis_history_returns_503_when_cosmos_query_fails(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        req = _make_req("/api/analysis/history", body={}, method="GET")
        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("blueprints.pipeline.history._cosmos_mod.query_items", side_effect=RuntimeError("query failed")),
        ):
            resp = asyncio.run(
                _build_analysis_history_response(req, _HistoryDurableClient({}), "user-123", active_org=_ORG_123)
            )

        assert resp.status_code == 503
        assert "temporarily unavailable" in json.loads(resp.get_body())["error"]

    def test_submission_history_recovers_after_cosmos_returns(self):
        from blueprints.pipeline.history import (
            RunRecordPersistenceError,
            _build_analysis_history_response,
            _persist_submission_record,
        )

        record = {
            "submission_id": "restored-run",
            "instance_id": "restored-run",
            "user_id": "user-123",
            "org_id": "org-123",
            "submitted_at": "2026-04-01T12:00:00Z",
            "status": "submitted",
        }
        req = _make_req("/api/analysis/history", body={}, method="GET")
        with (
            patch(
                "blueprints.pipeline.history._cosmos_mod.cosmos_available",
                side_effect=[False, True, True],
            ),
            patch("treesight.storage.cosmos.upsert_item") as upsert_item,
            patch("treesight.storage.cosmos.query_items", return_value=[record]),
        ):
            with pytest.raises(RunRecordPersistenceError):
                _persist_submission_record(record, "user-123", "restored-run")
            _persist_submission_record(record, "user-123", "restored-run")
            resp = asyncio.run(
                _build_analysis_history_response(req, _HistoryDurableClient({}), "user-123", active_org=_ORG_123)
            )

        upsert_item.assert_called_once_with("runs", {"id": "restored-run", **record})
        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert [run["instanceId"] for run in data["runs"]] == ["restored-run"]

    def test_analysis_history_does_not_treat_stalled_run_as_active(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        client = _HistoryDurableClient(
            {
                "stale-run": _FakeDurableStatus(
                    "stale-run",
                    runtime_status="Running",
                    created_time=datetime(2026, 3, 28, 19, 7, 20, tzinfo=UTC),
                    last_updated_time=datetime(2026, 3, 28, 19, 7, 53, tzinfo=UTC),
                    custom_status={"phase": "ingestion", "step": "preparing_aois"},
                ),
                "done-run": _FakeDurableStatus(
                    "done-run",
                    runtime_status="Completed",
                    created_time=datetime(2026, 3, 28, 18, 0, 0, tzinfo=UTC),
                    last_updated_time=datetime(2026, 3, 28, 18, 4, 0, tzinfo=UTC),
                    output={"status": "completed", "message": "Analysis complete"},
                ),
            }
        )
        req = _make_req(
            "/api/analysis/history",
            body={},
            method="GET",
            params={"limit": "2"},
        )

        with (
            patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch(
                "treesight.storage.cosmos.query_items",
                return_value=[
                    {
                        "submission_id": "done-run",
                        "instance_id": "done-run",
                        "user_id": "user-123",
                        "org_id": "org-123",
                        "submitted_at": "2026-03-28T18:00:00+00:00",
                        "submission_prefix": "analysis",
                        "status": "submitted",
                    },
                    {
                        "submission_id": "stale-run",
                        "instance_id": "stale-run",
                        "user_id": "user-123",
                        "org_id": "org-123",
                        "submitted_at": "2026-03-28T19:07:20+00:00",
                        "submission_prefix": "analysis",
                        "status": "submitted",
                    },
                ],
            ),
        ):
            resp = asyncio.run(_build_analysis_history_response(req, client, "user-123", active_org=_ORG_123))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        stale = next(run for run in data["runs"] if run["instanceId"] == "stale-run")
        assert stale["runtimeStatus"] == "Stalled"
        assert data["activeRun"] is None
        assert data["stats"]["activeRuns"] == 0
        assert data["stats"]["completedRuns"] == 1
        assert data["stats"]["failedRuns"] == 0

    @pytest.mark.parametrize(
        ("run", "active", "completed", "failed"),
        [
            ({"runtimeStatus": "Stalled"}, 0, 0, 0),
            ({"runtimeStatus": " sTaLlEd "}, 0, 0, 0),
            ({"runtimeStatus": "Running", "customStatus": {"stalled": True}}, 0, 0, 0),
            ({"runtimeStatus": "Completed", "customStatus": {"stalled": True}}, 0, 1, 0),
            ({"runtimeStatus": "Completed"}, 0, 1, 0),
            ({"runtimeStatus": " completed "}, 0, 1, 0),
            ({"runtimeStatus": "Failed"}, 0, 0, 1),
            ({"runtimeStatus": "Failed", "customStatus": {"stalled": True}}, 0, 0, 1),
            ({"runtimeStatus": "Terminated"}, 0, 0, 1),
            ({"runtimeStatus": "Canceled"}, 0, 0, 1),
            ({"runtimeStatus": " canceled "}, 0, 0, 1),
            ({"runtimeStatus": "Unknown"}, 1, 0, 0),
            ({"runtimeStatus": "Submitted"}, 1, 0, 0),
            ({"runtimeStatus": "Running", "customStatus": {"stalled": False}}, 1, 0, 0),
            ({"runtimeStatus": "Running", "customStatus": {"stalled": "true"}}, 1, 0, 0),
            ({"runtimeStatus": "Running", "customStatus": "stalled"}, 1, 0, 0),
            ({"runtimeStatus": ""}, 0, 0, 0),
            ({"runtimeStatus": " "}, 0, 0, 0),
            ({"runtimeStatus": None}, 0, 0, 0),
            ({}, 0, 0, 0),
        ],
    )
    def test_history_stats_and_active_selection_share_classification(self, run, active, completed, failed):
        from blueprints.pipeline.history import _history_run_is_active, _history_stats_from_runs

        assert _history_run_is_active(run) is bool(active)
        assert _history_stats_from_runs([run]) == {
            "totalRuns": 1,
            "activeRuns": active,
            "completedRuns": completed,
            "failedRuns": failed,
            "totalParcels": 0,
            "lastSubmittedAt": None,
        }

    def test_analysis_history_returns_recent_runs_and_active_run(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        # A genuinely active run must have a recent lastUpdatedTime, otherwise
        # stall detection reclassifies it as "Stalled" (see _is_stalled_runtime).
        recent = datetime.now(UTC)

        client = _HistoryDurableClient(
            {
                "active-run": _FakeDurableStatus(
                    "active-run",
                    runtime_status="Running",
                    created_time=recent,
                    last_updated_time=recent,
                    custom_status={"phase": "enrichment", "step": "fetching_data"},
                ),
                "done-run": _FakeDurableStatus(
                    "done-run",
                    runtime_status="Completed",
                    created_time=datetime(2026, 3, 28, 18, 0, 0, tzinfo=UTC),
                    last_updated_time=datetime(2026, 3, 28, 18, 4, 0, tzinfo=UTC),
                    output={
                        "status": "completed",
                        "message": "Analysis complete",
                        "blob_name": "analysis/done-run.kml",
                        "feature_count": 3,
                        "aoi_count": 3,
                        "metadata_count": 3,
                        "imagery_ready": 2,
                        "imagery_failed": 1,
                        "downloads_completed": 2,
                        "downloads_failed": 1,
                        "post_process_completed": 2,
                        "post_process_failed": 1,
                        "artifacts": {"report": "analysis/done-run/report.json"},
                    },
                ),
            }
        )
        req = _make_req(
            "/api/analysis/history",
            body={},
            method="GET",
            params={"limit": "2"},
        )

        cosmos_records = [
            {
                "submission_id": "active-run",
                "instance_id": "active-run",
                "user_id": "user-123",
                "org_id": "org-123",
                "submitted_at": "2026-03-28T19:07:20+00:00",
                "kml_blob_name": "analysis/active-run.kml",
                "kml_size_bytes": 240,
                "submission_prefix": "analysis",
                "feature_count": 50,
                "aoi_count": 50,
                "processing_mode": "May batch",
                "provider_name": "planetary_computer",
                "max_spread_km": 126.4,
                "status": "submitted",
            },
            {
                "submission_id": "done-run",
                "instance_id": "done-run",
                "user_id": "user-123",
                "org_id": "org-123",
                "submitted_at": "2026-03-28T18:00:00+00:00",
                "kml_blob_name": "analysis/done-run.kml",
                "kml_size_bytes": 120,
                "submission_prefix": "analysis",
                "feature_count": 3,
                "aoi_count": 3,
                "processing_mode": "Single run",
                "provider_name": "planetary_computer",
                "status": "submitted",
            },
        ]

        with (
            patch("blueprints.pipeline.diagnostics.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.query_items", return_value=cosmos_records),
        ):
            resp = asyncio.run(_build_analysis_history_response(req, client, "user-123", active_org=_ORG_123))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())

        assert [run["instanceId"] for run in data["runs"]] == ["active-run", "done-run"]
        assert data["activeRun"]["instanceId"] == "active-run"
        assert data["activeRun"]["runtimeStatus"] == "Running"
        assert data["stats"]["activeRuns"] == 1
        assert data["stats"]["completedRuns"] == 1
        assert data["stats"]["failedRuns"] == 0
        assert data["activeRun"]["featureCount"] == 50
        assert data["activeRun"]["aoiCount"] == 50
        assert data["activeRun"]["processingMode"] == "May batch"
        assert data["runs"][1]["runtimeStatus"] == "Completed"
        assert data["runs"][1]["output"]["blobName"] == "analysis/done-run.kml"
        assert data["runs"][1]["featureCount"] == 3
        assert data["runs"][1]["aoiCount"] == 3
        assert data["runs"][1]["partialFailures"] == {
            "imagery": 1,
            "downloads": 1,
            "postProcess": 1,
        }
        assert data["runs"][1]["artifactCount"] == 1

    def test_analysis_history_org_scope_returns_portfolio_stats(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        recent = datetime.now(UTC)
        client = _HistoryDurableClient(
            {
                "member-a-run": _FakeDurableStatus(
                    "member-a-run",
                    runtime_status="Running",
                    created_time=recent,
                    last_updated_time=recent,
                    custom_status={"phase": "acquisition"},
                ),
                "member-b-run": _FakeDurableStatus(
                    "member-b-run",
                    runtime_status="Completed",
                    created_time=datetime(2026, 4, 10, 9, 0, 0, tzinfo=UTC),
                    last_updated_time=datetime(2026, 4, 10, 9, 5, 0, tzinfo=UTC),
                    output={"feature_count": 2, "aoi_count": 2},
                ),
            }
        )
        req = _make_req(
            "/api/analysis/history",
            body={},
            method="GET",
            params={"limit": "6", "scope": "org"},
        )

        def _cosmos_query(_container: str, _query: str, parameters=None, partition_key=None):
            assert partition_key is None
            assert "c.org_id = @org" in _query
            return [
                {
                    "submission_id": "member-a-run",
                    "instance_id": "member-a-run",
                    "user_id": "user-123",
                    "org_id": "org-1",
                    "submitted_at": "2026-04-10T11:00:00+00:00",
                    "aoi_count": 5,
                    "status": "submitted",
                },
                {
                    "submission_id": "member-b-run",
                    "instance_id": "member-b-run",
                    "user_id": "member-b",
                    "org_id": "org-1",
                    "submitted_at": "2026-04-10T09:00:00+00:00",
                    "aoi_count": 2,
                    "status": "submitted",
                },
            ]

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.query_items", side_effect=_cosmos_query),
        ):
            active_org = {
                "org_id": "org-1",
                "members": [
                    {"user_id": "user-123", "role": "owner"},
                    {"user_id": "member-b", "role": "member"},
                ],
            }

            resp = asyncio.run(_build_analysis_history_response(req, client, "user-123", active_org=active_org))

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["scope"] == "org"
        assert data["orgId"] == "org-1"
        assert data["memberCount"] == 2
        assert [run["instanceId"] for run in data["runs"]] == ["member-a-run", "member-b-run"]
        assert data["activeRun"]["instanceId"] == "member-a-run"
        assert data["stats"] == {
            "totalRuns": 2,
            "activeRuns": 1,
            "completedRuns": 1,
            "failedRuns": 0,
            "totalParcels": 7,
            "lastSubmittedAt": "2026-04-10T11:00:00+00:00",
        }

    def test_analysis_history_org_scope_returns_503_when_membership_lookup_fails(self):
        from blueprints.pipeline.diagnostics import _build_analysis_history_route_response

        req = _make_req(
            "/api/analysis/history",
            body={},
            method="GET",
            params={"scope": "org"},
        )
        with (
            patch("blueprints.pipeline.diagnostics.check_auth", side_effect=RuntimeError("Cosmos down")),
            patch("treesight.storage.cosmos.query_items", return_value=[]),
        ):
            resp = asyncio.run(_build_analysis_history_route_response(req, _HistoryDurableClient({})))

        assert resp.status_code == 503

    def test_analysis_history_org_scope_denies_without_org(self):
        from blueprints.pipeline.history import _build_analysis_history_response

        client = _HistoryDurableClient({})
        req = _make_req(
            "/api/analysis/history",
            body={},
            method="GET",
            params={"limit": "2", "scope": "org"},
        )

        with (
            patch("blueprints.pipeline.history._fetch_submission_records", return_value=[]) as fetch,
        ):
            resp = asyncio.run(_build_analysis_history_response(req, client, "user-123", active_org=None))

        assert resp.status_code == 403
        fetch.assert_not_called()

    def test_prior_submission_id_skips_quota_consume_when_ticket_verified(self):
        """Fallback submit must not double-charge quota when upload-token already consumed it."""
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": prior_id,
            },
        )

        mock_reserve = MagicMock()
        reservation_created_at = "2026-11-20T12:00:00+00:00"
        storage = MagicMock()
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission.reserve_run", mock_reserve),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={
                    "org_id": "org-123",
                    "created_at": "2026-12-28T12:00:00+00:00",
                    "reservation_created_at": reservation_created_at,
                },
            ),
            patch("treesight.storage.client.BlobStorageClient", return_value=storage),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        data = json.loads(resp.get_body())
        assert data["instance_id"] == prior_id
        mock_reserve.assert_not_called()
        ticket = storage.upload_json.call_args.args[2]
        assert ticket["reservation_created_at"] == reservation_created_at
        assert ticket["created_at"] != reservation_created_at

    @pytest.mark.parametrize("publish_fails", [False, True])
    def test_prior_submission_preserves_accepted_history_and_reviews(self, publish_fails):
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        record = {
            "id": prior_id,
            "user_id": "user-123",
            "org_id": "org-123",
            "status": "Completed",
            "parcel_reviews": {"0": {"notes": "original review"}},
        }
        req = _make_req("/api/analysis/submit", {"kml_content": "<kml></kml>", "prior_submission_id": prior_id})
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission._load_prior_ticket_for_user", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission._submission_plan_overrides", return_value={"tier": "free"}),
            patch("blueprints.pipeline.submission.finalize_run") as finalize_run,
            patch("blueprints.pipeline.submission.release_admission_slot"),
            patch("treesight.storage.cosmos.read_item", return_value=record),
            patch("treesight.storage.cosmos.upsert_item") as upsert,
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            if publish_fails:
                storage_cls.return_value.upload_bytes.side_effect = OSError("storage unavailable")
            response = asyncio.run(_submit_analysis_request(req))

        assert response.status_code == (502 if publish_fails else 202)
        upsert.assert_not_called()
        finalize_run.assert_not_called()
        assert record["status"] == "Completed"
        assert record["parcel_reviews"]["0"]["notes"] == "original review"

    @pytest.mark.parametrize("status", [None, "failed", "terminated", "canceled"])
    def test_prior_ticket_requires_reusable_authoritative_history(self, status):
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        record = {"id": prior_id, "user_id": "user-123", "status": status} if status else None
        req = _make_req("/api/analysis/submit", {"kml_content": "<kml></kml>", "prior_submission_id": prior_id})
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission._load_prior_ticket_for_user", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission._submission_plan_overrides", return_value={"tier": "free"}),
            patch("blueprints.pipeline.submission.reserve_run") as reserve_run,
            patch("blueprints.pipeline.submission.finalize_run") as finalize_run,
            patch("blueprints.pipeline.submission.release_admission_slot"),
            patch("treesight.storage.cosmos.read_item", return_value=record),
            patch("treesight.storage.cosmos.upsert_item") as upsert,
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            response = asyncio.run(_submit_analysis_request(req))

        assert response.status_code == 503
        reserve_run.assert_not_called()
        finalize_run.assert_not_called()
        upsert.assert_not_called()
        storage_cls.return_value.upload_bytes.assert_not_called()

    def test_prior_ticket_lookup_storage_error_returns_503_without_reserving(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            },
        )
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission.reserve_admission_slot") as reserve_admission,
            patch("blueprints.pipeline.submission.reserve_run") as reserve_run,
            patch("treesight.storage.client.BlobStorageClient") as storage_cls,
        ):
            storage_cls.return_value.download_json.side_effect = OSError("storage unavailable")
            resp = asyncio.run(_submit_analysis_request(req))

        assert resp.status_code == 503
        reserve_admission.assert_not_called()
        reserve_run.assert_not_called()

    def test_missing_prior_ticket_is_a_confirmed_cache_miss(self):
        from blueprints.pipeline.submission import _load_prior_ticket_for_user

        with patch("treesight.storage.client.BlobStorageClient") as storage_cls:
            storage_cls.return_value.download_json.side_effect = ResourceNotFoundError("ticket missing")
            result = _load_prior_ticket_for_user("user-123", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        assert result is None

    def test_expired_prior_ticket_is_not_reusable(self):
        from blueprints.pipeline.submission import _load_prior_ticket_for_user
        from treesight.constants import RESERVATION_RETENTION_DAYS

        ticket = {
            "user_id": "user-123",
            "org_id": "org-123",
            "created_at": datetime.now(UTC).isoformat(),
            "reservation_created_at": (datetime.now(UTC) - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
        }
        with patch("treesight.storage.client.BlobStorageClient") as storage_cls:
            storage_cls.return_value.download_json.return_value = ticket
            result = _load_prior_ticket_for_user("user-123", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        assert result is None

    def test_fresh_prior_ticket_remains_reusable(self):
        from blueprints.pipeline.submission import _load_prior_ticket_for_user

        ticket = {
            "user_id": "user-123",
            "org_id": "org-123",
            "created_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        }
        with patch("treesight.storage.client.BlobStorageClient") as storage_cls:
            storage_cls.return_value.download_json.return_value = ticket
            result = _load_prior_ticket_for_user("user-123", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        assert result == ticket

    def test_prior_submission_retry_after_history_outage_keeps_reservation(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        ticket = {
            "user_id": "user-123",
            "org_id": "org-123",
            "eudr_mode": False,
            "parcel_count": 1,
        }
        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "prior_submission_id": prior_id},
        )
        reserve_run = MagicMock()
        finalize_run = MagicMock()
        release_admission = MagicMock()

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
            patch("blueprints.pipeline.submission.reserve_run", reserve_run),
            patch("blueprints.pipeline.submission.finalize_run", finalize_run),
            patch("blueprints.pipeline.submission.release_admission_slot", release_admission),
            patch("blueprints.pipeline.submission._load_prior_ticket_for_user", return_value=ticket),
            patch("blueprints.pipeline.submission._submission_plan_overrides", return_value={"tier": "free"}),
            patch(
                "blueprints.pipeline.history._cosmos_mod.cosmos_available",
                return_value=False,
            ) as cosmos_available,
            patch("treesight.storage.cosmos.upsert_item") as upsert_item,
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            first_response = asyncio.run(_submit_analysis_request(req))
            cosmos_available.return_value = True
            retry_response = asyncio.run(_submit_analysis_request(req))

        assert first_response.status_code == 503
        assert retry_response.status_code == 202
        finalize_run.assert_not_called()
        reserve_run.assert_not_called()
        release_admission.assert_called_once_with(prior_id)
        upsert_item.assert_not_called()
        mock_storage_cls.return_value.upload_bytes.assert_called_once()

    def test_prior_submission_id_rejects_mismatched_org_selector(self):
        """A prior ticket must not honour an org selector that isn't its own org."""
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": prior_id,
            },
            params={"org_id": "org-other"},
        )

        mock_reserve = MagicMock()
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission.reserve_run", mock_reserve),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123"},
            ),
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 403
        mock_reserve.assert_not_called()

    def test_invalid_prior_submission_id_still_consumes_quota(self):
        """A fake prior_submission_id must not bypass quota (ticket lookup returns False)."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "not-a-real-uuid",
            },
        )

        mock_reserve = MagicMock(return_value=None)
        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", mock_reserve),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value=None,
            ),
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        mock_reserve.assert_called_once()

    def test_prior_submission_id_rejects_eudr_mismatch(self):
        """A fallback submit cannot reinterpret a non-EUDR reserved ticket as EUDR."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "eudr_mode": True,
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123", "parcel_count": 1},
            ),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 409

    def test_prior_submission_id_rejects_missing_eudr_flag_for_eudr_ticket(self):
        """A fallback submit must preserve the reserved ticket's EUDR mode."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123", "eudr_mode": True, "parcel_count": 1},
            ),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 409

    def test_prior_submission_id_rejects_parcel_count_mismatch(self):
        """A fallback submit must preserve the original reserved parcel count."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                "parcel_count": 3,
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123", "parcel_count": 1},
            ),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 409

    def test_prior_submission_id_rejects_missing_parcel_count_for_multi_parcel_ticket(self):
        """A fallback submit cannot omit parcel_count when reserved ticket used >1 parcel."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123", "parcel_count": 3},
            ),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 409

    def test_prior_submission_id_accepts_matching_ticket_context(self):
        """A fallback submit reuses the reserved ticket when EUDR mode and parcel count match."""
        from blueprints.pipeline.submission import _submit_analysis_request

        prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "prior_submission_id": prior_id,
                "eudr_mode": True,
                "parcel_count": 3,
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.submission._load_prior_ticket_for_user",
                return_value={"org_id": "org-123", "eudr_mode": True, "parcel_count": 3},
            ),
            patch("blueprints.pipeline.submission.reserve_run") as mock_reserve,
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        data = json.loads(resp.get_body())
        assert data["instance_id"] == prior_id
        mock_reserve.assert_not_called()

    def test_submit_failure_refunds_reserved_submission_id(self):
        """Storage failures refund the same reserved submission id."""
        from blueprints.pipeline.submission import _submit_analysis_request

        submission_id = "11111111-2222-3333-4444-555555555555"
        req = _make_req("/api/analysis/submit", {"kml_content": "<kml></kml>"})
        mock_storage = MagicMock()
        mock_storage.upload_json.side_effect = RuntimeError("blob down")

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch(
                "blueprints.pipeline.submission.reserve_run",
                return_value={"reserved_parcels": 1},
            ),
            patch(
                "blueprints.pipeline.submission.get_effective_subscription",
                return_value={"tier": "free", "status": "none"},
            ),
            patch("treesight.storage.client.BlobStorageClient", return_value=mock_storage),
            patch("blueprints.pipeline.submission.finalize_run") as mock_finalize,
            patch("blueprints.pipeline.submission.uuid.uuid4", return_value=submission_id),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 502
        mock_finalize.assert_called_once_with(
            org_id="org-123",
            instance_id=submission_id,
            status="failed",
        )

    def test_reserve_run_failure_returns_503(self):
        """Transient accounting failures must block submission instead of creating free runs."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req("/api/analysis/submit", {"kml_content": "<kml></kml>"})

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch(
                "blueprints.pipeline.submission.reserve_run",
                side_effect=RuntimeError("cosmos down"),
            ),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 503

    def test_submit_rejects_non_integer_parcel_count(self):
        """Submit rejects non-integer parcel_count instead of coercing values."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "parcel_count": 1.9},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("blueprints.pipeline.submission.reserve_run") as mock_reserve,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 400
        mock_reserve.assert_not_called()


class TestBlobTriggerIngress:
    def _assert_claim_run(self, mock_claim, org_id: str, instance_id: str, previous_claim_id: str | None = None) -> str:
        mock_claim.assert_called_once()
        kwargs = mock_claim.call_args.kwargs
        assert kwargs["org_id"] == org_id
        assert kwargs["instance_id"] == instance_id
        assert kwargs["previous_claim_id"] == previous_claim_id
        claim_id = kwargs["claim_id"]
        assert isinstance(claim_id, str) and claim_id
        return claim_id

    def test_stale_delivery_cannot_release_claim_after_marker_takeover(self):  # noqa: C901 - interleaves two delivery attempts
        from types import SimpleNamespace

        from blueprints.pipeline.blob_trigger import _start_or_reuse_orchestration

        marker = {}
        claim_owner = {"value": None, "generation": 0}
        started = []

        class MarkerClient:
            def create_json_if_absent(self, _container, _path, value):
                if marker:
                    return False
                marker.update(value)
                return True

            def replace_json_if_older_than(self, _container, _path, _max_age, value):
                if not marker:
                    return None
                prior = dict(marker)
                marker.clear()
                marker.update(value(prior) if callable(value) else value)
                return prior

            def delete_json_if_owner(self, _container, _path, *, claim_id):
                if marker.get("claim_id") != claim_id:
                    return False
                marker.clear()
                return True

        class WinnerClient:
            async def start_new(self, _name, *, instance_id, client_input):
                del instance_id, client_input
                started.append("attempt-b")

            async def get_status(self, _instance_id):
                return None

        winner = WinnerClient()

        class StaleClient:
            async def start_new(self, _name, *, instance_id, client_input):
                del instance_id, client_input
                raise RuntimeError("stale start failed")

            async def get_status(self, _instance_id):
                await _start_or_reuse_orchestration(winner, "inst-overlap", {}, org_id="org-1")
                return None

        def claim_run(*, org_id, instance_id, claim_id, previous_claim_id, claim_generation):
            assert org_id == "org-1"
            assert instance_id == "inst-overlap"
            if (
                claim_owner["value"] is None
                or claim_owner["value"] == claim_id
                or (claim_owner["value"] == previous_claim_id and claim_generation > claim_owner["generation"])
            ):
                claim_owner["value"] = claim_id
                claim_owner["generation"] = claim_generation
                return True
            return False

        def release_run_claim(*, org_id, instance_id, claim_id):
            assert org_id == "org-1"
            assert instance_id == "inst-overlap"
            if claim_owner["value"] != claim_id:
                return False
            claim_owner["value"] = None
            return True

        with (
            patch("treesight.storage.client.BlobStorageClient", return_value=MarkerClient()),
            patch(
                "blueprints.pipeline.blob_trigger.uuid.uuid4",
                side_effect=[SimpleNamespace(hex="attempt-a"), SimpleNamespace(hex="attempt-b")],
            ),
            patch("treesight.billing.accounting.claim_run", side_effect=claim_run) as mock_claim,
            patch("treesight.billing.accounting.release_run_claim", side_effect=release_run_claim) as mock_release,
            pytest.raises(RuntimeError, match="stale start failed"),
        ):
            asyncio.run(_start_or_reuse_orchestration(StaleClient(), "inst-overlap", {}, org_id="org-1"))

        assert [call.kwargs["claim_id"] for call in mock_claim.call_args_list] == ["attempt-a", "attempt-b"]
        assert mock_claim.call_args_list[1].kwargs["previous_claim_id"] == "attempt-a"
        mock_release.assert_called_once_with(org_id="org-1", instance_id="inst-overlap", claim_id="attempt-a")
        assert claim_owner["value"] == "attempt-b"
        assert claim_owner["generation"] == 2
        assert marker["claim_id"] == "attempt-b"
        assert marker["claim_generation"] == 2

    def test_marker_takeover_preserves_reservation_owner_across_claim_crash(self):
        from types import SimpleNamespace

        from blueprints.pipeline.blob_trigger import _start_or_reuse_orchestration

        marker = {
            "instance_id": "inst-crash-window",
            "orchestrator": "treesight_orchestrator",
            "claim_id": "attempt-a",
            "reservation_claim_root_id": "attempt-a",
        }
        started = []

        class MarkerClient:
            def create_json_if_absent(self, _container, _path, value):
                if marker:
                    return False
                marker.update(value)
                return True

            def replace_json_if_older_than(self, _container, _path, _max_age, value):
                prior = dict(marker)
                marker.clear()
                marker.update(value(prior) if callable(value) else value)
                return prior

        class DurableClient:
            async def get_status(self, _instance_id):
                return None

            async def start_new(self, _name, *, instance_id, client_input):
                del client_input
                started.append(instance_id)

        client = DurableClient()
        claim_errors = [RuntimeError("crash before Cosmos transfer"), None]
        claim_calls = []

        def claim_run(**kwargs):
            claim_calls.append(kwargs)
            error = claim_errors.pop(0)
            if error:
                raise error
            return True

        with (
            patch("treesight.storage.client.BlobStorageClient", return_value=MarkerClient()),
            patch(
                "blueprints.pipeline.blob_trigger.uuid.uuid4",
                side_effect=[SimpleNamespace(hex="attempt-b"), SimpleNamespace(hex="attempt-c")],
            ),
            patch("treesight.billing.accounting.claim_run", side_effect=claim_run),
        ):
            with pytest.raises(RuntimeError, match="crash before Cosmos transfer"):
                asyncio.run(_start_or_reuse_orchestration(client, "inst-crash-window", {}, org_id="org-1"))
            assert marker["claim_id"] == "attempt-b"
            assert marker["reservation_claim_root_id"] == "attempt-a"

            assert asyncio.run(_start_or_reuse_orchestration(client, "inst-crash-window", {}, org_id="org-1")) is True

        assert [call["previous_claim_id"] for call in claim_calls] == ["attempt-a", "attempt-a"]
        assert [call["claim_generation"] for call in claim_calls] == [2, 3]
        assert started == ["inst-crash-window"]

    def test_uncertain_reservation_claim_failure_keeps_marker_for_retry(self):
        from types import SimpleNamespace

        from blueprints.pipeline.blob_trigger import _start_or_reuse_orchestration

        marker = MagicMock()
        marker.create_json_if_absent.return_value = True
        client = _FakeDurableClient()
        with (
            patch("treesight.storage.client.BlobStorageClient", return_value=marker),
            patch(
                "blueprints.pipeline.blob_trigger.uuid.uuid4",
                return_value=SimpleNamespace(hex="attempt-uncertain"),
            ),
            patch(
                "treesight.billing.accounting.claim_run",
                side_effect=RuntimeError("Cosmos response lost after write"),
            ),
            pytest.raises(RuntimeError, match="response lost after write"),
        ):
            asyncio.run(_start_or_reuse_orchestration(client, "inst-uncertain", {}, org_id="org-1"))

        marker.delete_json_if_owner.assert_not_called()
        assert client.calls == []

    def _make_blob_event(self, blob_name: str, event_id: str) -> MagicMock:
        event = MagicMock()
        event.id = event_id
        event.event_time = datetime(2026, 4, 5, 15, 11, 35, tzinfo=UTC)
        event.get_json.return_value = {
            "url": f"https://devstoreaccount1.blob.core.windows.net/kml-input/{blob_name}",
            "contentLength": 42,
            "contentType": "application/vnd.google-earth.kml+xml",
        }
        return event

    def test_api_blob_with_user_ticket_missing_org_does_not_start(self):
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-no-org")

        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.return_value = {"user_id": "user-abc"}
            asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []

    def test_blob_trigger_processes_analysis_prefix_blobs(self):
        """After event-driven unification, blob_trigger processes ALL blobs."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-analysis")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
                "provider_name": "planetary_computer",
                "created_at": "2026-04-05T15:11:00Z",
            }
            asyncio.run(_process_blob_trigger(event, client))

        assert len(client.calls) == 1
        assert client.calls[0]["name"] == "treesight_orchestrator"
        # Uses submission_id (UUID) from blob path, not event.id
        assert client.calls[0]["instance_id"] == sub_id
        assert client.calls[0]["client_input"]["blob_name"] == f"analysis/{sub_id}.kml"
        self._assert_claim_run(claim_run, "org-123", sub_id)

    def test_duplicate_completed_analysis_does_not_start_new_generation(self):
        """A redelivered API event must preserve the existing Durable instance."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        status = _FakeDurableStatus(
            sub_id,
            runtime_status="Completed",
            created_time=datetime(2026, 4, 5, 15, 11, tzinfo=UTC),
            last_updated_time=datetime(2026, 4, 5, 15, 12, tzinfo=UTC),
        )
        client = _HistoryDurableClient({sub_id: status})
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-duplicate")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
            }
            mock_storage_cls.return_value.create_json_if_absent.return_value = False
            asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []
        claim_run.assert_not_called()

    def test_concurrent_duplicate_reuses_instance_after_atomic_start_conflict(self):
        """A start race must resolve to the instance that won Durable admission."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        status = _FakeDurableStatus(
            sub_id,
            runtime_status="Running",
            created_time=datetime(2026, 4, 5, 15, 11, tzinfo=UTC),
            last_updated_time=datetime(2026, 4, 5, 15, 12, tzinfo=UTC),
        )
        client = _RacingDurableClient({sub_id: status})
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-race")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch("treesight.billing.accounting.release_run_claim", create=True) as release_claim,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
                "tier": "pro",
            }
            asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []
        self._assert_claim_run(claim_run, "org-123", sub_id)
        release_claim.assert_not_called()

    def test_atomic_marker_winner_is_required_before_start(self):
        """A duplicate with no Durable status still loses to the marker winner."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        client = _HistoryDurableClient({})
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-marker-duplicate")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
            }
            mock_storage_cls.return_value.create_json_if_absent.return_value = False
            mock_storage_cls.return_value.replace_json_if_older_than.return_value = None
            with pytest.raises(RuntimeError, match="admission marker is pending"):
                asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []
        claim_run.assert_not_called()

    def test_expired_reservation_blocks_late_api_blob_event(self):
        """An expired ticket cannot start orchestration after cleanup refunds its reservation."""
        from copy import deepcopy

        from blueprints.pipeline.blob_trigger import _process_blob_trigger
        from treesight.constants import RESERVATION_RETENTION_DAYS

        now = datetime(2026, 4, 5, tzinfo=UTC)
        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        org = {
            "id": "org-123",
            "org_id": "org-123",
            "members": [{"user_id": "user-123", "role": "owner"}],
            "usage": {
                "period_start": "2026-04-01T00:00:00+00:00",
                "period_end": "2026-05-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    sub_id: {
                        "user_id": "user-123",
                        "parcel_count": 1,
                        "is_eudr": False,
                        "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"user-123": 1},
            },
        }

        def read_org(_container, _item_id, _partition_key):
            return deepcopy(org), "etag-1"

        def replace_org(_container, updated_org, *, etag):
            assert etag == "etag-1"
            org.clear()
            org.update(updated_org)
            return updated_org

        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-late")
        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.storage.cosmos.read_item_with_etag", side_effect=read_org),
            patch("treesight.storage.cosmos.replace_item_with_etag", side_effect=replace_org),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-123",
                "created_at": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
            }
            asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []
        assert org["usage"]["runs_reserved"] == 0
        assert org["usage"]["runs_refunded"] == 1

    def test_start_failure_preserves_original_error_when_status_is_unavailable(self):
        """A transport failure must not be rewritten as duplicate delivery."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        client = _UncertainDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-uncertain")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch("treesight.billing.accounting.release_run_claim", create=True) as release_claim,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
                "tier": "pro",
            }
            mock_storage_cls.return_value.create_json_if_absent.return_value = True
            with pytest.raises(RuntimeError, match="start unavailable"):
                asyncio.run(_process_blob_trigger(event, client))
        self._assert_claim_run(claim_run, "org-123", sub_id)
        release_claim.assert_not_called()

    def test_start_failure_with_confirmed_missing_status_releases_reservation_claim(self):
        """Only a successful empty status lookup proves the claim can be released."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        class StartFailureWithoutInstance(_FakeDurableClient):
            async def start_new(self, name: str, instance_id: str, client_input: dict[str, object]) -> str:
                del name, instance_id, client_input
                raise RuntimeError("start unavailable")

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        client = StartFailureWithoutInstance()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-not-started")

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch("treesight.billing.accounting.release_run_claim", create=True) as release_claim,
            pytest.raises(RuntimeError, match="start unavailable"),
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
                "tier": "pro",
            }
            mock_storage_cls.return_value.create_json_if_absent.return_value = True
            asyncio.run(_process_blob_trigger(event, client))

        claim_id = self._assert_claim_run(claim_run, "org-123", sub_id)
        release_claim.assert_called_once_with(org_id="org-123", instance_id=sub_id, claim_id=claim_id)

    def test_marker_cleanup_failure_still_releases_confirmed_unstarted_claim(self):
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        class StartFailureWithoutInstance(_FakeDurableClient):
            async def start_new(self, name: str, instance_id: str, client_input: dict[str, object]) -> str:
                del name, instance_id, client_input
                raise RuntimeError("start unavailable")

        sub_id = "550e8400-e29b-41d4-a716-446655440000"
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-cleanup-failed")
        client = StartFailureWithoutInstance()
        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch("treesight.billing.accounting.release_run_claim", create=True) as release_claim,
            pytest.raises(RuntimeError, match="start unavailable"),
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-123",
                "user_id": "user-abc",
            }
            mock_storage_cls.return_value.create_json_if_absent.return_value = True
            mock_storage_cls.return_value.delete_json_if_owner.side_effect = OSError("marker store unavailable")
            asyncio.run(_process_blob_trigger(event, client))

        claim_id = self._assert_claim_run(claim_run, "org-123", sub_id)
        release_claim.assert_called_once_with(org_id="org-123", instance_id=sub_id, claim_id=claim_id)

    def test_blob_trigger_enriches_from_ticket(self):
        """Blob trigger reads ticket blob for user metadata."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        sub_id = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-1")

        ticket = {
            "org_id": "org-xyz",
            "user_id": "user-xyz",
            "provider_name": "planetary_computer",
            "created_at": "2026-04-05T15:00:00Z",
        }
        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch(
                "blueprints.pipeline.blob_trigger.get_effective_subscription",
                return_value={"tier": "pro", "status": "active"},
            ),
        ):
            mock_storage_cls.return_value.download_json.return_value = ticket
            asyncio.run(_process_blob_trigger(event, client))

        self._assert_claim_run(claim_run, "org-xyz", sub_id)
        orch_input = client.calls[0]["client_input"]
        assert orch_input["user_id"] == "user-xyz"
        assert orch_input["provider_name"] == "planetary_computer"
        assert orch_input["tier"] == "pro"

    def test_blob_trigger_enriches_from_ticket_for_root_level_blob(self):
        """Ticket enrichment must apply for bare-filename (single-segment) blob paths.

        Root-level container uploads (e.g. via simulate_upload.py / corpus_runner.py)
        have no subfolder, so blob_name is just "foo.kml" — this must still read
        and apply the sibling .tickets/foo.json ticket.
        """
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        event = self._make_blob_event("cattle_para_brazil.kml", "evt-root")

        ticket = {
            "user_id": "anonymous",
            "tier": "enterprise",
            "eudr_mode": True,
        }
        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.return_value = ticket
            asyncio.run(_process_blob_trigger(event, client))

        orch_input = client.calls[0]["client_input"]
        assert orch_input["user_id"] == "anonymous"
        assert orch_input["tier"] == "enterprise"
        assert orch_input["eudr_mode"] is True

    def test_blob_trigger_enriches_with_pre_resolved_tier(self):
        """When ticket already has tier, billing lookup is skipped."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        sub_id = "deadbeef-dead-beef-dead-beefdeadbeef"
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-pre")

        ticket = {
            "org_id": "org-pre",
            "user_id": "user-pre",
            "tier": "pro",
            "cadence": "monthly",
            "max_history_years": 5,
            "provider_name": "planetary_computer",
            "created_at": "2026-04-05T15:00:00Z",
        }
        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
        ):
            mock_storage_cls.return_value.download_json.return_value = ticket
            # No billing mock — should NOT be called
            asyncio.run(_process_blob_trigger(event, client))

        self._assert_claim_run(claim_run, "org-pre", sub_id)
        orch_input = client.calls[0]["client_input"]
        assert orch_input["user_id"] == "user-pre"
        assert orch_input["tier"] == "pro"
        assert orch_input["cadence"] == "monthly"
        assert orch_input["max_history_years"] == 5

    def test_blob_trigger_works_without_ticket(self):
        """Storage-native uploads (no ticket) still work — any error is ignored."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        event = self._make_blob_event("uploads/test-run.kml", "evt-upload")

        # Use a generic (non-NotFound) exception to confirm storage-native path
        # never fails-closed regardless of error type.
        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.side_effect = OSError("network error")
            asyncio.run(_process_blob_trigger(event, client))

        assert len(client.calls) == 1
        assert client.calls[0]["name"] == "treesight_orchestrator"
        assert client.calls[0]["instance_id"] == "evt-upload"
        assert client.calls[0]["client_input"]["blob_name"] == "uploads/test-run.kml"
        # No user_id when no ticket
        assert "user_id" not in client.calls[0]["client_input"]

    def test_blob_trigger_api_blob_missing_ticket_raises(self):
        """Missing ticket on an API blob must raise so Event Grid retries."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "aaaabbbb-cccc-dddd-eeee-ffffffffffff"
        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-notfound")

        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.side_effect = ResourceNotFoundError("404")
            with pytest.raises(RuntimeError, match="Ticket read failed for API blob"):
                asyncio.run(_process_blob_trigger(event, client))

        assert client.calls == []

    def test_blob_trigger_storage_native_missing_ticket_is_ticketless(self):
        """Genuine missing ticket on a storage-native analysis path is allowed."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        event = self._make_blob_event("analysis/storage-native.kml", "evt-native-notfound")

        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.side_effect = ResourceNotFoundError("404")
            asyncio.run(_process_blob_trigger(event, client))

        assert len(client.calls) == 1
        assert client.calls[0]["instance_id"] == "evt-native-notfound"
        assert "user_id" not in client.calls[0]["client_input"]

    def test_blob_trigger_api_blob_transient_error_raises(self):
        """Transient storage error on an API blob must raise so Event Grid retries."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "11112222-3333-4444-5555-666677778888"
        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-transient")

        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.side_effect = OSError("storage unavailable")
            with pytest.raises(RuntimeError, match="Ticket read failed for API blob"):
                asyncio.run(_process_blob_trigger(event, client))

        # Orchestration must NOT have started
        assert len(client.calls) == 0

    def test_blob_trigger_api_blob_auth_error_raises(self):
        """Auth error on ticket read for API blob must raise, not silently proceed."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "aaaabbbb-1111-2222-3333-ccccddddeeee"
        client = _FakeDurableClient()
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-auth-error")

        with patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls:
            mock_storage_cls.return_value.download_json.side_effect = PermissionError("auth denied")
            with pytest.raises(RuntimeError, match="Ticket read failed for API blob"):
                asyncio.run(_process_blob_trigger(event, client))

        assert len(client.calls) == 0

    def test_blob_trigger_applies_free_tier_limits(self):
        """Free tier ticket should apply cadence and history limits."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        client = _FakeDurableClient()
        sub_id = "12345678-1234-1234-1234-123456789012"
        event = self._make_blob_event(f"analysis/{sub_id}.kml", "evt-free")

        ticket = {"org_id": "org-free", "user_id": "free-user", "created_at": "2026-04-05T15:00:00Z"}
        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
            patch(
                "blueprints.pipeline.blob_trigger.get_effective_subscription",
                return_value={"tier": "free", "status": "none"},
            ),
        ):
            mock_storage_cls.return_value.download_json.return_value = ticket
            asyncio.run(_process_blob_trigger(event, client))

        self._assert_claim_run(claim_run, "org-free", sub_id)
        orch_input = client.calls[0]["client_input"]
        assert orch_input["tier"] == "free"
        assert orch_input["cadence"] == "seasonal"
        assert orch_input["max_history_years"] == 2

    def test_blob_trigger_accepts_kmz_blob(self):
        """Blob trigger accepts .kmz blobs — pipeline decompresses via maybe_unzip (fixes #768)."""
        from blueprints.pipeline.blob_trigger import _process_blob_trigger

        sub_id = "cccccccc-dddd-eeee-ffff-aaaaaaaaaaaa"
        client = _FakeDurableClient()
        event = MagicMock()
        event.id = "evt-kmz"
        event.event_time = datetime(2026, 4, 5, 15, 11, 35, tzinfo=UTC)
        event.get_json.return_value = {
            "url": f"https://devstoreaccount1.blob.core.windows.net/kml-input/analysis/{sub_id}.kmz",
            "contentLength": 1024,
            "contentType": "application/vnd.google-earth.kmz",
        }

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
            patch("treesight.billing.accounting.claim_run", return_value=True) as claim_run,
        ):
            mock_storage_cls.return_value.download_json.return_value = {
                "org_id": "org-kmz",
                "user_id": "user-kmz",
                "created_at": "2026-04-05T15:11:00Z",
            }
            asyncio.run(_process_blob_trigger(event, client))

        assert len(client.calls) == 1
        assert client.calls[0]["client_input"]["blob_name"] == f"analysis/{sub_id}.kmz"
        self._assert_claim_run(claim_run, "org-kmz", sub_id)


class TestDeriveInstanceId:
    """Unit tests for _derive_instance_id (pure function)."""

    def test_analysis_prefix_uses_stem(self):
        from blueprints.pipeline.blob_trigger import _derive_instance_id

        # Valid UUID stem → used as instance_id
        test_uuid = "550e8400-e29b-41d4-a716-446655440000"
        assert _derive_instance_id(f"analysis/{test_uuid}.kml", "evt-1") == test_uuid

    def test_non_analysis_prefix_uses_event_id(self):
        from blueprints.pipeline.blob_trigger import _derive_instance_id

        assert _derive_instance_id("uploads/test.kml", "evt-2") == "evt-2"

    def test_single_part_path_uses_event_id(self):
        from blueprints.pipeline.blob_trigger import _derive_instance_id

        assert _derive_instance_id("orphan.kml", "evt-3") == "evt-3"

    def test_nested_analysis_path_uses_event_id(self):
        from blueprints.pipeline.blob_trigger import _derive_instance_id

        # Nested paths (analysis/sub/deep.kml) are not
        # direct submissions — fall back to event_id
        assert _derive_instance_id("analysis/sub/deep.kml", "evt-4") == "evt-4"

    def test_non_uuid_stem_uses_event_id(self):
        from blueprints.pipeline.blob_trigger import _derive_instance_id

        # Non-UUID stem should not be used as instance_id
        assert _derive_instance_id("analysis/not-a-uuid.kml", "evt-5") == "evt-5"


class TestEnrichFromTicket:
    """Unit tests for _enrich_from_ticket type validation."""

    def test_rejects_non_string_user_id(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch = {}
        _enrich_from_ticket(orch, {"user_id": 12345})
        assert "user_id" not in orch

    @patch(
        "blueprints.pipeline.blob_trigger.get_effective_subscription",
        return_value={"tier": "free", "status": "none"},
    )
    def test_rejects_non_string_tier(self, _mock_billing):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "tier": 999})
        # tier 999 rejected; billing lookup sets "free"
        assert orch["tier"] == "free"

    @patch(
        "blueprints.pipeline.blob_trigger.get_effective_subscription",
        return_value={"tier": "free", "status": "none"},
    )
    def test_rejects_non_numeric_max_history_years(self, _mock_billing):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "max_history_years": "unlimited"})
        assert "max_history_years" not in orch or isinstance(orch.get("max_history_years"), int)

    def test_accepts_valid_typed_fields(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch = {}
        _enrich_from_ticket(
            orch,
            {
                "user_id": "u1",
                "tier": "pro",
                "cadence": "monthly",
                "max_history_years": 5,
                "provider_name": "planetary_computer",
            },
        )
        assert orch["user_id"] == "u1"
        assert orch["tier"] == "pro"
        assert orch["cadence"] == "monthly"
        assert orch["max_history_years"] == 5
        assert orch["provider_name"] == "planetary_computer"

    def test_copies_eudr_mode_true(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch: dict[str, object] = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "tier": "pro", "eudr_mode": True})
        assert orch["eudr_mode"] is True

    def test_copies_eudr_mode_false(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch: dict[str, object] = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "tier": "pro", "eudr_mode": False})
        assert orch.get("eudr_mode") is False

    def test_rejects_non_bool_eudr_mode(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch: dict[str, object] = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "tier": "pro", "eudr_mode": "yes"})
        assert "eudr_mode" not in orch

    def test_eudr_mode_absent_not_injected(self):
        from blueprints.pipeline.blob_trigger import _enrich_from_ticket

        orch: dict[str, object] = {}
        _enrich_from_ticket(orch, {"user_id": "u1", "tier": "pro"})
        assert "eudr_mode" not in orch


# ---------------------------------------------------------------------------
# EUDR mode submission flag (#600)
# ---------------------------------------------------------------------------


class TestEudrModeSubmission:
    @pytest.fixture(autouse=True)
    def _cosmos_run_store(self):
        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item"),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
        ):
            yield

    """Verify eudr_mode flows from request body to ticket and run record."""

    def test_eudr_mode_true_included_in_ticket(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "eudr_mode": True},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202

        ticket_calls = [c for c in mock_storage_cls.return_value.upload_json.call_args_list if ".tickets/" in str(c)]
        assert len(ticket_calls) >= 1
        ticket_data = ticket_calls[0][0][2]
        assert ticket_data["eudr_mode"] is True

    def test_eudr_mode_false_not_in_ticket(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "eudr_mode": False},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202

        ticket_calls = [c for c in mock_storage_cls.return_value.upload_json.call_args_list if ".tickets/" in str(c)]
        ticket_data = ticket_calls[0][0][2]
        assert ticket_data.get("eudr_mode") is not True

    def test_eudr_mode_non_bool_rejected(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml></kml>", "eudr_mode": "yes"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202

        ticket_calls = [c for c in mock_storage_cls.return_value.upload_json.call_args_list if ".tickets/" in str(c)]
        ticket_data = ticket_calls[0][0][2]
        assert "eudr_mode" not in ticket_data

    def test_eudr_mode_stored_in_run_record(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {
                "kml_content": "<kml></kml>",
                "eudr_mode": True,
                "submission_context": {"feature_count": 1},
            },
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.cosmos.upsert_item") as mock_upsert,
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202

        # Check the authoritative Cosmos run record.
        mock_upsert.assert_called_once()
        record = mock_upsert.call_args.args[1]
        assert record["eudr_mode"] is True


# ---------------------------------------------------------------------------
# EUDR mode — acquisition date filtering (#600)
# ---------------------------------------------------------------------------


class TestEudrModeAcquisitionDateFilter:
    """When eudr_mode=True, imagery_filters.date_start must be >= EUDR cutoff."""

    def test_eudr_mode_sets_date_start_on_imagery_filters(self):
        """Orchestrator input with eudr_mode=True should inject imagery_filters date_start."""
        from treesight.constants import EUDR_CUTOFF_DATE
        from treesight.pipeline.submission_helpers import build_eudr_imagery_overrides

        overrides = build_eudr_imagery_overrides(eudr_mode=True, existing_filters=None)
        assert overrides is not None
        assert overrides["date_start"]
        # date_start should be the EUDR cutoff
        assert EUDR_CUTOFF_DATE in overrides["date_start"]

    def test_eudr_mode_false_no_overrides(self):
        from treesight.pipeline.submission_helpers import build_eudr_imagery_overrides

        overrides = build_eudr_imagery_overrides(eudr_mode=False, existing_filters=None)
        assert overrides is None

    def test_eudr_mode_preserves_existing_filters(self):
        from treesight.constants import EUDR_CUTOFF_DATE
        from treesight.pipeline.submission_helpers import build_eudr_imagery_overrides

        existing = {"max_cloud_cover_pct": 15.0}
        overrides = build_eudr_imagery_overrides(eudr_mode=True, existing_filters=existing)
        assert overrides is not None
        assert overrides["max_cloud_cover_pct"] == 15.0
        assert EUDR_CUTOFF_DATE in overrides["date_start"]


# ---------------------------------------------------------------------------
# Cosmos DB paths — _fetch_submission_records / _persist_submission_record
# ---------------------------------------------------------------------------


class TestFetchSubmissionRecordsCosmos:
    def test_queries_cosmos_when_available(self):
        from blueprints.pipeline.history import _fetch_submission_records

        records = [
            {"submission_id": "r1", "user_id": "u1", "submitted_at": "2026-04-01T12:00:00Z"},
        ]

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.query_items", return_value=records) as mock_q,
        ):
            result = _fetch_submission_records("u1", 8, org_id="org-123")

        assert result == records
        mock_q.assert_called_once()
        args, kwargs = mock_q.call_args
        assert args[0] == "runs"
        assert kwargs["partition_key"] == "u1"

    def test_raises_when_cosmos_not_available(self):
        from blueprints.pipeline.history import AnalysisHistoryUnavailableError, _fetch_submission_records

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=False),
            pytest.raises(AnalysisHistoryUnavailableError, match="Cosmos unavailable"),
        ):
            _fetch_submission_records("u1", 8, org_id="org-123")

    def test_raises_on_cosmos_query_error(self):
        from blueprints.pipeline.history import AnalysisHistoryUnavailableError, _fetch_submission_records

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.query_items", side_effect=RuntimeError("boom")),
            pytest.raises(AnalysisHistoryUnavailableError, match="History query failed"),
        ):
            _fetch_submission_records("u1", 8, org_id="org-123")


class TestPersistSubmissionRecordCosmos:
    def test_upserts_to_cosmos_when_available(self):
        from blueprints.pipeline.history import _persist_submission_record

        record = {"submission_id": "s1", "user_id": "u1", "org_id": "org-123", "status": "submitted"}

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item") as mock_upsert,
        ):
            _persist_submission_record(record, "u1", "s1")

        mock_upsert.assert_called_once()
        args = mock_upsert.call_args[0]
        assert args[0] == "runs"
        assert args[1]["id"] == "s1"

    def test_raises_when_cosmos_unavailable(self):
        from blueprints.pipeline.history import RunRecordPersistenceError, _persist_submission_record

        record = {"submission_id": "s1", "user_id": "u1", "org_id": "org-123", "status": "submitted"}

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=False),
            pytest.raises(RunRecordPersistenceError, match="Cosmos unavailable"),
        ):
            _persist_submission_record(record, "u1", "s1")

    def test_raises_on_cosmos_write_error(self):
        from blueprints.pipeline.history import RunRecordPersistenceError, _persist_submission_record

        record = {"submission_id": "s1", "user_id": "u1", "org_id": "org-123", "status": "submitted"}

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item", side_effect=RuntimeError("boom")),
            pytest.raises(RunRecordPersistenceError, match="could not be verified"),
        ):
            _persist_submission_record(record, "u1", "s1")

    def test_stale_record_does_not_confirm_failed_update(self):
        from blueprints.pipeline.history import RunRecordPersistenceError, _persist_submission_record

        record = {"submission_id": "s1", "user_id": "u1", "org_id": "org-123", "status": "failed"}
        stored_record = {"id": "s1", **record, "status": "Pending", "_etag": "old"}
        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item", side_effect=TimeoutError("write failed")),
            patch("treesight.storage.cosmos.read_item", return_value=stored_record),
            pytest.raises(RunRecordPersistenceError, match="persistence failed"),
        ):
            _persist_submission_record(record, "u1", "s1")


class TestCoordinateSubmission:
    """Tests for coordinate/CSV submission paths (#601)."""

    @pytest.fixture(autouse=True)
    def _cosmos_run_store(self):
        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.storage.cosmos.upsert_item"),
            patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
        ):
            yield

    def test_coordinate_text_submission(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"coordinates": "51.5, -0.1"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        # Verify KML was generated from coordinates
        upload_calls = list(mock_storage_cls.return_value.upload_bytes.call_args_list)
        assert len(upload_calls) >= 1
        kml_bytes = upload_calls[0][0][2]
        assert b"<kml" in kml_bytes
        assert b"Point" in kml_bytes  # Feature name contains "Point"

    def test_csv_submission(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"csv_content": "name,lat,lon\nFarm A,51.5,-0.1\nFarm B,48.8,2.3"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient") as mock_storage_cls,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202
        kml_bytes = mock_storage_cls.return_value.upload_bytes.call_args_list[0][0][2]
        assert b"Farm A" in kml_bytes
        assert b"Farm B" in kml_bytes

    def test_invalid_coordinates_returns_400(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"coordinates": "not valid coords"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.cosmos.upsert_item") as mock_upsert,
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 400
        mock_upsert.assert_not_called()

    def test_invalid_csv_returns_400(self):
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"csv_content": "x,y\n1,2"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 400

    def test_kml_still_works(self):
        """Classic KML submission still functions after coordinate support added."""
        from blueprints.pipeline.submission import _submit_analysis_request

        req = _make_req(
            "/api/analysis/submit",
            {"kml_content": "<kml><Document></Document></kml>"},
        )

        with (
            patch("blueprints.pipeline.submission.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.orgs.get_user_org", return_value={"org_id": "org-123"}),
            patch("blueprints.pipeline.submission.reserve_run", return_value={"reserved_parcels": 1}),
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            resp = asyncio.run(_submit_analysis_request(req, blob_prefix="analysis"))

        assert resp.status_code == 202


# ---------------------------------------------------------------------------
# Parcel annotation and override endpoints (Stage 3C.2 / 3C.3)
# ---------------------------------------------------------------------------

_FAKE_RUN = {
    "id": "inst-abc",
    "user_id": "user-123",
    "org_id": "org-123",
    "submitted_at": "2026-04-01T10:00:00Z",
    "status": "completed",
}


@pytest.mark.parametrize("requesting_user", ["bob", "alice"])
def test_run_access_uses_originating_org(requesting_user: str) -> None:
    from blueprints.pipeline.history import assert_run_write_access

    record = {"id": "org-b-run", "user_id": "alice", "org_id": "org-b"}
    other_org = {"org_id": "org-a", "members": [{"user_id": "alice"}, {"user_id": "bob"}]}
    with (
        patch("treesight.security.orgs.resolve_active_org_for_user", side_effect=AssertionError("must not resolve")),
        pytest.raises(ValueError, match="permission"),
    ):
        assert_run_write_access(record, requesting_user, active_org=other_org)


def test_direct_submission_persists_selected_originating_org() -> None:
    from blueprints.pipeline.submission import _submit_analysis_request

    org = {"org_id": "org-b", "members": [{"user_id": "alice"}]}
    with (
        patch("blueprints.pipeline.submission.check_auth", return_value=({}, "alice", org)),
        patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True),
        patch("blueprints.pipeline.submission.reserve_run"),
        patch("blueprints.pipeline.submission._submission_plan_overrides", return_value={"tier": "free"}),
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.upsert_item") as upsert,
        patch("treesight.storage.client.BlobStorageClient") as storage,
    ):
        response = asyncio.run(_submit_analysis_request(_make_req("/api/analysis/submit")))
    assert response.status_code == 202
    assert upsert.call_args.args[1]["org_id"] == "org-b"
    assert storage.return_value.upload_json.call_args.args[2]["org_id"] == "org-b"


def test_portfolio_query_filters_origin_before_pagination() -> None:
    from blueprints.pipeline.history import _fetch_portfolio_submission_records

    org = {"org_id": "org-b", "members": [{"user_id": "carol"}]}
    record = {"user_id": "former-member", "org_id": "org-b"}
    with (
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.query_items", return_value=[record]) as query,
    ):
        result = _fetch_portfolio_submission_records("carol", 2, offset=3, active_org=org)
    assert result == ([record], "org", "org-b", 1)
    sql = query.call_args.args[1]
    assert sql.index("c.org_id = @org") < sql.index("OFFSET")
    assert "c.user_id" not in sql
    assert {parameter["name"]: parameter["value"] for parameter in query.call_args.kwargs["parameters"]} == {
        "@org": "org-b",
        "@off": 3,
        "@lim": 2,
    }


def test_upload_record_persists_originating_org() -> None:
    from blueprints.upload import _build_run_record

    record = _build_run_record(
        submission_id="run-b",
        user_id="alice",
        org_id="org-b",
        blob_name="analysis/run-b.kml",
        effective_provider="planetary_computer",
        submission_context={},
        is_eudr=True,
    )
    assert record["org_id"] == "org-b"


@pytest.mark.parametrize("requesting_user", ["alice", "carol"])
def test_originating_org_current_members_can_access_run(requesting_user: str) -> None:
    from blueprints.pipeline.history import assert_run_write_access

    record = {"user_id": "alice", "org_id": "org-b"}
    org = {"org_id": "org-b", "members": [{"user_id": "alice"}, {"user_id": "carol"}]}
    with patch(
        "treesight.security.orgs.resolve_active_org_for_user", side_effect=AssertionError("must not re-resolve org")
    ):
        assert_run_write_access(record, requesting_user, active_org=org)


@pytest.mark.parametrize("org_id", [None, "", 42])
def test_unknown_run_org_denies_even_creator(org_id):
    from blueprints.pipeline.history import assert_run_write_access

    with pytest.raises(ValueError, match="permission"):
        assert_run_write_access(
            {"user_id": "alice", "org_id": org_id},
            "alice",
            active_org={"org_id": "org-b", "members": [{"user_id": "alice"}]},
        )


def test_removed_creator_cannot_access_originating_org_run() -> None:
    from blueprints.pipeline.history import assert_run_write_access

    with pytest.raises(ValueError, match="permission"):
        assert_run_write_access(
            {"user_id": "alice", "org_id": "org-b"},
            "alice",
            active_org={"org_id": "org-b", "members": [{"user_id": "carol"}]},
        )


@pytest.mark.parametrize("requesting_user", ["bob", "alice"])
def test_authenticated_review_rejects_other_origin_without_mutation(requesting_user):
    from blueprints.pipeline.annotations import analysis_notes

    user_id = f"tenant:{requesting_user}"
    org = {"org_id": "org-a", "members": [{"user_id": "tenant:alice"}, {"user_id": "tenant:bob"}]}
    req = _make_req("/api/analysis/notes", {"instance_id": "b-run", "parcel_key": "0", "note": "private"})
    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": requesting_user}),
        patch("blueprints._helpers._resolve_active_org", return_value=org) as resolve,
        patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        patch("blueprints.pipeline.annotations.get_pipeline_limiter") as limiter,
        patch(
            "blueprints.pipeline.annotations.get_run_record_by_instance_id",
            return_value={
                "user_id": "tenant:alice",
                "org_id": "org-b",
                "id": "b-run",
            },
        ),
        patch("blueprints.pipeline.annotations.cosmos.upsert_item") as upsert,
    ):
        limiter.return_value.is_allowed.return_value = True
        response = analysis_notes(req)
    assert response.status_code == 403
    upsert.assert_not_called()
    resolve.assert_called_once_with(req, user_id, {"tid": "tenant", "oid": requesting_user}, raise_on_error=True)


def test_current_org_peer_can_review_after_creator_leaves():
    from blueprints.pipeline.annotations import analysis_notes

    org = {"org_id": "org-b", "members": [{"user_id": "tenant:carol"}]}
    record = {"id": "b-run", "user_id": "tenant:alice", "org_id": "org-b"}
    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "carol"}),
        patch("blueprints._helpers._resolve_active_org", return_value=org),
        patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        patch("blueprints.pipeline.annotations.get_pipeline_limiter") as limiter,
        patch("blueprints.pipeline.annotations.get_run_record_by_instance_id", return_value=record),
        patch("blueprints.pipeline.annotations.cosmos.upsert_item") as upsert,
    ):
        limiter.return_value.is_allowed.return_value = True
        response = analysis_notes(
            _make_req(
                "/api/analysis/notes",
                {
                    "instance_id": "b-run",
                    "parcel_key": "0",
                    "note": "Org B evidence review",
                },
            )
        )
    assert response.status_code == 200
    saved = upsert.call_args.args[1]
    assert saved["org_id"] == "org-b"
    assert saved["user_id"] == "tenant:alice"


def test_new_run_requires_nonempty_origin_before_write():
    from blueprints.pipeline.history import RunRecordPersistenceError, _persist_submission_record

    with (
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.upsert_item") as upsert,
        pytest.raises(RunRecordPersistenceError, match="Originating organisation"),
    ):
        _persist_submission_record({"user_id": "alice"}, "alice", "new-run")
    upsert.assert_not_called()


@pytest.mark.parametrize("operation", ["save", "load"])
def test_saved_analysis_membership_outage_stops_before_evidence_lookup(operation):
    from blueprints.pipeline.enrichment import timelapse_analysis_load, timelapse_analysis_save

    req = _make_req("/api/timelapse-analysis-save", {"instance_id": "b-run", "analysis": {"summary": "private"}})
    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "bob"}),
        patch("blueprints._helpers._resolve_active_org", side_effect=OSError("membership unavailable")),
        patch("blueprints.pipeline.enrichment.get_run_record_by_instance_id") as lookup,
        patch("treesight.storage.client.BlobStorageClient") as storage,
    ):
        response = timelapse_analysis_save(req) if operation == "save" else timelapse_analysis_load(req)
    assert response.status_code == 503
    lookup.assert_not_called()
    storage.assert_not_called()


def test_eudr_history_uses_selected_origin_with_departed_creator():
    from blueprints.eudr import _fetch_org_run_records

    org = {"org_id": "org-b", "members": [{"user_id": "carol"}]}
    record = {"user_id": "departed-alice", "org_id": "org-b"}
    with (
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.query_items", return_value=[record]) as query,
        patch("treesight.security.orgs.resolve_active_org_for_user", side_effect=AssertionError("must not resolve")),
    ):
        assert _fetch_org_run_records("carol", active_org=org) == [record]
    assert "c.org_id = @org" in query.call_args.args[1]
    assert query.call_args.kwargs["partition_key"] is None


def test_eudr_usage_denies_missing_membership_before_records():
    from blueprints.eudr import eudr_usage_status

    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "bob"}),
        patch("blueprints._helpers._resolve_active_org", return_value={"org_id": "org-b", "members": []}),
        patch("treesight.storage.cosmos.query_items") as query,
    ):
        response = eudr_usage_status(_make_req("/api/eudr/usage", method="GET"))
    assert response.status_code == 403
    query.assert_not_called()


@pytest.mark.parametrize("operation", ["review_get", "review_post", "analysis_save", "analysis_load"])
def test_review_and_saved_evidence_endpoints_deny_cross_org(operation):
    from blueprints.pipeline.annotations import analysis_parcel_review, analysis_review_list
    from blueprints.pipeline.enrichment import timelapse_analysis_load, timelapse_analysis_save

    handlers = {
        "review_get": analysis_review_list,
        "review_post": analysis_parcel_review,
        "analysis_save": timelapse_analysis_save,
        "analysis_load": timelapse_analysis_load,
    }
    record = {"id": "b-run", "user_id": "tenant:alice", "org_id": "org-b"}
    req = func.HttpRequest(
        url="/api/analysis/b-run/review",
        method="POST" if operation.endswith(("post", "save")) else "GET",
        body=json.dumps(
            {"instance_id": "b-run", "analysis": {"summary": "private"}, "note": "Review note", "override": False}
        ).encode(),
        route_params={"instance_id": "b-run", "aoi_index": "0"},
        headers={"Authorization": "Bearer fake-token", "Content-Type": "application/json"},
        params={},
    )
    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "bob"}),
        patch(
            "blueprints._helpers._resolve_active_org",
            return_value={"org_id": "org-a", "members": [{"user_id": "tenant:bob"}]},
        ),
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("blueprints.pipeline.annotations.get_pipeline_limiter") as limiter,
        patch("blueprints.pipeline.annotations.get_run_record_by_instance_id", return_value=record),
        patch("blueprints.pipeline.enrichment.get_run_record_by_instance_id", return_value=record),
        patch("treesight.storage.cosmos.upsert_item") as upsert,
        patch("treesight.storage.client.BlobStorageClient") as storage,
    ):
        limiter.return_value.is_allowed.return_value = True
        response = handlers[operation](req)
    assert response.status_code == 403
    upsert.assert_not_called()
    storage.assert_not_called()


def test_review_membership_outage_stops_before_run_lookup():
    from blueprints.pipeline.annotations import analysis_notes

    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "bob"}),
        patch("blueprints._helpers._resolve_active_org", side_effect=OSError("membership unavailable")),
        patch("blueprints.pipeline.annotations.get_run_record_by_instance_id") as lookup,
        patch("blueprints.pipeline.annotations.cosmos.upsert_item") as upsert,
    ):
        response = analysis_notes(_make_req("/api/analysis/notes", {"instance_id": "b-run", "note": "private"}))
    assert response.status_code == 503
    lookup.assert_not_called()
    upsert.assert_not_called()


def test_history_never_serializes_other_or_unknown_org_records():
    from blueprints.pipeline.history import _build_analysis_history_response

    client = MagicMock()
    client.get_status = AsyncMock(return_value=None)
    records = [
        {"instance_id": "a-run", "org_id": "org-123", "user_id": "user-123", "status": "Pending"},
        {"instance_id": "private-b-run", "org_id": "org-b", "user_id": "user-123", "status": "Pending"},
        {"instance_id": "unknown-origin", "user_id": "user-123", "status": "Pending"},
    ]
    with (
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.query_items", return_value=records) as query,
    ):
        response = asyncio.run(
            _build_analysis_history_response(
                _make_req("/api/analysis/history", method="GET"),
                client,
                "user-123",
                active_org=_ORG_123,
            )
        )
    assert response.status_code == 200
    payload = json.loads(response.get_body())
    assert [run["instanceId"] for run in payload["runs"]] == ["a-run"]
    assert "private-b-run" not in response.get_body().decode()
    assert "unknown-origin" not in response.get_body().decode()
    assert payload["stats"]["totalRuns"] == 1
    assert "c.org_id = @org AND c.user_id = @uid" in query.call_args.args[1]
    client.get_status.assert_awaited_once()


@pytest.mark.parametrize("stored_org", [None, "org-b"])
def test_retry_cannot_rebind_missing_or_other_origin(stored_org):
    from blueprints.pipeline.history import RunRecordPersistenceError, _persist_submission_record

    record = {"id": "run", "user_id": "alice", "org_id": stored_org, "status": "Pending"}
    with (
        patch("treesight.storage.cosmos.cosmos_available", return_value=True),
        patch("treesight.storage.cosmos.read_item", return_value=record),
        patch("treesight.storage.cosmos.upsert_item") as upsert,
        pytest.raises(RunRecordPersistenceError, match="not reusable"),
    ):
        _persist_submission_record({"user_id": "alice", "org_id": "org-a"}, "alice", "run", reuse_existing=True)
    upsert.assert_not_called()
    assert record["org_id"] == stored_org


def test_cross_org_retry_denial_preserves_running_admission_slot():
    from blueprints.pipeline.submission import _submit_analysis_request

    prior_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    slots = {prior_id}
    with (
        patch(
            "blueprints.pipeline.submission.check_auth",
            return_value=(
                {},
                "alice",
                {
                    "org_id": "org-a",
                    "members": [{"user_id": "alice"}],
                },
            ),
        ),
        patch("blueprints.pipeline.submission._load_prior_ticket_for_user", return_value={"org_id": "org-b"}),
        patch("blueprints.pipeline.submission.reserve_admission_slot", return_value=True) as admission,
        patch("blueprints.pipeline.submission.release_admission_slot", side_effect=slots.discard),
        patch("blueprints.pipeline.submission.reserve_run") as quota,
    ):
        response = asyncio.run(
            _submit_analysis_request(
                _make_req(
                    "/api/analysis/submit",
                    {
                        "kml_content": "<kml/>",
                        "prior_submission_id": prior_id,
                    },
                )
            )
        )
    assert response.status_code == 403
    assert slots == {prior_id}
    admission.assert_not_called()
    quota.assert_not_called()


def test_summary_export_denies_before_storage_or_durable_access():
    from blueprints.eudr import _eudr_summary_export

    client = MagicMock()
    with (
        patch("blueprints._helpers._resolve_bearer_claims", return_value={"tid": "tenant", "oid": "bob"}),
        patch("blueprints._helpers._resolve_active_org", return_value=None),
        patch("treesight.storage.client.BlobStorageClient", side_effect=RuntimeError("storage unavailable")) as storage,
    ):
        response = asyncio.run(_eudr_summary_export(_make_req("/api/eudr/summary-export", method="GET"), client))
    assert response.status_code == 403
    storage.assert_not_called()
    client.get_status.assert_not_called()


def test_removed_creator_submission_denied_before_admission():
    from blueprints.pipeline.submission import _submit_analysis_request

    with (
        patch(
            "blueprints.pipeline.submission.check_auth",
            return_value=(
                {},
                "alice",
                {
                    "org_id": "org-b",
                    "members": [{"user_id": "carol"}],
                },
            ),
        ),
        patch("blueprints.pipeline.submission.reserve_admission_slot") as admission,
        patch("blueprints.pipeline.submission.reserve_run") as quota,
        patch("treesight.storage.client.BlobStorageClient") as storage,
    ):
        response = asyncio.run(_submit_analysis_request(_make_req("/api/analysis/submit")))
    assert response.status_code == 403
    admission.assert_not_called()
    quota.assert_not_called()
    storage.assert_not_called()


class TestRunRecordLookup:
    """Unit tests for get_run_record_by_instance_id and assert_run_write_access."""

    def test_get_run_record_returns_none_when_cosmos_unavailable(self):
        from blueprints.pipeline.history import get_run_record_by_instance_id

        with patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=False):
            result = get_run_record_by_instance_id("inst-abc")

        assert result is None

    def test_get_run_record_queries_cosmos_by_id(self):
        from blueprints.pipeline.history import get_run_record_by_instance_id

        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.history._cosmos_mod.query_items",
                return_value=[_FAKE_RUN],
            ) as mock_query,
        ):
            result = get_run_record_by_instance_id("inst-abc")

        assert result == _FAKE_RUN
        mock_query.assert_called_once()
        call_args = mock_query.call_args
        assert "@id" in str(call_args)

    def test_get_run_record_returns_none_when_not_found(self):
        from blueprints.pipeline.history import get_run_record_by_instance_id

        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch("blueprints.pipeline.history._cosmos_mod.query_items", return_value=[]),
        ):
            result = get_run_record_by_instance_id("no-such-id")

        assert result is None

    def test_get_run_record_raises_when_configured_and_cosmos_unavailable(self):
        import pytest

        from blueprints.pipeline.history import (
            RunRecordLookupError,
            get_run_record_by_instance_id,
        )

        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=False),
            pytest.raises(RunRecordLookupError, match="Cosmos unavailable"),
        ):
            get_run_record_by_instance_id("inst-abc", raise_on_error=True)

    def test_get_run_record_raises_when_configured_and_query_fails(self):
        import pytest

        from blueprints.pipeline.history import (
            RunRecordLookupError,
            get_run_record_by_instance_id,
        )

        with (
            patch("blueprints.pipeline.history._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.history._cosmos_mod.query_items",
                side_effect=RuntimeError("boom"),
            ),
            pytest.raises(RunRecordLookupError, match="Run lookup failed"),
        ):
            get_run_record_by_instance_id("inst-abc", raise_on_error=True)

    def test_assert_run_write_access_permits_owner(self):
        from blueprints.pipeline.history import assert_run_write_access

        # Should not raise
        assert_run_write_access(_FAKE_RUN, "user-123", active_org=_ORG_123)

    def test_assert_run_write_access_permits_org_member(self):
        from blueprints.pipeline.history import assert_run_write_access

        org = {"org_id": "org-123", "members": [{"user_id": "user-123"}, {"user_id": "user-456"}]}
        assert_run_write_access(_FAKE_RUN, "user-456", active_org=org)

    def test_assert_run_write_access_denies_stranger(self):
        import pytest

        from blueprints.pipeline.history import assert_run_write_access

        with pytest.raises(ValueError, match="permission"):
            assert_run_write_access(_FAKE_RUN, "stranger-999")


class TestAnnotationEndpoints:
    """Endpoint-level tests for /api/analysis/notes and /api/analysis/override."""

    def _make_req(self, url: str, body: dict) -> func.HttpRequest:
        return make_test_request(
            url=url,
            method="POST",
            body=body,
            origin=TEST_LOCAL_ORIGIN,
            auth_header="Bearer fake-token",
        )

    def test_notes_requires_auth(self):
        from blueprints.pipeline.annotations import analysis_notes

        req = make_test_request(
            url="/api/analysis/notes",
            method="POST",
            body={"instance_id": "inst-abc", "parcel_key": "0", "note": "test"},
            origin=TEST_LOCAL_ORIGIN,
            auth_header=None,
        )
        with patch(
            "blueprints.pipeline.annotations.check_auth",
            side_effect=ValueError("Unauthorized"),
        ):
            resp = analysis_notes(req)
        assert resp.status_code == 401

    def test_notes_saves_note_to_cosmos(self):
        from blueprints.pipeline.annotations import analysis_notes

        req = self._make_req(
            "/api/analysis/notes",
            {"instance_id": "inst-abc", "parcel_key": "0", "note": "This parcel looks fine."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            resp = analysis_notes(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["saved"] is True
        assert data["parcel_key"] == "0"
        mock_cosmos.upsert_item.assert_called_once()
        upserted = mock_cosmos.upsert_item.call_args[0][1]
        assert "parcel_notes" in upserted
        assert upserted["parcel_notes"]["0"]["text"] == "This parcel looks fine."
        assert upserted["parcel_notes"]["0"]["author_id"] == "user-123"

    def test_notes_denies_non_owner(self):
        from blueprints.pipeline.annotations import analysis_notes

        req = self._make_req(
            "/api/analysis/notes",
            {"instance_id": "inst-abc", "parcel_key": "0", "note": "sneaky"},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "stranger-999", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch(
                "blueprints.pipeline.annotations.assert_run_write_access",
                side_effect=ValueError("permission"),
            ),
        ):
            resp = analysis_notes(req)

        assert resp.status_code == 403

    def test_override_requires_reason_min_length(self):
        from blueprints.pipeline.annotations import analysis_override

        req = self._make_req(
            "/api/analysis/override",
            {"instance_id": "inst-abc", "parcel_key": "0", "reason": "too short"},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_override(req)

        assert resp.status_code == 400
        assert b"20 characters" in resp.get_body()

    def test_override_saves_to_cosmos_with_audit_trail(self):
        from blueprints.pipeline.annotations import analysis_override

        reason = "Seasonal clearing — farmer confirmed replanting schedule on record."
        req = self._make_req(
            "/api/analysis/override",
            {"instance_id": "inst-abc", "parcel_key": "1", "reason": reason},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            resp = analysis_override(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["saved"] is True
        assert data["reverted"] is False
        upserted = mock_cosmos.upsert_item.call_args[0][1]
        override = upserted["parcel_overrides"]["1"]
        assert override["override_determination"] == "compliant"
        assert override["overridden_by"] == "user-123"
        assert override["reason"] == reason

    def test_override_revert_removes_entry(self):
        from blueprints.pipeline.annotations import analysis_override

        run_with_override = dict(_FAKE_RUN)
        run_with_override["parcel_overrides"] = {
            "0": {
                "reason": "old reason",
                "overridden_by": "user-123",
                "override_determination": "compliant",
            }
        }
        req = self._make_req(
            "/api/analysis/override",
            {"instance_id": "inst-abc", "parcel_key": "0", "revert": True},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=run_with_override,
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            resp = analysis_override(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["reverted"] is True
        upserted = mock_cosmos.upsert_item.call_args[0][1]
        assert "0" not in upserted.get("parcel_overrides", {})


# ---------------------------------------------------------------------------
# timelapse-analysis-save ownership check (issue #696)
# ---------------------------------------------------------------------------


class TestParcelReviewEndpoints:
    """Endpoint-level tests for GET/POST /api/analysis/{instance_id}[/parcel/{idx}]/review."""

    def _make_post_req(self, instance_id: str, aoi_index: int, body: dict) -> func.HttpRequest:
        import json as _json

        return func.HttpRequest(
            method="POST",
            url=f"/api/analysis/{instance_id}/parcel/{aoi_index}/review",
            headers={
                "Origin": TEST_LOCAL_ORIGIN,
                "Authorization": "******",
                "Content-Type": "application/json",
            },
            params={},
            route_params={"instance_id": instance_id, "aoi_index": str(aoi_index)},
            body=_json.dumps(body).encode(),
        )

    def _make_get_req(self, instance_id: str) -> func.HttpRequest:
        return func.HttpRequest(
            method="GET",
            url=f"/api/analysis/{instance_id}/review",
            headers={"Origin": TEST_LOCAL_ORIGIN, "Authorization": "******"},
            params={},
            route_params={"instance_id": instance_id},
            body=b"",
        )

    def test_review_requires_auth(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = func.HttpRequest(
            method="POST",
            url="/api/analysis/inst-abc/parcel/0/review",
            headers={"Origin": TEST_LOCAL_ORIGIN},
            params={},
            route_params={"instance_id": "inst-abc", "aoi_index": "0"},
            body=b'{"override": true, "note": "long enough explanation here for the test"}',
        )
        with patch(
            "blueprints.pipeline.annotations.check_auth",
            side_effect=ValueError("Unauthorized"),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 401

    def test_review_rejects_non_integer_aoi_index(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = func.HttpRequest(
            method="POST",
            url="/api/analysis/inst-abc/parcel/abc/review",
            headers={
                "Origin": TEST_LOCAL_ORIGIN,
                "Authorization": "******",
                "Content-Type": "application/json",
            },
            params={},
            route_params={"instance_id": "inst-abc", "aoi_index": "abc"},
            body=b'{"override": false, "note": "valid note text here"}',
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"integer" in resp.get_body()

    def test_review_requires_note(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req("inst-abc", 0, {"override": False, "note": ""})
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400

    def test_review_override_requires_min_length_note(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req("inst-abc", 0, {"override": True, "note": "too short"})
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"20 characters" in resp.get_body()

    def test_review_saves_with_audit_fields(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        note = "Seasonal clearing — farmer confirmed replanting schedule on record."
        req = self._make_post_req("inst-abc", 2, {"override": True, "note": note})
        with (
            patch(
                "blueprints.pipeline.annotations.check_auth",
                return_value=({}, "reviewer@org.com", _ORG_123),
            ),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            resp = analysis_parcel_review(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["saved"] is True
        assert data["aoi_index"] == 2
        upserted = mock_cosmos.upsert_item.call_args[0][1]
        review = upserted["parcel_reviews"]["2"]
        assert review["override"] is True
        assert review["note"] == note
        assert review["reviewed_by"] == "reviewer@org.com"
        assert "reviewed_at" in review

    def test_review_informational_note_without_override(self):
        from blueprints.pipeline.annotations import analysis_parcel_review

        note = "Short note."
        req = self._make_post_req("inst-abc", 0, {"override": False, "note": note})
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            resp = analysis_parcel_review(req)

        assert resp.status_code == 200
        upserted = mock_cosmos.upsert_item.call_args[0][1]
        review = upserted["parcel_reviews"]["0"]
        assert review["override"] is False
        assert review["note"] == note

    def test_review_list_requires_auth(self):
        from blueprints.pipeline.annotations import analysis_review_list

        req = func.HttpRequest(
            method="GET",
            url="/api/analysis/inst-abc/review",
            headers={"Origin": TEST_LOCAL_ORIGIN},
            params={},
            route_params={"instance_id": "inst-abc"},
            body=b"",
        )
        with patch(
            "blueprints.pipeline.annotations.check_auth",
            side_effect=ValueError("Unauthorized"),
        ):
            resp = analysis_review_list(req)
        assert resp.status_code == 401

    def test_review_list_returns_empty_when_no_reviews(self):
        from blueprints.pipeline.annotations import analysis_review_list

        req = self._make_get_req("inst-abc")
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(_FAKE_RUN),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
        ):
            resp = analysis_review_list(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["instance_id"] == "inst-abc"
        assert data["reviews"] == {}

    def test_review_list_returns_saved_reviews(self):
        from blueprints.pipeline.annotations import analysis_review_list

        run_with_reviews = dict(_FAKE_RUN)
        run_with_reviews["parcel_reviews"] = {
            "1": {
                "override": True,
                "note": "Seasonal clearing confirmed",
                "reviewed_by": "user-123",
                "reviewed_at": "2026-05-21T10:00:00Z",
            }
        }
        req = self._make_get_req("inst-abc")
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=run_with_reviews,
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
        ):
            resp = analysis_review_list(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["reviews"]["1"]["override"] is True
        assert data["reviews"]["1"]["reviewed_by"] == "user-123"

    # --- audit history (append-only) ----------------------------------------

    def _patch_standard_guards(self):
        from unittest.mock import patch

        return (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "reviewer@org.com", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        )

    def test_second_save_preserves_first_revision(self):
        """A second save must append to history, not overwrite the first revision."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        first_note = "Seasonal clearing — farmer confirmed on file, first review."
        second_note = "Updated: additional documentation received confirming no deforestation."
        run = dict(_FAKE_RUN)

        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "reviewer@org.com", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                side_effect=lambda _, **_kwargs: dict(run),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            # First save — captured via upsert_item side_effect so state carries over
            def capture_upsert(_, record):
                run.update(record)

            mock_cosmos.upsert_item.side_effect = capture_upsert

            req1 = self._make_post_req("inst-abc", 1, {"override": True, "note": first_note})
            resp1 = analysis_parcel_review(req1)
            assert resp1.status_code == 200

            req2 = self._make_post_req("inst-abc", 1, {"override": True, "note": second_note})
            resp2 = analysis_parcel_review(req2)
            assert resp2.status_code == 200

        history = run["parcel_review_history"]["1"]
        assert len(history) == 2, "both revisions must be in history"
        assert history[0]["note"] == first_note
        assert history[1]["note"] == second_note
        # Latest-state lookup reflects second save
        assert run["parcel_reviews"]["1"]["note"] == second_note

    def test_revert_preserves_all_prior_revisions(self):
        """Revert must append a revision to history and clear latest state."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        note = "Seasonal clearing — farmer confirmed, compliant."
        run = dict(_FAKE_RUN)
        run["parcel_reviews"] = {
            "0": {
                "override": True,
                "note": note,
                "reviewed_by": "reviewer@org.com",
                "reviewed_at": "2026-05-21T10:00:00Z",
            }
        }
        run["parcel_review_history"] = {
            "0": [
                {
                    "action": "save",
                    "override": True,
                    "note": note,
                    "reviewed_by": "reviewer@org.com",
                    "reviewed_at": "2026-05-21T10:00:00Z",
                }
            ]
        }

        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "reviewer@org.com", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=dict(run),
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
            patch("blueprints.pipeline.annotations.cosmos") as mock_cosmos,
        ):
            req = self._make_post_req("inst-abc", 0, {"action": "revert"})
            resp = analysis_parcel_review(req)

        assert resp.status_code == 200
        body = json.loads(resp.get_body())
        assert body["action"] == "revert"
        assert body["revision_count"] == 2

        upserted = mock_cosmos.upsert_item.call_args[0][1]
        history = upserted["parcel_review_history"]["0"]
        assert len(history) == 2
        assert history[0]["action"] == "save"  # original revision preserved
        assert history[1]["action"] == "revert"  # revert appended
        # Latest-state cleared
        assert "0" not in upserted.get("parcel_reviews", {})

    def test_rejects_string_override(self):
        """String 'true' is not a JSON boolean and must be rejected."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req(
            "inst-abc",
            0,
            {"override": "true", "note": "Seasonal clearing confirmed by farmer visit."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"boolean" in resp.get_body()

    def test_rejects_string_false_override(self):
        """String 'false' must be rejected — bool('false') == True would be wrong."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req(
            "inst-abc",
            0,
            {"override": "false", "note": "Some note here."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"boolean" in resp.get_body()

    def test_rejects_numeric_override(self):
        """Numeric 1 is not a JSON boolean and must be rejected."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req(
            "inst-abc",
            0,
            {"override": 1, "note": "Seasonal clearing confirmed."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"boolean" in resp.get_body()

    def test_rejects_null_override(self):
        """null override is not a JSON boolean and must be rejected."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = self._make_post_req(
            "inst-abc",
            0,
            {"override": None, "note": "Some note here."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"boolean" in resp.get_body()

    def test_rejects_negative_aoi_index(self):
        """aoi_index < 0 must be rejected before any DB lookup."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        req = func.HttpRequest(
            method="POST",
            url="/api/analysis/inst-abc/parcel/-1/review",
            headers={"Origin": TEST_LOCAL_ORIGIN, "Authorization": "******"},
            params={},
            route_params={"instance_id": "inst-abc", "aoi_index": "-1"},
            body=b'{"override": false, "note": "valid note text here"}',
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400

    def test_rejects_aoi_index_equal_to_count(self):
        """aoi_index == aoi_count is out of range (zero-based) and must be rejected."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        run = {**_FAKE_RUN, "aoi_count": 3}  # valid indexes 0, 1, 2
        req = self._make_post_req(
            "inst-abc",
            3,
            {"override": False, "note": "Some note about this parcel."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"out of range" in resp.get_body()

    def test_rejects_very_large_aoi_index(self):
        """A very large aoi_index must be rejected when aoi_count is known."""
        from blueprints.pipeline.annotations import analysis_parcel_review

        run = {**_FAKE_RUN, "aoi_count": 5}
        req = self._make_post_req(
            "inst-abc",
            999,
            {"override": False, "note": "Note for a non-existent parcel."},
        )
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
        ):
            resp = analysis_parcel_review(req)
        assert resp.status_code == 400
        assert b"out of range" in resp.get_body()

    def test_review_list_returns_history(self):
        """GET /review should return review_history alongside latest reviews."""
        from blueprints.pipeline.annotations import analysis_review_list

        run_with_history = dict(_FAKE_RUN)
        run_with_history["parcel_reviews"] = {
            "0": {
                "override": True,
                "note": "Updated note",
                "reviewed_by": "user-123",
                "reviewed_at": "2026-05-22T10:00:00Z",
            }
        }
        run_with_history["parcel_review_history"] = {
            "0": [
                {
                    "action": "save",
                    "override": True,
                    "note": "First note",
                    "reviewed_by": "user-123",
                    "reviewed_at": "2026-05-21T10:00:00Z",
                },
                {
                    "action": "save",
                    "override": True,
                    "note": "Updated note",
                    "reviewed_by": "user-123",
                    "reviewed_at": "2026-05-22T10:00:00Z",
                },
            ]
        }
        req = self._make_get_req("inst-abc")
        with (
            patch("blueprints.pipeline.annotations.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch("treesight.security.rate_limit.pipeline_limiter.is_allowed", return_value=True),
            patch("blueprints.pipeline.annotations._cosmos_mod.cosmos_available", return_value=True),
            patch(
                "blueprints.pipeline.annotations.get_run_record_by_instance_id",
                return_value=run_with_history,
            ),
            patch("blueprints.pipeline.annotations.assert_run_write_access"),
        ):
            resp = analysis_review_list(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert len(data["review_history"]["0"]) == 2
        assert data["review_history"]["0"][0]["note"] == "First note"
        assert data["reviews"]["0"]["note"] == "Updated note"


# ---------------------------------------------------------------------------
# timelapse-analysis-save ownership check (issue #696)
# ---------------------------------------------------------------------------


class TestTimelapseAnalysisSave:
    """Regression tests for the run ownership gate on POST /api/timelapse-analysis-save."""

    def _make_req(
        self,
        body: dict,
        auth_header: str | None = "Bearer fake-token",
    ) -> func.HttpRequest:
        return make_test_request(
            url="https://example.com/api/timelapse-analysis-save",
            method="POST",
            body=body,
            origin=TEST_LOCAL_ORIGIN,
            auth_header=auth_header,
        )

    def test_rejects_unauthenticated(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        req = self._make_req(
            {"instance_id": "inst-abc", "analysis": {"result": "ok"}},
            auth_header=None,
        )
        with patch(
            "blueprints.pipeline.enrichment.check_auth",
            side_effect=ValueError("Unauthorized"),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 401

    def test_rejects_anonymous_user(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        req = self._make_req({"instance_id": "inst-abc", "analysis": {"result": "ok"}})
        with patch(
            "blueprints.pipeline.enrichment.check_auth",
            return_value=({}, "anonymous", _ORG_123),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 401

    def test_rejects_non_dict_body(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        # JSON array instead of object
        req = make_test_request(
            url="https://example.com/api/timelapse-analysis-save",
            method="POST",
            body=b"[1, 2, 3]",
            origin=TEST_LOCAL_ORIGIN,
            auth_header="Bearer fake-token",
        )
        with patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 400

    def test_returns_503_when_cosmos_unavailable(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save
        from blueprints.pipeline.history import RunRecordLookupError

        req = self._make_req({"instance_id": "inst-abc", "analysis": {"result": "ok"}})
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                side_effect=RunRecordLookupError("Cosmos unavailable"),
            ),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 503

    def test_rejects_missing_run(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        req = self._make_req({"instance_id": "inst-abc", "analysis": {"result": "ok"}})
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=None,
            ),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 404

    def test_rejects_non_owner(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        req = self._make_req({"instance_id": "inst-abc", "analysis": {"result": "ok"}})
        run = {"id": "inst-abc", "user_id": "owner-999", "org_id": "org-1"}
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "attacker-456", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch(
                "blueprints.pipeline.enrichment.assert_run_write_access",
                side_effect=ValueError("Access denied"),
            ),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 403

    def test_permits_owner_and_saves(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_save

        req = self._make_req({"instance_id": "inst-abc", "analysis": {"model": "gpt-4o", "result": "ok"}})
        run = {"id": "inst-abc", "user_id": "user-123", "org_id": "org-1"}
        mock_storage = MagicMock()
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch("blueprints.pipeline.enrichment.assert_run_write_access"),
            patch(
                "treesight.storage.client.BlobStorageClient",
                return_value=mock_storage,
            ),
        ):
            resp = timelapse_analysis_save(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["saved"] is True
        mock_storage.upload_json.assert_called_once()


class TestTimelapseAnalysisLoad:
    """Regression tests for the run ownership gate on GET /api/timelapse-analysis-load."""

    def _make_req(
        self,
        instance_id: str,
        auth_header: str | None = "Bearer fake-token",
    ) -> func.HttpRequest:
        headers: dict[str, str] = {"Origin": TEST_LOCAL_ORIGIN}
        if auth_header:
            headers["Authorization"] = auth_header

        return func.HttpRequest(
            method="GET",
            url=f"https://example.com/api/timelapse-analysis-load/{instance_id}",
            headers=headers,
            params={},
            route_params={"instance_id": instance_id} if instance_id else {},
            body=b"",
        )

    def test_rejects_unauthenticated(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load

        req = self._make_req("inst-abc", auth_header=None)
        with patch(
            "blueprints.pipeline.enrichment.check_auth",
            side_effect=ValueError("Unauthorized"),
        ):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 401

    def test_rejects_anonymous_user(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load

        req = self._make_req("inst-abc")
        with patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "anonymous", _ORG_123)):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 401

    def test_returns_503_on_lookup_error(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load
        from blueprints.pipeline.history import RunRecordLookupError

        req = self._make_req("inst-abc")
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                side_effect=RunRecordLookupError("Run lookup failed"),
            ),
        ):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 503

    def test_returns_404_when_run_missing(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load

        req = self._make_req("inst-abc")
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=None,
            ),
        ):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 404

    def test_rejects_non_owner(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load

        req = self._make_req("inst-abc")
        run = {"id": "inst-abc", "user_id": "owner-999", "org_id": "org-1"}
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "attacker-456", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch(
                "blueprints.pipeline.enrichment.assert_run_write_access",
                side_effect=ValueError("Access denied"),
            ),
        ):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 403

    def test_permits_owner_and_loads(self):
        from blueprints.pipeline.enrichment import timelapse_analysis_load

        req = self._make_req("inst-abc")
        run = {"id": "inst-abc", "user_id": "user-123", "org_id": "org-1"}
        mock_storage = MagicMock()
        mock_storage.download_json.return_value = {"summary": "ok"}
        with (
            patch("blueprints.pipeline.enrichment.check_auth", return_value=({}, "user-123", _ORG_123)),
            patch(
                "blueprints.pipeline.enrichment.get_run_record_by_instance_id",
                return_value=run,
            ),
            patch("blueprints.pipeline.enrichment.assert_run_write_access"),
            patch("treesight.storage.client.BlobStorageClient", return_value=mock_storage),
        ):
            resp = timelapse_analysis_load(req)

        assert resp.status_code == 200
        data = json.loads(resp.get_body())
        assert data["summary"] == "ok"
        mock_storage.download_json.assert_called_once()
