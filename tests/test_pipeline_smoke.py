"""Tests for the deployment pipeline smoke client."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import Mock

import pipeline_smoke
import pytest


class _Response:
    def __init__(self, body: dict[str, object]) -> None:
        self._body = json.dumps(body).encode()

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def test_pipeline_smoke_reservation_uses_function_key_and_validates_receipt(monkeypatch) -> None:
    calls: list[object] = []

    def urlopen(request, timeout):
        calls.extend((request, timeout))
        return _Response(
            {
                "org_id": "org-canopex-pipeline-smoke",
                "user_id": "canopex-pipeline-smoke",
                "instance_id": "00000000-0000-0000-0000-000000000001",
                "parcel_count": 2,
            }
        )

    monkeypatch.setattr(pipeline_smoke.urllib.request, "urlopen", urlopen)
    receipt = pipeline_smoke.create_pipeline_smoke_reservation(
        "func-kmlsat-dev.example.test",
        "scoped-key",
        "00000000-0000-0000-0000-000000000001",
        b"two-parcel-kml",
    )

    request = calls[0]
    assert request.full_url == "https://func-kmlsat-dev.example.test/api/pipeline-smoke-reservation"
    assert request.get_method() == "POST"
    assert request.get_header("X-functions-key") == "scoped-key"
    assert json.loads(request.data) == {
        "instance_id": "00000000-0000-0000-0000-000000000001",
        "kml_base64": base64.b64encode(b"two-parcel-kml").decode("ascii"),
    }
    assert calls[1] == 30
    assert receipt == {
        "org_id": "org-canopex-pipeline-smoke",
        "user_id": "canopex-pipeline-smoke",
        "instance_id": "00000000-0000-0000-0000-000000000001",
        "parcel_count": 2,
    }


def test_function_key_fetch_is_scoped_to_pipeline_smoke(monkeypatch) -> None:
    run = Mock(return_value=Mock(stdout="function-key\n"))
    monkeypatch.setattr(pipeline_smoke.subprocess, "run", run)

    assert pipeline_smoke.get_pipeline_smoke_function_key("rg-dev", "func-kmlsat-dev-orch") == "function-key"
    command = run.call_args.args[0]
    assert command[:5] == ["az", "functionapp", "function", "keys", "list"]
    assert command[command.index("--function-name") + 1] == "pipeline_smoke_reservation"
    assert command[command.index("--query") + 1] == "default"


def test_function_key_fetch_fails_when_key_is_empty(monkeypatch) -> None:
    monkeypatch.setattr(pipeline_smoke.subprocess, "run", Mock(return_value=Mock(stdout=" \n")))
    with pytest.raises(RuntimeError, match="empty pipeline smoke function key"):
        pipeline_smoke.get_pipeline_smoke_function_key("rg-dev", "func-kmlsat-dev-orch")


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"org_id": "org-canopex-pipeline-smoke"}, "invalid receipt"),
        (
            {
                "org_id": "org-canopex-pipeline-smoke",
                "user_id": "canopex-pipeline-smoke",
                "instance_id": "different-instance",
                "parcel_count": 1,
            },
            "different instance ID",
        ),
    ],
)
def test_reservation_rejects_bad_receipts(monkeypatch, body, error) -> None:
    monkeypatch.setattr(pipeline_smoke.urllib.request, "urlopen", lambda *_args, **_kwargs: _Response(body))
    with pytest.raises(RuntimeError, match=error):
        pipeline_smoke.create_pipeline_smoke_reservation(
            "func-kmlsat-dev.example.test",
            "scoped-key",
            "00000000-0000-0000-0000-000000000001",
            b"kml-bytes",
        )


def test_upload_smoke_ticket_carries_the_reservation_owner(monkeypatch) -> None:
    tickets: list[dict[str, str]] = []

    def run(command, **_kwargs):
        if command[command.index("--name") + 1].startswith(".tickets/"):
            ticket_path = command[command.index("--file") + 1]
            tickets.append(json.loads(Path(ticket_path).read_bytes()))
        return Mock()

    monkeypatch.setattr(pipeline_smoke.subprocess, "run", run)
    pipeline_smoke.upload_smoke_blobs(
        "storage",
        "storage-key",
        "smoke-instance",
        b"kml",
        org_id="org-canopex-pipeline-smoke",
        user_id="canopex-pipeline-smoke",
    )

    assert tickets == [
        {
            "user_id": "canopex-pipeline-smoke",
            "tier": "enterprise",
            "correlation_id": "smoke-instance",
            "org_id": "org-canopex-pipeline-smoke",
        }
    ]


def test_main_uses_reservation_receipt_before_publishing(monkeypatch, tmp_path) -> None:
    from uuid import UUID

    fixture = tmp_path / "sample.kml"
    fixture.write_bytes(b"kml-data")
    calls: list[tuple[str, tuple, dict]] = []

    def record(name, result=None):
        def inner(*args, **kwargs):
            calls.append((name, args, kwargs))
            return result

        return inner

    monkeypatch.setattr(
        pipeline_smoke.sys,
        "argv",
        [
            "pipeline_smoke.py",
            "--storage-account",
            "storage",
            "--orch-hostname",
            "func-kmlsat-dev.example.test",
            "--resource-group",
            "rg-dev",
            "--orch-app-name",
            "func-kmlsat-dev-orch",
            "--kml-file",
            str(fixture),
        ],
    )
    monkeypatch.setattr(pipeline_smoke, "get_storage_key", record("storage-key", "storage-secret"))
    monkeypatch.setattr(pipeline_smoke, "get_durable_key", record("durable-key", "durable-secret"))
    monkeypatch.setattr(pipeline_smoke, "get_pipeline_smoke_function_key", record("function-key", "function-secret"))
    monkeypatch.setattr(
        pipeline_smoke.uuid,
        "uuid4",
        lambda: UUID("00000000-0000-0000-0000-000000000001"),
    )
    monkeypatch.setattr(
        pipeline_smoke,
        "create_pipeline_smoke_reservation",
        record(
            "reserve",
            {
                "org_id": "org-canopex-pipeline-smoke",
                "user_id": "canopex-pipeline-smoke",
                "instance_id": "00000000-0000-0000-0000-000000000001",
                "parcel_count": 2,
            },
        ),
    )
    monkeypatch.setattr(pipeline_smoke, "upload_smoke_blobs", record("upload"))
    monkeypatch.setattr(pipeline_smoke, "poll_orchestration", record("poll", {"runtimeStatus": "Completed"}))
    monkeypatch.setattr(pipeline_smoke, "delete_smoke_blobs", record("cleanup"))

    pipeline_smoke.main()

    names = [name for name, _args, _kwargs in calls]
    assert names.index("reserve") < names.index("upload") < names.index("poll") < names.index("cleanup")
    reservation_call = next(call for call in calls if call[0] == "reserve")
    assert reservation_call[1] == (
        "func-kmlsat-dev.example.test",
        "function-secret",
        "00000000-0000-0000-0000-000000000001",
        b"kml-data",
    )
    upload_call = next(call for call in calls if call[0] == "upload")
    assert upload_call[1][2] == "00000000-0000-0000-0000-000000000001"
    assert upload_call[1][3] == b"kml-data"
    assert upload_call[2] == {"org_id": "org-canopex-pipeline-smoke", "user_id": "canopex-pipeline-smoke"}
