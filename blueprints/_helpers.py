"""Shared helpers for blueprint HTTP endpoints."""

import inspect
import json
import logging
import os
import re
from collections.abc import Callable, Mapping
from functools import partial, wraps
from typing import Any, Literal, overload

import azure.functions as func

from treesight.security.auth import (
    get_user_id,
    get_user_id_from_bearer_claims,
    parse_bearer_token,
    parse_client_principal,
    verify_bearer_token,
)

logger = logging.getLogger(__name__)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_FIELD_LEN = 2000
OrgPolicy = Literal["required", "optional", "skip"]
AuthEndpoint = Callable[..., func.HttpResponse]


class OrgMembershipRequiredError(ValueError):
    """Raised when a required organization policy resolves no membership."""


def _track_req(
    req: func.HttpRequest,
    resp: func.HttpResponse,
    user_id: str,
    t0: float,
) -> None:
    """Record request for ops dashboard (best-effort, never raises)."""
    import time

    try:
        from blueprints.ops import track_request

        track_request(
            method=req.method or "",
            path=req.url.split("/api/")[-1].split("?")[0] if "/api/" in req.url else req.url,
            status=resp.status_code,
            user_id=user_id,
            duration_ms=(time.monotonic() - t0) * 1000,
        )
    except Exception:  # noqa: S110 — must never break request handling
        pass


def _build_allowed_origins() -> set[str]:
    """Build allowed origins from the infra-managed CORS_ALLOWED_ORIGINS env var.

    Production origins come exclusively from the env var which is set by
    OpenTofu (``local.browser_allowed_origins``).  Localhost dev origins
    are added only when ``REQUIRE_AUTH`` is not enforced.
    """
    origins: set[str] = set()

    configured = os.environ.get("CORS_ALLOWED_ORIGINS", "")
    for origin in configured.split(","):
        origin = origin.strip()
        if origin and origin.startswith("https://"):
            origins.add(origin)

    if os.environ.get("REQUIRE_AUTH", "").lower() not in ("true", "1", "yes"):
        origins.update({"http://localhost:4280", "http://localhost:1111"})

    return origins


_ALLOWED_ORIGINS: set[str] = _build_allowed_origins()


def _cors_origin(req: func.HttpRequest) -> str:
    """Return the request Origin if it is in the allowed set, else empty."""
    origin = req.headers.get("Origin", "")
    return origin if origin in _ALLOWED_ORIGINS else ""


def sanitise(value: str) -> str:
    """Strip and truncate a user-supplied string field."""
    return value.strip()[:MAX_FIELD_LEN] if isinstance(value, str) else ""


def error_response(
    status: int,
    message: str,
    *,
    req: func.HttpRequest | None = None,
    extra: dict | None = None,
) -> func.HttpResponse:
    """Return a JSON error response with the given status code.

    *extra* is merged into the JSON body alongside ``"error"`` to allow callers
    to surface machine-readable signals (e.g. ``quota_exhausted: true``) that
    frontend clients can act on without brittle message parsing.
    """
    origin = _cors_origin(req) if req else ""
    headers: dict[str, str] = {}
    if origin:
        headers["Access-Control-Allow-Origin"] = origin
    body: dict = {"error": message}
    if extra:
        body.update(extra)
    return func.HttpResponse(
        json.dumps(body),
        status_code=status,
        mimetype="application/json",
        headers=headers or None,
    )


def auth_error_response(req: func.HttpRequest, exc: ValueError) -> func.HttpResponse:
    """Map auth failures to 401, except missing required membership to 403."""
    status = 403 if isinstance(exc, OrgMembershipRequiredError) else 401
    return error_response(status, str(exc), req=req)


def cors_headers(req: func.HttpRequest) -> dict[str, str]:
    """Build CORS response headers scoped to the request Origin."""
    origin = _cors_origin(req)
    if not origin:
        return {}
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "GET, POST, PATCH, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
    }


def cors_preflight(req: func.HttpRequest) -> func.HttpResponse:
    """Return a 204 CORS preflight response."""
    return func.HttpResponse(status_code=204, headers=cors_headers(req))


