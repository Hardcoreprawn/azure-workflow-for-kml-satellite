"""Organisation management endpoints (#614).

Provides CRUD for orgs, member management, and invite handling.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
Azure Functions worker cannot resolve deferred type annotations at
function-index time.
"""

import json
import logging
from typing import Any

import azure.functions as func

from blueprints._helpers import _requested_org_id, cors_headers, error_response, require_auth

logger = logging.getLogger(__name__)

bp = func.Blueprint()


def _safe_members(members: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: value for key, value in member.items() if not key.startswith("_")} for member in members]


def _safe_org(org: dict[str, Any]) -> dict[str, Any]:
    safe = {key: value for key, value in org.items() if not key.startswith("_")}
    members = safe.get("members")
    if isinstance(members, list):
        safe["members"] = _safe_members([member for member in members if isinstance(member, dict)])
    return safe


def _require_org_owner(user_id: str, org_id: str) -> tuple[dict[str, Any] | None, func.HttpResponse | None]:
    """Return (org, None) if user is an owner, or (None, error_response)."""
    from treesight.security.orgs import get_org

    org = get_org(org_id)
    if not org:
        return None, None  # will be handled by caller
    members = org.get("members", [])
    me = next((m for m in members if m["user_id"] == user_id), None)
    if not me or me.get("role") != "owner":
        return None, None
    return org, None


# ── GET/POST /api/org ────────────────────────────────────────


