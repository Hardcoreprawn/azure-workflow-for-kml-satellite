"""User profile persistence and operator lookup.

User records live in the Cosmos ``users`` container (partition key ``/user_id``).
A user document looks like::

    {
        "id": "<swa_user_id>",
        "user_id": "<swa_user_id>",
        "email": "j.brewster@outlook.com",
        "display_name": "James Brewster",
        "identity_provider": "aad",
        "billing_allowed": true,
        "first_seen": "2026-04-13T18:00:00+00:00",
        "last_seen": "2026-04-13T19:30:00+00:00",
        "quota": { ... }       # legacy per-user counter (retired; read-compat only)
    }

The ``billing_allowed`` flag replaces the static env-var allow-list;
operators can set it at runtime via ``POST /api/ops/users/{id}/role``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


class UserStoreUnavailableError(RuntimeError):
    """Raised when the user profile store cannot distinguish absence from failure."""


def _preserve_quota_fields(doc: dict[str, Any], latest: dict[str, Any] | None) -> None:
    """Merge quota fields from latest persisted user doc into *doc*.

    This prevents unrelated profile writes from resetting concurrently updated
    quota counters.
    """
    if not isinstance(latest, dict):
        return
    latest_quota_raw = latest.get("quota")
    if not isinstance(latest_quota_raw, dict):
        return
    latest_quota: dict[str, Any] = latest_quota_raw

    current_quota_raw = doc.get("quota")
    current_quota: dict[str, Any] = current_quota_raw if isinstance(current_quota_raw, dict) else {}
    # Instrumentation: log when a legacy per-user quota field is actually preserved.
    # Fires only when the persisted document carries a non-empty quota dict, meaning
    # at least one counter has been written under the old per-user accounting scheme.
    # Safe to remove this shim once logs show zero hits in production.
    # Track removal at https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1298
    if latest_quota:
        logger.warning(
            "LEGACY_COMPAT_HIT per_user_quota_preserved user_id=%s"
            " — legacy per-user quota field is still present on this document."
            " Quota accounting was retired in favour of org-level counters (D3)."
            " Track removal at"
            " https://github.com/Hardcoreprawn/azure-workflow-for-kml-satellite/issues/1298",
            doc.get("user_id") or doc.get("id", "<unknown>"),
        )
    merged_quota = dict(latest_quota)
    merged_quota.update(current_quota)
    merged_quota["used"] = max(int(latest_quota.get("used", 0)), int(current_quota.get("used", 0)))

    latest_runs = latest_quota.get("runs", [])
    current_runs = current_quota.get("runs", [])
    if (
        ("runs" in latest_quota or "runs" in current_quota)
        and isinstance(latest_runs, list)
        and isinstance(current_runs, list)
    ):
        merged_quota["runs"] = latest_runs if len(latest_runs) >= len(current_runs) else current_runs

    doc["quota"] = merged_quota


def record_user_sign_in(
    user_id: str,
    *,
    email: str = "",
    display_name: str = "",
    identity_provider: str = "",
) -> None:
    """Upsert a lightweight profile record on every sign-in.

    Merges into existing document so quota and subscription data
    are never overwritten.
    """
    if not user_id or user_id == "anonymous":
        return

    from treesight.storage.cosmos import cosmos_available, read_item, upsert_item

    if not cosmos_available():
        raise RuntimeError("Cosmos DB is not available")

    existing = read_item("users", user_id, user_id) or {}
    now = datetime.now(UTC).isoformat()

    existing.setdefault("id", user_id)
    existing.setdefault("user_id", user_id)
    existing.setdefault("first_seen", now)
    existing.setdefault("created_at", now)
    existing["last_seen"] = now

    if email:
        existing["email"] = email
    if display_name:
        existing["display_name"] = display_name
    if identity_provider:
        existing["identity_provider"] = identity_provider

    from treesight.models.records import UserRecord

    UserRecord.model_validate(existing)
    latest = read_item("users", user_id, user_id)
    _preserve_quota_fields(existing, latest)
    upsert_item("users", existing)


def get_user(user_id: str) -> dict[str, Any] | None:
    """Return the user document from Cosmos, or None."""
    from treesight.storage.cosmos import cosmos_available, read_item

    if not cosmos_available():
        return None
    try:
        return read_item("users", user_id, user_id)
    except Exception:
        logger.warning("Failed to read user=%s", user_id, exc_info=True)
        return None


def get_user_strict(user_id: str) -> dict[str, Any] | None:
    """Read a user profile, raising when Cosmos is unavailable or the read fails."""
    from treesight.storage.cosmos import cosmos_available, read_item

    if not cosmos_available():
        raise UserStoreUnavailableError("User profile store unavailable")
    try:
        return read_item("users", user_id, user_id)
    except Exception as exc:
        raise UserStoreUnavailableError("User profile store unavailable") from exc


def is_billing_allowed(user_id: str) -> bool:
    """Check the Cosmos user record for operator / billing-allowed status."""
    doc = get_user(user_id)
    return bool(doc and doc.get("billing_allowed"))


def set_user_role(
    user_id: str,
    *,
    billing_allowed: bool | None = None,
    tier: str | None = None,
) -> dict[str, Any]:
    """Set operator flags on a user record. Returns the updated document."""
    from treesight.storage.cosmos import cosmos_available, read_item, upsert_item

    if not cosmos_available():
        raise RuntimeError("Cosmos DB is not available")

    existing: dict[str, Any] = read_item("users", user_id, user_id) or {
        "id": user_id,
        "user_id": user_id,
        "first_seen": datetime.now(UTC).isoformat(),
    }

    existing["last_modified"] = datetime.now(UTC).isoformat()

    if billing_allowed is not None:
        existing["billing_allowed"] = billing_allowed

    if tier is not None:
        from treesight.security.billing import normalize_tier, save_subscription

        normalized = normalize_tier(tier)
        save_subscription(user_id, {"tier": normalized, "status": "active"})
        existing["assigned_tier"] = normalized

    from treesight.models.records import UserRecord

    UserRecord.model_validate(existing)
    latest = read_item("users", user_id, user_id)
    _preserve_quota_fields(existing, latest)
    upsert_item("users", existing)
    return existing


def lookup_user_by_email(email: str) -> dict[str, Any] | None:
    """Find a user by email address (case-insensitive)."""
    from treesight.storage.cosmos import cosmos_available, query_items

    if not cosmos_available() or not email:
        return None

    try:
        results = query_items(
            "users",
            "SELECT * FROM c WHERE LOWER(c.email) = LOWER(@email)",
            parameters=[{"name": "@email", "value": email.strip()}],
        )
        return results[0] if results else None
    except Exception:
        logger.warning("Email lookup failed for email=%s", email, exc_info=True)
        return None


def list_users(*, limit: int = 50) -> list[dict[str, Any]]:
    """Return recent users ordered by last_seen."""
    from treesight.storage.cosmos import cosmos_available, query_items

    if not cosmos_available():
        return []

    try:
        return query_items(
            "users",
            "SELECT c.id, c.user_id, c.email, c.display_name,"
            " c.identity_provider, c.billing_allowed, c.assigned_tier,"
            " c.first_seen, c.last_seen"
            " FROM c ORDER BY c.last_seen DESC OFFSET 0 LIMIT @limit",
            parameters=[{"name": "@limit", "value": min(limit, 200)}],
        )
    except Exception:
        logger.warning("User list query failed", exc_info=True)
        return []


def update_user_profile(user_id: str, *, display_name: str) -> dict[str, Any]:
    """Update a user's profile (e.g., display name).

    Raises ValueError if user not found or display_name invalid.
    """
    from treesight.storage.cosmos import cosmos_available, read_item, upsert_item

    if not cosmos_available():
        raise RuntimeError("Cosmos DB is not available")

    if not display_name or not display_name.strip():
        raise ValueError("display_name must not be empty")

    if len(display_name) > 200:
        raise ValueError("display_name must be ≤200 characters")

    existing = read_item("users", user_id, user_id)
    if not existing:
        raise ValueError(f"User {user_id} not found")

    from treesight.models.records import UserRecord

    existing["display_name"] = display_name.strip()
    existing["last_modified"] = datetime.now(UTC).isoformat()

    UserRecord.model_validate(existing)
    latest = read_item("users", user_id, user_id)
    _preserve_quota_fields(existing, latest)
    upsert_item("users", existing)
    logger.info("Profile updated user=%s", user_id)
    return existing


def delete_user(user_id: str, *, transfer_to_user_id: str | None = None) -> None:
    """Delete a user account with cascade cleanup (GDPR erasure).

    Execution order:
    1. Fail-closed org membership lookup — any storage error aborts erasure.
    2. Org ownership transfer / membership removal.
    3. Revoke all pending invites sent to this user's email.
    4. Cancel active subscription (marks it cancelled; billing records retained
       for legal/tax purposes).
    5. Delete all personal run records.  Any item failure is collected; if any
       deletion failed, the user document is NOT removed so erasure is retryable.
    6. Delete the user identity document — the very last step.

    Raises:
        ValueError: sole owner without a transfer target, or transfer target not
            a member of the org.
        RuntimeError: Cosmos DB unavailable, or any cleanup step failed that
            prevents a complete erasure (user doc is preserved for retry).
    """
    from treesight.security.orgs import (
        change_member_role,
        list_orgs_for_user_strict,
        remove_member,
        revoke_pending_invites_for_user,
    )
    from treesight.storage.cosmos import cosmos_available, delete_item, query_items

    if not cosmos_available():
        raise RuntimeError("Cosmos DB is not available")

    # Read the identity anchor before any organization mutation. Storage errors
    # must abort erasure so the caller can retry safely.
    user_doc = _get_user_for_erasure(user_id)

    # 1. Fail-closed org lookup — propagate any storage error.
    user_orgs = list_orgs_for_user_strict(user_id)

    # Validate every ownership transfer before mutating any organization.
    orgs_to_transfer = _validate_org_transfers(user_orgs, user_id, transfer_to_user_id)
    transfer_target = transfer_to_user_id or ""
    if orgs_to_transfer and not transfer_target:
        raise RuntimeError("Ownership transfer target missing after erasure preflight")

    # 2. Org ownership transfer / membership removal.
    for user_org in user_orgs:
        org_id = user_org.get("org_id")
        if not isinstance(org_id, str) or not org_id:
            continue
        if org_id in orgs_to_transfer:
            from treesight.security.orgs import change_member_role

            change_member_role(org_id, transfer_target, "owner")
            logger.info("Ownership transferred org=%s from=%s to=%s", org_id, user_id, transfer_to_user_id)
        remove_member(org_id, user_id)

    # 3. Revoke pending invites for this user's email.
    user_email = user_doc.get("email", "") if user_doc else ""
    if user_email:
        revoked = revoke_pending_invites_for_user(user_email)
        if revoked:
            logger.info("Revoked %d pending invite(s) on erasure user=%s", revoked, user_id)

    # 4. Cancel active subscription (preserve record for billing/legal retention).
    _cancel_subscription_on_erasure(user_id)

    # 5. Delete run records; collect any item-level failures.
    failed_runs = _delete_user_runs(user_id, query_items, delete_item)
    if failed_runs:
        raise RuntimeError(
            f"Erasure incomplete for user={user_id}: "
            f"{len(failed_runs)} run(s) could not be deleted: {failed_runs}. "
            "User identity preserved — retry erasure to complete."
        )

    # 6. Delete user identity document — only reached if all cleanup succeeded.
    delete_item("users", user_id, user_id)
    logger.info("User deleted user=%s", user_id)


def _validate_org_transfers(user_orgs: list[dict[str, Any]], user_id: str, transfer_to_user_id: str | None) -> set[str]:
    """Validate all sole-owner transfers before changing any organization."""
    from treesight.security.orgs import get_org, member_removal_closure

    orgs_to_transfer: set[str] = set()
    for user_org in user_orgs:
        org_id = user_org.get("org_id")
        if not isinstance(org_id, str) or not org_id:
            logger.warning("Skipping org entry with missing org_id for user %s", user_id)
            continue
        org = get_org(org_id)
        if not org:
            if user_org.get("org_role") != "owner":
                continue
            raise RuntimeError(f"Organization {org_id} could not be read during erasure")
        members = org.get("members", [])
        if not isinstance(members, list) or any(not isinstance(member, dict) for member in members):
            raise RuntimeError(f"Organization {org_id} has a malformed member list during erasure")
        removal_closure = member_removal_closure(members, user_id)
        if not removal_closure:
            raise RuntimeError(f"User {user_id} is not a member of org {org_id} during erasure")
        remaining_owners = [
            member
            for member in members
            if member.get("role") == "owner" and member.get("user_id") not in removal_closure
        ]
        if remaining_owners:
            continue
        if not transfer_to_user_id:
            raise ValueError(f"User {user_id} is sole owner of org {org_id}; must specify transfer_to_user_id")
        target_member = next((member for member in members if member.get("user_id") == transfer_to_user_id), None)
        if not target_member:
            raise ValueError(f"User {transfer_to_user_id} is not a member of org {org_id}")
        if transfer_to_user_id in removal_closure:
            raise ValueError(f"Transfer target {transfer_to_user_id} will be removed with user {user_id}")
        orgs_to_transfer.add(org_id)
    return orgs_to_transfer


def _get_user_for_erasure(user_id: str) -> dict[str, Any] | None:
    """Read the user document for erasure purposes; propagate storage failures."""
    from treesight.storage.cosmos import read_item

    return read_item("users", user_id, user_id)


def _cancel_subscription_on_erasure(user_id: str) -> None:
    """Mark the user's subscription as cancelled on account erasure.

    Billing history is intentionally retained for legal/tax purposes.
    This does not delete the subscription record; it stamps it as cancelled.
    """
    from datetime import UTC, datetime

    from treesight.storage.cosmos import read_item, upsert_item

    sub = read_item("subscriptions", user_id, user_id)
    if sub and sub.get("status") not in ("cancelled", "none", None):
        cancelled_sub = {
            **sub,
            "status": "cancelled",
            "cancelled_at": datetime.now(UTC).isoformat(),
            "cancelled_reason": "gdpr_erasure",
        }
        upsert_item("subscriptions", cancelled_sub)
        logger.info("Subscription cancelled on erasure user=%s", user_id)


def _delete_user_runs(
    user_id: str,
    query_items: Any,
    delete_item: Any,
) -> list[str]:
    """Delete all run records for *user_id*.

    Returns a list of run IDs that could not be deleted (empty means success).
    Raises if the run query itself fails (not a partial item failure).
    """
    runs = query_items(
        "runs",
        "SELECT c.id FROM c WHERE c.user_id = @user_id",
        parameters=[{"name": "@user_id", "value": user_id}],
        partition_key=user_id,
    )
    failed: list[str] = []
    for run in runs:
        run_id = run["id"]
        try:
            delete_item("runs", run_id, user_id)
        except Exception:
            logger.error(
                "Failed to delete run during user erasure user=%s run=%s",
                user_id,
                run_id,
                exc_info=True,
            )
            failed.append(run_id)
    return failed
