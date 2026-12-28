from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from scripts import load_baseline, local_durable, simulate_upload


@pytest.mark.parametrize("poller", ["simulate", "load"])
def test_storage_native_polling_uses_local_management_without_customer_bearer(monkeypatch, poller):
    module = simulate_upload if poller == "simulate" else load_baseline
    requests = []
    monkeypatch.delenv("CANOPEX_API_BEARER_TOKEN", raising=False)

    def get(url, **kwargs):
        requests.append((url, kwargs))
        return SimpleNamespace(status_code=200, json=lambda: {"runtimeStatus": "Completed"})

    monkeypatch.setattr(local_durable.httpx, "get", get)
    if poller == "simulate":
        module.poll_orchestrator("run", timeout=2, interval=0)
    else:
        assert module._poll_status("run", timeout_s=2, poll_interval_s=0)[0] == "Completed"
    assert requests[0][0] == f"{module.FUNC_BASE}/runtime/webhooks/durabletask/instances/run"
    assert "Authorization" not in requests[0][1].get("headers", {})


class _DummyResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def test_fire_event_grid_includes_function_name_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _fake_post(url: str, **kwargs: object) -> _DummyResponse:
        captured["url"] = url
        captured["params"] = kwargs.get("params")
        return _DummyResponse(202, "accepted")

    monkeypatch.setattr(simulate_upload.httpx, "post", _fake_post)
    monkeypatch.setattr(uuid, "uuid4", lambda: "test-id")

    instance_id = simulate_upload.fire_event_grid(
        blob_url="http://127.0.0.1:10000/devstoreaccount1/kml-input/file.kml",
        blob_name="file.kml",
        content_length=123,
        container="kml-input",
        function_name="blob_trigger",
        function_key="abc123",
    )

    assert instance_id == "test-id"
    assert captured["url"] == "http://localhost:7072/runtime/webhooks/eventgrid"
    assert captured["params"] == {"functionName": "blob_trigger", "code": "abc123"}


def test_fire_event_grid_redacts_key_in_logs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fake_post(*_: object, **__: object) -> _DummyResponse:
        return _DummyResponse(202, "accepted")

    monkeypatch.setattr(simulate_upload.httpx, "post", _fake_post)

    simulate_upload.fire_event_grid(
        blob_url="http://127.0.0.1:10000/devstoreaccount1/kml-input/file.kml",
        blob_name="file.kml",
        content_length=123,
        container="kml-input",
        function_name="blob_trigger",
        function_key="secret-key",
    )

    output = capsys.readouterr().out
    assert "secret-key" not in output
    assert "***REDACTED***" in output


def test_fire_event_grid_raises_on_rejected_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_post(*_: object, **__: object) -> _DummyResponse:
        return _DummyResponse(401, "Unauthorized")

    monkeypatch.setattr(simulate_upload.httpx, "post", _fake_post)

    with pytest.raises(simulate_upload.EventGridDeliveryError, match="HTTP 401") as raised:
        simulate_upload.fire_event_grid(
            blob_url="http://127.0.0.1:10000/devstoreaccount1/kml-input/file.kml",
            blob_name="file.kml",
            content_length=123,
            container="kml-input",
        )
    assert raised.value.status_code == 401


def test_fire_event_grid_preserves_ambiguous_server_error_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(simulate_upload.httpx, "post", lambda *_args, **_kwargs: _DummyResponse(500, "unknown"))

    with pytest.raises(simulate_upload.EventGridDeliveryError) as raised:
        simulate_upload.fire_event_grid(
            blob_url="http://127.0.0.1:10000/devstoreaccount1/kml-input/file.kml",
            blob_name="file.kml",
            content_length=123,
            container="kml-input",
        )

    assert raised.value.status_code == 500


def test_fire_event_grid_honours_func_base_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller running against a sibling container (e.g. the dev Event Grid
    relay service, #1269 follow-up) needs to target the func service by
    container name, not the localhost default."""
    captured: dict[str, object] = {}

    def _fake_post(url: str, **kwargs: object) -> _DummyResponse:
        captured["url"] = url
        return _DummyResponse(202, "accepted")

    monkeypatch.setattr(simulate_upload.httpx, "post", _fake_post)

    simulate_upload.fire_event_grid(
        blob_url="http://azurite:10000/devstoreaccount1/kml-input/file.kml",
        blob_name="file.kml",
        content_length=123,
        container="kml-input",
        func_base="http://orch:80",
    )

    assert captured["url"] == "http://orch:80/runtime/webhooks/eventgrid"


def test_upload_kmz_uses_kmz_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    service = MagicMock()
    container = MagicMock()
    container.exists.return_value = True
    blob = MagicMock()
    service.get_container_client.return_value = container
    service.get_blob_client.return_value = blob
    monkeypatch.setattr(simulate_upload.BlobServiceClient, "from_connection_string", lambda *_: service)
    fixture = Path(__file__).parent / "fixtures" / "medium_50.kmz"

    simulate_upload.upload_kml(fixture, "kml-input")

    assert blob.upload_blob.call_args.kwargs["content_settings"].content_type == "application/vnd.google-earth.kmz"


def test_fire_event_grid_marks_kmz_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _fake_post(_url: str, **kwargs: object) -> _DummyResponse:
        captured["json"] = kwargs.get("json")
        return _DummyResponse(202, "accepted")

    monkeypatch.setattr(simulate_upload.httpx, "post", _fake_post)
    simulate_upload.fire_event_grid(
        blob_url="http://127.0.0.1:10000/devstoreaccount1/kml-input/parcel.kmz",
        blob_name="parcel.kmz",
        content_length=123,
        container="kml-input",
    )

    payload = captured["json"]
    assert isinstance(payload, list)
    event = payload[0]
    assert isinstance(event, dict)
    data = event["data"]
    assert isinstance(data, dict)
    assert data["contentType"] == "application/vnd.google-earth.kmz"
