"""Submission HTTP endpoints for signed-in analysis requests.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
See blueprints/pipeline/__init__.py for details.
"""

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import azure.functions as func
from azure.core.exceptions import ResourceNotFoundError

from blueprints._helpers import (
    OrgMembershipRequiredError,
    _requested_org_id,
    check_auth,
    cors_headers,
    cors_preflight,
    error_response,
)
from treesight.billing.accounting import (
    MemberCapExceededError,
    OrgNotFoundError,
    QuotaExhaustedError,
    finalize_run,
    reserve_run,
)
from treesight.constants import (
    DEFAULT_INPUT_CONTAINER,
    DEFAULT_PROVIDER,
    MAX_KML_FILE_SIZE_BYTES,
    RESERVATION_RETENTION_DAYS,
)
from treesight.pipeline.concurrency import (
    AdmissionUnavailableError,
    release_admission_slot,
    reserve_admission_slot,
)
from treesight.security.billing import get_effective_subscription, plan_capabilities
from treesight.security.redact import redact_user_id as _redact

from . import bp
from .history import (
    RunRecordPersistenceError,
    _extract_submission_context,
    _persist_submission_record,
    assert_run_write_access,
)

logger = logging.getLogger(__name__)


def _finalize_run_on_failure(org_id: str, instance_id: str) -> None:
    """Best-effort run refund on submission failure — never raises."""
    try:
        finalize_run(org_id=org_id, instance_id=instance_id, status="failed")
    except Exception:
        logger.exception("Failed to finalize run for org=%s instance=%s", org_id, instance_id)


def _release_admission_on_failure(instance_id: str) -> None:
    """Best-effort admission-slot release on pre-orchestrator failure."""
    try:
        release_admission_slot(instance_id)
    except Exception:
        logger.exception("Failed to release admission slot for instance=%s", instance_id)


def _refund_submission_failure(response: func.HttpResponse, org_id: str, submission_id: str) -> None:
    if response.status_code == 502:
        from blueprints.upload import _revoke_upload_ticket

        try:
            _revoke_upload_ticket(submission_id)
        except Exception:
            logger.exception(
                "Direct submission ticket revocation failed; reservation retained instance=%s", submission_id
            )
            return
    _finalize_run_on_failure(org_id, submission_id)


def _build_submission_history_record(
    blob_prefix: str,
    submission_id: str,
    user_id: str,
    org_id: str,
    submission_context: dict[str, Any],
    effective_provider: str,
    eudr_mode: Any,
    body: Any,
) -> dict[str, Any] | None:
    """Build the run record for analysis submissions, if this path is enabled."""
    if (blob_prefix.strip("/") or "analysis") != "analysis":
        return None

    from treesight.models.records import RunRecord

    context = {key: value for key, value in submission_context.items() if key != "provider_name"}
    kml_content = body.get("kml_content", "") if isinstance(body, dict) else ""
    run = RunRecord(
        submission_id=submission_id,
        instance_id=submission_id,
        user_id=user_id,
        org_id=org_id,
        submitted_at=datetime.now(UTC).isoformat(),
        kml_blob_name=f"{blob_prefix.strip('/') or 'analysis'}/{submission_id}.kml",
        kml_size_bytes=len(kml_content.encode("utf-8")) if isinstance(kml_content, str) else 0,
        submission_prefix=blob_prefix.strip("/") or "analysis",
        provider_name=effective_provider,
        status="Pending",
        eudr_mode=eudr_mode is True,
        **context,
    )
    return run.model_dump(exclude_none=True)


def _mark_submission_history_failed(
    response: func.HttpResponse,
    history_record: dict[str, Any] | None,
    user_id: str,
    submission_id: str,
) -> None:
    """Mark an unpublished run failed after a history or blob storage failure."""
    if response.status_code not in {502, 503} or history_record is None:
        return
    try:
        _persist_submission_record(history_record | {"status": "failed"}, user_id, submission_id)
    except RunRecordPersistenceError:
        logger.exception("Unable to mark failed submission in history instance=%s", submission_id)


