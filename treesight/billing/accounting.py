"""Org-pooled run accounting (umbrella issue #814).

A single source of truth for "how many parcels has this org consumed in
the current period". Replaces the divergent per-user ``quota`` and
legacy per-org EUDR trial counter.

Model
-----
* **1 run = 1 parcel processed.** EUDR is just a flag on the run for
    reporting/audit and EUDR-specific shadow pricing.
* **Pool = sum of member allowances.** Each member contributes their
  plan's ``run_limit`` to the org pool every period. Org with one Pro
  member (50) and two Free members (5) has a pool of 60 parcels/period.
* **Two-phase, idempotent.** ``reserve_run`` debits the pool at submit
  time and is keyed on the orchestrator ``instance_id``. ``finalize_run``
  moves the reservation into either ``runs_completed`` (success) or
  ``runs_refunded`` (failure) and is also idempotent.
* **ETag optimistic concurrency.** Concurrent reservations against the
  same org doc retry up to ``MAX_ETAG_RETRIES`` times before surfacing a
  ``ConcurrencyError``.

Period
------
Periods are calendar months in UTC. The block is initialised lazily on
the first reservation of a new month. EUDR shadow pricing uses a separate
EUDR completed-parcel count inside this same block.

This module is the only writer for the org ``usage`` block. Readers can
load the org doc directly or use :func:`get_pool_status` for a serialised
snapshot suitable for the UI.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from treesight.constants import RESERVATION_RETENTION_DAYS

logger = logging.getLogger(__name__)

#: Maximum number of times ``reserve_run`` / ``finalize_run`` will retry
#: on an ETag conflict before raising :class:`ConcurrencyError`.
MAX_ETAG_RETRIES = 5

FinalizeStatus = Literal["completed", "failed"]


# ── Errors ───────────────────────────────────────────────────────────────


class AccountingError(Exception):
    """Base class for accounting rejections.

    All subclasses carry a stable :attr:`reason` string suitable for
    surfacing in API error payloads and structured logs.
    """

    reason: str = "accounting_error"


class OrgNotFoundError(AccountingError):
    reason = "org_not_found"


class QuotaExhaustedError(AccountingError):
    reason = "quota_exhausted"


class MemberCapExceededError(AccountingError):
    reason = "member_cap_exceeded"


class ReservationAlreadyFinalizedError(AccountingError):
    reason = "reservation_already_finalized"


class ConcurrencyError(AccountingError):
    reason = "concurrency_retries_exhausted"


# ── Public types ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Reservation:
    """The receipt returned by :func:`reserve_run`."""

    org_id: str
    user_id: str
    instance_id: str
    parcel_count: int
    is_eudr: bool
    period_start: str
    period_end: str
    pool_remaining: int


# ── Internal helpers ─────────────────────────────────────────────────────


def _now() -> datetime:
    """Indirect ``datetime.now`` for test patching."""
    return datetime.now(UTC)


def _current_period_bounds(now: datetime) -> tuple[str, str]:
    """Return ``(period_start, period_end)`` ISO strings for the UTC month."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0, tzinfo=UTC)
    end = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    return start.isoformat(), end.isoformat()


def _reservation_is_expired(reservation: dict[str, Any], now: datetime) -> bool:
    retention_cutoff = now - timedelta(days=RESERVATION_RETENTION_DAYS)
    try:
        reserved_at = datetime.fromisoformat(str(reservation.get("ts", "")).replace("Z", "+00:00"))
    except ValueError:
        reserved_at = retention_cutoff - timedelta(microseconds=1)
    if reserved_at.tzinfo is None:
        reserved_at = reserved_at.replace(tzinfo=UTC)
    if reserved_at >= retention_cutoff:
        return False

    terminal_status = reservation.get("terminal_status")
    return reservation.get("claimed") is not True or terminal_status in {"completed", "failed"}


def _expire_orphaned_reservations(usage: dict[str, Any], now: datetime) -> None:
    reservations = usage.get("reservations")
    if not isinstance(reservations, dict):
        return

    for instance_id, reservation in list(reservations.items()):
        if not isinstance(reservation, dict):
            continue
        if not _reservation_is_expired(reservation, now):
            continue
        terminal_status = reservation.get("terminal_status")

        parcel_count = int(reservation["parcel_count"])
        usage["runs_reserved"] = max(0, int(usage.get("runs_reserved", 0)) - parcel_count)
        if terminal_status == "completed":
            usage["runs_completed"] = int(usage.get("runs_completed", 0)) + parcel_count
            if reservation.get("is_eudr") is True:
                _record_completed_eudr_usage(usage, parcel_count)
        else:
            usage["runs_refunded"] = int(usage.get("runs_refunded", 0)) + parcel_count
            user_id = reservation.get("user_id")
            if user_id:
                member_used = usage.setdefault("member_used", {})
                member_used[user_id] = max(0, int(member_used.get(user_id, 0)) - parcel_count)
        del reservations[instance_id]
        usage.setdefault("finalized_instance_ids", []).append(instance_id)


