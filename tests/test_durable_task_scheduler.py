from __future__ import annotations

import json
from pathlib import Path


def test_python_host_uses_azure_managed_provider() -> None:
    host_config = json.loads(Path("host.json").read_text())
    durable_config = host_config["extensions"]["durableTask"]
    provider = durable_config.get("storageProvider", {})

    assert provider.get("type") == "azureManaged"
    assert provider.get("connectionStringName") == "DURABLE_TASK_SCHEDULER_CONNECTION_STRING"
    assert "payloadStorageEnabled" not in provider


def test_extension_bundle_meets_durable_task_scheduler_minimum() -> None:
    host_config = json.loads(Path("host.json").read_text())

    assert host_config["extensionBundle"]["version"] == "[4.32.0, 5.0.0)"


def test_local_host_env_keeps_task_scheduler_and_host_storage_separate() -> None:
    from scripts.e2e_local import build_func_host_env

    env = build_func_host_env(
        {
            "AzureFunctionsJobHost__extensions__durableTask__storageProvider__type": "AzureStorage",
            "DURABLE_TASK_SCHEDULER_CONNECTION_STRING": (
                "Endpoint=http://127.0.0.1:8080;TaskHub=DurableFunctionsHub;Authentication=None"
            ),
        }
    )

    assert env["DURABLE_TASK_SCHEDULER_CONNECTION_STRING"].startswith("Endpoint=http://127.0.0.1:8080;")
    assert env["AzureWebJobsStorage"]
    assert "AzureFunctionsJobHost__extensions__durableTask__storageProvider__type" not in env


def test_standard_dev_stack_uses_dts_for_both_functions_hosts() -> None:
    import yaml

    compose = yaml.safe_load(Path("docker-compose.yml").read_text())
    services = compose["services"]
    scheduler_connection = "Endpoint=http://durable-task-scheduler:8080;TaskHub=DurableFunctionsHub;Authentication=None"

    assert services["durable-task-scheduler"]["image"].startswith("mcr.microsoft.com/dts/dts-emulator@sha256:")
    assert services["durable-task-scheduler"]["ports"] == [
        {"target": 8080, "published": "0", "host_ip": "127.0.0.1"}
    ]
    for host_name in ("func", "orch"):
        host = services[host_name]
        assert host["environment"]["DURABLE_TASK_SCHEDULER_CONNECTION_STRING"] == scheduler_connection
        assert "durable-task-scheduler" in host["depends_on"]


def test_infrastructure_does_not_override_host_json_durable_provider() -> None:
    infrastructure = Path("infra/tofu/main.tf").read_text()

    assert "AzureFunctionsJobHost__extensions__durableTask__storageProvider__type" not in infrastructure
