"""Org-pooled run accounting (umbrella issue #814).

A single source of truth for "how many parcels has this org consumed in
the current period". Replaces the divergent per-user ``quota`` and
per-org ``eudr_assessments_used`` counters.

Model
-----
* **1 run = 1 parcel processed.** EUDR is just a flag on the run for
  reporting/audit, not a separate counter.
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
the first reservation of a new month. Stripe-driven billing periods can
overlay this in a later stage without changing the public API here.

This module is the only writer for the org ``usage`` block. Readers can
load the org doc directly or use :func:`get_pool_status` for a serialised
snapshot suitable for the UI.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from treesight.constants import (
    EUDR_METERING_MAX_PAGES_PER_TICK,
    EUDR_METERING_PAGE_SIZE,
    EUDR_METERING_SAFE_RETRY_HOURS,
)
from treesight.security.payment_provider import EudrMeteringResult

logger = logging.getLogger(__name__)

#: Maximum number of times ``reserve_run`` / ``finalize_run`` will retry
#: on an ETag conflict before raising :class:`ConcurrencyError`.
MAX_ETAG_RETRIES = 5
EUDR_METERING_OUTBOX = "pending_eudr_metering"
EUDR_METERING_RETRY_WINDOW = timedelta(hours=EUDR_METERING_SAFE_RETRY_HOURS)
EUDR_METERING_CURSOR_ID = "__eudr_metering_retry_cursor__"
EUDR_METERING_CURSOR_PARTITION = "__eudr_metering_system__"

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


def _ensure_usage_block(org: dict[str, Any], now: datetime) -> None:
    """Initialise or roll over the ``usage`` block in place.

    A rollover archives the previous block to ``usage_history`` (capped at
    twelve entries) so audits can answer "how many parcels in March".
    """
    period_start, period_end = _current_period_bounds(now)
    usage = org.get("usage")
    if usage and usage.get("period_end") == period_end:
        return

    if usage:
        history = org.get("usage_history", [])
        history.append(usage)
        org["usage_history"] = history[-12:]

    org["usage"] = {
        "period_start": period_start,
        "period_end": period_end,
        "runs_reserved": 0,
        "runs_completed": 0,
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


def _record_completed_eudr_counters(org: dict[str, Any], parcel_count: int) -> None:
    """Persist completed EUDR counters on the org document in place."""
    org["eudr_assessments_used"] = int(org.get("eudr_assessments_used", 0)) + parcel_count

    billing = org.get("billing", {})
    if billing.get("eudr_status") != "active":
        return

    billing["eudr_period_parcels"] = int(billing.get("eudr_period_parcels", 0)) + parcel_count
    org["billing"] = billing


def _should_report_completed_eudr_metering(org: dict[str, Any]) -> bool:
    """Return True when EUDR metering should be reported for this org."""
    billing = org.get("billing")
    return isinstance(billing, dict) and billing.get("eudr_status") == "active"


def _is_retryable_metering_record(record: dict[str, Any]) -> bool:
    return record.get("status") in {"pending", "retryable_failure"}


def _refresh_metering_retry_flag(org: dict[str, Any]) -> None:
    pending = org.get(EUDR_METERING_OUTBOX) or {}
    org["eudr_metering_retryable"] = any(
        _is_retryable_metering_record(record) for record in pending.values() if isinstance(record, dict)
    )


def _metering_record(
    *,
    org: dict[str, Any],
    reservation: dict[str, Any],
    org_id: str,
    instance_id: str,
    parcel_count: int,
    event_time: datetime,
) -> dict[str, Any]:
    billing = org.get("billing") or {}
    record: dict[str, Any] = {
        "org_id": org_id,
        "instance_id": instance_id,
        "idempotency_key": instance_id,
        "quantity": parcel_count,
        "subscription_item_id": billing.get("stripe_subscription_item_id"),
        "event_timestamp": event_time.isoformat(),
        "period_start": reservation.get("period_start"),
        "period_end": reservation.get("period_end"),
        "status": "pending",
        "attempts": 0,
        "created_at": event_time.isoformat(),
    }
    hold_reason = _metering_safety_hold_reason(record, event_time)
    if hold_reason:
        record["status"] = "manual_hold"
        record["last_error"] = hold_reason
    elif not record["subscription_item_id"]:
        record["status"] = "permanent_failure"
        record["last_error"] = "missing_original_subscription_item"
    return record


def _metering_safety_hold_reason(record: dict[str, Any], now: datetime) -> str | None:
    period_start = record.get("period_start")
    period_end = record.get("period_end")
    event_timestamp = record.get("event_timestamp")
    if not isinstance(period_start, str) or not period_start:
        return "missing_original_period_or_timestamp"
    if not isinstance(period_end, str) or not period_end:
        return "missing_original_period_or_timestamp"
    if not isinstance(event_timestamp, str) or not event_timestamp:
        return "missing_original_period_or_timestamp"
    try:
        start = datetime.fromisoformat(period_start)
        end = datetime.fromisoformat(period_end)
        event_time = datetime.fromisoformat(event_timestamp)
    except ValueError:
        return "invalid_original_period_or_timestamp"
    if any(value.tzinfo is None or value.utcoffset() is None for value in (start, end, event_time)):
        return "invalid_original_period_or_timestamp"
    now = now.astimezone(UTC)
    if not start <= event_time < end or not start <= now < end:
        return "original_period_changed"
    if now - event_time >= EUDR_METERING_RETRY_WINDOW:
        return "stripe_idempotency_window_expired"
    return None


def _report_completed_eudr_metering(
    *,
    org_id: str,
    record: dict[str, Any],
) -> EudrMeteringResult:
    """Attempt a pinned required EUDR usage report."""
    try:
        from treesight.security.eudr_billing import report_eudr_stripe_usage

        result = report_eudr_stripe_usage(
            org_id,
            subscription_item_id=record.get("subscription_item_id"),
            parcel_count=int(record["quantity"]),
            idempotency_key=str(record["idempotency_key"]),
            event_timestamp=str(record["event_timestamp"]),
        )
        if isinstance(result, EudrMeteringResult):
            return result
        logger.error(
            "EUDR metering provider returned an invalid result org=%s instance=%s",
            org_id,
            record["instance_id"],
        )
        return EudrMeteringResult(status="permanent_failure", reason="invalid_provider_result")
    except Exception as exc:
        logger.error(
            "finalize_run metering report failed org=%s instance=%s parcels=%d error_type=%s",
            org_id,
            record["instance_id"],
            int(record["quantity"]),
            type(exc).__name__,
        )
        return EudrMeteringResult(status="retryable_failure", reason=f"report_error_{type(exc).__name__}")


def _queue_completed_eudr_metering(
    *,
    org: dict[str, Any],
    reservation: dict[str, Any],
    org_id: str,
    instance_id: str,
    parcel_count: int,
) -> None:
    """Persist the durable report intent alongside completion accounting."""
    if not _should_report_completed_eudr_metering(org):
        return
    pending = org.setdefault(EUDR_METERING_OUTBOX, {})
    if instance_id in pending:
        return
    event_time = _now()
    pending[instance_id] = _metering_record(
        org=org,
        reservation=reservation,
        org_id=org_id,
        instance_id=instance_id,
        parcel_count=parcel_count,
        event_time=event_time,
    )
    _refresh_metering_retry_flag(org)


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
            on the reservation for audit and Stripe-overage attribution;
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

        # Idempotency — replay returns the existing receipt.
        existing = usage.get("reservations", {}).get(instance_id)
        if existing:
            allowance = compute_pool_allowance(org)
            in_flight = int(usage.get("runs_reserved", 0)) + int(usage.get("runs_completed", 0))
            return Reservation(
                org_id=org_id,
                user_id=existing["user_id"],
                instance_id=instance_id,
                parcel_count=int(existing["parcel_count"]),
                is_eudr=bool(existing.get("is_eudr", False)),
                period_start=usage["period_start"],
                period_end=usage["period_end"],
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
            "period_start": usage["period_start"],
            "period_end": usage["period_end"],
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


def _same_metering_intent(current: dict[str, Any], expected: dict[str, Any]) -> bool:
    fields = ("idempotency_key", "quantity", "subscription_item_id", "event_timestamp", "period_start", "period_end")
    return all(current.get(field) == expected.get(field) for field in fields)


def _next_retryable_metering_instance(org: dict[str, Any]) -> str | None:
    pending = org.get(EUDR_METERING_OUTBOX) or {}
    instance_ids = sorted(
        instance_id
        for instance_id, record in pending.items()
        if isinstance(record, dict) and _is_retryable_metering_record(record)
    )
    if not instance_ids:
        return None
    last_instance_id = org.get("eudr_metering_last_instance_id")
    if isinstance(last_instance_id, str):
        return next((instance_id for instance_id in instance_ids if instance_id > last_instance_id), instance_ids[0])
    return instance_ids[0]


def _advance_metering_fairness_cursor(*, org_id: str, instance_id: str) -> bool:
    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            return False
        org, etag = loaded
        record = (org.get(EUDR_METERING_OUTBOX) or {}).get(instance_id)
        if not isinstance(record, dict) or not _is_retryable_metering_record(record):
            return False
        org["eudr_metering_last_instance_id"] = instance_id
        try:
            replace_item_with_etag("orgs", org, etag=etag)
            return True
        except EtagPreconditionFailedError:
            continue
    raise ConcurrencyError(f"metering fairness cursor org={org_id} instance={instance_id}: ETag retries exhausted")


def _save_metering_result(
    *,
    org_id: str,
    instance_id: str,
    expected: dict[str, Any],
    result: EudrMeteringResult,
) -> bool:
    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    last_error: Exception | None = None
    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            return False
        org, etag = loaded
        pending = org.get(EUDR_METERING_OUTBOX) or {}
        current = pending.get(instance_id)
        if not isinstance(current, dict) or not _same_metering_intent(current, expected):
            return False

        updated = dict(pending)
        if not _is_retryable_metering_record(current) and result.status != "reported":
            return False
        if result.status == "reported" and result.record_id and result.record_id.strip():
            if not _is_retryable_metering_record(current):
                changed = dict(current)
                changed["reported_record_id"] = result.record_id
                changed["reported_at"] = _now().isoformat()
                updated[instance_id] = changed
            else:
                del updated[instance_id]
        else:
            failure_status = result.status
            reason = result.reason or result.status
            if result.status == "reported":
                failure_status = "permanent_failure"
                reason = "reported_result_missing_record_id"
            elif result.status == "not_applicable":
                failure_status = "permanent_failure"
                reason = "not_applicable_for_required_eudr_record"
            changed = dict(current)
            changed["status"] = failure_status
            changed["attempts"] = int(current.get("attempts", 0)) + 1
            changed["last_attempt_at"] = _now().isoformat()
            changed["last_error"] = reason
            updated[instance_id] = changed

        if updated:
            org[EUDR_METERING_OUTBOX] = updated
        else:
            org.pop(EUDR_METERING_OUTBOX, None)
        _refresh_metering_retry_flag(org)
        try:
            replace_item_with_etag("orgs", org, etag=etag)
            return True
        except EtagPreconditionFailedError as exc:
            last_error = exc
            logger.debug("EUDR metering result ETag conflict org=%s instance=%s", org_id, instance_id)
    raise ConcurrencyError(
        f"metering result org={org_id} instance={instance_id}: "
        f"{MAX_ETAG_RETRIES} etag retries exhausted (last={last_error})"
    )


def retry_pending_eudr_metering(*, org_id: str, instance_id: str) -> bool:
    """Attempt one durable outbox entry without consulting current billing state."""
    from treesight.storage.cosmos import read_item_with_etag

    loaded = read_item_with_etag("orgs", org_id, org_id)
    if not loaded:
        return False
    org, _etag = loaded
    pending = org.get(EUDR_METERING_OUTBOX) or {}
    record = pending.get(instance_id)
    if not isinstance(record, dict) or not _is_retryable_metering_record(record):
        return False

    hold_reason = _metering_safety_hold_reason(record, _now())
    if hold_reason:
        return _mark_metering_manual_hold(
            org_id=org_id,
            instance_id=instance_id,
            expected=record,
            reason=hold_reason,
        )

    result = _report_completed_eudr_metering(org_id=org_id, record=record)
    return _save_metering_result(
        org_id=org_id,
        instance_id=instance_id,
        expected=record,
        result=result,
    )


def _mark_metering_manual_hold(
    *,
    org_id: str,
    instance_id: str,
    expected: dict[str, Any],
    reason: str,
) -> bool:
    from treesight.storage.cosmos import (
        EtagPreconditionFailedError,
        read_item_with_etag,
        replace_item_with_etag,
    )

    for _ in range(MAX_ETAG_RETRIES):
        loaded = read_item_with_etag("orgs", org_id, org_id)
        if not loaded:
            return False
        org, etag = loaded
        pending = org.get(EUDR_METERING_OUTBOX) or {}
        current = pending.get(instance_id)
        if not isinstance(current, dict) or not _same_metering_intent(current, expected):
            return False
        changed = dict(current)
        changed["status"] = "manual_hold"
        changed["last_error"] = reason
        changed["attempts"] = int(current.get("attempts", 0)) + 1
        changed["last_attempt_at"] = _now().isoformat()
        updated = dict(pending)
        updated[instance_id] = changed
        org[EUDR_METERING_OUTBOX] = updated
        _refresh_metering_retry_flag(org)
        try:
            replace_item_with_etag("orgs", org, etag=etag)
            logger.error(
                "EUDR metering placed on manual hold org=%s instance=%s reason=%s",
                org_id,
                instance_id,
                changed["last_error"],
            )
            return True
        except EtagPreconditionFailedError:
            continue
    raise ConcurrencyError(f"manual hold update org={org_id} instance={instance_id}: ETag retries exhausted")


def drain_pending_eudr_metering(
    *,
    max_pages: int = EUDR_METERING_MAX_PAGES_PER_TICK,
    page_size: int = EUDR_METERING_PAGE_SIZE,
) -> int:
    """Drain a bounded, paginated slice of retryable org outbox entries."""
    from treesight.storage.cosmos import query_items_page, read_item, upsert_item

    if max_pages <= 0 or page_size <= 0:
        raise ValueError("max_pages and page_size must be positive")
    page_limit = min(max_pages, EUDR_METERING_MAX_PAGES_PER_TICK)
    item_limit = min(page_size, EUDR_METERING_PAGE_SIZE)
    cursor_doc = read_item("orgs", EUDR_METERING_CURSOR_ID, EUDR_METERING_CURSOR_PARTITION)
    continuation = cursor_doc.get("continuation_token") if cursor_doc else None
    query = "SELECT * FROM c WHERE c.doc_type = 'org' AND c.eudr_metering_retryable = true"
    attempted = 0

    for _ in range(page_limit):
        page, next_continuation = query_items_page(
            "orgs",
            query,
            continuation_token=continuation,
            max_item_count=item_limit,
        )
        for org in page:
            if attempted >= page_limit * item_limit:
                break
            instance_id = _next_retryable_metering_instance(org)
            if instance_id is None:
                continue
            attempted += 1
            try:
                if _advance_metering_fairness_cursor(org_id=org["org_id"], instance_id=instance_id):
                    retry_pending_eudr_metering(org_id=org["org_id"], instance_id=instance_id)
            except Exception as exc:
                logger.error(
                    "EUDR metering retry item failed org=%s instance=%s error_type=%s",
                    org["org_id"],
                    instance_id,
                    type(exc).__name__,
                )

        continuation = next_continuation
        upsert_item(
            "orgs",
            {
                "id": EUDR_METERING_CURSOR_ID,
                "org_id": EUDR_METERING_CURSOR_PARTITION,
                "doc_type": "eudr_metering_cursor",
                "continuation_token": continuation,
            },
        )
        if continuation is None:
            break
    logger.info("EUDR metering drain attempted=%d pages<=%d", attempted, page_limit)
    return attempted


def finalize_run(  # noqa: C901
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
    before reaching ``reserve_run``). Completed EUDR runs also increment
    the org's lifetime parcel counter and emit a Stripe metered usage
    event keyed to the durable instance id.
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

        usage = org.get("usage")
        if not usage:
            logger.warning(
                "finalize_run org=%s instance=%s: no usage block — ignoring",
                org_id,
                instance_id,
            )
            return

        if instance_id in usage.get("finalized_instance_ids", []):
            return

        reservation = usage.get("reservations", {}).get(instance_id)
        if not reservation:
            logger.warning(
                "finalize_run org=%s instance=%s: no matching reservation — ignoring",
                org_id,
                instance_id,
            )
            return

        n = int(reservation["parcel_count"])
        res_user_id = reservation.get("user_id")
        is_eudr = reservation.get("is_eudr", False)
        usage["runs_reserved"] = max(0, int(usage.get("runs_reserved", 0)) - n)
        if status == "completed":
            usage["runs_completed"] = int(usage.get("runs_completed", 0)) + n
            if is_eudr:
                _record_completed_eudr_counters(org, n)
                _queue_completed_eudr_metering(
                    org=org,
                    reservation=reservation,
                    org_id=org_id,
                    instance_id=instance_id,
                    parcel_count=n,
                )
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
        if status == "completed" and is_eudr and instance_id in org.get(EUDR_METERING_OUTBOX, {}):
            try:
                retry_pending_eudr_metering(org_id=org_id, instance_id=instance_id)
            except Exception as exc:
                logger.error(
                    "finalize_run post-commit metering attempt failed org=%s instance=%s "
                    "error_type=%s; outbox retained",
                    org_id,
                    instance_id,
                    type(exc).__name__,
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
        reserved = completed = refunded = 0
        per_member_used: dict[str, int] = {}
    else:
        reserved = int(usage.get("runs_reserved", 0))
        completed = int(usage.get("runs_completed", 0))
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
        "refunded": refunded,
        "available": max(allowance - reserved - completed, 0),
        "per_member": per_member,
    }
