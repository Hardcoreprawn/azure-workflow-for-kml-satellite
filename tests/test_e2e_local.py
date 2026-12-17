"""Tests for the local/CI pipeline e2e gate (#1215).

Only the pure decision logic is unit-tested here — starting a real `func`
process and polling a real orchestrator is inherently I/O, exercised for
real by ``make test-pipeline-local``, not something worth mocking in unit tests.
"""

from __future__ import annotations

import builtins
import json
import os
import subprocess
from functools import partial
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import MagicMock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

import scripts.e2e_local as runner
import scripts.local_durable as management


def test_local_management_polling_rejects_remote_host(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("must not read or send local keys")

    monkeypatch.setattr(management.BlobServiceClient, "from_connection_string", unexpected)
    monkeypatch.setattr(management.httpx, "get", unexpected)
    with pytest.raises(ValueError, match="local Functions host"):
        management.local_durable_keys("https://production.example")
    with pytest.raises(ValueError, match="local Functions host"):
        management.fetch_poll_status("https://production.example/status", management_keys=["local-test-key"])


def test_local_management_polling_tries_keys_in_headers_without_url_secret(monkeypatch):
    requests = []

    def get(url, *, timeout, headers):
        requests.append((url, headers))
        return SimpleNamespace(
            status_code=401 if len(requests) == 1 else 200,
            json=lambda: {"runtimeStatus": "Completed", "output": {"status": "completed"}},
        )

    monkeypatch.setattr(runner.httpx, "get", get)
    result = runner._fetch_poll_status(
        "http://func/runtime/webhooks/durabletask/instances/run", management_keys=["old-test-key", "current-test-key"]
    )
    assert result[:2] == (200, "status")
    assert [headers["x-functions-key"] for _, headers in requests] == ["old-test-key", "current-test-key"]
    assert all("key" not in url and "code=" not in url for url, _ in requests)


@pytest.mark.parametrize("available", [True, False])
def test_local_polling_restores_offloaded_inventory_or_fails_explicitly(monkeypatch, available):
    from blueprints.pipeline._status import SummaryArtifactInventoryUnavailableError

    ref = "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json"
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "runtimeStatus": "Completed",
        "output": {
            "instance_id": "run-1",
            "status": "completed",
            "details_refs": [{"field": "download_results", "container": "kml-output", "ref": ref, "count": 1}],
            "artifacts": {"rawImageryPaths": []},
        },
    }
    monkeypatch.setattr(management.httpx, "get", MagicMock(return_value=response))
    storage = MagicMock()
    if available:
        storage.download_json.return_value = {
            "field": "download_results",
            "items": ["imagery/raw/aoi-0/scene-0.tif"],
        }
    else:
        storage.download_json.side_effect = FileNotFoundError("inventory missing")
    monkeypatch.setattr("treesight.storage.client.BlobStorageClient", MagicMock(return_value=storage))

    url = "http://localhost/runtime/webhooks/durabletask/instances/run-1"
    if available:
        code, kind, payload = management.fetch_poll_status(url)
        assert (code, kind) == (200, "status")
        assert payload is not None
        assert payload["output"]["artifacts"]["rawImageryPaths"] == ["imagery/raw/aoi-0/scene-0.tif"]
    else:
        with pytest.raises(SummaryArtifactInventoryUnavailableError):
            management.fetch_poll_status(url)


@pytest.mark.parametrize("host", ["localhost:7071", "127.0.0.1:7072"])
def test_loopback_management_polling_discovers_keys_only_after_unauthorized(monkeypatch, host):
    service = MagicMock()
    container = service.get_container_client.return_value
    container.list_blobs.return_value = [SimpleNamespace(name="host.json")]
    container.get_blob_client.return_value.download_blob.return_value.readall.return_value = json.dumps(
        {"systemKeys": [{"name": "durabletask_extension", "value": "durable-test"}]}
    ).encode()
    monkeypatch.setattr(management.BlobServiceClient, "from_connection_string", lambda _connection: service)
    requests = []

    def get(url, *, timeout, headers=None):
        requests.append((url, headers))
        return SimpleNamespace(status_code=401 if headers is None else 200, json=lambda: {"runtimeStatus": "Completed"})

    monkeypatch.setattr(runner.httpx, "get", get)
    result = runner._fetch_poll_status(f"http://{host}/runtime/webhooks/durabletask/instances/run")
    assert result[:2] == (200, "status")
    assert requests[0][1] is None
    assert requests[1][1] == {"x-functions-key": "durable-test"}