def _resolve_bearer_claims(req: func.HttpRequest) -> dict[str, Any] | None:
    """Return verified bearer claims when auth headers are present.

    Production path uses Authorization bearer tokens only.
    For tests, X-MS-CLIENT-PRINCIPAL is accepted when either CANOPEX_TEST_MODE
    (synthetic imagery + test principal) or CANOPEX_ALLOW_TEST_PRINCIPAL (test
    principal only, real imagery — see scripts/real_acquisition_runner.py, #1379)
    is explicitly enabled. The two are decoupled so a real-acquisition local run
    can authenticate its own export-fetch calls without also switching imagery
    back to the synthetic stub.
    """

    require_auth_enabled = os.environ.get("REQUIRE_AUTH", "").lower() in ("true", "1", "yes")
    test_mode_enabled = os.environ.get("CANOPEX_TEST_MODE", "").lower() in ("true", "1", "yes")
    allow_test_principal = os.environ.get("CANOPEX_ALLOW_TEST_PRINCIPAL", "").lower() in ("true", "1", "yes")
    if (test_mode_enabled or allow_test_principal) and not require_auth_enabled:
        principal_header = req.headers.get("X-MS-CLIENT-PRINCIPAL", "")
        if principal_header:
            principal = parse_client_principal(principal_header)
            uid = get_user_id(principal)
            if uid:
                return {"oid": uid, "ver": "2.0", "auth_path": "test_principal"}

    auth_header = req.headers.get("Authorization", "")
    bearer = parse_bearer_token(auth_header)
    if bearer:
        return verify_bearer_token(bearer)

    return None


def _requested_org_id(req: func.HttpRequest) -> str | None:
    """Extract an optional org selector from query params or headers."""
    query_params = getattr(req, "params", None)
    requested = str(query_params.get("org_id", "")).strip() if isinstance(query_params, Mapping) else ""
    if requested:
        return requested
    for header_name in ("X-Canopex-Org-Id", "X-Org-Id"):
        candidate = str(req.headers.get(header_name, "")).strip()
        if candidate:
            return candidate
    return None


