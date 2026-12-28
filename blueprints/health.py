"""Health, readiness, and contract endpoints (§4.1, §4.4).

NOTE: Do NOT add ``from __future__ import annotations`` to blueprint modules.
See blueprints/pipeline.py module docstring for details.
"""

import base64
import binascii
import json
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import azure.functions as func

from treesight import __git_sha__, __version__
from treesight.constants import API_CONTRACT_VERSION, MAX_FEATURES_PER_KML, MAX_KML_FILE_SIZE_BYTES

from ._helpers import cors_headers, cors_preflight

bp = func.Blueprint()
probes_bp = func.Blueprint()
logger = logging.getLogger(__name__)

_INTERNAL_SMOKE_HOST_RE = re.compile(r"^func-kmlsat-(dev|prd)-orch\..+\.azurecontainerapps\.io$")
_PIPELINE_SMOKE_USER_ID = "canopex-pipeline-smoke"
_PIPELINE_SMOKE_ORG_ID = "org-canopex-pipeline-smoke"


def _internal_smoke_allowed(req: func.HttpRequest) -> bool:
    """Allow internal smoke checks only on dev/prd orchestrator ingress hosts."""
    hostname = (urlparse(req.url).hostname or "").lower()
    return bool(_INTERNAL_SMOKE_HOST_RE.fullmatch(hostname))


def _pipeline_smoke_allowed(req: func.HttpRequest) -> bool:
    hostname = (urlparse(req.url).hostname or "").lower()
    match = _INTERNAL_SMOKE_HOST_RE.fullmatch(hostname)
    return bool(match and match.group(1) == "dev")


