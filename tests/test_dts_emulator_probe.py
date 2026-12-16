from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from scripts import dts_emulator_probe as probe


class _Response:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self.payload

    def raise_for_status(self) -> None:
        return None


class _Socket:
    def __init__(self, connection_result: int = 1) -> None:
        self.connection_result = connection_result

    def __enter__(self) -> _Socket:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def connect_ex(self, _address: tuple[str, int]) -> int:
        return self.connection_result


def _set_probe_paths(monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    log_path = probe.REPO_ROOT / ".dts-emulator-probe-unit.log"
    secrets_path = probe.REPO_ROOT / ".dts-emulator-probe-unit-secrets"
    assert not log_path.exists()
    assert not secrets_path.exists()
    monkeypatch.setattr(probe, "LOG_PATH", log_path)
    monkeypatch.setattr(probe, "SECRETS_PATH", secrets_path)
    return log_path, secrets_path


def test_probe_restarts_host_then_completes_event_and_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    log_path, secrets_path = _set_probe_paths(monkeypatch)
    monkeypatch.setenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", "Endpoint=http://localhost:8080")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SOCKS_PROXY"):
        monkeypatch.setenv(name, "http://proxy.invalid")
    monkeypatch.setattr(probe.socket, "socket", _Socket)

    first_host = object()
    second_host = object()
    hosts = iter((first_host, second_host))

    def start_host() -> object:
        return next(hosts)

    monkeypatch.setattr(probe, "_start_host", start_host)
    monkeypatch.setattr(probe, "_wait_for_host", lambda _host: None)
    stopped: list[object] = []
    monkeypatch.setattr(probe, "_stop_host", stopped.append)

    management = {
        "id": "run-1",
        "statusQueryGetUri": "http://localhost/status/run-1",
        "sendEventPostUri": "http://localhost/events/{eventName}",
    }
    post_responses = iter((_Response(management), _Response({})))
    posted: list[tuple[str, dict]] = []
    timeline: list[str] = []

    def post(url: str, **kwargs: dict) -> _Response:
        posted.append((url, kwargs))
        if url.endswith("/events/continue"):
            timeline.append("external_event")
        return next(post_responses)

    status_responses = iter(
        (
            {
                "runtimeStatus": "Running",
                "customStatus": {"timerScheduled": True, "timerFired": False},
            },
            {
                "runtimeStatus": "Running",
                "customStatus": {"timerScheduled": True, "timerFired": True},
            },
            {
                "runtimeStatus": "Completed",
                "output": {
                    "event": {"recoveredAfterRestart": True},
                    "timerScheduled": True,
                    "timerFired": True,
                },
            },
        )
    )

    def get_status(*_args: object, **_kwargs: object) -> _Response:
        payload = next(status_responses)
        custom_status = payload.get("customStatus", {})
        if custom_status.get("timerFired") is True:
            timeline.append("timer_fired")
        elif custom_status.get("timerScheduled") is True:
            timeline.append("timer_pending")
        status_code = 202 if payload["runtimeStatus"] == "Running" else 200
        return _Response(payload, status_code=status_code)

    monkeypatch.setattr(probe.httpx, "post", post)
    monkeypatch.setattr(probe.httpx, "get", get_status)

    result = probe.run_probe()

    assert result["instanceId"] == "run-1"
    assert result["hostRestartedWhileWaiting"] is True
    assert result["timerScheduledBeforeRestart"] is True
    assert result["output"] == {
        "event": {"recoveredAfterRestart": True},
        "timerScheduled": True,
        "timerFired": True,
    }
    assert posted[1][0] == "http://localhost/events/continue"
    assert posted[1][1]["json"] == {"recoveredAfterRestart": True}
    assert timeline == ["timer_pending", "timer_fired", "external_event"]
    assert stopped == [first_host, second_host]
    assert not log_path.exists()
    assert not secrets_path.exists()
    assert all(name not in probe.os.environ for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SOCKS_PROXY"))


def test_probe_does_not_send_event_until_recovered_timer_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_probe_paths(monkeypatch)
    monkeypatch.setenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", "Endpoint=http://localhost:8080")
    monkeypatch.setattr(probe.socket, "socket", _Socket)
    hosts = iter((object(), object()))

    def start_host() -> object:
        return next(hosts)

    monkeypatch.setattr(probe, "_start_host", start_host)
    monkeypatch.setattr(probe, "_wait_for_host", lambda _host: None)
    monkeypatch.setattr(probe, "_stop_host", lambda _host: None)

    management = {
        "id": "run-1",
        "statusQueryGetUri": "http://localhost/status/run-1",
        "sendEventPostUri": "http://localhost/events/{eventName}",
    }
    posted_urls: list[str] = []

    def post(url: str, **_kwargs: dict) -> _Response:
        posted_urls.append(url)
        if url.endswith("/api/start"):
            return _Response(management)
        return _Response({})

    monkeypatch.setattr(probe.httpx, "post", post)
    monkeypatch.setattr(
        probe.httpx,
        "get",
        lambda *_args, **_kwargs: _Response(
            {"runtimeStatus": "Completed", "output": {"event": {}, "timerScheduled": True, "timerFired": True}}
        ),
    )
    monkeypatch.setattr(
        probe,
        "_wait_for_timer_scheduled",
        lambda _status_url: {"customStatus": {"timerScheduled": True, "timerFired": False}},
    )

    def missing_recovery(_status_url: str) -> dict:
        raise TimeoutError("Probe timer did not fire after host restart")

    monkeypatch.setattr(probe, "_wait_for_timer_fired", missing_recovery, raising=False)

    with pytest.raises(TimeoutError, match="did not fire after host restart"):
        probe.run_probe()

    assert posted_urls == ["http://127.0.0.1:7073/api/start"]


def test_probe_requires_scheduler_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_probe_paths(monkeypatch)
    monkeypatch.delenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", raising=False)

    with pytest.raises(RuntimeError, match="DURABLE_TASK_SCHEDULER_CONNECTION_STRING"):
        probe.run_probe()


def test_probe_refuses_preexisting_log_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", "Endpoint=http://localhost:8080")
    monkeypatch.setattr(probe, "LOG_PATH", Mock(exists=Mock(return_value=True)))

    with pytest.raises(RuntimeError, match="refusing to overwrite"):
        probe.run_probe()


def test_probe_refuses_an_occupied_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_probe_paths(monkeypatch)
    monkeypatch.setenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", "Endpoint=http://localhost:8080")
    monkeypatch.setattr(probe.socket, "socket", lambda: _Socket(connection_result=0))

    with pytest.raises(RuntimeError, match="requires free local port"):
        probe.run_probe()


def test_start_host_uses_shared_environment_and_isolated_script_root(monkeypatch: pytest.MonkeyPatch) -> None:
    log_path = probe.REPO_ROOT / ".dts-emulator-probe-start-host.log"
    assert not log_path.exists()
    monkeypatch.setattr(probe, "LOG_PATH", log_path)
    monkeypatch.setenv("PYTHONPATH", "/existing/python/path")
    monkeypatch.setenv("DURABLE_TASK_SCHEDULER_CONNECTION_STRING", "Endpoint=http://localhost:8080")
    monkeypatch.setenv(
        "AzureFunctionsJobHost__extensions__durableTask__storageProvider__type",
        "AzureStorage",
    )
    environment_builder = Mock(wraps=probe.build_func_host_env)
    monkeypatch.setattr(probe, "build_func_host_env", environment_builder, raising=False)
    popen = Mock(return_value=object())
    monkeypatch.setattr(probe.subprocess, "Popen", popen)
    try:
        probe._start_host()
    finally:
        log_path.unlink(missing_ok=True)

    environment_builder.assert_called_once()
    assert environment_builder.call_args.kwargs == {"test_mode": True, "role": "compute"}
    args, kwargs = popen.call_args
    assert args[0] == ["func", "start", "--python", "--port", str(probe.PORT)]
    assert kwargs["cwd"] == probe.PROBE_ROOT
    assert kwargs["env"]["DURABLE_TASK_SCHEDULER_CONNECTION_STRING"] == "Endpoint=http://localhost:8080"
    assert "AzureFunctionsJobHost__extensions__durableTask__storageProvider__type" not in kwargs["env"]
    assert kwargs["env"]["AzureWebJobsScriptRoot"] == str(probe.PROBE_ROOT)
    assert kwargs["env"]["PYTHONPATH"].startswith(f"{probe.PROBE_ROOT}:")


def test_stop_host_uses_graceful_shutdown_and_escalates() -> None:
    stopped = Mock(poll=Mock(return_value=0))
    probe._stop_host(stopped)
    stopped.terminate.assert_not_called()

    graceful = Mock(poll=Mock(return_value=None))
    probe._stop_host(graceful)
    graceful.terminate.assert_called_once()
    graceful.wait.assert_called_once_with(timeout=10)

    forced = Mock(poll=Mock(return_value=None))
    forced.wait.side_effect = (subprocess.TimeoutExpired("func", 10), None)
    probe._stop_host(forced)
    forced.kill.assert_called_once()
    assert forced.wait.call_args_list[-1].args == ()
    assert forced.wait.call_args_list[-1].kwargs == {"timeout": 5}


def test_wait_for_host_handles_ready_exit_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    running = Mock(poll=Mock(return_value=None))
    monkeypatch.setattr(probe.httpx, "get", lambda *_args, **_kwargs: _Response({}, status_code=200))
    probe._wait_for_host(running)

    exited = Mock(poll=Mock(return_value=9), returncode=9)
    with pytest.raises(RuntimeError, match="exited with code 9"):
        probe._wait_for_host(exited)

    monkeypatch.setattr(probe.time, "monotonic", Mock(side_effect=(0, 0, 2)))
    monkeypatch.setattr(probe.time, "sleep", Mock())
    monkeypatch.setattr(probe.httpx, "get", lambda *_args, **_kwargs: _Response({}, status_code=503))
    with pytest.raises(TimeoutError, match="did not become ready"):
        probe._wait_for_host(running, timeout=1)


def test_fetch_status_handles_completion_failure_and_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    completed = {"runtimeStatus": "Completed", "output": {"ok": True}}
    monkeypatch.setattr(probe.httpx, "get", lambda *_args, **_kwargs: _Response(completed))
    assert probe._fetch_status("http://localhost/status") == completed

    failed = {"runtimeStatus": "Failed"}
    monkeypatch.setattr(probe.httpx, "get", lambda *_args, **_kwargs: _Response(failed))
    with pytest.raises(RuntimeError, match="ended as Failed"):
        probe._fetch_status("http://localhost/status")

    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(probe.time, "monotonic", Mock(side_effect=(0, 0, 2)))
    monkeypatch.setattr(probe.time, "sleep", Mock())
    monkeypatch.setattr(
        probe.httpx,
        "get",
        lambda *_args, **_kwargs: _Response({"runtimeStatus": "Running"}),
    )
    with pytest.raises(TimeoutError, match="did not complete"):
        probe._fetch_status("http://localhost/status")


def test_probe_requires_timer_pending_before_host_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(probe.time, "monotonic", Mock(side_effect=(0, 0, 2)))
    monkeypatch.setattr(probe.time, "sleep", Mock())
    monkeypatch.setattr(
        probe.httpx,
        "get",
        lambda *_args, **_kwargs: _Response({"runtimeStatus": "Running", "customStatus": None}, status_code=202),
    )

    with pytest.raises(TimeoutError, match="timer was not scheduled"):
        probe._wait_for_timer_scheduled("http://localhost/status", timeout=1.0)


def test_wait_for_timer_fired_times_out_while_timer_is_still_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(probe.time, "monotonic", Mock(side_effect=(0, 0, 2)))
    monkeypatch.setattr(probe.time, "sleep", Mock())
    monkeypatch.setattr(
        probe.httpx,
        "get",
        lambda *_args, **_kwargs: _Response(
            {
                "runtimeStatus": "Running",
                "customStatus": {"timerScheduled": True, "timerFired": False},
            },
            status_code=202,
        ),
    )

    with pytest.raises(TimeoutError, match="did not fire after host restart"):
        probe._wait_for_timer_fired("http://localhost/status", timeout=1.0)


def test_timer_waiters_read_running_status_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    statuses = iter(
        (
            _Response(
                {"runtimeStatus": "Running", "customStatus": {"timerScheduled": True, "timerFired": False}},
                status_code=202,
            ),
            _Response(
                {"runtimeStatus": "Running", "customStatus": {"timerScheduled": True, "timerFired": True}},
                status_code=202,
            ),
        )
    )
    monkeypatch.setattr(probe.httpx, "get", lambda *_args, **_kwargs: next(statuses))
    monkeypatch.setattr(probe.time, "monotonic", Mock(side_effect=(0, 0, 2, 0, 0, 2)))
    monkeypatch.setattr(probe.time, "sleep", Mock())

    pending = probe._wait_for_timer_scheduled("http://localhost/status", timeout=1.0)
    fired = probe._wait_for_timer_fired("http://localhost/status", timeout=1.0)

    assert pending["customStatus"]["timerFired"] is False
    assert fired["customStatus"]["timerFired"] is True