def test_auth_disabled_management_polling_does_not_read_secrets(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("auth-disabled host must not need key discovery")

    monkeypatch.setattr(management.BlobServiceClient, "from_connection_string", unexpected)
    monkeypatch.setattr(
        management.httpx,
        "get",
        lambda *_args, **_kwargs: SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Completed"}),
    )
    assert management.fetch_poll_status("http://localhost/runtime/webhooks/durabletask/instances/run")[:2] == (
        200,
        "status",
    )


class TestBuildFuncHostEnv:
    @pytest.mark.parametrize("available", [False, True])
    def test_local_container_polling_reads_only_durable_system_key(self, monkeypatch, available):
        service = MagicMock()
        container = service.get_container_client.return_value
        container.list_blobs.return_value = [SimpleNamespace(name="host.json")]
        payload = {"systemKeys": [{"name": "eventgrid_extension", "value": "eventgrid-test"}]}
        if available:
            payload["systemKeys"].append({"name": "durabletask_extension", "value": "durable-test"})
        container.get_blob_client.return_value.download_blob.return_value.readall.return_value = json.dumps(
            payload
        ).encode()
        monkeypatch.setattr(management.BlobServiceClient, "from_connection_string", lambda _connection: service)
        if available:
            assert management.local_durable_keys("http://func:80") == ["durable-test"]
        else:
            with pytest.raises(RuntimeError, match="extension key unavailable"):
                management.local_durable_keys("http://func:80")

    def test_always_enables_test_mode(self):
        env = runner.build_func_host_env({})
        assert env["CANOPEX_TEST_MODE"] == "1"

    def test_fills_in_dummy_ciam_values_when_missing(self):
        env = runner.build_func_host_env({})
        assert env["CIAM_AUTHORITY"]
        assert env["CIAM_TENANT_ID"]
        assert env["CIAM_API_AUDIENCE"]

    def test_preserves_a_real_ciam_value_if_already_set(self):
        env = runner.build_func_host_env({"CIAM_TENANT_ID": "real-tenant"})
        assert env["CIAM_TENANT_ID"] == "real-tenant"

    def test_always_pins_script_root_to_repo_root(self):
        """Dockerfile.base sets AzureWebJobsScriptRoot=/home/site/wwwroot for
        the production container convention; func start trusts it over the
        actual working directory, so any image inheriting it makes func
        silently look for function_app.py in the wrong place. This must be
        overridden unconditionally, never a setdefault."""
        env = runner.build_func_host_env({"AzureWebJobsScriptRoot": "/home/site/wwwroot"})
        assert env["AzureWebJobsScriptRoot"] == str(runner.REPO_ROOT)

    def test_pins_pwd_to_repo_root(self):
        env = runner.build_func_host_env({"PWD": "/workspace"})
        assert env["PWD"] == str(runner.REPO_ROOT)

    def test_client_claim_hydration_uses_the_selected_azurite_connection(self, monkeypatch):
        monkeypatch.setenv("AzureWebJobsStorage", "inherited-remote-storage")
        monkeypatch.setattr(runner, "AZURITE_CONN_STR", "selected-azurite-connection")

        runner.configure_local_client_storage()

        assert os.environ[runner._AZURE_WEB_JOBS_STORAGE_KEY] == "selected-azurite-connection"

    def test_host_start_requires_dts_connection_before_launch(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", raising=False)
        launch = MagicMock()
        monkeypatch.setattr(runner.subprocess, "Popen", launch)

        with pytest.raises(RuntimeError, match="DURABLE_TASK_SCHEDULER_CONNECTION_STRING"):
            runner._start_role_host(
                role="compute",
                port=7071,
                log_path=tmp_path / "host.log",
                test_mode=True,
            )

        launch.assert_not_called()

    def test_forces_filesystem_secrets_storage(self):
        """The Functions host's blob-backed secrets repository resolves
        devstoreaccount1 straight to 127.0.0.1, ignoring AzureWebJobsStorage's
        actual endpoint — breaks whenever Azurite isn't on localhost."""
        env = runner.build_func_host_env({})
        assert env["AzureWebJobsSecretStorageType"] == "files"  # pragma: allowlist secret

    def test_fills_in_azure_web_jobs_storage_when_missing(self):
        env = runner.build_func_host_env({})
        assert "AzureWebJobsStorage" in env
        assert env["AzureWebJobsStorage"]

    def test_overrides_inherited_storage_with_selected_azurite(self):
        env = runner.build_func_host_env({"AzureWebJobsStorage": "UseDevelopmentStorage=true"})
        assert env["AzureWebJobsStorage"] == runner.AZURITE_CONN_STR

    def test_test_mode_false_omits_canopex_test_mode(self):
        """scripts/real_acquisition_runner.py (#1379) needs the real imagery
        provider, not the synthetic stub CANOPEX_TEST_MODE selects."""
        env = runner.build_func_host_env({}, test_mode=False)
        assert "CANOPEX_TEST_MODE" not in env

    def test_test_mode_false_strips_an_inherited_value(self):
        """A developer's shell may already export CANOPEX_TEST_MODE from a
        previous test-mode run — it must never leak into a real-acquisition
        run just because the parent process happened to have it set."""
        env = runner.build_func_host_env({"CANOPEX_TEST_MODE": "1"}, test_mode=False)
        assert "CANOPEX_TEST_MODE" not in env

    def test_test_mode_false_still_allows_test_principal_auth(self):
        """real_acquisition_runner.py (#1379) needs real imagery (CANOPEX_TEST_MODE
        unset) but must still be able to authenticate its own export-fetch calls
        via a test X-MS-CLIENT-PRINCIPAL header — CANOPEX_ALLOW_TEST_PRINCIPAL is
        the decoupled flag for exactly that."""
        env = runner.build_func_host_env({}, test_mode=False)
        assert env["CANOPEX_ALLOW_TEST_PRINCIPAL"] == "1"

    def test_test_mode_true_does_not_need_allow_test_principal(self):
        """Stub-imagery runs already get test-principal auth via CANOPEX_TEST_MODE
        itself — no need to also set the decoupled flag."""
        env = runner.build_func_host_env({})
        assert "CANOPEX_ALLOW_TEST_PRINCIPAL" not in env


class TestAssertPipelineSucceeded:
    def test_passes_for_a_real_successful_run(self):
        runner.assert_pipeline_succeeded(
            {
                "runtimeStatus": "Completed",
                "output": {
                    "downloadsCompleted": 1,
                    "artifacts": {"rawImageryPaths": ["imagery/raw/x/y/z.tif"]},
                },
            }
        )

    def test_rejects_non_completed_status(self):
        with pytest.raises(AssertionError, match="Failed"):
            runner.assert_pipeline_succeeded({"runtimeStatus": "Failed", "output": {}})

    def test_rejects_zero_completed_downloads(self):
        with pytest.raises(AssertionError, match="completed download"):
            runner.assert_pipeline_succeeded(
                {
                    "runtimeStatus": "Completed",
                    "output": {"downloadsCompleted": 0, "artifacts": {"rawImageryPaths": []}},
                }
            )

    def test_rejects_missing_raw_imagery_paths(self):
        with pytest.raises(AssertionError, match="rawImageryPaths"):
            runner.assert_pipeline_succeeded(
                {
                    "runtimeStatus": "Completed",
                    "output": {"downloadsCompleted": 1, "artifacts": {"rawImageryPaths": []}},
                }
            )


class TestStopFuncHost:
    def test_returns_immediately_if_already_exited(self):
        proc = MagicMock()
        proc.poll.return_value = 0
        runner._stop_role_host(proc)
        proc.terminate.assert_not_called()

    def test_terminates_cleanly_when_process_responds(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.return_value = 0
        runner._stop_role_host(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_not_called()

    def test_escalates_to_kill_when_terminate_times_out(self):
        proc = MagicMock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired(cmd="func", timeout=10.0), 0]
        runner._stop_role_host(proc)
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()


class TestRepresentativeScenario:
    def test_rejected_event_fails_without_polling(self, monkeypatch):
        monkeypatch.setattr(runner, "upload_kml", lambda *_: ("sample.kml", "url", 1))
        submit = MagicMock(side_effect=RuntimeError("Webhook rejected with HTTP 500"))
        poll = MagicMock()
        monkeypatch.setattr(runner, "fire_event_grid", submit)
        monkeypatch.setattr(runner, "poll_orchestration", poll)

        result = runner._run_single_case(runner.build_representative_case_matrix()[0], timeout=1)

        assert submit.call_args.kwargs == {"strict": True}
        poll.assert_not_called()
        assert result["status"] == "Failed"
        assert result["instanceId"] is None
        assert "HTTP 500" in result["error"]

    def test_matrix_containers_match_trigger_contract(self):
        from blueprints.pipeline._blob_url import _validate_blob_event

        for case in runner.build_representative_case_matrix():
            _validate_blob_event("sample.kml", case["container"], {"contentLength": 1})

    def test_timed_out_case_retains_instance_id(self, monkeypatch):
        monkeypatch.setattr(runner, "upload_kml", lambda *_: ("sample.kml", "url", 1))
        monkeypatch.setattr(runner, "fire_event_grid", lambda *args, **kwargs: "pending-instance")

        def timeout(*args, **kwargs):
            raise TimeoutError("last_status=Running")

        monkeypatch.setattr(runner, "poll_orchestration", timeout)
        result = runner._run_single_case(runner.build_representative_case_matrix()[0], timeout=1)
        assert result["instanceId"] == "pending-instance"
        assert result["status"] == "Failed"
        assert "Running" in result["error"]

    def test_scenario_continues_after_failure_and_stops_host(self, monkeypatch, capsys):
        host = MagicMock()
        stop = MagicMock()
        monkeypatch.setattr(runner, "start_func_host", lambda **kwargs: host)
        monkeypatch.setattr(runner, "stop_func_host", stop)
        monkeypatch.setattr(runner, "wait_for_func_host", lambda **kwargs: None)
        matrix = runner.build_representative_case_matrix()
        first_case_id = matrix[0]["caseId"]

        def fake_run_case(case, **_kwargs):
            status = "Failed" if case["caseId"] == first_case_id else "Succeeded"
            return {"status": status, "instanceId": case["caseId"]}

        run_case = MagicMock(side_effect=fake_run_case)
        monkeypatch.setattr(runner, "_run_single_case", run_case)
        summary = runner.run_scenario("representative", dry_run_matrix=False, timeout=17, interval=0.1)
        assert summary["totals"] == {"succeeded": len(matrix) - 1, "failed": 1, "dryRun": 0}
        assert run_case.call_count == len(matrix)
        stop.assert_called_once_with(host)
        output = capsys.readouterr().out
        assert (
            f"[1/{len(matrix)}] rep-001-sample-kml: Failed (passed=0 failed=1 remaining={len(matrix) - 1})"
        ) in output
        assert (
            f"[{len(matrix)}/{len(matrix)}] rep-011-high-vertex-kml: Succeeded "
            f"(passed={len(matrix) - 1} failed=1 remaining=0)"
        ) in output

    def test_dry_run_never_starts_host(self, monkeypatch):
        host = MagicMock(side_effect=AssertionError("dry run started host"))
        monkeypatch.setattr(runner, "start_func_host", host)
        runner.run_scenario("representative", dry_run_matrix=True)
        host.assert_not_called()

    def test_failed_case_retains_orchestration_evidence(self, monkeypatch):
        monkeypatch.setattr(runner, "upload_kml", lambda *_: ("sample.kml", "url", 1))
        monkeypatch.setattr(runner, "fire_event_grid", lambda *args, **kwargs: "failed-instance")
        monkeypatch.setattr(
            runner,
            "poll_orchestration",
            lambda *args, **kwargs: {"runtimeStatus": "Failed", "output": {"message": "failure"}},
        )
        result = runner._run_single_case(runner.build_representative_case_matrix()[0], timeout=1)
        assert result["status"] == "Failed"
        assert result["instanceId"] == "failed-instance"
        assert result["runtimeStatus"] == "Failed"

    def test_representative_case_matrix_uses_stable_case_ids(self):
        matrix = runner.build_representative_case_matrix()
        assert [case["caseId"] for case in matrix] == [
            "rep-001-sample-kml",
            "rep-002-adjacent-polygons",
            "rep-003-five-polygons",
            "rep-004-vineyard-multi-feature",
            "rep-005-polygon-with-hole",
            "rep-006-multipolygon-placemark",
            "rep-007-many-parcels-kml",
            "rep-008-many-parcels-kmz",
            "rep-009-portfolio-kml",
            "rep-010-portfolio-kmz",
            "rep-011-high-vertex-kml",
        ]

    def test_run_scenario_dry_run_tracks_each_case_and_totals(self):
        summary = runner.run_scenario("representative", dry_run_matrix=True)
        expected = runner.build_representative_case_matrix()
        assert summary["scenario"] == "representative"
        assert summary["totalCases"] == len(expected)
        assert [case["caseId"] for case in summary["cases"]] == [case["caseId"] for case in expected]
        assert all(case["status"] == "DryRun" for case in summary["cases"])
        assert all(case["instanceId"] is None for case in summary["cases"])
        assert summary["totals"] == {"succeeded": 0, "failed": 0, "dryRun": len(expected)}

    def test_representative_dry_run_profiles_mixed_inputs_for_five_synthetic_users(self):
        from treesight.constants import MAX_FEATURES_PER_KML, MAX_KML_FILE_SIZE_BYTES, MAX_KMZ_DECOMPRESSED_BYTES

        first = runner.run_scenario("representative", dry_run_matrix=True, users=5)
        second = runner.run_scenario("representative", dry_run_matrix=True, users=5)

        assert first["totalCases"] >= 10
        assert first["cases"] == second["cases"]
        assert first["users"] == 5
        assert first["totals"]["dryRun"] == first["totalCases"]
        assert {Path(case["inputPath"]).suffix.lower() for case in first["cases"]} == {".kml", ".kmz"}
        owners = [case["syntheticUserId"] for case in first["cases"]]
        assert set(owners) == {f"synthetic-user-{index:03d}" for index in range(1, 6)}
        assert all(owners[index] == f"synthetic-user-{index % 5 + 1:03d}" for index in range(len(owners)))
        assert all(owners.count(owner) >= 2 for owner in set(owners))
        assert sum(case["aoiCount"] > 1 for case in first["cases"]) >= 4
        assert any(case["aoiCount"] > 1 and case["inputPath"].endswith(".kmz") for case in first["cases"])

        for case in first["cases"]:
            assert case["rawBytes"] == Path(case["inputPath"]).stat().st_size
            assert case["rawBytes"] <= MAX_KML_FILE_SIZE_BYTES
            assert case["decompressedBytes"] >= case["rawBytes"]
            assert case["decompressedBytes"] <= MAX_KMZ_DECOMPRESSED_BYTES
            assert case["aoiCount"] > 0
            assert case["placemarkAoiCount"] == case["aoiCount"]
            assert case["aoiCount"] <= MAX_FEATURES_PER_KML
            assert case["polygonPartCount"] >= case["aoiCount"]
            assert case["holeCount"] >= 0
            assert case["vertexCount"] >= case["aoiCount"] * 3

        profiles = {case["profile"]: case for case in first["cases"]}
        assert profiles["many-ordinary-parcel"]["aoiCount"] >= 50
        assert profiles["high-vertex"]["vertexCount"] >= 2_000
        assert profiles["multipart"]["polygonPartCount"] > profiles["multipart"]["aoiCount"]
        assert profiles["with-holes"]["holeCount"] > 0
        assert first["pipelineContext"]["targetIssue"].endswith("/issues/1726")
        assert first["pipelineContext"]["targetAdr"].endswith("/docs/adr/0009-unified-bounded-kml-ingestion.md")
        assert first["pipelineContext"]["documentationPr"].endswith("/pull/1733")
        assert "do not prove bounded streaming" in first["pipelineContext"]["scopeNote"]

    def test_representative_cli_reports_configured_owners_and_concurrency(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "sys.argv",
            [
                "e2e_local.py",
                "--scenario",
                "representative",
                "--users",
                "5",
                "--execution",
                "parallel",
                "--concurrency",
                "3",
                "--dry-run-matrix",
            ],
        )

        runner.main()

        summary = json.loads(capsys.readouterr().out.split("Scenario summary:\n", 1)[1])
        assert summary["totalCases"] >= 10
        assert summary["users"] == 5
        assert summary["execution"] == "parallel"
        assert summary["concurrency"] == 3
        assert all(case["syntheticUserId"].startswith("synthetic-user-") for case in summary["cases"])
        assert all(case["rawBytes"] > 0 and case["decompressedBytes"] >= case["rawBytes"] for case in summary["cases"])
        assert summary["totals"]["dryRun"] == summary["totalCases"]

    def test_run_scenario_raises_for_unknown_scenario(self):
        with pytest.raises(ValueError, match="Unknown scenario"):
            runner.run_scenario("unknown-scenario", dry_run_matrix=True)


class TestFixtureManifest:
    def test_trigger_size_limit_is_inclusive(self, tmp_path):
        from treesight.constants import MAX_KML_FILE_SIZE_BYTES

        fixture = tmp_path / "field.KMZ"
        with fixture.open("wb") as stream:
            stream.truncate(MAX_KML_FILE_SIZE_BYTES)
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "cases": [
                        {
                            "caseId": "limit",
                            "inputPath": fixture.name,
                            "container": "alternate-input",
                            "profile": "normal",
                            "expectedStatus": "Succeeded",
                        }
                    ],
                }
            )
        )
        assert runner.build_representative_case_matrix(manifest)[0]["inputPath"] == str(fixture)

    @pytest.mark.parametrize("defect", ["container", "empty-blob", "oversized"])
    def test_trigger_invalid_fixture_fails_before_host_start(self, monkeypatch, tmp_path, defect):
        from treesight.constants import MAX_KML_FILE_SIZE_BYTES
        from treesight.errors import ContractError

        fixture = tmp_path / "field.kml"
        fixture.write_bytes(b"fixture")
        if defect == "empty-blob":
            fixture.write_bytes(b"")
        elif defect == "oversized":
            with fixture.open("r+b") as stream:
                stream.truncate(MAX_KML_FILE_SIZE_BYTES + 1)
        case = {
            "caseId": "field-001",
            "inputPath": fixture.name,
            "container": "kml-output" if defect == "container" else "kml-input",
            "profile": "normal",
            "expectedStatus": "Succeeded",
        }
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(json.dumps({"schemaVersion": 2, "cases": [case]}))
        host = MagicMock(side_effect=AssertionError("invalid catalogue started host"))
        monkeypatch.setattr(runner, "start_func_host", host)

        with pytest.raises(ContractError):
            runner.run_scenario("representative", dry_run_matrix=False, manifest=manifest)
        host.assert_not_called()

    def test_distinct_fixtures_cannot_share_a_blob_key(self, monkeypatch, tmp_path):
        cases = []
        for directory in ("first", "second"):
            folder = tmp_path / directory
            folder.mkdir()
            (folder / "field.kml").write_text(directory)
            cases.append(
                {
                    "caseId": directory,
                    "inputPath": f"{directory}/field.kml",
                    "container": "kml-input",
                    "profile": "normal",
                    "expectedStatus": "Succeeded",
                }
            )
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(json.dumps({"schemaVersion": 2, "cases": cases}))
        host = MagicMock(side_effect=AssertionError("invalid catalogue started host"))
        monkeypatch.setattr(runner, "start_func_host", host)

        with pytest.raises(ValueError, match="share a blob key"):
            runner.run_scenario("representative", dry_run_matrix=False, manifest=manifest, execution="parallel")
        host.assert_not_called()

    def test_external_manifest_defines_matrix_relative_to_its_location(self, tmp_path):
        fixture = tmp_path / "field.kml"
        fixture.write_text("fixture")
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "cases": [
                        {
                            "caseId": "field-001",
                            "inputPath": "field.kml",
                            "container": "kml-input",
                            "profile": "normal",
                            "expectedStatus": "Succeeded",
                        }
                    ],
                }
            )
        )

        cases = runner.build_representative_case_matrix(manifest)

        assert cases == [
            {
                "caseId": "field-001",
                "inputPath": str(fixture),
                "container": "kml-input",
                "profile": "normal",
                "syntheticUserId": "synthetic-user-001",
            }
        ]

    @pytest.mark.parametrize(
        "defect", ["empty", "duplicate", "missing", "unsupported-outcome", "version", "unknown-field"]
    )
    def test_invalid_manifest_fails_before_host_start(self, monkeypatch, tmp_path, defect):
        fixture = tmp_path / "field.kml"
        fixture.write_text("fixture")
        case = {
            "caseId": "field-001",
            "inputPath": "field.kml",
            "container": "kml-input",
            "profile": "normal",
            "expectedStatus": "Succeeded",
        }
        payload = {"schemaVersion": 2, "cases": [case]}
        if defect == "empty":
            payload["cases"] = []
        elif defect == "duplicate":
            payload["cases"] = [case, case]
        elif defect == "missing":
            case["inputPath"] = "missing.kml"
        elif defect == "unsupported-outcome":
            case["expectedStatus"] = "Failed"
        elif defect == "version":
            payload["schemaVersion"] = 1
        else:
            case["expectdStatus"] = "Succeeded"
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(json.dumps(payload))
        host = MagicMock()
        monkeypatch.setattr(runner, "start_func_host", host)

        with pytest.raises(ValueError):
            runner.run_scenario("representative", dry_run_matrix=False, manifest=manifest)
        host.assert_not_called()

    def test_cli_loads_external_catalogue_in_parallel_dry_run(self, monkeypatch, tmp_path, capsys):
        fixture = tmp_path / "external.kmz"
        archive = BytesIO()
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as zipped:
            zipped.writestr("doc.kml", (Path(__file__).parent / "fixtures" / "sample.kml").read_bytes())
        fixture.write_bytes(archive.getvalue())
        manifest = tmp_path / "catalogue.json"
        manifest.write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "cases": [
                        {
                            "caseId": "external-case",
                            "inputPath": "external.kmz",
                            "container": "kml-input",
                            "profile": "normal",
                            "expectedStatus": "Succeeded",
                        }
                    ],
                }
            )
        )
        monkeypatch.setattr(
            "sys.argv",
            [
                "e2e_local.py",
                "--scenario",
                "representative",
                "--manifest",
                str(manifest),
                "--execution",
                "parallel",
                "--dry-run-matrix",
            ],
        )
        runner.main()
        summary = json.loads(capsys.readouterr().out.split("Scenario summary:\n", 1)[1])
        assert summary["totalCases"] == 1
        assert summary["cases"][0]["inputPath"] == str(fixture)
        assert summary["manifest"] == str(manifest)