def _decode_pipeline_smoke_request(req: func.HttpRequest) -> tuple[str, bytes] | None:
    try:
        request_body = req.get_json()
        instance_id = request_body.get("instance_id") if isinstance(request_body, dict) else None
        kml_base64 = request_body.get("kml_base64") if isinstance(request_body, dict) else None
        if (
            not isinstance(request_body, dict)
            or set(request_body) != {"instance_id", "kml_base64"}
            or not isinstance(instance_id, str)
            or str(uuid.UUID(instance_id)) != instance_id
            or not isinstance(kml_base64, str)
            or len(kml_base64) > ((MAX_KML_FILE_SIZE_BYTES + 2) // 3) * 4
        ):
            return None
        kml_bytes = base64.b64decode(kml_base64, validate=True)
    except (ValueError, TypeError, AttributeError, binascii.Error):
        return None
    if len(kml_bytes) > MAX_KML_FILE_SIZE_BYTES:
        return None
    return instance_id, kml_bytes


def _pipeline_smoke_parcel_count(kml_bytes: bytes) -> int | None:
    try:
        from treesight.pipeline.ingestion import parse_kml_bytes

        parcel_count = len(parse_kml_bytes(kml_bytes, source_file="pipeline-smoke.kml"))
    except ValueError:
        return None
    return parcel_count if 0 < parcel_count <= MAX_FEATURES_PER_KML else None


@probes_bp.route(route="health", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def health(req: func.HttpRequest) -> func.HttpResponse:
    if req.method == "OPTIONS":
        return cors_preflight(req)
    return func.HttpResponse(
        json.dumps({"status": "healthy", "version": __version__, "commit": __git_sha__}),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@bp.route(route="internal-health", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def internal_health(req: func.HttpRequest) -> func.HttpResponse:
    """Lightweight warm-up probe for client-side cold-start masking.

    Called silently on app-shell init so the container is warm before
    the user submits their first analysis request. GET returns 200 with a
    minimal JSON body; OPTIONS returns the standard 204 CORS preflight response.
    """
    if req.method == "OPTIONS":
        return cors_preflight(req)
    return func.HttpResponse(
        json.dumps({"status": "warm"}),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@probes_bp.route(route="readiness", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def readiness(req: func.HttpRequest) -> func.HttpResponse:
    if req.method == "OPTIONS":
        return cors_preflight(req)
    return func.HttpResponse(
        json.dumps(
            {
                "status": "ready",
                "api_version": API_CONTRACT_VERSION,
                "version": __version__,
                "commit": __git_sha__,
            }
        ),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@bp.route(route="contract", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def contract(req: func.HttpRequest) -> func.HttpResponse:
    if req.method == "OPTIONS":
        return cors_preflight(req)
    return func.HttpResponse(
        json.dumps({"api_version": API_CONTRACT_VERSION}),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@bp.route(route="internal-smoke", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def internal_smoke(req: func.HttpRequest) -> func.HttpResponse:
    """Internal deploy smoke probe, restricted to dev orchestrator ingress."""
    if not _internal_smoke_allowed(req):
        return func.HttpResponse(status_code=404)

    if req.method == "OPTIONS":
        return cors_preflight(req)

    return func.HttpResponse(
        json.dumps(
            {
                "status": "ok",
                "scope": "internal-deploy-smoke",
                "target": "dev-orchestrator",
            }
        ),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@bp.route(
    route="pipeline-smoke-reservation",
    methods=["POST"],
    auth_level=func.AuthLevel.FUNCTION,
)
def pipeline_smoke_reservation(req: func.HttpRequest) -> func.HttpResponse:
    """Provision the stable internal org and reserve one deploy-smoke parcel."""
    if not _pipeline_smoke_allowed(req):
        return func.HttpResponse(status_code=404)

    request_data = _decode_pipeline_smoke_request(req)
    if request_data is None:
        return func.HttpResponse(status_code=400)
    instance_id, kml_bytes = request_data
    parcel_count = _pipeline_smoke_parcel_count(kml_bytes)
    if parcel_count is None:
        return func.HttpResponse(status_code=400)

    from treesight.billing.accounting import QuotaExhaustedError, reserve_run
    from treesight.security.billing import get_subscription, save_subscription
    from treesight.security.orgs import create_org, get_org

    try:
        org = get_org(_PIPELINE_SMOKE_ORG_ID)
        if org is None:
            org = create_org(
                _PIPELINE_SMOKE_USER_ID,
                name="Canopex deployment smoke",
                org_id=_PIPELINE_SMOKE_ORG_ID,
            )
        members = org.get("members")
        if (
            not isinstance(members, list)
            or len(members) != 1
            or not isinstance(members[0], dict)
            or members[0].get("user_id") != _PIPELINE_SMOKE_USER_ID
        ):
            logger.error("Pipeline smoke org has unexpected membership org=%s", _PIPELINE_SMOKE_ORG_ID)
            return func.HttpResponse(status_code=503)

        subscription = get_subscription(_PIPELINE_SMOKE_USER_ID)
        if subscription.get("stripe_customer_id") or subscription.get("stripe_subscription_id"):
            logger.error("Pipeline smoke identity has Stripe-backed subscription user=%s", _PIPELINE_SMOKE_USER_ID)
            return func.HttpResponse(status_code=503)
        if subscription.get("tier") != "enterprise" or subscription.get("status") != "active":
            save_subscription(_PIPELINE_SMOKE_USER_ID, {"tier": "enterprise", "status": "active"})

        reservation = reserve_run(
            org_id=_PIPELINE_SMOKE_ORG_ID,
            user_id=_PIPELINE_SMOKE_USER_ID,
            parcel_count=parcel_count,
            is_eudr=False,
            instance_id=instance_id,
        )
    except QuotaExhaustedError:
        logger.warning("Pipeline smoke org quota exhausted org=%s", _PIPELINE_SMOKE_ORG_ID)
        return func.HttpResponse(
            json.dumps({"error": "pipeline_smoke_quota_exhausted"}),
            status_code=409,
            mimetype="application/json",
        )
    except Exception:
        logger.exception("Failed to reserve pipeline smoke run org=%s", _PIPELINE_SMOKE_ORG_ID)
        return func.HttpResponse(status_code=503)

    return func.HttpResponse(
        json.dumps(
            {
                "org_id": reservation.org_id,
                "user_id": reservation.user_id,
                "instance_id": reservation.instance_id,
                "parcel_count": reservation.parcel_count,
            }
        ),
        status_code=200,
        mimetype="application/json",
    )


# ---------------------------------------------------------------------------
# Deep health (#760) — pre-demo smoke validation
# ---------------------------------------------------------------------------


def _check_ciam(authority: str) -> dict:
    """Check CIAM OIDC discovery endpoint reachability."""
    if not authority:
        return {"status": "unconfigured"}
    url = authority.rstrip("/") + "/v2.0/.well-known/openid-configuration"
    # Only allow HTTPS to prevent config-driven SSRF to non-HTTPS targets.
    if not url.startswith("https://"):
        return {"status": "unconfigured", "reason": "authority must be https"}
    try:
        import requests  # imported locally to keep startup cost low

        r = requests.get(url, timeout=3)
        return {"status": "ok"} if r.status_code == 200 else {"status": "unreachable", "http": r.status_code}
    except Exception as exc:
        return {"status": "unreachable", "error": str(exc)}


def _check_blob(container_name: str = "kml-input") -> dict:
    """Check Blob storage list access on the input container."""
    from treesight.storage.client import BlobStorageClient

    try:
        client = BlobStorageClient()
        # list_blobs returns a list; we only need proof of access, so stop at first item.
        blobs = client.list_blobs(container_name)
        _ = blobs[:1]
        return {"status": "ok"}
    except PermissionError:
        return {"status": "permission_denied"}
    except Exception as exc:
        return {"status": "unreachable", "error": str(exc)}


def _check_recent_pipeline(lookback_hours: int = 24) -> dict:
    """Check whether a completed pipeline run exists in the last ``lookback_hours``."""
    from treesight.storage import cosmos as _cosmos

    if not _cosmos.cosmos_available():
        return {"status": "cosmos_unavailable"}

    cutoff = (datetime.now(UTC) - timedelta(hours=lookback_hours)).isoformat()
    try:
        rows = _cosmos.query_items(
            "run-records",
            ("SELECT VALUE COUNT(1) FROM c WHERE c.status = 'completed' AND c.submitted_at >= @cutoff"),
            parameters=[{"name": "@cutoff", "value": cutoff}],
        )
        count = int(rows[0]) if rows else 0
        if count > 0:
            return {"status": "ok", "recent_completed": count}
        return {"status": "no_recent_run"}
    except Exception as exc:
        return {"status": "error", "error": str(exc)}


def _build_deep_status(components: dict) -> str:
    """Derive overall status from component results."""
    statuses = {v.get("status") for v in components.values() if isinstance(v, dict)}
    if any(s in ("unreachable", "permission_denied", "error") for s in statuses):
        return "failing"
    if any(s in ("no_recent_run", "unconfigured", "cosmos_unavailable") for s in statuses):
        return "degraded"
    return "healthy"


@bp.route(route="health/deep", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
def health_deep(req: func.HttpRequest) -> func.HttpResponse:
    """GET /api/health/deep — pre-demo infra smoke check (#760).

    Checks CIAM discoverability, Blob storage list access, and recent
    pipeline completion.  Returns ``200`` for all states (healthy/degraded/
    failing) so monitoring tools can always parse the body.
    """
    if req.method == "OPTIONS":
        return cors_preflight(req)

    from treesight import config
    from treesight.pipeline.concurrency import count_active_runs

    components = {
        "ciam": _check_ciam(config.CIAM_AUTHORITY),
        "blob": _check_blob(),
        "recent_pipeline": _check_recent_pipeline(),
    }
    status = _build_deep_status(components)

    body = {
        "status": status,
        "components": components,
        "config": {
            "max_concurrent_jobs": config.MAX_CONCURRENT_JOBS,
            "safe_mode": config.SAFE_MODE,
            "active_runs": count_active_runs(),
        },
    }
    return func.HttpResponse(
        json.dumps(body),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )
