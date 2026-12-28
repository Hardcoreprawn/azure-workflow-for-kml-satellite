"""Upload a test KML to blob storage and verify the pipeline completes end-to-end.

Used as a CI smoke gate after deployment to confirm the parse → acquire → fulfil
pipeline works without going through the authenticated HTTP submission flow.

Usage (requires ``az login`` to be active and ARM Contributor on the resource group):

  python scripts/pipeline_smoke.py \\
    --storage-account stkmlsatdevfxmh \\
    --orch-hostname func-kmlsat-dev-orch.jollysea-48e72cf8.uksouth.azurecontainerapps.io \\
    --resource-group rg-kmlsat-dev \\
    --orch-app-name func-kmlsat-dev-orch

How it works
------------
1. Fetches the storage account key via ``az storage account keys list`` and
    the Durable extension key via ``az functionapp keys list``.
   ARM Contributor on the resource group is sufficient; no Storage Blob Data
   RBAC role is required on the deploy principal.
2. Fetches the Durable extension key and scoped pipeline-smoke function key.
3. Requests one reservation for the stable internal smoke org.
4. Writes its user/org metadata to ``.tickets/{id}.json`` and uploads
    ``tests/fixtures/sample.kml`` as ``kml-input/analysis/{id}.kml`` via
   ``az storage blob upload --account-key``.
   Event Grid fires ``blob_trigger`` automatically — no synthetic event needed.
5. Polls the Durable management API (urllib.request — stdlib only) until the
   orchestration reaches a terminal state.
6. Asserts ``runtimeStatus == "Completed"`` and prints key output fields.
7. Cleans up both blobs (pass ``--no-cleanup`` to retain them for debugging).

Dependencies: standard library only — no pip install required.
Azure CLI (``az``) must be authenticated before this script is invoked.
"""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import TypedDict, cast

_TASK_HUB = "DurableFunctionsHub"
_INPUT_CONTAINER = "kml-input"
_TERMINAL_STATUSES = frozenset({"Completed", "Failed", "Canceled", "Terminated"})


class PipelineSmokeReservation(TypedDict):
    org_id: str
    user_id: str
    instance_id: str
    parcel_count: int