def _reserve_admission_or_response(req: func.HttpRequest, submission_id: str) -> func.HttpResponse | None:
    """Reserve admission slot or return an HTTP rejection response."""
    try:
        admitted = reserve_admission_slot(submission_id)
    except AdmissionUnavailableError:
        return error_response(503, "Admission control unavailable — please retry.", req=req)
    if admitted:
        return None
    return func.HttpResponse(
        json.dumps({"error": "Concurrency cap reached — try again later"}),
        status_code=429,
        mimetype="application/json",
        headers={**cors_headers(req), "Retry-After": "30"},
    )


def _submission_auth_context(req: func.HttpRequest) -> tuple[str, dict[str, Any] | None, func.HttpResponse | None]:
    try:
        _claims, user_id, active_org = check_auth(req, org_policy="required")
    except OrgMembershipRequiredError as exc:
        return "", None, error_response(403, str(exc), req=req)
    except ValueError as exc:
        return "", None, error_response(401, str(exc), req=req)
    except Exception:
        return "", None, error_response(503, "Organisation lookup unavailable", req=req)
    if user_id == "anonymous":
        return "", None, error_response(401, "Authentication required", req=req)
    try:
        assert_run_write_access(
            {"org_id": active_org.get("org_id") if active_org else None}, user_id, active_org=active_org
        )
    except ValueError as exc:
        return "", None, error_response(403, str(exc), req=req)
    return user_id, active_org, None


_PRIOR_SUBMISSION_ID_RE = __import__("re").compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    __import__("re").IGNORECASE,
)


class PriorSubmissionTicketLookupError(RuntimeError):
    """Raised when a prior upload ticket cannot be verified due to storage failure."""


def _prior_ticket_reservation_metadata(ticket: dict[str, Any] | None) -> dict[str, str]:
    if not ticket:
        return {}
    reservation_created_at = ticket.get("reservation_created_at", ticket.get("created_at"))
    if not isinstance(reservation_created_at, str):
        return {}
    return {"reservation_created_at": reservation_created_at}


def _load_prior_ticket_for_user(user_id: str, prior_submission_id: str) -> dict[str, Any] | None:
    """Return the prior ticket when it belongs to *user_id*, else ``None``.

    A confirmed missing ticket is a cache miss. Other lookup failures must not
    be treated as a miss because that could reserve quota a second time.
    """
    if not _PRIOR_SUBMISSION_ID_RE.match(prior_submission_id):
        return None
    try:
        from treesight.storage.client import BlobStorageClient

        storage = BlobStorageClient()
        ticket = storage.download_json(DEFAULT_INPUT_CONTAINER, f".tickets/{prior_submission_id}.json")
        if isinstance(ticket, dict) and ticket.get("user_id") == user_id:
            try:
                reservation_created_at = datetime.fromisoformat(
                    str(ticket.get("reservation_created_at", ticket.get("created_at", ""))).replace("Z", "+00:00")
                )
            except ValueError:
                return None
            if reservation_created_at.tzinfo is None:
                reservation_created_at = reservation_created_at.replace(tzinfo=UTC)
            if reservation_created_at >= datetime.now(UTC) - timedelta(days=RESERVATION_RETENTION_DAYS):
                return ticket
        return None
    except ResourceNotFoundError:
        return None
    except Exception as exc:
        logger.warning(
            "Prior quota ticket lookup failed for prior_submission_id=%s",
            prior_submission_id,
            exc_info=True,
        )
        raise PriorSubmissionTicketLookupError("Prior submission ticket lookup failed") from exc


def _quota_already_consumed(user_id: str, prior_submission_id: str) -> bool:
    """Return True when upload-token already consumed quota for *prior_submission_id*."""
    return _load_prior_ticket_for_user(user_id, prior_submission_id) is not None