class TestExecutionMode:
    def test_parallel_reports_completion_before_slow_first_case(self, monkeypatch, capsys):
        release_first = Event()
        matrix = runner.build_representative_case_matrix()
        monkeypatch.setattr(runner, "start_func_host", lambda **kwargs: MagicMock())
        monkeypatch.setattr(runner, "stop_func_host", lambda *_: None)
        monkeypatch.setattr(runner, "wait_for_func_host", lambda **kwargs: None)

        def run_case(case, **kwargs):
            if case["caseId"] == matrix[0]["caseId"]:
                assert release_first.wait(timeout=5), "first case blocked completion reporting"
            return {"caseId": case["caseId"], "status": "Succeeded"}

        def report(message, **kwargs):
            builtins.print(message, **kwargs)
            second_case_id = matrix[1]["caseId"]
            if f"{second_case_id}: Succeeded" in message:
                assert f"passed=1 failed=0 remaining={len(matrix) - 1}" in message
                assert kwargs["flush"] is True
                release_first.set()

        monkeypatch.setattr(runner, "_run_single_case", run_case)
        monkeypatch.setattr(runner, "print", report, raising=False)
        summary = runner.run_scenario("representative", dry_run_matrix=False, execution="parallel", concurrency=2)

        output = capsys.readouterr().out
        assert output.index(f"{matrix[1]['caseId']}: Succeeded") < output.index(f"{matrix[0]['caseId']}: Succeeded")
        assert [case["caseId"] for case in summary["cases"]] == [case["caseId"] for case in matrix]

    @pytest.mark.parametrize("scenario", ["representative", "single"])
    def test_parallel_clamps_workers_to_case_count(self, scenario):
        summary = runner.run_scenario(scenario, dry_run_matrix=True, execution="parallel", concurrency=99)
        expected = len(runner.build_representative_case_matrix()) if scenario == "representative" else 1
        assert summary["concurrency"] == expected

    def test_parallel_overlaps_cases_with_bounded_concurrency_and_retains_failures(self, monkeypatch):
        rendezvous = Barrier(2, timeout=5)
        lock = Lock()
        active = {"count": 0, "peak": 0}
        matrix = runner.build_representative_case_matrix()
        host = MagicMock()
        stop = MagicMock()
        monkeypatch.setattr(runner, "start_func_host", lambda **kwargs: host)
        monkeypatch.setattr(runner, "stop_func_host", stop)
        monkeypatch.setattr(runner, "wait_for_func_host", lambda **kwargs: None)

        def run_case(case, **kwargs):
            with lock:
                active["count"] += 1
                active["peak"] = max(active["peak"], active["count"])
            if case["caseId"] != matrix[-1]["caseId"]:
                rendezvous.wait()
            with lock:
                active["count"] -= 1
            status = "Failed" if case["caseId"] == matrix[0]["caseId"] else "Succeeded"
            return {"caseId": case["caseId"], "status": status}

        monkeypatch.setattr(runner, "_run_single_case", run_case)
        summary = runner.run_scenario("representative", dry_run_matrix=False, execution="parallel", concurrency=2)

        assert active == {"count": 0, "peak": 2}
        assert [case["caseId"] for case in summary["cases"]] == [case["caseId"] for case in matrix]
        assert summary["totals"] == {"succeeded": len(matrix) - 1, "failed": 1, "dryRun": 0}
        assert summary["execution"] == "parallel"
        assert summary["concurrency"] == 2
        assert summary["elapsedSeconds"] >= 0
        stop.assert_called_once_with(host)

    @pytest.mark.parametrize("execution,concurrency", [("unknown", 2), ("parallel", 0), ("serial", -1)])
    def test_invalid_execution_is_rejected_before_starting_host(self, monkeypatch, execution, concurrency):
        host = MagicMock()
        monkeypatch.setattr(runner, "start_func_host", host)
        with pytest.raises(ValueError):
            runner.run_scenario("representative", dry_run_matrix=False, execution=execution, concurrency=concurrency)
        host.assert_not_called()

    def test_nonpositive_synthetic_user_count_is_rejected_before_starting_host(self, monkeypatch):
        host = MagicMock()
        monkeypatch.setattr(runner, "start_func_host", host)
        with pytest.raises(ValueError, match="users must be positive"):
            runner.run_scenario("representative", dry_run_matrix=False, users=0)
        host.assert_not_called()

    def test_cli_parallel_dry_run_reports_effective_concurrency(self, monkeypatch, capsys):
        monkeypatch.setattr(
            "sys.argv",
            [
                "e2e_local.py",
                "--scenario",
                "representative",
                "--execution",
                "parallel",
                "--concurrency",
                "2",
                "--dry-run-matrix",
            ],
        )
        runner.main()
        summary = json.loads(capsys.readouterr().out.split("Scenario summary:\n", 1)[1])
        assert summary["execution"] == "parallel"
        assert summary["concurrency"] == 2
        assert summary["totals"]["dryRun"] == len(runner.build_representative_case_matrix())

    def test_serial_dry_run_uses_one_worker(self):
        summary = runner.run_scenario("representative", dry_run_matrix=True, execution="serial", concurrency=3)
        assert summary["concurrency"] == 1