def get_storage_key(storage_account: str, resource_group: str) -> str:
    """Fetch the first storage account key via the Azure CLI.

    ARM Contributor on the resource group is sufficient; no Storage Blob Data
    RBAC role is needed on the deploy principal.
    """
    result = subprocess.run(
        [
            "az",
            "storage",
            "account",
            "keys",
            "list",
            "--account-name",
            storage_account,
            "--resource-group",
            resource_group,
            "--query",
            "[0].value",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    key = result.stdout.strip()
    if not key:
        raise RuntimeError(f"No storage key returned for {storage_account}")
    return key


def upload_smoke_blobs(
    storage_account: str,
    account_key: str,
    instance_id: str,
    kml_bytes: bytes,
    *,
    org_id: str,
    user_id: str,
) -> None:
    """Write the smoke ticket then the KML blob to trigger the Durable pipeline.

    The ticket must land before the KML blob so the blob_trigger can read it.
    The stable internal smoke org's KML-derived reservation is finalized like
    any other org-backed run; its synthetic enterprise entitlement is the
    safety bound and has no Stripe customer or subscription.
    Uses ``az storage blob upload --account-key`` so no Storage Blob Data RBAC
    role is required on the deploy principal.
    """
    ticket: dict[str, str] = {
        "user_id": user_id,
        "tier": "enterprise",
        "correlation_id": instance_id,
        "org_id": org_id,
    }

    with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
        tf.write(json.dumps(ticket).encode())
        ticket_tmp = tf.name
    try:
        subprocess.run(
            [
                "az",
                "storage",
                "blob",
                "upload",
                "--account-name",
                storage_account,
                "--account-key",
                account_key,
                "--container-name",
                _INPUT_CONTAINER,
                "--name",
                f".tickets/{instance_id}.json",
                "--file",
                ticket_tmp,
                "--overwrite",
                "--no-progress",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        Path(ticket_tmp).unlink(missing_ok=True)
    print(f"  uploaded ticket  .tickets/{instance_id}.json")

    # Uploading the KML last triggers Event Grid → blob_trigger → orchestrator.
    with tempfile.NamedTemporaryFile(suffix=".kml", delete=False) as tf:
        tf.write(kml_bytes)
        kml_tmp = tf.name
    try:
        subprocess.run(
            [
                "az",
                "storage",
                "blob",
                "upload",
                "--account-name",
                storage_account,
                "--account-key",
                account_key,
                "--container-name",
                _INPUT_CONTAINER,
                "--name",
                f"analysis/{instance_id}.kml",
                "--file",
                kml_tmp,
                "--content-type",
                "application/vnd.google-earth.kml+xml",
                "--overwrite",
                "--no-progress",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    finally:
        Path(kml_tmp).unlink(missing_ok=True)
    print(f"  uploaded KML     analysis/{instance_id}.kml")


def delete_smoke_blobs(
    storage_account: str,
    account_key: str,
    instance_id: str,
) -> None:
    """Best-effort cleanup — never raises; logs failures to stderr."""
    for name in (f".tickets/{instance_id}.json", f"analysis/{instance_id}.kml"):
        try:
            subprocess.run(
                [
                    "az",
                    "storage",
                    "blob",
                    "delete",
                    "--account-name",
                    storage_account,
                    "--account-key",
                    account_key,
                    "--container-name",
                    _INPUT_CONTAINER,
                    "--name",
                    name,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            print(f"  deleted  {name}")
        except Exception as exc:
            print(f"  cleanup skipped for {name}: {exc}", file=sys.stderr)


def get_durable_key(resource_group: str, orch_app_name: str) -> str:
    """Fetch the Durable extension system key via the Azure CLI."""
    result = subprocess.run(
        [
            "az",
            "functionapp",
            "keys",
            "list",
            "--name",
            orch_app_name,
            "--resource-group",
            resource_group,
            "--query",
            "systemKeys.durabletask_extension",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    key = result.stdout.strip()
    if not key:
        raise RuntimeError(
            f"az functionapp keys list returned an empty Durable extension key for {orch_app_name} in {resource_group}"
        )
    return key


def get_pipeline_smoke_function_key(resource_group: str, orch_app_name: str) -> str:
    """Fetch only the key for the pipeline smoke reservation function."""
    result = subprocess.run(
        [
            "az",
            "functionapp",
            "function",
            "keys",
            "list",
            "--name",
            orch_app_name,
            "--resource-group",
            resource_group,
            "--function-name",
            "pipeline_smoke_reservation",
            "--query",
            "default",
            "-o",
            "tsv",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    key = result.stdout.strip()
    if not key:
        raise RuntimeError(f"Azure CLI returned an empty pipeline smoke function key for {orch_app_name}")
    return key


def create_pipeline_smoke_reservation(
    orch_hostname: str,
    function_key: str,
    instance_id: str,
    kml_bytes: bytes,
) -> PipelineSmokeReservation:
    """Ask the dev orchestrator to reserve one run for its stable smoke org."""
    request = urllib.request.Request(
        f"https://{orch_hostname}/api/pipeline-smoke-reservation",
        data=json.dumps(
            {"instance_id": instance_id, "kml_base64": base64.b64encode(kml_bytes).decode("ascii")}
        ).encode(),
        headers={"x-functions-key": function_key, "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.loads(response.read())
    if not isinstance(payload, dict) or any(
        not isinstance(payload.get(key), str) or not payload[key] for key in ("org_id", "user_id", "instance_id")
    ):
        raise RuntimeError("Pipeline smoke reservation endpoint returned an invalid receipt")
    parcel_count = payload.get("parcel_count")
    if not isinstance(parcel_count, int) or isinstance(parcel_count, bool) or parcel_count <= 0:
        raise RuntimeError("Pipeline smoke reservation endpoint returned an invalid parcel count")
    if payload["instance_id"] != instance_id:
        raise RuntimeError("Pipeline smoke reservation endpoint returned a different instance ID")
    return cast(PipelineSmokeReservation, payload)


def poll_orchestration(
    orch_hostname: str,
    durable_key: str,
    instance_id: str,
    *,
    max_attempts: int,
    poll_interval: int,
) -> dict:
    """Poll the Durable management API until a terminal status is reached.

    Returns the final status payload.
    Raises TimeoutError if the orchestration does not complete within
    ``max_attempts × poll_interval`` seconds.
    Uses urllib.request (stdlib) — no third-party HTTP library required.
    """
    url = (
        f"https://{orch_hostname}/runtime/webhooks/durabletask"
        f"/instances/{instance_id}"
        f"?taskHub={_TASK_HUB}&connection=Storage&code={durable_key}"
    )
    for attempt in range(1, max_attempts + 1):
        try:
            with urllib.request.urlopen(url, timeout=15) as resp:
                payload: dict = json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print(f"  [{attempt}/{max_attempts}] not yet started — waiting…")
                time.sleep(poll_interval)
                continue
            raise
        status = payload.get("runtimeStatus", "Unknown")
        custom = payload.get("customStatus") or {}
        phase_label = f" phase={custom.get('phase', '')}" if isinstance(custom, dict) and custom.get("phase") else ""
        print(f"  [{attempt}/{max_attempts}] runtimeStatus={status}{phase_label}")
        if status in _TERMINAL_STATUSES:
            return payload
        time.sleep(poll_interval)
    raise TimeoutError(
        f"Pipeline did not reach a terminal state after {max_attempts} attempts (instance_id={instance_id})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Pipeline end-to-end smoke test")
    parser.add_argument("--storage-account", required=True)
    parser.add_argument("--orch-hostname", required=True)
    parser.add_argument("--resource-group", required=True)
    parser.add_argument("--orch-app-name", required=True)
    parser.add_argument("--kml-file", default="tests/fixtures/sample.kml")
    parser.add_argument("--max-attempts", type=int, default=60)
    parser.add_argument("--poll-interval", type=int, default=5)
    parser.add_argument(
        "--no-cleanup",
        action="store_true",
        help="Retain smoke blobs after the test (useful for debugging failures)",
    )
    args = parser.parse_args()

    kml_bytes = Path(args.kml_file).read_bytes()

    print(f"Fetching storage key for {args.storage_account}…")
    account_key = get_storage_key(args.storage_account, args.resource_group)

    print(f"Fetching Durable key for {args.orch_app_name}…")
    durable_key = get_durable_key(args.resource_group, args.orch_app_name)

    print(f"Fetching pipeline smoke function key for {args.orch_app_name}…")
    smoke_function_key = get_pipeline_smoke_function_key(args.resource_group, args.orch_app_name)

    instance_id = str(uuid.uuid4())
    print("Reserving the parsed parcels in the stable pipeline smoke org…")
    reservation = create_pipeline_smoke_reservation(args.orch_hostname, smoke_function_key, instance_id, kml_bytes)
    instance_id = reservation["instance_id"]
    print(f"Pipeline smoke test  instance_id={instance_id}")

    print(f"Uploading to {args.storage_account}…")
    upload_smoke_blobs(
        args.storage_account,
        account_key,
        instance_id,
        kml_bytes,
        org_id=reservation["org_id"],
        user_id=reservation["user_id"],
    )

    print(f"Polling {args.orch_hostname} (max {args.max_attempts} × {args.poll_interval}s)…")
    result = poll_orchestration(
        args.orch_hostname,
        durable_key,
        instance_id,
        max_attempts=args.max_attempts,
        poll_interval=args.poll_interval,
    )

    if not args.no_cleanup:
        print("Cleaning up…")
        delete_smoke_blobs(args.storage_account, account_key, instance_id)

    runtime_status = result.get("runtimeStatus")
    if runtime_status != "Completed":
        output = result.get("output")
        print(f"\n❌  Pipeline smoke test FAILED  runtimeStatus={runtime_status}", file=sys.stderr)
        if output:
            print(json.dumps(output, indent=2), file=sys.stderr)
        sys.exit(1)

    output = result.get("output", {})
    features = output.get("featureCount", "?") if isinstance(output, dict) else "?"
    aois = output.get("aoiCount", "?") if isinstance(output, dict) else "?"
    print(f"\n✅  Pipeline smoke test PASSED  features={features} aoiCount={aois}")


if __name__ == "__main__":
    main()