def _requested_is_eudr(body: Any) -> bool:
    """Return True only for explicit EUDR submissions."""
    return isinstance(body, dict) and body.get("eudr_mode") is True


def _requested_parcel_count(body: Any, *, default: int = 1) -> int:
    """Return a positive parcel count from request body.

    Returns *default* when parcel_count is missing.
    Returns 0 for invalid values so callers can reject malformed requests.
    """
    if not isinstance(body, dict):
        return default
    if "parcel_count" not in body:
        return default
    parcel_count = body.get("parcel_count")
    if isinstance(parcel_count, bool):
        return 0
    if isinstance(parcel_count, int) and parcel_count > 0:
        return parcel_count
    if isinstance(parcel_count, float) and parcel_count.is_integer() and parcel_count > 0:
        return int(parcel_count)
    return 0


def _prior_ticket_matches_request(ticket: dict[str, Any], body: Any) -> bool:
    """Return True when fallback submission matches the reserved upload ticket."""
    ticket_is_eudr = ticket.get("eudr_mode") is True
    ticket_parcel_count = _requested_parcel_count(ticket, default=1)
    requested_parcel_count = _requested_parcel_count(body, default=1)
    if _requested_is_eudr(body) is not ticket_is_eudr:
        return False
    return requested_parcel_count == ticket_parcel_count


def _submission_plan_overrides(user_id: str) -> dict[str, Any]:
    """Return orchestration input overrides for the signed-in user's tier."""
    try:
        subscription = get_effective_subscription(user_id)
        plan = plan_capabilities(subscription.get("tier"))
    except Exception:
        logger.exception(
            "Billing lookup unavailable for user=%s — defaulting to free-tier controls",
            user_id,
        )
        plan = plan_capabilities("free")

    tier = plan.get("tier", "free")
    overrides: dict[str, Any] = {"tier": tier}
    if tier in {"free", "demo"}:
        overrides["cadence"] = plan.get("temporal_cadence", "seasonal")
        max_history_years = plan.get("max_history_years")
        if max_history_years is not None:
            overrides["max_history_years"] = max_history_years
    return overrides


def _validated_kml_bytes(req: func.HttpRequest, body: Any) -> bytes | func.HttpResponse:
    """Return validated KML bytes or an error response.

    Accepts ``kml_content`` (raw KML), ``coordinates`` (lat/lon text),
    or ``csv_content`` (CSV with lat/lon columns).  Coordinate inputs
    are converted to minimal KML so the rest of the pipeline is unchanged.
    """
    if not isinstance(body, dict):
        return error_response(400, "kml_content, coordinates, or csv_content is required", req=req)

    # --- coordinate text input (#601) ---
    coordinates = body.get("coordinates", "")
    if isinstance(coordinates, str) and coordinates.strip():
        return _coordinates_to_kml(coordinates, body, req)

    # --- CSV input (#601) ---
    csv_content = body.get("csv_content", "")
    if isinstance(csv_content, str) and csv_content.strip():
        return _csv_to_kml(csv_content, body, req)

    # --- classic KML input ---
    kml_content = body.get("kml_content", "")
    if not isinstance(kml_content, str) or not kml_content.strip():
        return error_response(400, "kml_content, coordinates, or csv_content is required", req=req)

    kml_bytes = kml_content.encode("utf-8")
    if len(kml_bytes) > MAX_KML_FILE_SIZE_BYTES:
        return error_response(400, f"KML exceeds {MAX_KML_FILE_SIZE_BYTES} bytes", req=req)

    return kml_bytes


def _coordinates_to_kml(text: str, body: dict, req: func.HttpRequest) -> bytes | func.HttpResponse:
    """Convert coordinate text to KML bytes."""
    from treesight.parsers.coordinate_parser import parse_coordinate_text

    buffer_m = body.get("buffer_m", 500.0)
    if not isinstance(buffer_m, (int, float)) or buffer_m <= 0:
        buffer_m = 500.0

    try:
        features = parse_coordinate_text(text, buffer_m=float(buffer_m))
    except ValueError as exc:
        return error_response(400, str(exc), req=req)

    return _features_to_kml_bytes(features)