def _resolve_active_org(
    req: func.HttpRequest,
    user_id: str,
    claims: dict[str, Any] | None = None,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Resolve the caller's active organisation once at the auth boundary."""
    from treesight.security.auth import get_email_from_bearer_claims
    from treesight.security.orgs import resolve_active_org_for_user

    verified_email = get_email_from_bearer_claims(claims) if claims else ""
    return resolve_active_org_for_user(
        user_id,
        requested_org_id=_requested_org_id(req),
        verified_email=verified_email,
        raise_on_error=raise_on_error,
    )


def _resolve_org_for_policy(
    req: func.HttpRequest,
    user_id: str,
    claims: dict[str, Any],
    policy: OrgPolicy,
) -> dict[str, Any] | None:
    """Apply the shared skip/optional/required organization lookup policy."""
    if policy == "skip":
        return None
    try:
        active_org = _resolve_active_org(req, user_id, claims, raise_on_error=True)
    except ValueError as exc:
        from treesight.security.orgs import OrganizationMembershipLookupError

        raise OrganizationMembershipLookupError("Organization membership lookup failed") from exc
    if policy == "required" and active_org is None:
        raise OrgMembershipRequiredError("Organisation membership required")
    return active_org


def _invoke_endpoint_with_auth(
    fn: Any,
    req: func.HttpRequest,
    *,
    auth_claims: dict[str, Any],
    user_id: str,
    active_org: dict[str, Any] | None,
    accepts_active_org: bool,
) -> func.HttpResponse:
    """Invoke a require_auth-wrapped endpoint with compatible kwargs."""
    kwargs: dict[str, Any] = {"auth_claims": auth_claims, "user_id": user_id}
    if accepts_active_org:
        kwargs["active_org"] = active_org
    return fn(req, **kwargs)


@overload
def require_auth(fn: AuthEndpoint, *, policy: OrgPolicy) -> AuthEndpoint:
    raise NotImplementedError


@overload
def require_auth(fn: None = None, *, policy: OrgPolicy) -> Callable[[AuthEndpoint], AuthEndpoint]:
    raise NotImplementedError


def require_auth(
    fn: AuthEndpoint | None = None,
    *,
    policy: OrgPolicy,
) -> AuthEndpoint | Callable[[AuthEndpoint], AuthEndpoint]:
    """Decorator that validates bearer JWT auth on the request.

    When no bearer token is present and REQUIRE_AUTH is not set, requests
    pass through as anonymous for local development only.

    On success, the original function receives two extra keyword arguments:
        auth_claims  — verified bearer JWT claims
        user_id      — stable user identifier (<tid>:<oid>)

    ``required`` and ``optional`` perform a strict active-organization lookup;
    lookup failures return 503. ``required`` also rejects a successful lookup
    with no membership, while ``optional`` permits it. ``skip`` never resolves
    an organization.
    """
    if policy not in ("required", "optional", "skip"):
        raise ValueError("Invalid organisation policy")
    if fn is None:
        return partial(require_auth, policy=policy)

    accepts_active_org = "active_org" in inspect.signature(fn).parameters

    @wraps(fn)
    def wrapper(req: func.HttpRequest) -> func.HttpResponse:
        if req.method == "OPTIONS":
            return cors_preflight(req)

        import time as _time

        _t0 = _time.monotonic()
        try:
            claims = _resolve_bearer_claims(req)
        except ValueError as exc:
            return error_response(401, str(exc), req=req)

        if claims:
            uid = get_user_id_from_bearer_claims(claims)
            logger.info("auth_path=bearer")
            try:
                active_org = _resolve_org_for_policy(req, uid, claims, policy)
            except OrgMembershipRequiredError as exc:
                return error_response(403, str(exc), req=req)
            except Exception:
                logger.exception("Active organisation lookup unavailable")
                return error_response(503, "Organisation lookup unavailable", req=req)
            resp = _invoke_endpoint_with_auth(
                fn,
                req,
                auth_claims=claims,
                user_id=uid,
                active_org=active_org,
                accepts_active_org=accepts_active_org,
            )
            _track_req(req, resp, uid, _t0)
            return resp

        if policy == "skip" and os.environ.get("REQUIRE_AUTH", "").lower() not in ("true", "1", "yes"):
            resp = _invoke_endpoint_with_auth(
                fn,
                req,
                auth_claims={},
                user_id="anonymous",
                active_org=None,
                accepts_active_org=accepts_active_org,
            )
            _track_req(req, resp, "anonymous", _t0)
            return resp
        return error_response(401, "Authentication required", req=req)

    # @wraps copies __wrapped__, which makes inspect.signature() expose
    # the inner function's extra parameters (auth_claims, user_id).
    # The Azure Functions worker treats every parameter as a binding;
    # these are not bindings, so we remove __wrapped__ to hide them.
    del wrapper.__wrapped__
    return wrapper


def check_auth(
    req: func.HttpRequest,
    *,
    org_policy: OrgPolicy,
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    """Parse bearer JWT and return (claims, user_id, active_org).

    Returns ({}, "anonymous", None) only for ``skip`` when no principal
    header is present and REQUIRE_AUTH is not set. Required and optional
    policies still require authentication. A required policy with no
    membership raises ``OrgMembershipRequiredError``; token failures raise
    ``ValueError`` and org lookup failures propagate for the caller to map to
    503. Every caller must choose an organization policy explicitly.
    """
    if org_policy not in ("required", "optional", "skip"):
        raise ValueError("Invalid organisation policy")
    claims = _resolve_bearer_claims(req)
    if claims:
        uid = get_user_id_from_bearer_claims(claims)
        logger.info("auth_path=bearer")
        active_org = _resolve_org_for_policy(req, uid, claims, org_policy)
        return claims, uid, active_org

    if org_policy == "skip" and os.environ.get("REQUIRE_AUTH", "").lower() not in ("true", "1", "yes"):
        return {}, "anonymous", None
    raise ValueError("Authentication required")


def submit_contact(
    req: func.HttpRequest,
    body: dict,
    source: str,
    *,
    extra_fields: dict | None = None,
) -> func.HttpResponse:
    """Shared contact-submission logic: rate-limit, validate, store, notify.

    Used by both the marketing contact form and the billing interest endpoint.
    """
    import uuid
    from datetime import UTC, datetime

    from treesight.constants import PIPELINE_PAYLOADS_CONTAINER
    from treesight.email import send_contact_notification
    from treesight.security.rate_limit import get_client_ip, get_form_limiter
    from treesight.storage.client import BlobStorageClient

    if not get_form_limiter().is_allowed(get_client_ip(req)):
        return error_response(429, "Rate limit exceeded \u2014 try again later", req=req)

    if not isinstance(body, dict):
        return error_response(400, "Expected JSON object", req=req)

    # Honeypot: if a hidden field is filled, silently accept (bot detected)
    if body.get("website"):
        return func.HttpResponse(
            json.dumps({"status": "received", "submission_id": "ok"}),
            status_code=200,
            mimetype="application/json",
            headers=cors_headers(req),
        )

    email = sanitise(body.get("email", ""))
    if not email or not EMAIL_RE.match(email):
        return error_response(400, "Valid email is required", req=req)

    organization = sanitise(body.get("organization", ""))

    submission_id = str(uuid.uuid4())
    record = {
        "submission_id": submission_id,
        "email": email,
        "organization": organization,
        "submitted_at": datetime.now(UTC).isoformat(),
        "source": source,
    }
    if extra_fields:
        record.update(extra_fields)

    storage = BlobStorageClient()
    storage.upload_json(
        PIPELINE_PAYLOADS_CONTAINER,
        f"contact-submissions/{submission_id}.json",
        record,
    )

    send_contact_notification(record)

    return func.HttpResponse(
        json.dumps({"status": "received", "submission_id": submission_id}),
        status_code=200,
        mimetype="application/json",
        headers=cors_headers(req),
    )


def _parse_json_field(value: Any) -> Any:
    """Parse a Durable Functions status field that may be a JSON string."""
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return {}
    return value


def _manifest_run_access_error(
    req: func.HttpRequest, instance_id: str, user_id: str, active_org: dict[str, Any] | None
) -> func.HttpResponse | None:
    from treesight.pipeline.run_access import (
        RunRecordLookupError,
        assert_run_write_access,
        get_run_record_by_instance_id,
    )

    try:
        record = get_run_record_by_instance_id(instance_id, raise_on_error=True)
        if not record:
            return error_response(404, "Pipeline not found or not complete", req=req)
        assert_run_write_access(record, user_id, active_org=active_org)
    except RunRecordLookupError:
        return error_response(503, "Run history unavailable", req=req)
    except ValueError:
        return error_response(404, "Pipeline not found or not complete", req=req)
    return None


async def fetch_enrichment_manifest(
    req: func.HttpRequest,
    client: Any,
    *,
    reshape_output: Any | None = None,
) -> tuple[dict[str, Any] | None, func.HttpResponse | None]:
    """Return (manifest_dict, None) on success or (None, error_response) on failure.

    Shared between export and timelapse-data endpoints.
    When *reshape_output* is provided, it is applied to status.output before
    extracting the manifest path.
    """
    try:
        _, caller_user_id, active_org = check_auth(req, org_policy="required")
    except ValueError as exc:
        return None, auth_error_response(req, exc)
    except Exception:
        return None, error_response(503, "Organisation lookup unavailable", req=req)
    if caller_user_id == "anonymous":
        return None, error_response(401, "Authentication required", req=req)

    instance_id = req.route_params.get("instance_id", "")
    if not instance_id:
        return None, error_response(400, "instance_id required", req=req)

    access_error = _manifest_run_access_error(req, instance_id, caller_user_id, active_org)
    if access_error:
        return None, access_error

    status = await client.get_status(instance_id)
    if not status or not status.output:
        return None, error_response(404, "Pipeline not found or not complete", req=req)

    output = _parse_json_field(status.output)
    if not isinstance(output, dict):
        output = {}
    if reshape_output is not None:
        output = reshape_output(output) if output else {}
    manifest_path = output.get("enrichment_manifest") or output.get("enrichmentManifest")
    if not manifest_path:
        return None, error_response(404, "No enrichment data for this pipeline run", req=req)

    from treesight.constants import DEFAULT_OUTPUT_CONTAINER
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    try:
        data = storage.download_json(DEFAULT_OUTPUT_CONTAINER, manifest_path)
    except Exception:
        logger.exception("Failed to download enrichment manifest")
        return None, error_response(404, "Enrichment manifest not found in storage", req=req)

    return data, None