def _ensure_usage_block(org: dict[str, Any], now: datetime) -> None:
    """Initialise or roll over the ``usage`` block in place.

    A rollover retains unfinished reservation periods for late finalization
    and caps completed history to the most recent twelve entries.
    """
    current_usage = org.get("usage")
    if isinstance(current_usage, dict):
        _expire_orphaned_reservations(current_usage, now)
    for historical_usage in org.get("usage_history", []):
        if isinstance(historical_usage, dict):
            _expire_orphaned_reservations(historical_usage, now)

    period_start, period_end = _current_period_bounds(now)
    usage = org.get("usage")
    if usage and usage.get("period_end") == period_end:
        return

    if usage:
        history = [*org.get("usage_history", []), usage]
        pending = [block for block in history if block.get("reservations")]
        completed = [block for block in history if not block.get("reservations")]
        org["usage_history"] = sorted(
            [*pending, *completed[-12:]],
            key=lambda block: block.get("period_start", ""),
        )

    org["usage"] = {
        "period_start": period_start,
        "period_end": period_end,
        "runs_reserved": 0,
        "runs_completed": 0,
        "eudr_runs_completed": 0,
        "runs_refunded": 0,
        "reservations": {},
        "finalized_instance_ids": [],
        # Persistent per-user counter that survives finalize() so per-member
        # caps actually bind across the whole period, not just in-flight runs.
        # Incremented at reserve, decremented only on failed-finalize (refund).
        "member_used": {},
    }


def _member_user_ids(org: dict[str, Any]) -> list[str]:
    return [m["user_id"] for m in org.get("members", []) if m.get("user_id")]


def _member_run_allowance(user_id: str) -> int:
    """Return the per-period run allowance the member contributes to the pool.

    Members on an active paid plan contribute their tier's ``run_limit``;
    members on no/expired subscription contribute the free-tier allowance.
    """
    from treesight.security.billing import (
        get_effective_subscription,
        normalize_tier,
        plan_capabilities,
    )

    sub = get_effective_subscription(user_id)
    tier = normalize_tier(sub.get("tier"))
    if tier == "free" or sub.get("status") == "active":
        return int(plan_capabilities(tier)["run_limit"])
    return int(plan_capabilities("free")["run_limit"])


def compute_pool_allowance(org: dict[str, Any]) -> int:
    """Return the org's parcels-per-period allowance for the current state.

    Sum of every member's plan ``run_limit``. Members removed from the org
    immediately stop contributing; new members add their allowance from
    the next reservation onwards.
    """
    return sum(_member_run_allowance(uid) for uid in _member_user_ids(org))


def _member_period_usage(usage: dict[str, Any], user_id: str) -> int:
    """Return *user_id*'s reserved + completed parcels in the current period.

    Reads the persistent ``member_used`` counter, which includes both
    in-flight reservations and successfully completed runs. Failed runs
    are refunded by :func:`finalize_run` so they don't count.
    """
    return int(usage.get("member_used", {}).get(user_id, 0))


def _record_completed_eudr_usage(usage: dict[str, Any], parcel_count: int) -> None:
    """Persist completed EUDR parcels in the current org usage period."""
    usage["eudr_runs_completed"] = int(usage.get("eudr_runs_completed", 0)) + parcel_count


# ── Public API ───────────────────────────────────────────────────────────


