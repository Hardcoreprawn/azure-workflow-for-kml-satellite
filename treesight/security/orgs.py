"""Organisation management service (#614).

CRUD operations for orgs, members, and invites.  All documents live in
the Cosmos ``orgs`` container (partition key ``/org_id``).
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

logger = logging.getLogger(__name__)
ReadItemFn = Callable[[str, str, str], dict[str, Any] | None]

# Invite validity window
INVITE_TTL_DAYS = 7


class OrganizationMembershipLookupError(RuntimeError):
    """Raised when the authoritative organization-membership query fails."""


class OrganizationMutationUnavailableError(RuntimeError):
    """Raised when a conditional org mutation cannot complete safely."""


class OrganizationIdCollisionError(ValueError):
    """Raised when an org ID exists but the caller is not a current member."""


def update_org_with_etag(
    org_id: str,
    transform: Callable[[dict[str, Any]], dict[str, Any] | None],
) -> dict[str, Any] | None:
    """Apply a pure org-document transform with bounded ETag/If-Match retries.

    Transforms are reapplied to the latest document and must not perform I/O or
    external side effects. Returning ``None`` means the document needs no
    update. A missing org returns ``None``; exhausted conflicts fail closed.
    """
    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        ItemMutationUnavailableError,
        update_item_with_etag,
    )

    try:
        return update_item_with_etag("orgs", org_id, org_id, transform)
    except (EtagPreconditionFailedError, ItemMutationUnavailableError) as exc:
        raise OrganizationMutationUnavailableError("Organization update temporarily unavailable") from exc


# ── Invite Token Helpers ──────────────────────────────────────


def _get_invite_secret() -> str:
    """Get the signing secret for invite tokens.

    Raises RuntimeError in Azure Functions runtime if INVITE_TOKEN_SECRET is
    not configured — an absent secret in production would allow token forgery.
    For local dev / test environments the key falls back to a stable default.
    """
    import os

    secret = os.environ.get("INVITE_TOKEN_SECRET")
    if not secret:
        raise RuntimeError(
            "INVITE_TOKEN_SECRET environment variable is not set. "
            "Set it in Azure Functions application settings (production) "
            "or in your local.settings.json / test environment."
        )
    return secret


def create_invite_token(org_id: str, email: str) -> str:
    """Create a signed JWT token for an invite link.

    Token expires in INVITE_TTL_DAYS.
    Payload: { org_id, email, iat, exp }
    """
    now = datetime.now(UTC)
    exp = now + timedelta(days=INVITE_TTL_DAYS)

    payload = {
        "org_id": org_id,
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }

    return jwt.encode(
        payload,
        _get_invite_secret(),
        algorithm="HS256",
    )


def validate_invite_token(token: str) -> dict[str, Any] | None:
    """Validate and decode a signed invite token.

    Returns the payload dict on success, None on failure.
    """
    try:
        payload = jwt.decode(
            token,
            _get_invite_secret(),
            algorithms=["HS256"],
        )
        return payload
    except jwt.ExpiredSignatureError:
        logger.warning("Invite token expired")
        return None
    except jwt.InvalidTokenError:
        logger.warning("Invalid invite token")
        return None
    except Exception:
        logger.error("Invite token validation failed", exc_info=True)
        return None


# ── Org CRUD ──────────────────────────────────────────────────


def personal_org_id_for_user(user_id: str) -> str:
    """Return the stable, opaque org ID reserved for one user's personal workspace."""
    if not user_id:
        raise ValueError("user_id is required")
    digest = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    return f"personal-{digest}"


def _personal_org_id_for_generation(user_id: str, generation: int) -> str:
    base_id = personal_org_id_for_user(user_id)
    if generation == 0:
        return base_id
    return f"{base_id}-g{generation}"


def create_personal_org(
    user_id: str,
    *,
    name: str = "My Organisation",
    email: str = "",
) -> dict[str, Any]:
    """Create a new personal workspace generation after a caller leaves one."""
    from treesight.storage.cosmos import query_items, read_item

    personal_key = hashlib.sha256(user_id.encode("utf-8")).hexdigest()
    base_id = personal_org_id_for_user(user_id)
    try:
        previous_orgs = query_items(
            "orgs",
            "SELECT c.id, c.org_id, c._personal_org_generation, c.members"
            " FROM c WHERE c.doc_type = 'org' AND c._personal_org_key = @personal_org_key",
            parameters=[{"name": "@personal_org_key", "value": personal_key}],
        )
        base_org = read_item("orgs", base_id, base_id)
    except Exception as exc:
        raise OrganizationMutationUnavailableError("Organization creation temporarily unavailable") from exc

    if base_org and not any(org.get("org_id") == base_id for org in previous_orgs):
        previous_orgs.append(base_org)

    owned_orgs = [
        org
        for org in previous_orgs
        if isinstance(org.get("members"), list)
        and any(isinstance(member, dict) and member.get("user_id") == user_id for member in org["members"])
    ]
    if owned_orgs:
        latest = max(owned_orgs, key=lambda org: int(org.get("_personal_org_generation", 0)))
        return create_org(user_id, name=name, email=email, org_id=str(latest["org_id"]))

    highest_generation = max(
        (int(org.get("_personal_org_generation", 0)) for org in previous_orgs),
        default=-1,
    )
    for generation in range(highest_generation + 1, highest_generation + 6):
        try:
            return create_org(
                user_id,
                name=name,
                email=email,
                org_id=_personal_org_id_for_generation(user_id, generation),
                personal_org_key=personal_key,
                personal_org_generation=generation,
            )
        except OrganizationIdCollisionError:
            continue
    raise OrganizationMutationUnavailableError("Personal workspace generation could not be allocated")