class TestPollingProgress:
    @pytest.mark.parametrize("payload", [[], {}, {"runtimeStatus": []}, {"runtimeStatus": "private payload"}])
    def test_invalid_status_payloads_are_classified_without_leaking_content(self, monkeypatch, payload):
        monkeypatch.setattr(
            runner.httpx, "get", lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: payload)
        )
        assert runner._fetch_poll_status("http://localhost/status") == (200, "invalid_status", None)

    def test_http_errors_are_observed_without_becoming_runtime_status(self, monkeypatch, capsys):
        clock = {"seconds": 0.0}
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock["seconds"])
        monkeypatch.setattr(runner.time, "sleep", lambda seconds: clock.update(seconds=clock["seconds"] + seconds))
        responses = [
            SimpleNamespace(status_code=429, json=lambda: {"error": "private payload"}),
            SimpleNamespace(status_code=503, json=lambda: {"error": "private payload"}),
            SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Completed"}),
        ]
        monkeypatch.setattr(runner.httpx, "get", MagicMock(side_effect=responses))
        observations = []

        result = runner.poll_orchestration("run-1", timeout=60, interval=3, observations=observations)

        assert result["runtimeStatus"] == "Completed"
        assert [sample["httpStatus"] for sample in observations] == [429, 503, 200]
        assert [sample["category"] for sample in observations] == ["rate_limited", "http_error", "status"]
        assert "private payload" not in json.dumps(observations)
        output = capsys.readouterr().out
        assert "http_status=429 category=rate_limited" in output
        assert "Unknown" not in output

    def test_running_orchestration_emits_flushed_heartbeat(self, monkeypatch, capsys):
        clock = {"seconds": 0.0}
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock["seconds"])
        monkeypatch.setattr(runner.time, "sleep", lambda seconds: clock.update(seconds=clock["seconds"] + seconds))
        responses = [
            SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Running"}),
            SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Running"}),
            SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Running"}),
            SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Completed"}),
        ]
        monkeypatch.setattr(runner.httpx, "get", MagicMock(side_effect=responses))
        output = MagicMock(wraps=builtins.print)
        monkeypatch.setattr(runner, "print", output, raising=False)

        result = runner.poll_orchestration("run-1", timeout=60, interval=10)

        assert result["runtimeStatus"] == "Completed"
        captured = capsys.readouterr().out
        assert "[run-1] status=Running elapsed=0s" in captured
        assert "[run-1] status=Running elapsed=20s" in captured
        assert "[run-1] status=Completed elapsed=30s" in captured
        assert all(call.kwargs.get("flush") is True for call in output.call_args_list)

    @pytest.mark.parametrize("unavailable", [404, "transport"])
    def test_unavailable_status_emits_progress_before_timeout(self, monkeypatch, capsys, unavailable):
        clock = {"seconds": 0.0}
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock["seconds"])
        monkeypatch.setattr(runner.time, "sleep", lambda seconds: clock.update(seconds=clock["seconds"] + seconds))
        response = MagicMock(return_value=SimpleNamespace(status_code=404))
        if unavailable == "transport":
            response.side_effect = runner.httpx.ConnectError("unavailable")
        monkeypatch.setattr(runner.httpx, "get", response)

        with pytest.raises(TimeoutError, match="did not reach a terminal state"):
            runner.poll_orchestration("waiting-run", timeout=30, interval=10)

        assert "[waiting-run] status=Awaiting status elapsed=20s" in capsys.readouterr().out

    def test_not_found_status_has_explicit_early_abort(self, monkeypatch):
        clock = {"seconds": 0.0}
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock["seconds"])
        monkeypatch.setattr(runner.time, "sleep", lambda seconds: clock.update(seconds=clock["seconds"] + seconds))
        monkeypatch.setattr(runner.httpx, "get", MagicMock(return_value=SimpleNamespace(status_code=404)))

        with pytest.raises(TimeoutError, match="remained not found for 30s"):
            runner.poll_orchestration("missing-run", timeout=600, interval=10, not_found_timeout=30)

    def test_poll_request_timeout_is_clamped_to_remaining_deadline(self, monkeypatch):
        clock = {"seconds": 0.0}
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock["seconds"])
        monkeypatch.setattr(runner.time, "sleep", lambda seconds: clock.update(seconds=clock["seconds"] + seconds))
        requests = []

        def fetch(*_args, **kwargs):
            requests.append(kwargs["timeout"])
            clock["seconds"] += kwargs["timeout"]
            return SimpleNamespace(status_code=404)

        monkeypatch.setattr(runner.httpx, "get", fetch)
        with pytest.raises(TimeoutError):
            runner.poll_orchestration("slow-run", timeout=3, interval=10, not_found_timeout=30)
        assert requests == [3.0]


