"""Diagnostic HTTP endpoints: orchestrator status, analysis history.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
See blueprints/pipeline/__init__.py for details.
"""

import asyncio
import json

import azure.durable_functions as df
import azure.functions as func

from blueprints._helpers import check_auth, cors_headers, cors_preflight, error_response
from treesight.security.rate_limit import get_client_ip, get_pipeline_limiter

from . import bp
from ._status import (
    SummaryArtifactInventoryUnavailableError,
    _durable_status_payload,
    _fetch_instance_telemetry_hint,
    _needs_telemetry_recovery,
)
from .history import RunRecordLookupError, _build_analysis_history_response, get_authorized_run_record


@bp.route(
    route="orchestrator/{instance_id}",
    methods=["GET", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@bp.durable_client_input(client_name="client")
async def orchestrator_status(
    req: func.HttpRequest,
    client: df.DurableOrchestrationClient,
) -> func.HttpResponse:
    """GET /api/orchestrator/{instance_id} — direct JSON diagnostics."""
    return await _build_orchestrator_status_response(req, client)


async def _build_orchestrator_status_response(
    req: func.HttpRequest,
    client: df.DurableOrchestrationClient,
) -> func.HttpResponse:
    """Build diagnostics only after verified identity and originating-org access."""
    if req.method == "OPTIONS":
        return cors_preflight(req)

    try:
        _claims, user_id, active_org = check_auth(req, include_active_org=True)
    except ValueError as exc:
        return error_response(401, str(exc), req=req)
    except Exception:
        return error_response(503, "Organisation lookup unavailable", req=req)
    if user_id == "anonymous":
        return error_response(401, "Authentication required", req=req)

    if not get_pipeline_limiter().is_allowed(get_client_ip(req)):
        return error_response(429, "Rate limit exceeded — try again later", req=req)

    instance_id = req.route_params.get("instance_id", "")
    if not instance_id:
        return func.HttpResponse(
            json.dumps({"error": "instance_id required"}),
            status_code=400,
            mimetype="application/json",
        )

    try:
        get_authorized_run_record(instance_id, user_id, active_org=active_org)
    except RunRecordLookupError:
        return error_response(503, "Run history unavailable", req=req)
    except ValueError:
        return error_response(404, "Run not found", req=req)

    # This endpoint is polled every ~3s by the frontend. Fetching full
    # execution history on each poll is expensive and grows with run length.
    # Stall detection relies on lastUpdatedTime + customStatus, which
    # get_status returns without history, so omit show_history.
    status = await client.get_status(instance_id)
    if not status:
        return error_response(404, "Run not found", req=req)

    telemetry_hint = None
    if _needs_telemetry_recovery(status):
        telemetry_hint = await asyncio.to_thread(_fetch_instance_telemetry_hint, instance_id)
    try:
        result = await asyncio.to_thread(_durable_status_payload, status, telemetry_hint=telemetry_hint)
    except SummaryArtifactInventoryUnavailableError:
        return error_response(503, "Run artifact inventory is temporarily unavailable. Please retry.", req=req)
    return func.HttpResponse(
        json.dumps(result, default=str),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


@bp.route(
    route="analysis/history",
    methods=["GET", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@bp.durable_client_input(client_name="client")
async def analysis_history(
    req: func.HttpRequest,
    client: df.DurableOrchestrationClient,
) -> func.HttpResponse:
    """GET /api/analysis/history — recent signed-in runs for the current user."""
    return await _build_analysis_history_route_response(req, client)


async def _build_analysis_history_route_response(
    req: func.HttpRequest,
    client: df.DurableOrchestrationClient,
) -> func.HttpResponse:
    """Build analysis-history response after bindings resolve."""
    if req.method == "OPTIONS":
        return cors_preflight(req)

    try:
        _claims, user_id, active_org = check_auth(req, include_active_org=True)
    except ValueError as exc:
        return error_response(401, str(exc), req=req)
    except Exception:
        return error_response(503, "Organisation lookup unavailable", req=req)

    if user_id == "anonymous":
        return error_response(401, "Authentication required for analysis history", req=req)

    if not get_pipeline_limiter().is_allowed(get_client_ip(req)):
        return error_response(429, "Rate limit exceeded — try again later", req=req)

    return await _build_analysis_history_response(req, client, user_id, active_org=active_org)