def create_org(
    user_id: str,
    *,
    name: str = "My Organisation",
    email: str = "",
    org_id: str | None = None,
    personal_org_key: str | None = None,
    personal_org_generation: int | None = None,
) -> dict[str, Any]:
    """Create a new organisation with *user_id* as the initial owner."""
    from treesight.storage.cosmos import create_item_if_absent, read_item

    org_id = org_id or str(uuid.uuid4())
    now = datetime.now(UTC).isoformat()

    doc: dict[str, Any] = {
        "id": org_id,
        "org_id": org_id,
        "doc_type": "org",
        "name": name,
        "created_by": user_id,
        "created_at": now,
        "members": [
            {
                "user_id": user_id,
                "email": email,
                "role": "owner",
                "joined_at": now,
            }
        ],
        "billing": {},
    }
    if personal_org_key is not None and personal_org_generation is not None:
        doc["_personal_org_key"] = personal_org_key
        doc["_personal_org_generation"] = personal_org_generation

    try:
        created = create_item_if_absent("orgs", doc)
    except Exception as exc:
        raise OrganizationMutationUnavailableError("Organization creation temporarily unavailable") from exc
    if created is not None:
        _set_user_org(user_id, org_id, "owner")
        logger.info("Org created org_id=%s by user=%s", org_id, user_id)
        return created

    try:
        existing = read_item("orgs", org_id, org_id)
    except Exception as exc:
        raise OrganizationMutationUnavailableError("Organization creation temporarily unavailable") from exc
    if existing is None:
        raise OrganizationMutationUnavailableError("Organization creation conflicted but winner is unavailable")
    members = existing.get("members", [])
    member = (
        next(
            (entry for entry in members if isinstance(entry, dict) and entry.get("user_id") == user_id),
            None,
        )
        if isinstance(members, list)
        else None
    )
    if member is None:
        raise OrganizationIdCollisionError("Organization already exists and caller is not a member")

    _set_user_org(user_id, org_id, str(member.get("role", "member")))
    logger.info("Existing org creation request reused org_id=%s for user=%s", org_id, user_id)
    return existing


def get_org(org_id: str) -> dict[str, Any] | None:
    """Return the org document, or None."""
    from treesight.storage.cosmos import read_item

    return read_item("orgs", org_id, org_id)


def update_org_name(org_id: str, name: str) -> dict[str, Any]:
    """Update the org display name."""

    def rename(org: dict[str, Any]) -> dict[str, Any]:
        return {**org, "name": name[:200]}

    org = update_org_with_etag(org_id, rename)
    if not org:
        raise ValueError(f"Org {org_id} not found")
    return org


def get_user_org(user_id: str) -> dict[str, Any] | None:
    """Return the org the user belongs to, or None.

    Membership on the orgs container is authoritative.  Resolution is
    read-only in steady state; ``users.org_id`` is backfilled only when it is
    missing or stale (see ``resolve_active_org_for_user``).
    """
    return resolve_active_org_for_user(user_id)


def get_user_org_strict(user_id: str) -> dict[str, Any] | None:
    """Resolve the user's org while propagating membership and legacy-read failures."""
    return resolve_active_org_for_user(user_id, raise_on_error=True)


