"""Fresh-process startup keeps active protection without retired valet storage."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("entrypoint", "pipeline_role"),
    [("function_app", "full"), ("function_app_orch", "orchestrator")],
)
@pytest.mark.parametrize("storage_mode", ["connection_string", "managed_identity"])
def test_valet_replay_store_is_not_wired(entrypoint: str, pipeline_role: str, storage_mode: str) -> None:
    env = {
        **os.environ,
        "PIPELINE_ROLE": pipeline_role,
        "AzureWebJobsStorage": "UseDevelopmentStorage=true" if storage_mode == "connection_string" else "",
        "AzureWebJobsStorage__accountName": "startupstorage" if storage_mode == "managed_identity" else "",
    }
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import importlib
import json
import sys
from unittest.mock import MagicMock, call, patch

table_service = MagicMock()
with patch("azure.data.tables.TableServiceClient", return_value=table_service) as client:
    client.from_connection_string.return_value = table_service
    with patch("azure.identity.DefaultAzureCredential") as credential:
        app = importlib.import_module(sys.argv[1]).app

if sys.argv[2] == "connection_string":
    client.assert_not_called()
    credential.assert_not_called()
    assert client.from_connection_string.call_args_list == [
        call("UseDevelopmentStorage=true"),
    ] * 3
else:
    client.from_connection_string.assert_not_called()
    credential.assert_called_once_with()
    client.assert_called_once_with(
        "https://startupstorage.table.core.windows.net",
        credential=credential.return_value,
    )

from treesight.security.rate_limit import (
    TableRateLimiter, get_demo_limiter, get_form_limiter, get_pipeline_limiter,
)

print(json.dumps({
    "retired_modules": sorted(
        name for name in sys.modules
        if name in {"treesight.security.valet", "treesight.security.replay"}
    ),
    "tables": [call.args[0] for call in table_service.create_table_if_not_exists.call_args_list],
    "distributed_limiters": all(
        isinstance(getter(), TableRateLimiter)
        for getter in (get_demo_limiter, get_form_limiter, get_pipeline_limiter)
    ),
    "registered_functions": len(app.get_functions()),
}))
""",
            entrypoint,
            storage_mode,
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    startup = json.loads(result.stdout.splitlines()[-1])
    assert "Could not initialise Table replay store" not in result.stderr + result.stdout
    assert startup["retired_modules"] == []
    assert startup["tables"] == ["ratelimits"] * 3
    assert startup["distributed_limiters"] is True
    assert startup["registered_functions"] > 0