@bp.route(
    route="org",
    methods=["GET", "POST", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@require_auth(policy="optional")
def org_endpoint(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """Org discovery/setup: GET the active org or POST to create one."""
    if req.method == "GET":
        return _get_org(req, active_org)
    if req.method == "POST":
        return _create_org(req, user_id, active_org, auth_claims)
    return error_response(405, "Method not allowed", req=req)


@bp.route(route="org", methods=["PATCH"], auth_level=func.AuthLevel.ANONYMOUS)
@require_auth(policy="required")
def org_update_endpoint(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """Rename an organization after required membership resolution."""
    del auth_claims  # unused
    return _update_org(req, user_id, active_org)


def _get_org(req: func.HttpRequest, org: dict[str, Any] | None) -> func.HttpResponse:
    if not org:
        return func.HttpResponse(
            json.dumps({"org": None}),
            status_code=200,
            headers={**cors_headers(req), "Content-Type": "application/json"},
        )
    safe = _safe_org(org)
    return func.HttpResponse(
        json.dumps({"org": safe}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


def _create_org(
    req: func.HttpRequest,
    user_id: str,
    existing: dict[str, Any] | None,
    auth_claims: dict[str, Any],
) -> func.HttpResponse:
    from treesight.security.auth import get_email_from_bearer_claims
    from treesight.security.orgs import (
        OrganizationIdCollisionError,
        OrganizationMutationUnavailableError,
        create_personal_org,
    )

    if _requested_org_id(req) and existing is None:
        return error_response(403, "Requested organisation is unavailable or not accessible", req=req)

    # Check user doesn't already have an org
    if existing:
        return error_response(409, "You already belong to an organisation", req=req)

    try:
        body = req.get_json()
    except ValueError:
        body = {}

    name = body.get("name", "My Organisation") if isinstance(body, dict) else "My Organisation"
    email = get_email_from_bearer_claims(auth_claims)

    try:
        org = create_personal_org(user_id, name=str(name)[:200], email=email)
    except OrganizationMutationUnavailableError:
        return error_response(503, "Organization creation temporarily unavailable", req=req)
    except OrganizationIdCollisionError as exc:
        return error_response(409, str(exc), req=req)
    safe = _safe_org(org)
    return func.HttpResponse(
        json.dumps({"org": safe}),
        status_code=201,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


def _update_org(req: func.HttpRequest, user_id: str, org: dict[str, Any] | None) -> func.HttpResponse:
    from treesight.security.orgs import OrganizationMutationUnavailableError, update_org_name

    if not org:
        return error_response(403, "Organisation membership required", req=req)
    org_id = str(org.get("org_id", "")).strip()
    if not org_id:
        return error_response(503, "Organisation not found", req=req)
    members = org.get("members", [])
    me = next((m for m in members if isinstance(m, dict) and m.get("user_id") == user_id), None)
    if not me or me.get("role") != "owner":
        return error_response(403, "Only owners can rename the organisation", req=req)

    try:
        body = req.get_json()
    except ValueError:
        return error_response(400, "Invalid JSON", req=req)

    name = body.get("name") if isinstance(body, dict) else None
    if not name or not isinstance(name, str):
        return error_response(400, "name is required", req=req)

    try:
        updated = update_org_name(org_id, name)
    except OrganizationMutationUnavailableError:
        return error_response(503, "Organization update temporarily unavailable", req=req)
    safe = _safe_org(updated)
    return func.HttpResponse(
        json.dumps({"org": safe}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


# ── POST /api/org/invite ────────────────────────────────────


@bp.route(route="org/invite", methods=["POST", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
@require_auth(policy="required")
def org_invite(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """POST /api/org/invite — owner invites a member by email."""
    del auth_claims  # unused
    from treesight.security.orgs import create_invite

    org = active_org
    if not org:
        return error_response(403, "Organisation membership required", req=req)
    org_id = str(org.get("org_id", "")).strip()
    if not org_id:
        return error_response(503, "Organisation not found", req=req)
    _members = org.get("members", [])
    _me = next((m for m in _members if m["user_id"] == user_id), None)
    if not _me or _me.get("role") != "owner":
        return error_response(403, "Only owners can invite members", req=req)

    try:
        body = req.get_json()
    except ValueError:
        return error_response(400, "Invalid JSON", req=req)

    email = body.get("email") if isinstance(body, dict) else None
    if not email or not isinstance(email, str) or "@" not in email:
        return error_response(400, "Valid email is required", req=req)

    invite = create_invite(org_id, email, invited_by=user_id)
    safe = {k: v for k, v in invite.items() if not k.startswith("_")}
    return func.HttpResponse(
        json.dumps({"invite": safe}),
        status_code=201,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


# ── GET /api/org/members ────────────────────────────────────


@bp.route(route="org/members", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
@require_auth(policy="required")
def org_members_list(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """GET /api/org/members — list org members."""
    del auth_claims  # unused
    from treesight.security.orgs import list_members

    org_id = str((active_org or {}).get("org_id", "")).strip()
    if not org_id:
        return error_response(403, "Organisation membership required", req=req)

    members = _safe_members(list_members(org_id))
    return func.HttpResponse(
        json.dumps({"members": members}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


# ── DELETE/PATCH /api/org/members/{user_id} ──────────────────


@bp.route(
    route="org/members/{member_id}",
    methods=["DELETE", "PATCH", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@require_auth(policy="required")
def org_member_manage(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """DELETE (remove) or PATCH (change role) a member."""
    del auth_claims  # unused
    member_id = req.route_params.get("member_id", "")
    if not member_id:
        return error_response(400, "member_id is required", req=req)

    org = active_org
    if org is None:
        return error_response(403, "Organisation membership required", req=req)
    org_id = str(org.get("org_id", "")).strip()
    if not org_id:
        return error_response(403, "Organisation membership required", req=req)
    _members = org.get("members", [])
    _me = next((m for m in _members if isinstance(m, dict) and m.get("user_id") == user_id), None)
    if not _me or _me.get("role") != "owner":
        return error_response(403, "Only owners can manage members", req=req)

    if req.method == "DELETE":
        return _remove_member(req, org_id, member_id)
    if req.method == "PATCH":
        return _change_role(req, org_id, member_id)
    return error_response(405, "Method not allowed", req=req)


def _remove_member(req: func.HttpRequest, org_id: str, member_id: str) -> func.HttpResponse:
    from treesight.security.orgs import OrganizationMutationUnavailableError, remove_member

    try:
        remove_member(org_id, member_id)
    except OrganizationMutationUnavailableError:
        return error_response(503, "Organization update temporarily unavailable", req=req)
    except ValueError as exc:
        return error_response(400, str(exc), req=req)

    return func.HttpResponse(
        json.dumps({"removed": member_id}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


def _change_role(req: func.HttpRequest, org_id: str, member_id: str) -> func.HttpResponse:
    from treesight.security.orgs import OrganizationMutationUnavailableError, change_member_role

    try:
        body = req.get_json()
    except ValueError:
        return error_response(400, "Invalid JSON", req=req)

    role = body.get("role") if isinstance(body, dict) else None
    if role not in ("owner", "member"):
        return error_response(400, "role must be 'owner' or 'member'", req=req)

    try:
        org = change_member_role(org_id, member_id, role)
    except OrganizationMutationUnavailableError:
        return error_response(503, "Organization update temporarily unavailable", req=req)
    except ValueError as exc:
        return error_response(400, str(exc), req=req)

    safe = _safe_org(org)
    return func.HttpResponse(
        json.dumps({"org": safe}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


# ── GET /api/org/invites ────────────────────────────────────


@bp.route(route="org/invites", methods=["GET", "OPTIONS"], auth_level=func.AuthLevel.ANONYMOUS)
@require_auth(policy="required")
def org_invites_list(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """GET /api/org/invites — list pending invitations for the org."""
    del auth_claims  # unused
    from treesight.security.orgs import list_pending_invites

    org = active_org
    if org is None:
        return error_response(403, "Organisation membership required", req=req)
    org_id = str(org.get("org_id", "")).strip()
    if not org_id:
        return error_response(403, "Organisation membership required", req=req)
    _members = org.get("members", [])
    _me = next((m for m in _members if isinstance(m, dict) and m.get("user_id") == user_id), None)
    if not _me or _me.get("role") != "owner":
        return error_response(403, "Only owners can view pending invitations", req=req)

    invites = list_pending_invites(org_id)
    # Filter sensitive fields; exclude token — live JWTs must not be exposed in listings.
    safe_invites = [{k: v for k, v in inv.items() if not k.startswith("_") and k != "token"} for inv in invites]
    return func.HttpResponse(
        json.dumps({"invites": safe_invites}),
        status_code=200,
        headers={**cors_headers(req), "Content-Type": "application/json"},
    )


# ── PATCH /api/org/invites/{email}/revoke ──────────────────


@bp.route(
    route="org/invites/{email}/revoke",
    methods=["PATCH", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@require_auth(policy="required")
def org_invite_revoke(
    req: func.HttpRequest,
    *,
    auth_claims: dict,
    user_id: str,
    active_org: dict[str, Any] | None = None,
) -> func.HttpResponse:
    """PATCH /api/org/invites/{email}/revoke — revoke a pending invitation."""
    del auth_claims  # unused
    email = req.route_params.get("email", "")
    if not email:
        return error_response(400, "email is required", req=req)

    from treesight.security.orgs import revoke_invite

    org = active_org
    if org is None:
        return error_response(403, "Organisation membership required", req=req)
    org_id = str(org.get("org_id", "")).strip()
    if not org_id:
        return error_response(403, "Organisation membership required", req=req)
    _members = org.get("members", [])
    _me = next((m for m in _members if isinstance(m, dict) and m.get("user_id") == user_id), None)
    if not _me or _me.get("role") != "owner":
        return error_response(403, "Only owners can revoke invitations", req=req)

    try:
        invite_doc = revoke_invite(org_id, email)
        safe = {k: v for k, v in invite_doc.items() if not k.startswith("_")}
        return func.HttpResponse(
            json.dumps({"invite": safe}),  # N1 fix: was "org"
            status_code=200,
            headers={**cors_headers(req), "Content-Type": "application/json"},
        )
    except ValueError as exc:
        return error_response(400, str(exc), req=req)


# ── POST /api/org/invites/{token}/accept ───────────────────


@bp.route(
    route="org/invites/{token}/accept",
    methods=["POST", "OPTIONS"],
    auth_level=func.AuthLevel.ANONYMOUS,
)
@require_auth(policy="optional")
def org_invite_accept(req: func.HttpRequest, *, auth_claims: dict, user_id: str) -> func.HttpResponse:
    """POST /api/org/invites/{token}/accept — accept an invitation by token."""
    token = req.route_params.get("token", "")
    if not token:
        return error_response(400, "token is required", req=req)

    from treesight.security.auth import get_email_from_bearer_claims
    from treesight.security.users import record_user_sign_in

    email = get_email_from_bearer_claims(auth_claims)
    if not email:
        return error_response(403, "A verified email is required to accept an invitation", req=req)

    try:
        record_user_sign_in(
            user_id,
            email=email,
            display_name=auth_claims.get("name", "") if isinstance(auth_claims.get("name"), str) else "",
            identity_provider=(
                auth_claims.get("identityProvider", "") if isinstance(auth_claims.get("identityProvider"), str) else ""
            ),
        )
    except Exception:
        logger.exception("Unable to persist invitee profile user=%s", user_id)
        return error_response(503, "User profile temporarily unavailable", req=req)

    from treesight.security.orgs import accept_invite_by_token

    try:
        org = accept_invite_by_token(token, user_id)
        safe = _safe_org(org)
        return func.HttpResponse(
            json.dumps({"org": safe}),
            status_code=200,
            headers={**cors_headers(req), "Content-Type": "application/json"},
        )
    except ValueError as exc:
        return error_response(400, str(exc), req=req)
    except Exception:
        logger.exception("Unable to accept invitation user=%s", user_id)
        return error_response(503, "Invitation service temporarily unavailable", req=req)