def _csv_to_kml(csv_text: str, body: dict, req: func.HttpRequest) -> bytes | func.HttpResponse:
    """Convert CSV text to KML bytes."""
    from treesight.parsers.coordinate_parser import parse_csv

    buffer_m = body.get("buffer_m", 500.0)
    if not isinstance(buffer_m, (int, float)) or buffer_m <= 0:
        buffer_m = 500.0

    try:
        features = parse_csv(csv_text, buffer_m=float(buffer_m))
    except ValueError as exc:
        return error_response(400, str(exc), req=req)

    return _features_to_kml_bytes(features)


def _features_to_kml_bytes(features: list) -> bytes:
    """Convert a list of Feature objects to minimal KML XML bytes."""
    from lxml.etree import Element, SubElement, tostring

    kml = Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    doc = SubElement(kml, "Document")
    SubElement(doc, "name").text = "Coordinate Input"

    for f in features:
        pm = SubElement(doc, "Placemark")
        SubElement(pm, "name").text = f.name
        if f.description:
            SubElement(pm, "description").text = f.description
        geometry_parent = SubElement(pm, "MultiGeometry") if len(f.geometry.parts) > 1 else pm
        for part in f.geometry.parts:
            polygon = SubElement(geometry_parent, "Polygon")
            outer = SubElement(polygon, "outerBoundaryIs")
            _write_kml_ring(outer, part.outer)
            for hole in part.inners:
                inner = SubElement(polygon, "innerBoundaryIs")
                _write_kml_ring(inner, hole)

    return tostring(kml, encoding="utf-8", xml_declaration=True)


def _write_kml_ring(parent: Any, ring: tuple[tuple[float, float], ...]) -> None:
    from lxml.etree import SubElement

    linear_ring = SubElement(parent, "LinearRing")
    coordinates = " ".join(f"{longitude},{latitude},0" for longitude, latitude in ring)
    SubElement(linear_ring, "coordinates").text = coordinates


