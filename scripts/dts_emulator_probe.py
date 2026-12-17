"""Verify Durable external events, timers, and host restart against the local DTS emulator."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx

from scripts.e2e_local import build_func_host_env

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBE_ROOT = REPO_ROOT / "tests" / "fixtures" / "dts_probe"
PORT = 7073
BASE_URL = f"http://127.0.0.1:{PORT}"
LOG_PATH = REPO_ROOT / ".dts-emulator-probe.log"
SECRETS_PATH = REPO_ROOT / ".e2e-secrets-compute"
TIMEOUT_SECONDS = 90.0
TIMER_WAIT_SECONDS = 15


def _start_host() -> subprocess.Popen:
    env = build_func_host_env(dict(os.environ), test_mode=True, role="compute")
    env.update(
        {
            "AzureWebJobsScriptRoot": str(PROBE_ROOT),
            "AzureFunctionsWebHost__hostid": "canopex-dts-probe-1713",
            "PYTHON_SCRIPT_FILE_NAME": "function_app.py",
            "PWD": str(PROBE_ROOT),
        }
    )
    env["PYTHONPATH"] = os.pathsep.join(part for part in (str(PROBE_ROOT), env.get("PYTHONPATH", "")) if part)
    log = LOG_PATH.open("a", encoding="utf-8")
    try:
        return subprocess.Popen(
            ["func", "start", "--python", "--port", str(PORT)],
            cwd=PROBE_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
    finally:
        log.close()


def _stop_host(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _wait_for_host(proc: subprocess.Popen, timeout: float = TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Probe Functions host exited with code {proc.returncode}; see {LOG_PATH}")
        try:
            response = httpx.get(f"{BASE_URL}/api/health", timeout=2)
        except httpx.TransportError:
            # The health endpoint is unavailable until Core Tools finishes starting; retry.
            response = None
        if response is not None and response.status_code == 200:
            return
        time.sleep(0.25)
    raise TimeoutError(f"Probe Functions host did not become ready; see {LOG_PATH}")


def _fetch_status(status_url: str) -> dict:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        response = httpx.get(status_url, timeout=5)
        if response.status_code in {200, 202}:
            payload = response.json()
            if payload.get("runtimeStatus") == "Completed":
                return payload
            if payload.get("runtimeStatus") in {"Failed", "Canceled", "Terminated"}:
                raise RuntimeError(f"Probe orchestration ended as {payload['runtimeStatus']}: {payload}")
        time.sleep(0.25)
    raise TimeoutError("Probe orchestration did not complete after external event and timer")


def _wait_for_timer_scheduled(status_url: str, timeout: float = TIMEOUT_SECONDS) -> dict:
    deadline = time.monotonic() + timeout
    last_status = None
    while time.monotonic() < deadline:
        response = httpx.get(status_url, timeout=5)
        if response.status_code in {200, 202}:
            payload = response.json()
            last_status = payload
            status = payload.get("runtimeStatus")
            if status in {"Failed", "Canceled", "Terminated", "Completed"}:
                raise RuntimeError(f"Probe orchestration ended before scheduling its timer: {payload}")
            custom_status = payload.get("customStatus")
            if (
                isinstance(custom_status, dict)
                and custom_status.get("timerScheduled") is True
                and custom_status.get("timerFired") is False
            ):
                return payload
        time.sleep(0.25)
    raise TimeoutError(f"Probe orchestration timer was not scheduled before host restart: {last_status}")


def _wait_for_timer_fired(status_url: str, timeout: float = TIMEOUT_SECONDS) -> dict:
    deadline = time.monotonic() + timeout
    last_status = None
    while time.monotonic() < deadline:
        response = httpx.get(status_url, timeout=5)
        if response.status_code in {200, 202}:
            payload = response.json()
            last_status = payload
            status = payload.get("runtimeStatus")
            if status in {"Failed", "Canceled", "Terminated", "Completed"}:
                raise RuntimeError(f"Probe orchestration ended before its timer fired: {payload}")
            custom_status = payload.get("customStatus")
            if (
                isinstance(custom_status, dict)
                and custom_status.get("timerScheduled") is True
                and custom_status.get("timerFired") is True
            ):
                return payload
        time.sleep(0.25)
    raise TimeoutError(f"Probe timer did not fire after host restart: {last_status}")


def run_probe() -> dict:
    if not os.environ.get("DURABLE_TASK_SCHEDULER_CONNECTION_STRING"):
        raise RuntimeError("Set DURABLE_TASK_SCHEDULER_CONNECTION_STRING for the local DTS emulator")
    if LOG_PATH.exists() or SECRETS_PATH.exists():
        raise RuntimeError("Probe log or secrets path already exists; refusing to overwrite unrelated files")
    with socket.socket() as connection:
        if connection.connect_ex(("127.0.0.1", PORT)) == 0:
            raise RuntimeError(f"Probe requires free local port {PORT}; refusing to use an existing host")

    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "SOCKS_PROXY"):
        os.environ.pop(var, None)

    host = None
    succeeded = False
    try:
        host = _start_host()
        _wait_for_host(host)
        response = httpx.post(f"{BASE_URL}/api/start", timeout=10)
        response.raise_for_status()
        management = response.json()
        status_url = management["statusQueryGetUri"]
        event_url = management["sendEventPostUri"].replace("{eventName}", "continue")
        instance_id = management["id"]

        _wait_for_timer_scheduled(status_url)

        _stop_host(host)
        host = _start_host()
        _wait_for_host(host)
        _wait_for_timer_fired(status_url)
        event = {"recoveredAfterRestart": True}
        response = httpx.post(event_url, json=event, timeout=10)
        response.raise_for_status()

        result = _fetch_status(status_url)
        expected = {"event": event, "timerScheduled": True, "timerFired": True}
        if result.get("output") != expected:
            raise AssertionError(f"Unexpected probe output: {result.get('output')!r}")
        succeeded = True
        return {
            "instanceId": instance_id,
            "status": result["runtimeStatus"],
            "output": result["output"],
            "hostRestartedWhileWaiting": True,
            "timerScheduledBeforeRestart": True,
            "timerWaitSeconds": TIMER_WAIT_SECONDS,
        }
    finally:
        if host is not None:
            _stop_host(host)
        shutil.rmtree(SECRETS_PATH, ignore_errors=True)
        if succeeded:
            LOG_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    print(run_probe())