class TestScenarioCommand:
    def test_partial_failure_persists_evidence_before_raising(self, monkeypatch, tmp_path: Path):
        result_path = tmp_path / "result.json"
        result_path.write_text('{"stale": true}')
        monkeypatch.setattr(runner, "E2E_RESULT_PATH", result_path)
        monkeypatch.setattr(
            runner,
            "_parse_args",
            lambda: SimpleNamespace(
                scenario="representative",
                dry_run_matrix=False,
                execution="serial",
                concurrency=runner.E2E_DEFAULT_CONCURRENCY,
                users=runner.DEFAULT_SYNTHETIC_USERS,
                manifest=None,
                orchestration_timeout_seconds=17,
                poll_interval_seconds=0.1,
            ),
        )
        summary = {
            "scenario": "representative",
            "totalCases": 3,
            "cases": [
                {"caseId": "rep-001-sample-kml", "status": "Failed", "instanceId": "failed-instance"},
                {"caseId": "rep-002-adjacent-polygons", "status": "Succeeded", "instanceId": "second-instance"},
                {"caseId": "rep-003-five-polygons", "status": "Succeeded", "instanceId": "third-instance"},
            ],
            "totals": {"succeeded": 2, "failed": 1, "dryRun": 0},
        }
        scenario = MagicMock(return_value=summary)
        monkeypatch.setattr(runner, "run_scenario", scenario)

        with pytest.raises(AssertionError, match="1 failing case"):
            runner.main()

        assert json.loads(result_path.read_text()) == summary
        scenario.assert_called_once_with(
            "representative",
            dry_run_matrix=False,
            timeout=17,
            interval=0.1,
            execution="serial",
            concurrency=runner.E2E_DEFAULT_CONCURRENCY,
            manifest=None,
            users=runner.DEFAULT_SYNTHETIC_USERS,
        )

    def test_dry_run_preserves_proof_without_starting_host(self, monkeypatch, tmp_path: Path, capsys):
        result_path = tmp_path / "result.json"
        previous_proof = '{"previous": "completed"}'
        result_path.write_text(previous_proof)
        monkeypatch.setattr(runner, "E2E_RESULT_PATH", result_path)
        monkeypatch.setattr(
            runner,
            "_parse_args",
            lambda: SimpleNamespace(
                scenario="representative",
                dry_run_matrix=True,
                execution="serial",
                concurrency=runner.E2E_DEFAULT_CONCURRENCY,
                users=runner.DEFAULT_SYNTHETIC_USERS,
                manifest=None,
                orchestration_timeout_seconds=17,
                poll_interval_seconds=0.1,
            ),
        )
        host = MagicMock(side_effect=AssertionError("dry run started host"))
        monkeypatch.setattr(runner, "start_func_host", host)

        runner.main()

        host.assert_not_called()
        assert result_path.read_text() == previous_proof
        output = capsys.readouterr().out
        summary = json.loads(output.split("Scenario summary:\n", 1)[1])
        assert summary["totals"] == {
            "succeeded": 0,
            "failed": 0,
            "dryRun": len(runner.build_representative_case_matrix()),
        }
        assert "PASS" not in output

    def test_default_single_command_preserves_proof_format(self, monkeypatch, tmp_path: Path):
        result_path = tmp_path / "result.json"
        monkeypatch.setattr(runner, "E2E_RESULT_PATH", result_path)
        monkeypatch.setattr(runner, "write_e2e_result", partial(runner.write_e2e_result, path=result_path))
        monkeypatch.setattr("sys.argv", ["e2e_local.py"])
        completed = {
            "runtimeStatus": "Completed",
            "instanceId": "single-instance",
            "output": {"downloadsCompleted": 1},
        }
        scenario = MagicMock(
            return_value={
                "scenario": "single",
                "cases": [completed],
                "totals": {"succeeded": 1, "failed": 0, "dryRun": 0},
            }
        )
        monkeypatch.setattr(runner, "run_scenario", scenario)

        runner.main()

        assert scenario.call_args.args == ("single",)
        assert scenario.call_args.kwargs["dry_run_matrix"] is False
        assert scenario.call_args.kwargs["execution"] == "serial"
        assert json.loads(result_path.read_text()) == {
            "fixture": "tests/fixtures/sample.kml",
            **completed,
        }


class TestWriteE2eResult:
    def test_writes_validated_run_summary(self, tmp_path: Path):
        result_path = tmp_path / "result.json"

        runner.write_e2e_result(
            {
                "runtimeStatus": "Completed",
                "instanceId": "instance-1",
                "output": {"downloadsCompleted": 1},
            },
            result_path,
        )

        assert '"fixture": "tests/fixtures/sample.kml"' in result_path.read_text()
        assert '"instanceId": "instance-1"' in result_path.read_text()
        assert '"runtimeStatus": "Completed"' in result_path.read_text()

    def test_overwrites_previous_result(self, tmp_path: Path):
        result_path = tmp_path / "result.json"
        result_path.write_text("old")

        runner.write_e2e_result({"runtimeStatus": "Completed", "output": {}}, result_path)

        assert result_path.read_text().startswith("{")