def resolve_active_org_for_user(
    user_id: str,
    *,
    requested_org_id: str | None = None,
    verified_email: str = "",
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Resolve an active org and apply the requested storage-failure policy."""
    try:
        return _resolve_active_org_for_user(
            user_id,
            requested_org_id=requested_org_id,
            verified_email=verified_email,
            raise_on_error=raise_on_error,
        )
    except OrganizationMembershipLookupError:
        if raise_on_error:
            raise
        logger.warning("Organization lookup unavailable for user=%s", user_id, exc_info=True)
        return None
    except Exception as exc:
        if raise_on_error:
            raise OrganizationMembershipLookupError("Organization membership lookup failed") from exc
        logger.warning("Organization lookup unavailable for user=%s", user_id, exc_info=True)
        return None


def _resolve_active_org_for_user(
    user_id: str,
    *,
    requested_org_id: str | None = None,
    verified_email: str = "",
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Resolve the active org for *user_id* from membership data.

    Membership on org documents is authoritative. Legacy ``users.org_id`` is
    used only after a successful empty membership query, for legacy orgs with
    no member list, until #1300's telemetry gate permits removal. A failed
    query propagates when strict, otherwise returns None without fallback.

    When *verified_email* is supplied (extracted from a cryptographically-
    verified bearer JWT) and no membership is found by user_id, the function
    attempts to heal the membership by adding *user_id* to an existing org
    whose member list already contains *verified_email*.  This recovers
    sessions where a CIAM identity provider issued a new ``oid`` for the same
    user (e.g. LocalAccount → MicrosoftAccount federation).
    """
    # Read user directly to avoid a circular import with users.py.
    from treesight.storage.cosmos import read_item

    requested = (requested_org_id or "").strip()
    try:
        orgs = list_orgs_for_user_strict(user_id)
    except Exception:
        if raise_on_error:
            raise
        logger.warning("Failed to list org memberships for user=%s", user_id, exc_info=True)
        return None
    if orgs:
        selected = _select_membership_org(user_id, orgs, requested, read_item, raise_on_error=raise_on_error)
        if not selected:
            return None
        org_id = str(selected.get("org_id", "")).strip()
        if not org_id:
            return None
        org = get_org(org_id)
        if not org:
            return None
        members = org.get("members")
        if not isinstance(members, list) or not any(
            isinstance(member, dict) and member.get("user_id") == user_id for member in members
        ):
            return None
        if org and not requested:
            # Self-heal the legacy ``users.org_id`` pointer only for the
            # default (non-requested) resolution, and only when it actually
            # changed.  This avoids a Cosmos write on every authenticated read
            # and stops a transient per-request org selector from becoming the
            # durable default (multi-tab stickiness).
            _repair_user_org_if_changed(
                user_id,
                org_id,
                str(selected.get("org_role", "member")),
                read_item,
                raise_on_error=raise_on_error,
            )
        return org

    # No membership found by user_id.  Try email-based healing when a verified
    # email is available (bearer JWT only — never from anonymous/user-supplied
    # input) and no specific org was requested (healing should only apply to
    # the default resolution path).
    if verified_email and not requested:
        healed = _heal_membership_from_verified_email(
            user_id,
            verified_email,
            raise_on_error=raise_on_error,
        )
        if healed:
            return healed

    return _resolve_legacy_user_org(user_id, requested, read_item, raise_on_error=raise_on_error)


def _repair_user_org_if_changed(
    user_id: str,
    org_id: str,
    role: str,
    read_item: ReadItemFn,
    *,
    raise_on_error: bool = False,
) -> None:
    """Backfill ``users.org_id`` only when it differs from the resolved org.

    Keeps the auth-boundary resolution read-only in steady state; the write
    fires only when the stored pointer is missing or stale.
    """
    try:
        user = read_item("users", user_id, user_id) or {}
    except Exception:
        if raise_on_error:
            raise
        logger.warning("Failed to read user org pointer for user=%s", user_id, exc_info=True)
        return
    if str(user.get("org_id", "")).strip() == org_id and str(user.get("org_role", "")) == role:
        return
    _set_user_org(user_id, org_id, role)


def _heal_membership_from_verified_email(
    user_id: str,
    verified_email: str,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Add *user_id* to an existing org when a member with *verified_email* exists.

    This handles the case where a user's CIAM identity subject (``oid``) changes
    between sign-ins — e.g. after a LocalAccount → federated MicrosoftAccount
    merge — causing their *user_id* (``tid:oid``) to differ from the one stored
    in the org's members array.  The fix adds the new *user_id* to that org as
    an additional member with the same role as the original member so both
    identities are valid going forward.

    Safety: *verified_email* must originate from a cryptographically-verified
    bearer JWT claim.  It must never be set from user-supplied request input.
    """
    if not user_id or not verified_email or "@" not in verified_email:
        return None

    from treesight.storage.cosmos import query_items

    email_lower = verified_email.strip().lower()

    # Member emails are stored as-written (create_org/add_member do not
    # normalize casing), so matching must be done via LOWER() rather than
    # ARRAY_CONTAINS's case-sensitive equality — otherwise healing silently
    # fails whenever stored casing differs from the verified JWT email.
    try:
        results = query_items(
            "orgs",
            "SELECT c.org_id, c.name, c.created_at, c.members"
            ", c._revoked_member_ids"
            " FROM c WHERE c.doc_type = 'org'"
            " AND EXISTS(SELECT VALUE m FROM m IN c.members WHERE LOWER(m.email) = @email)",
            parameters=[{"name": "@email", "value": email_lower}],
        )
    except Exception as exc:
        raise OrganizationMembershipLookupError("Verified-email organization lookup failed") from exc

    if not results:
        return None

    eligible_sources = _eligible_verified_email_sources(results, email_lower)
    if len(eligible_sources) != 1:
        if len(eligible_sources) > 1:
            logger.warning("Verified-email org recovery is ambiguous for user=%s", user_id)
        return None

    # Sort deterministically: oldest org first (same tie-breaking as _select_membership_org).
    candidates = sorted(
        results,
        key=lambda o: (str(o.get("created_at", "")), str(o.get("org_id", ""))),
    )

    for candidate in candidates:
        handled, org = _heal_membership_candidate(
            candidate,
            user_id,
            verified_email,
            email_lower,
        )
        if handled:
            return org

    return None


def _eligible_verified_email_sources(
    orgs: list[dict[str, Any]],
    email_lower: str,
) -> set[tuple[str, str]]:
    sources: set[tuple[str, str]] = set()
    for org in orgs:
        org_id = str(org.get("org_id", "")).strip()
        members = org.get("members", [])
        if not org_id or not isinstance(members, list):
            continue
        for member in members:
            if not isinstance(member, dict) or member.get("_email_recovery_disabled", False):
                continue
            member_id = member.get("user_id")
            member_email = member.get("email")
            if (
                isinstance(member_id, str)
                and isinstance(member_email, str)
                and member_email.strip().lower() == email_lower
            ):
                sources.add((org_id, member_id))
    return sources


def _heal_membership_candidate(
    candidate: dict[str, Any],
    user_id: str,
    verified_email: str,
    email_lower: str,
) -> tuple[bool, dict[str, Any] | None]:
    """Try to heal one verified-email candidate; report whether it was decisive."""
    org_id = str(candidate.get("org_id", "")).strip()
    if not org_id:
        return False, None
    joined_at = datetime.now(UTC).isoformat()

    def heal(org: dict[str, Any]) -> dict[str, Any] | None:
        members = org.get("members", [])
        if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
            return None
        revoked_hashes = org.get("_revoked_member_hashes", [])
        if not isinstance(revoked_hashes, list) or _revoked_member_hash(org_id, user_id) in revoked_hashes:
            return None

        existing_uid_member = next((member for member in members if member.get("user_id") == user_id), None)
        if existing_uid_member is not None:
            return None

        source_member = next(
            (
                member
                for member in members
                if not member.get("_email_recovery_disabled", False)
                and isinstance(member.get("email"), str)
                and member["email"].strip().lower() == email_lower
            ),
            None,
        )
        if source_member is None:
            return None

        role = str(source_member.get("role", "member"))
        return {
            **org,
            "members": [
                *members,
                {
                    "user_id": user_id,
                    "email": verified_email,
                    "role": role,
                    "joined_at": joined_at,
                    "_email_recovered": True,
                },
            ],
        }

    org = update_org_with_etag(org_id, heal)
    if org is None:
        return False, None
    member = next((entry for entry in org.get("members", []) if entry.get("user_id") == user_id), None)
    if not isinstance(member, dict) or str(member.get("email", "")).strip().lower() != email_lower:
        return False, None
    logger.info("Membership healed via verified email org=%s user=%s role=%s", org_id, user_id, member.get("role"))
    return True, org


def _select_membership_org(
    user_id: str,
    orgs: list[dict[str, Any]],
    requested_org_id: str,
    read_item: ReadItemFn,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    if requested_org_id:
        selected = next((o for o in orgs if o.get("org_id") == requested_org_id), None)
        if selected is None:
            return None
        return selected

    try:
        user = read_item("users", user_id, user_id) or {}
    except Exception:
        if raise_on_error:
            raise
        logger.warning("Failed to read legacy org preference for user=%s", user_id, exc_info=True)
        return None
    preferred_org_id = str(user.get("org_id", "")).strip()
    if preferred_org_id:
        selected = next((o for o in orgs if o.get("org_id") == preferred_org_id), None)
        if selected is not None:
            return selected

    # ``created_at`` is written via datetime.isoformat() in create_org, so
    # lexical ordering matches chronological ordering for deterministic picks.
    return sorted(
        orgs,
        key=lambda o: (str(o.get("created_at", "")), str(o.get("org_id", ""))),
    )[0]


def _resolve_legacy_user_org(
    user_id: str,
    requested_org_id: str,
    read_item: ReadItemFn,
    *,
    raise_on_error: bool = False,
) -> dict[str, Any] | None:
    """Compatibility fallback for legacy users documents that only have org_id."""
    try:
        user = read_item("users", user_id, user_id) or {}
    except Exception:
        logger.warning("Failed to read legacy org for user=%s", user_id, exc_info=True)
        if raise_on_error:
            raise
        return None
    legacy_org_id = str(user.get("org_id", "")).strip()
    if not legacy_org_id:
        return None
    if requested_org_id and requested_org_id != legacy_org_id:
        return None
    org = get_org(legacy_org_id)
    # A populated member list overrides stale pointers left by best-effort
    # removal cleanup. Empty/missing lists retain #1300 legacy compatibility.
    if org is not None:
        members = org.get("members", [])
        if not isinstance(members, list) or any(not isinstance(m, dict) for m in members):
            return None
        if members and not any(m.get("user_id") == user_id for m in members):
            return None
        logger.warning(
            "LEGACY_COMPAT_HIT legacy_user_org_resolved user_id=%s org_id=%s"
            " — user document lacks org-membership record; resolved via bare org_id field."
            " Track removal at https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1300",
            user_id,
            legacy_org_id,
        )
    return org


# ── Member management ────────────────────────────────────────


def add_member(
    org_id: str,
    user_id: str,
    *,
    email: str = "",
    role: str = "member",
) -> dict[str, Any]:
    """Add a member to an org."""
    joined_at = datetime.now(UTC).isoformat()

    def add(org: dict[str, Any]) -> dict[str, Any]:
        members = org.get("members", [])
        if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
            raise ValueError("Organization member list is malformed")
        revoked_hashes = org.get("_revoked_member_hashes", [])
        if not isinstance(revoked_hashes, list):
            raise ValueError("Organization member revocations are malformed")
        if any(member.get("user_id") == user_id for member in members):
            raise ValueError(f"User {user_id} is already a member")
        new_member = {
            "user_id": user_id,
            "email": email,
            "role": role,
            "joined_at": joined_at,
        }
        return {
            **org,
            "members": [*members, new_member],
            "_revoked_member_hashes": [
                value for value in revoked_hashes if value != _revoked_member_hash(org_id, user_id)
            ],
        }

    org = update_org_with_etag(org_id, add)
    if org is None:
        raise ValueError(f"Org {org_id} not found")
    _set_user_org(user_id, org_id, role)
    return org


def remove_member(org_id: str, user_id: str) -> dict[str, Any]:
    """Remove a member from an org.  Cannot remove the last owner."""
    org = update_org_with_etag(org_id, lambda latest: _remove_member_transform(latest, org_id, user_id))
    if org is None:
        raise ValueError(f"Org {org_id} not found")
    _clear_user_org(user_id)
    return org


def _remove_member_transform(org: dict[str, Any], org_id: str, user_id: str) -> dict[str, Any]:
    members = org.get("members", [])
    if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
        raise ValueError("Organization member list is malformed")
    revoked_hashes = org.get("_revoked_member_hashes", [])
    if not isinstance(revoked_hashes, list):
        raise ValueError("Organization member revocations are malformed")
    target = next((member for member in members if member.get("user_id") == user_id), None)
    if target is None:
        raise ValueError(f"User {user_id} is not a member")

    remaining = _remaining_members_after_removal(members, user_id, target)
    if not any(member.get("role") == "owner" for member in remaining):
        raise ValueError("Cannot remove the last owner — transfer ownership first")
    removal_closure = member_removal_closure(members, user_id)
    removal_hashes = [_revoked_member_hash(org_id, identity) for identity in removal_closure]
    revoked_hashes = list(dict.fromkeys([*revoked_hashes, *removal_hashes]))
    return {**org, "members": remaining, "_revoked_member_hashes": revoked_hashes}


def _remaining_members_after_removal(
    members: list[dict[str, Any]],
    user_id: str,
    target: dict[str, Any],
) -> list[dict[str, Any]]:
    removal_closure = member_removal_closure(members, user_id)
    target_email = str(target.get("email", "")).strip().lower()
    remaining: list[dict[str, Any]] = []
    for member in members:
        if member.get("user_id") in removal_closure:
            continue
        member_email = str(member.get("email", "")).strip().lower()
        same_email = bool(target_email) and member_email == target_email
        if same_email and member.get("_email_recovered", False):
            continue
        if same_email:
            remaining.append({**member, "_email_recovery_disabled": True})
        else:
            remaining.append(member)
    return remaining


def member_removal_closure(members: list[dict[str, Any]], user_id: str) -> set[str]:
    """Return the identity IDs removed with a member, including recovered aliases."""
    target = next((member for member in members if member.get("user_id") == user_id), None)
    if target is None:
        return set()
    target_email = str(target.get("email", "")).strip().lower()
    closure = {user_id}
    if target_email:
        for member in members:
            member_id = member.get("user_id")
            if (
                isinstance(member_id, str)
                and member.get("_email_recovered", False)
                and str(member.get("email", "")).strip().lower() == target_email
            ):
                closure.add(member_id)
    return closure


def _revoked_member_hash(org_id: str, user_id: str) -> str:
    """Return an org-scoped non-plaintext marker for a removed identity."""
    return hashlib.sha256(f"treesight:revoked-member:{org_id}:{user_id}".encode()).hexdigest()


def change_member_role(org_id: str, user_id: str, new_role: str) -> dict[str, Any]:
    """Change a member's role.  Blocked if demoting the last owner."""
    if new_role not in ("owner", "member"):
        raise ValueError(f"Invalid role: {new_role}")

    def update_role(org: dict[str, Any]) -> dict[str, Any]:
        members = org.get("members", [])
        if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
            raise ValueError("Organization member list is malformed")
        target = next((member for member in members if member.get("user_id") == user_id), None)
        if target is None:
            raise ValueError(f"User {user_id} is not a member")

        if target.get("role") == "owner" and new_role == "member":
            owners = [member for member in members if member.get("role") == "owner"]
            if len(owners) <= 1:
                raise ValueError("Cannot demote the last owner — promote someone else first")

        updated_members = [
            {**member, "role": new_role} if member.get("user_id") == user_id else member for member in members
        ]
        return {**org, "members": updated_members}

    org = update_org_with_etag(org_id, update_role)
    if org is None:
        raise ValueError(f"Org {org_id} not found")
    _set_user_org(user_id, org_id, new_role)
    return org


def list_members(org_id: str) -> list[dict[str, Any]]:
    """Return the member list for an org."""
    org = get_org(org_id)
    if not org:
        return []
    return org.get("members", [])


# ── Invites ──────────────────────────────────────────────────


def create_invite(org_id: str, email: str, *, invited_by: str) -> dict[str, Any]:
    """Create a pending invite.  Idempotent — overwrites existing invite for same email."""
    from treesight.storage.cosmos import upsert_item

    now = datetime.now(UTC)
    invite_id = f"invite:{org_id}:{email.lower().strip()}"
    token = create_invite_token(org_id, email.lower().strip())

    doc: dict[str, Any] = {
        "id": invite_id,
        "org_id": org_id,
        "doc_type": "invite",
        "email": email.lower().strip(),
        "token": token,
        "status": "pending",
        "invited_by": invited_by,
        "invited_at": now.isoformat(),
        "expires_at": (now + timedelta(days=INVITE_TTL_DAYS)).isoformat(),
        "email_sent_at": None,
        "email_resent_count": 0,
        "accepted_at": None,
        "accepted_by": None,
    }

    upsert_item("orgs", doc)
    logger.info("Invite created org=%s email=%s", org_id, email)
    return doc


def check_pending_invite(email: str) -> dict[str, Any] | None:
    """Find a non-expired invite for *email*."""
    from treesight.storage.cosmos import query_items

    now = datetime.now(UTC).isoformat()
    results = query_items(
        "orgs",
        "SELECT * FROM c WHERE c.doc_type = 'invite' AND LOWER(c.email) = LOWER(@email) AND c.expires_at > @now",
        parameters=[
            {"name": "@email", "value": email.lower().strip()},
            {"name": "@now", "value": now},
        ],
    )
    return results[0] if results else None


def accept_invite(invite: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Accept a pending invite — add user to org and delete the invite."""
    from treesight.storage.cosmos import delete_item

    org = add_member(
        invite["org_id"],
        user_id,
        email=invite["email"],
        role="member",
    )

    delete_item("orgs", invite["id"], invite["org_id"])
    logger.info(
        "Invite accepted org=%s user=%s email=%s",
        invite["org_id"],
        user_id,
        invite["email"],
    )
    return org


def accept_invite_by_token(token: str, user_id: str) -> dict[str, Any]:
    """Accept an invite using a signed token.

    Token must be valid (not expired, correct signature).
    The authenticated user's email must match the invite email (prevents a
    forwarded link from being accepted by an unintended recipient).
    Returns the updated org document.
    Raises ValueError if token is invalid, invite not found, or email mismatch.
    """
    from treesight.storage.cosmos import query_items, read_item, upsert_item

    payload = validate_invite_token(token)
    if not payload:
        raise ValueError("Invalid or expired invite token")

    org_id = payload.get("org_id")
    email = payload.get("email")

    if not org_id or not email:
        raise ValueError("Malformed invite token — missing org_id or email")

    # Verify the token was issued for this user's email address.
    # Fetch directly from storage to avoid a circular import with users.py.
    user_doc = read_item("users", user_id, user_id)
    if not user_doc:
        raise ValueError("Authenticated user not found")
    user_email = user_doc.get("email", "").lower().strip()
    if user_email != email.lower().strip():
        raise ValueError("This invite was not issued to your email address")

    # Find the invite document
    now = datetime.now(UTC).isoformat()
    results = query_items(
        "orgs",
        "SELECT * FROM c WHERE c.org_id = @org_id AND c.doc_type = 'invite' AND LOWER(c.email) = LOWER(@email)",
        parameters=[
            {"name": "@org_id", "value": org_id},
            {"name": "@email", "value": email.lower().strip()},
        ],
    )

    if not results:
        raise ValueError(f"Invite not found for org={org_id}, email={email}")

    invite = results[0]

    # Verify this is the current token — rejects replays of superseded/re-issued tokens.
    if invite.get("token") != token:
        raise ValueError("Invite token has been superseded — please request a new invitation")

    # Check status
    if invite.get("status") == "revoked":
        raise ValueError("This invite has been revoked")
    if invite.get("status") == "accepted":
        raise ValueError("This invite has already been accepted")

    # Add user to org
    org = add_member(
        org_id,
        user_id,
        email=email,
        role="member",
    )

    # Mark invite as accepted and update it (instead of deleting, for audit trail)
    invite["status"] = "accepted"
    invite["accepted_at"] = now
    invite["accepted_by"] = user_id
    upsert_item("orgs", invite)

    logger.info(
        "Invite accepted org=%s user=%s email=%s",
        org_id,
        user_id,
        email,
    )
    return org


def revoke_invite(org_id: str, invite_email: str) -> dict[str, Any]:
    """Revoke a pending invite by org and email."""
    from treesight.storage.cosmos import query_items, upsert_item

    results = query_items(
        "orgs",
        "SELECT * FROM c WHERE c.org_id = @org_id AND c.doc_type = 'invite' AND LOWER(c.email) = LOWER(@email)",
        parameters=[
            {"name": "@org_id", "value": org_id},
            {"name": "@email", "value": invite_email.lower().strip()},
        ],
    )

    if not results:
        raise ValueError(f"Invite not found for org={org_id}, email={invite_email}")

    invite = results[0]
    invite["status"] = "revoked"
    invite["revoked_at"] = datetime.now(UTC).isoformat()
    upsert_item("orgs", invite)

    logger.info("Invite revoked org=%s email=%s", org_id, invite_email)
    return invite


def list_pending_invites(org_id: str) -> list[dict[str, Any]]:
    """List all pending invites for an org."""
    from treesight.storage.cosmos import query_items

    results = query_items(
        "orgs",
        "SELECT * FROM c WHERE c.org_id = @org_id"
        " AND c.doc_type = 'invite'"
        " AND c.status = 'pending'"
        " ORDER BY c.invited_at DESC",
        parameters=[{"name": "@org_id", "value": org_id}],
    )
    return results


def list_orgs_for_user(user_id: str) -> list[dict[str, Any]]:
    """List all orgs a user is a member of, with role information.

    NOTE: Cosmos DB SQL subquery projections return arrays, not scalars.
    We include the full ``members`` array and extract the role in Python
    to guarantee ``org_role`` is a string (not ``["owner"]``).
    """
    try:
        return _query_user_orgs(user_id)
    except Exception:
        logger.warning("Failed to query orgs for user=%s", user_id, exc_info=True)
        return []


def list_orgs_for_user_strict(user_id: str) -> list[dict[str, Any]]:
    """Fail-closed variant of :func:`list_orgs_for_user`.

    Unlike the public helper, this function propagates any storage error
    instead of returning an empty list.  Use this when a false-empty result
    could silently skip org cleanup (e.g. account erasure).

    Raises:
        OrganizationMembershipLookupError: the membership query failed.
    """
    return _query_user_orgs(user_id, strict=True)


def _query_user_orgs(user_id: str, *, strict: bool = False) -> list[dict[str, Any]]:
    """Execute the org-membership query and return normalised rows.

    Shared by :func:`list_orgs_for_user` and :func:`list_orgs_for_user_strict`.
    Strict mode wraps query failures; row-normalisation errors remain unwrapped.
    """
    from treesight.storage.cosmos import query_items

    try:
        results = query_items(
            "orgs",
            "SELECT c.org_id, c.name, c.created_at, c.members"
            " FROM c WHERE c.doc_type = 'org'"
            ' AND ARRAY_CONTAINS(c.members, {"user_id": @user_id}, true)',
            # Note: Cosmos SQL requires quoted property names in object literals.
            parameters=[{"name": "@user_id", "value": user_id}],
        )
    except Exception as exc:
        if strict:
            raise OrganizationMembershipLookupError("Organization membership lookup failed") from exc
        raise
    # Extract role from members list; avoids the Cosmos subquery array-projection issue.
    # Copy each row before mutating so we don't disturb Cosmos SDK objects (or mock stores).
    output = []
    for result in results:
        row = {k: v for k, v in result.items() if k != "members"}
        members = result.get("members", [])
        member = next((m for m in members if m["user_id"] == user_id), None)
        row["org_role"] = member["role"] if member else None
        output.append(row)
    return output


def revoke_pending_invites_for_user(user_email: str) -> int:
    """Revoke all pending invites sent to *user_email* across all orgs.

    Returns the count of invites revoked.  Raises on storage failure so the
    caller (account erasure) can detect incomplete cleanup.
    """
    from treesight.storage.cosmos import query_items, upsert_item

    now = datetime.now(UTC).isoformat()
    pending = list(
        query_items(
            "orgs",
            "SELECT * FROM c WHERE c.doc_type = 'invite' AND LOWER(c.email) = LOWER(@email) AND c.status = 'pending'",
            parameters=[{"name": "@email", "value": user_email.lower().strip()}],
        )
    )
    for invite in pending:
        revoked_invite = {
            **invite,
            "status": "revoked",
            "revoked_at": now,
        }
        upsert_item("orgs", revoked_invite)
        logger.info("Invite revoked on erasure org=%s email=%s", invite.get("org_id"), user_email)
    return len(pending)


# ── Helpers ──────────────────────────────────────────────────


def _set_user_org(user_id: str, org_id: str, role: str) -> None:
    """Update the user document with org association."""
    from treesight.storage.cosmos import cosmos_available, read_item, upsert_item

    if not cosmos_available():
        return
    try:
        existing = read_item("users", user_id, user_id) or {}
        # setdefault ensures the partition-key field (/user_id) and id are
        # present even on legacy documents that pre-date field normalisation.
        # Without this, upsert_item raises because Cosmos cannot extract the
        # partition key from a doc that only has 'id' but not 'user_id'.
        existing.setdefault("id", user_id)
        existing.setdefault("user_id", user_id)
        existing["org_id"] = org_id
        existing["org_role"] = role

        latest = read_item("users", user_id, user_id)
        if isinstance(latest, dict):
            latest_quota_raw = latest.get("quota")
            if isinstance(latest_quota_raw, dict):
                logger.warning(
                    "LEGACY_COMPAT_HIT per_user_quota_preserved user_id=%s op=set_org"
                    " — legacy per-user quota field is still present on this document."
                    " Track removal at"
                    " https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1298",
                    user_id,
                )
                latest_quota: dict = latest_quota_raw
                existing_quota_raw = existing.get("quota")
                existing_quota: dict = existing_quota_raw if isinstance(existing_quota_raw, dict) else {}
                merged_quota = dict(latest_quota)
                merged_quota.update(existing_quota)
                merged_quota["used"] = max(int(latest_quota.get("used", 0)), int(existing_quota.get("used", 0)))
                latest_runs = latest_quota.get("runs", [])
                existing_runs = existing_quota.get("runs", [])
                if isinstance(latest_runs, list) and isinstance(existing_runs, list):
                    merged_quota["runs"] = latest_runs if len(latest_runs) >= len(existing_runs) else existing_runs
                existing["quota"] = merged_quota

        upsert_item("users", existing)
    except Exception:
        logger.warning("Failed to set org on user=%s", user_id, exc_info=True)


def _clear_user_org(user_id: str) -> None:
    """Remove org association from user document."""
    from treesight.storage.cosmos import cosmos_available, read_item, upsert_item

    if not cosmos_available():
        return
    try:
        existing = read_item("users", user_id, user_id)
        if existing:
            existing.pop("org_id", None)
            existing.pop("org_role", None)

            latest = read_item("users", user_id, user_id)
            if isinstance(latest, dict):
                latest_quota_raw = latest.get("quota")
                if isinstance(latest_quota_raw, dict):
                    logger.warning(
                        "LEGACY_COMPAT_HIT per_user_quota_preserved user_id=%s op=clear_org"
                        " — legacy per-user quota field is still present on this document."
                        " Track removal at"
                        " https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1298",
                        user_id,
                    )
                    latest_quota: dict = latest_quota_raw
                    existing_quota_raw = existing.get("quota") if isinstance(existing.get("quota"), dict) else {}
                    existing_quota: dict = existing_quota_raw if isinstance(existing_quota_raw, dict) else {}
                    merged_quota = dict(latest_quota)
                    merged_quota.update(existing_quota)
                    merged_quota["used"] = max(int(latest_quota.get("used", 0)), int(existing_quota.get("used", 0)))
                    latest_runs = latest_quota.get("runs", [])
                    existing_runs = existing_quota.get("runs", [])
                    if isinstance(latest_runs, list) and isinstance(existing_runs, list):
                        merged_quota["runs"] = latest_runs if len(latest_runs) >= len(existing_runs) else existing_runs
                    existing["quota"] = merged_quota

            upsert_item("users", existing)
    except Exception:
        logger.warning("Failed to clear org on user=%s", user_id, exc_info=True)