def reserve_run(
    *,
    org_id: str,
    user_id: str,
    parcel_count: int,
    is_eudr: bool,
    instance_id: str,
) -> Reservation:
    """Atomically reserve *parcel_count* parcels from the org pool.

    Idempotent on *instance_id* — calling twice with the same id returns
    the existing reservation without re-debiting. Raises a subclass of
    :class:`AccountingError` on rejection.

    Args:
        org_id: Cosmos org doc id.
        user_id: Member submitting the run.
        parcel_count: Number of parcels in this submission.
            is_eudr: Whether the run will produce an EUDR report. Recorded
            on the reservation for audit and product usage attribution;
            does not gate the debit (report capability is checked
            separately at output time).
        instance_id: Durable Functions orchestrator instance id, used as
            the idempotency key for both reserve and finalize.
    """
    if parcel_count <= 0:
        raise ValueError(f"parcel_count must be positive, got {parcel_count}")

    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            raise OrgNotFoundError(f"org {org_id} not found")
        org, etag = loaded

        now = _now()
        _ensure_usage_block(org, now)
        usage = org["usage"]

        # Idempotency spans the current and retained historical periods.
        existing_usage, existing_reservation = _find_usage_for_finalization(org, instance_id)
        if existing_usage is not None and existing_reservation is None:
            raise ReservationAlreadyFinalizedError(f"run {instance_id} was already finalized")
        if existing_reservation is not None and existing_usage is not None:
            allowance = compute_pool_allowance(org)
            in_flight = int(existing_usage.get("runs_reserved", 0)) + int(existing_usage.get("runs_completed", 0))
            return Reservation(
                org_id=org_id,
                user_id=existing_reservation["user_id"],
                instance_id=instance_id,
                parcel_count=int(existing_reservation["parcel_count"]),
                is_eudr=bool(existing_reservation.get("is_eudr", False)),
                period_start=existing_usage["period_start"],
                period_end=existing_usage["period_end"],
                pool_remaining=max(allowance - in_flight, 0),
            )

        # Pool check.
        allowance = compute_pool_allowance(org)
        in_flight = int(usage.get("runs_reserved", 0)) + int(usage.get("runs_completed", 0))
        available = allowance - in_flight
        if available < parcel_count:
            raise QuotaExhaustedError(
                f"org {org_id} pool exhausted: requested {parcel_count}, available {available} of {allowance}"
            )

        # Optional per-member cap.
        cap = (org.get("members_caps") or {}).get(user_id)
        if cap is not None:
            member_used = _member_period_usage(usage, user_id)
            if member_used + parcel_count > int(cap):
                raise MemberCapExceededError(
                    f"user {user_id} cap {cap} would be exceeded (used {member_used}, requesting {parcel_count})"
                )

        # Commit.
        usage["runs_reserved"] = int(usage.get("runs_reserved", 0)) + parcel_count
        usage.setdefault("reservations", {})[instance_id] = {
            "user_id": user_id,
            "parcel_count": parcel_count,
            "is_eudr": is_eudr,
            "ts": now.isoformat(),
        }
        member_used = usage.setdefault("member_used", {})
        member_used[user_id] = int(member_used.get(user_id, 0)) + parcel_count

        try:
            replace_item_with_etag("orgs", org, etag=etag)
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("reserve_run etag conflict org=%s instance=%s", org_id, instance_id)
            continue

        logger.info(
            "reserve_run org=%s user=%s instance=%s parcels=%d is_eudr=%s remaining=%d",
            org_id,
            user_id,
            instance_id,
            parcel_count,
            is_eudr,
            available - parcel_count,
        )
        return Reservation(
            org_id=org_id,
            user_id=user_id,
            instance_id=instance_id,
            parcel_count=parcel_count,
            is_eudr=is_eudr,
            period_start=usage["period_start"],
            period_end=usage["period_end"],
            pool_remaining=available - parcel_count,
        )

    raise ConcurrencyError(
        f"reserve_run org={org_id} instance={instance_id}: "
        f"{MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def claim_run(
    *,
    org_id: str,
    instance_id: str,
    claim_id: str,
    previous_claim_id: str | None = None,
    claim_generation: int | None = None,
) -> bool:
    """Claim a live reservation before orchestration admission.

    Repeated claims by the same attempt are idempotent. A new attempt may
    transfer ownership only from the token in an expired start marker.
    """
    if not claim_id:
        raise ValueError("claim_id must be non-empty")
    if claim_generation is not None and (
        not isinstance(claim_generation, int) or isinstance(claim_generation, bool) or claim_generation <= 0
    ):
        raise ValueError("claim_generation must be a positive integer")

    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            logger.warning("claim_run org=%s not found", org_id)
            return False
        org, etag = loaded

        _ensure_usage_block(org, _now())
        _usage, reservation = _find_usage_for_finalization(org, instance_id)
        if reservation is not None and _finalize_terminal_claim(org_id, instance_id, reservation):
            return False

        claimed = reservation is not None and _claim_reservation(
            reservation,
            claim_id=claim_id,
            previous_claim_id=previous_claim_id,
            claim_generation=claim_generation,
        )

        try:
            replace_item_with_etag("orgs", org, etag=etag)
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("claim_run etag conflict org=%s instance=%s", org_id, instance_id)
            continue

        if claimed:
            logger.info("claim_run org=%s instance=%s claimed", org_id, instance_id)
        else:
            logger.info("claim_run org=%s instance=%s reservation unavailable", org_id, instance_id)
        return claimed

    raise ConcurrencyError(
        f"claim_run org={org_id} instance={instance_id}: {MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def _finalize_terminal_claim(org_id: str, instance_id: str, reservation: dict[str, Any]) -> bool:
    status = reservation.get("terminal_status")
    if status not in {"completed", "failed"}:
        return False
    finalize_run(org_id=org_id, instance_id=instance_id, status=status)
    logger.info("claim_run org=%s instance=%s is terminal; refusing restart", org_id, instance_id)
    return True


def _claim_reservation(
    reservation: dict[str, Any],
    *,
    claim_id: str,
    previous_claim_id: str | None,
    claim_generation: int | None,
) -> bool:
    current_claim_id = reservation.get("claim_id")
    current_claim_root_id = reservation.get("claim_root_id")
    current_generation = reservation.get("claim_generation", 0)
    if not isinstance(current_generation, int) or isinstance(current_generation, bool):
        current_generation = 0

    claim_is_available = reservation.get("claimed") is not True and not current_claim_id
    claim_is_reentrant = current_claim_id == claim_id and (
        claim_generation is None or current_generation == claim_generation
    )
    claim_is_transferable = (
        bool(previous_claim_id)
        and (current_claim_id == previous_claim_id or reservation.get("claim_root_id") == previous_claim_id)
        and claim_generation is not None
        and claim_generation > current_generation
    )
    if not (claim_is_available or claim_is_reentrant or claim_is_transferable):
        return False

    reservation["claimed"] = True
    reservation["claim_id"] = claim_id
    if claim_generation is not None:
        reservation["claim_generation"] = claim_generation
    if current_claim_id != claim_id:
        reservation["claimed_at"] = _now().isoformat()
    if not current_claim_root_id:
        reservation["claim_root_id"] = previous_claim_id or claim_id
    return True


def release_run_claim(*, org_id: str, instance_id: str, claim_id: str) -> bool:
    """Release an orchestration claim only when owned by this attempt."""
    if not claim_id:
        raise ValueError("claim_id must be non-empty")

    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            logger.warning("release_run_claim org=%s not found", org_id)
            return False
        org, etag = loaded

        _usage, reservation = _find_usage_for_finalization(org, instance_id)
        if reservation is None or reservation.get("claimed") is not True or reservation.get("claim_id") != claim_id:
            return False
        del reservation["claimed"]
        del reservation["claim_id"]
        reservation.pop("claim_root_id", None)
        reservation.pop("claimed_at", None)
        reservation.pop("claim_generation", None)

        try:
            replace_item_with_etag("orgs", org, etag=etag)
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("release_run_claim etag conflict org=%s instance=%s", org_id, instance_id)
            continue

        logger.info("release_run_claim org=%s instance=%s released", org_id, instance_id)
        return True

    raise ConcurrencyError(
        f"release_run_claim org={org_id} instance={instance_id}: "
        f"{MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def record_run_terminal_status(*, org_id: str, instance_id: str, status: FinalizeStatus) -> bool:
    """Persist terminal intent so stale claimed reservations can be reconciled."""
    if status not in ("completed", "failed"):
        raise ValueError(f"status must be 'completed' or 'failed', got {status!r}")

    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            logger.warning("record_run_terminal_status org=%s not found", org_id)
            return False
        org, etag = loaded
        _usage, reservation = _find_usage_for_finalization(org, instance_id)
        if reservation is None:
            return False
        existing_status = reservation.get("terminal_status")
        if existing_status and existing_status != status:
            logger.error(
                "Conflicting terminal status org=%s instance=%s existing=%s requested=%s",
                org_id,
                instance_id,
                existing_status,
                status,
            )
            return False
        reservation["terminal_status"] = status
        try:
            replace_item_with_etag("orgs", org, etag=etag)
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("record_run_terminal_status etag conflict org=%s instance=%s", org_id, instance_id)
            continue
        return True

    raise ConcurrencyError(
        f"record_run_terminal_status org={org_id} instance={instance_id}: "
        f"{MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def _find_usage_for_finalization(
    org: dict[str, Any], instance_id: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find the current or archived period owning an instance reservation."""
    current_usage = org.get("usage")
    history = org.get("usage_history")
    usage_blocks = ([current_usage] if isinstance(current_usage, dict) else []) + list(reversed(history or []))

    for usage in usage_blocks:
        if not isinstance(usage, dict):
            continue
        if instance_id in usage.get("finalized_instance_ids", []):
            return usage, None
        reservation = (usage.get("reservations") or {}).get(instance_id)
        if isinstance(reservation, dict):
            return usage, reservation
    return None, None


def finalize_run(
    *,
    org_id: str,
    instance_id: str,
    status: FinalizeStatus,
) -> None:
    """Move a reservation into the completed or refunded counter.

    Idempotent on *instance_id* — replays after the first call are
    silently ignored. Unknown reservations are also no-ops (logged at
    warning) so this is safe to call from at-least-once orchestrator
    callbacks for runs that never reserved (e.g. submission rejected
    before reaching ``reserve_run``). Completed EUDR runs increment the
    reservation period's local shadow-pricing counter.
    """
    if status not in ("completed", "failed"):
        raise ValueError(f"status must be 'completed' or 'failed', got {status!r}")

    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            logger.warning("finalize_run org=%s not found", org_id)
            return
        org, etag = loaded

        usage, reservation = _find_usage_for_finalization(org, instance_id)
        if usage is None:
            logger.warning(
                "finalize_run org=%s instance=%s: no matching reservation — ignoring",
                org_id,
                instance_id,
            )
            return
        if not reservation:
            return

        n = int(reservation["parcel_count"])
        res_user_id = reservation.get("user_id")
        is_eudr = reservation.get("is_eudr", False)
        usage["runs_reserved"] = max(0, int(usage.get("runs_reserved", 0)) - n)
        if status == "completed":
            usage["runs_completed"] = int(usage.get("runs_completed", 0)) + n
            if is_eudr:
                _record_completed_eudr_usage(usage, n)
        else:
            usage["runs_refunded"] = int(usage.get("runs_refunded", 0)) + n
            # Refund the per-member counter so failures don't burn caps.
            if res_user_id:
                member_used = usage.setdefault("member_used", {})
                member_used[res_user_id] = max(0, int(member_used.get(res_user_id, 0)) - n)

        del usage["reservations"][instance_id]
        usage.setdefault("finalized_instance_ids", []).append(instance_id)

        try:
            replace_item_with_etag("orgs", org, etag=etag)
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("finalize_run etag conflict org=%s instance=%s", org_id, instance_id)
            continue

        logger.info(
            "finalize_run org=%s instance=%s status=%s parcels=%d",
            org_id,
            instance_id,
            status,
            n,
        )
        return

    raise ConcurrencyError(
        f"finalize_run org={org_id} instance={instance_id}: "
        f"{MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def get_pool_status(org_id: str) -> dict[str, Any]:
    """Return a serialisable snapshot of the org pool for UI display.

    Returns a dict with ``allowance``, ``reserved``, ``completed``,
    ``refunded``, ``available``, ``period_start``, ``period_end`` and
    ``per_member`` (mapping ``user_id`` → ``{allowance, used}``). All
    counts are parcels.
    """
    from treesight.security.orgs import get_org

    org = get_org(org_id)
    if not org:
        raise OrgNotFoundError(f"org {org_id} not found")

    now = _now()
    period_start, period_end = _current_period_bounds(now)
    usage = org.get("usage") or {}

    # If usage is from a previous period, surface zeros without writing.
    if usage.get("period_end") != period_end:
        reserved = completed = eudr_reserved = eudr_completed = refunded = 0
        per_member_used: dict[str, int] = {}
    else:
        reserved = int(usage.get("runs_reserved", 0))
        completed = int(usage.get("runs_completed", 0))
        eudr_completed = int(usage.get("eudr_runs_completed", 0))
        reservations = usage.get("reservations") or {}
        eudr_reserved = sum(
            int(reservation.get("parcel_count", 0))
            for reservation in reservations.values()
            if isinstance(reservation, dict) and reservation.get("is_eudr") is True
        )
        refunded = int(usage.get("runs_refunded", 0))
        per_member_used = {uid: int(n) for uid, n in (usage.get("member_used") or {}).items()}

    per_member: dict[str, dict[str, int | None]] = {}
    allowance = 0
    for uid in _member_user_ids(org):
        member_allow = _member_run_allowance(uid)
        per_member[uid] = {
            "allowance": member_allow,
            "used": per_member_used.get(uid, 0),
            "cap": (org.get("members_caps") or {}).get(uid),
        }
        allowance += member_allow

    return {
        "org_id": org_id,
        "period_start": period_start,
        "period_end": period_end,
        "allowance": allowance,
        "reserved": reserved,
        "completed": completed,
        "eudr_reserved": eudr_reserved,
        "eudr_completed": eudr_completed,
        "refunded": refunded,
        "available": max(allowance - reserved - completed, 0),
        "per_member": per_member,
    }