@bp.route(route="analysis/submit", methods=["POST", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
async def analysis_submit(
    req: func.HttpRequest,
) -> func.HttpResponse:
    """POST /api/analysis/submit — signed-in KML submission entry point."""
    if req.method == "OPTIONS":
        return cors_preflight(req)
    return await _submit_analysis_request(req)


def _resolve_quota(
    user_id: str,
    body: Any,
    submission_id: str,
    req: func.HttpRequest,
    *,
    prior_ticket: dict[str, Any] | None = None,
    active_org: dict[str, Any] | None = None,
) -> tuple[bool, str, func.HttpResponse | None]:
    """Reserve run via org-pooled accounting unless prior upload-token already reserved it.

    Returns ``(reserved, org_id, error_response_or_None)``.
    When the caller already has a verified ticket the run is considered
    reserved via prior_submission_id without a second charge (fixes #767).
    """
    if prior_ticket:
        logger.info(
            "Skipping reserve — reusing ticket from prior_submission_id=%s user=%s",
            submission_id,
            _redact(user_id),
        )
        org_id = prior_ticket.get("org_id", "")
        org_id = org_id if isinstance(org_id, str) else ""
        # A supplied org selector must match the ticket's org — never silently
        # ignore a mismatched selector on the prior-ticket path.
        requested_org_id = _requested_org_id(req) or ""
        if (requested_org_id and requested_org_id != org_id) or not active_org or active_org.get("org_id") != org_id:
            return (
                False,
                "",
                error_response(403, "Selected organisation is not accessible", req=req),
            )
        return True, org_id, None

    requested_org_id = _requested_org_id(req) or ""
    if requested_org_id and not active_org:
        return False, "", error_response(403, "Selected organisation is not accessible", req=req)

    user_org = active_org
    if not user_org:
        return False, "", error_response(403, "User not in any org", req=req)
    org_id = user_org.get("org_id", "")

    if not isinstance(org_id, str) or not org_id:
        return False, "", error_response(403, "User not in any org", req=req)

    is_eudr = _requested_is_eudr(body)
    parcel_count = _requested_parcel_count(body)

    try:
        reserve_run(
            org_id=org_id,
            user_id=user_id,
            parcel_count=parcel_count,
            is_eudr=is_eudr,
            instance_id=submission_id,
        )
        return True, org_id, None
    except MemberCapExceededError:
        return False, org_id, error_response(403, "Member parcel cap exceeded", req=req)
    except QuotaExhaustedError:
        return (
            False,
            org_id,
            error_response(403, "Org pool exhausted", req=req, extra={"quota_exhausted": True}),
        )
    except OrgNotFoundError:
        return False, "", error_response(503, "Org not found", req=req)
    except Exception:
        logger.exception(
            "Transient quota reserve failed for org=%s user=%s",
            org_id,
            _redact(user_id),
        )
        return False, org_id, error_response(503, "Unable to reserve runs right now.", req=req)


def _prior_submission_error(
    ticket: dict[str, Any] | None, body: Any, active_org: dict[str, Any] | None, req: func.HttpRequest
) -> func.HttpResponse | None:
    if not ticket:
        return None
    org_id = ticket.get("org_id")
    requested = _requested_org_id(req)
    if not active_org or active_org.get("org_id") != org_id or (requested and requested != org_id):
        return error_response(403, "Selected organisation is not accessible", req=req)
    if not _prior_ticket_matches_request(ticket, body):
        return error_response(409, "prior_submission_id does not match the requested submission context", req=req)
    return None


async def _submit_analysis_request(
    req: func.HttpRequest,
    *,
    blob_prefix: str = "analysis",
) -> func.HttpResponse:
    """Validate, persist, and enqueue a signed-in KML analysis submission."""
    user_id, active_org, auth_error = _submission_auth_context(req)
    if auth_error:
        return auth_error

    # Parse body early so we can check for a prior_submission_id before
    # deciding whether to reserve (avoids double-billing on fallback,
    # fixes #767).
    try:
        body = req.get_json()
    except ValueError:
        return error_response(400, "Invalid JSON body", req=req)

    requested_parcel_count = _requested_parcel_count(body, default=1)
    if requested_parcel_count <= 0:
        return error_response(400, "parcel_count must be a positive integer", req=req)

    prior_submission_id = body.get("prior_submission_id", "") if isinstance(body, dict) else ""
    try:
        prior_ticket = _load_prior_ticket_for_user(user_id, prior_submission_id)
    except PriorSubmissionTicketLookupError:
        return error_response(503, "Unable to verify the previous submission right now. Please retry.", req=req)
    prior_error = _prior_submission_error(prior_ticket, body, active_org, req)
    if prior_error:
        return prior_error

    submission_id = prior_submission_id if prior_ticket else str(uuid.uuid4())

    # Reserve admission atomically before quota and blob writes.
    admission_err = _reserve_admission_or_response(req, submission_id)
    if admission_err:
        return admission_err

    reserved, org_id, quota_err = _resolve_quota(
        user_id,
        body,
        submission_id,
        req,
        prior_ticket=prior_ticket,
        active_org=active_org,
    )
    if quota_err:
        _release_admission_on_failure(submission_id)
        return quota_err

    submission_context = _extract_submission_context(body)

    effective_provider = submission_context.get("provider_name", DEFAULT_PROVIDER)
    plan_overrides = _submission_plan_overrides(user_id)
    eudr_mode = body.get("eudr_mode") if isinstance(body, dict) else None

    history_record = _build_submission_history_record(
        blob_prefix,
        submission_id,
        user_id,
        org_id,
        submission_context,
        effective_provider,
        eudr_mode,
        body,
    )

    # EUDR mode flag — only accept strict boolean True
    eudr_input: dict[str, Any] = {}
    if eudr_mode is True:
        eudr_input["eudr_mode"] = True
        from treesight.pipeline.submission_helpers import build_eudr_imagery_overrides

        imagery_overrides = build_eudr_imagery_overrides(eudr_mode=True, existing_filters=None)
        if imagery_overrides:
            eudr_input["imagery_filters"] = imagery_overrides

    ticket_metadata = _prior_ticket_reservation_metadata(prior_ticket)

    resp = await _submit_kml(
        req,
        body,
        blob_prefix=blob_prefix,
        extra_input={
            "provider_name": effective_provider,
            "user_id": user_id,
            "org_id": org_id,
            "parcel_count": requested_parcel_count,
            **ticket_metadata,
            **plan_overrides,
            **eudr_input,
        },
        instance_id=submission_id,
        history_record=history_record,
        history_user_id=user_id,
        reuse_history=bool(prior_ticket),
        log_tag=f"Analysis process started prefix={blob_prefix}",
    )

    # Refund new reservations on failure; verified upload tickets remain retryable.
    if resp.status_code != 202:
        _mark_submission_history_failed(resp, None if prior_ticket else history_record, user_id, submission_id)
        # A verified upload ticket keeps its reservation alive for a same-ID retry.
        if reserved and org_id and not prior_ticket:
            _refund_submission_failure(resp, org_id, submission_id)
        _release_admission_on_failure(submission_id)

    return resp


async def _submit_kml(
    req: func.HttpRequest,
    body: Any,
    *,
    blob_prefix: str,
    instance_id: str,
    extra_input: dict[str, Any] | None = None,
    history_record: dict[str, Any] | None = None,
    history_user_id: str = "",
    reuse_history: bool = False,
    log_tag: str = "",
) -> func.HttpResponse:
    """Validate KML, write ticket, upload blob.

    The orchestrator is started by the Event Grid blob trigger, not here.
    The ticket blob at ``.tickets/{id}.json`` carries user metadata so
    that ``blob_trigger`` can enrich the orchestrator input.
    """
    kml_bytes = _validated_kml_bytes(req, body)
    if isinstance(kml_bytes, func.HttpResponse):
        return kml_bytes

    if history_record is not None:
        try:
            _persist_submission_record(history_record, history_user_id, instance_id, reuse_existing=reuse_history)
        except RunRecordPersistenceError:
            return error_response(
                503,
                "Unable to save submission history right now. Please retry.",
                req=req,
            )

    safe_prefix = blob_prefix.strip("/") or "analysis"
    kml_blob_name = f"{safe_prefix}/{instance_id}.kml"

    from treesight.storage.client import BlobStorageClient

    try:
        storage = BlobStorageClient()

        # Write ticket blob so blob_trigger can read user metadata
        created_at = datetime.now(UTC).isoformat()
        ticket: dict[str, Any] = {
            "created_at": created_at,
            "reservation_created_at": created_at,
        }
        if extra_input:
            ticket.update(extra_input)
        storage.upload_json(
            DEFAULT_INPUT_CONTAINER,
            f".tickets/{instance_id}.json",
            ticket,
        )

        storage.upload_bytes(
            DEFAULT_INPUT_CONTAINER,
            kml_blob_name,
            kml_bytes,
            content_type="application/vnd.google-earth.kml+xml",
        )
    except Exception:
        logger.exception("KML upload failed for %s", kml_blob_name)
        return error_response(
            502,
            "Storage service temporarily unavailable — please retry in a moment.",
            req=req,
        )

    logger.info("%s submission_id=%s blob=%s", log_tag, instance_id, kml_blob_name)

    return func.HttpResponse(
        json.dumps({"instance_id": instance_id, "submission_prefix": safe_prefix}),
        status_code=202,
        mimetype="application/json",
        headers=cors_headers(req),
    )
