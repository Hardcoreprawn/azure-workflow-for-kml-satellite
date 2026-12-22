"""Billing ledger — run-level billing classification and lifecycle (#589).

Every pipeline run gets billing metadata written at submission and updated
on completion or failure.  The billing fields live on the ``RunRecord``
document in the Cosmos ``runs`` container.

The ledger is **provider-agnostic**: it calls the configured
``PaymentProvider`` for overage reporting/crediting.  Stripe is one
implementation; ``NullProvider`` is used when billing is unconfigured.
"""

from __future__ import annotations

import logging
from typing import Any

from treesight.security.redact import redact_user_id as _redact

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def classify_run(tier: str, runs_used: int, included_limit: int) -> dict[str, Any]:
    """Classify a run as included, overage, free, or demo.

    Parameters
    ----------
    tier:
        The normalised subscription tier at submission time.
    runs_used:
        Number of runs already consumed *before* this one.
    included_limit:
        The ``run_limit`` for the tier (included runs per period).

    Returns
    -------
    dict with ``billing_type`` and ``overage_unit_price``.
    """
    from treesight.security.billing import PLAN_CATALOG, normalize_tier

    tier = normalize_tier(tier)
    plan = PLAN_CATALOG.get(tier, PLAN_CATALOG["free"])

    if tier == "demo":
        return {"billing_type": "demo", "overage_unit_price": None}
    if tier == "free":
        return {"billing_type": "free", "overage_unit_price": None}

    if runs_used < included_limit:
        return {"billing_type": "included", "overage_unit_price": None}

    rate = plan.get("overage_rate")
    return {"billing_type": "overage", "overage_unit_price": rate}


# ---------------------------------------------------------------------------
# Lifecycle helpers — called by submission / orchestrator
# ---------------------------------------------------------------------------


def billing_fields_for_submission(user_id: str) -> dict[str, Any]:
    """Return billing fields to embed in a ``RunRecord`` at submission time.

    Reads the user's effective subscription and current usage to classify the
    run.  Returns a dict suitable for unpacking into the ``RunRecord``
    constructor.
    """
    from treesight.billing.accounting import compute_pool_allowance
    from treesight.security.billing import (
        get_effective_subscription,
        normalize_tier,
    )
    from treesight.security.orgs import get_user_org_strict

    sub = get_effective_subscription(user_id)
    tier = normalize_tier(sub.get("tier"))
    org = get_user_org_strict(user_id)
    if org is None:
        raise ValueError("Organization membership required")

    usage_raw = org.get("usage")
    malformed_usage = usage_raw is not None and not isinstance(usage_raw, dict)
    if malformed_usage:
        logger.warning(
            "Unexpected org usage shape for billing classification user=%s type=%s; using zeroed fallback",
            _redact(user_id),
            type(usage_raw).__name__,
        )
    usage: dict[str, Any] = usage_raw if isinstance(usage_raw, dict) else {}
    used_now = int(usage.get("runs_reserved", 0)) + int(usage.get("runs_completed", 0))
    included_limit = compute_pool_allowance(org)

    # ``reserve_run`` has already debited the current submission, so classify
    # using the run count immediately before this reservation. The ``-1``
    # assumes a single-parcel debit; multi-parcel submissions that would
    # straddle the allowance are hard-rejected by ``reserve_run`` before they
    # reach here, so a successful reservation is always within the pool.
    used_before = max(used_now - 1, 0)

    classification = classify_run(tier, used_before, included_limit)

    return {
        "tier_at_submission": tier,
        "billing_type": classification["billing_type"],
        "overage_unit_price": classification["overage_unit_price"],
        "billing_status": "pending",
    }


def complete_run_billing(user_id: str, instance_id: str) -> None:
    """Record completed run pricing locally without collecting payment."""
    from treesight.storage.cosmos import read_item, upsert_item

    doc = read_item("runs", instance_id, user_id)
    if not doc:
        logger.warning(
            "No run document found for billing completion instance=%s user=%s",
            instance_id,
            _redact(user_id),
        )
        return

    if doc.get("billing_status") == "shadow":
        logger.info("Run already shadow-accounted instance=%s — skipping", instance_id)
        return

    billing_type = doc.get("billing_type")
    doc["billing_status"] = "shadow"
    upsert_item("runs", doc)

    # Inline billing-type sanitisation — only literal strings reach the
    # logger.  CodeQL cannot trace taint through equality checks, so this
    # avoids the false-positive py/clear-text-logging-sensitive-data alert
    # that fires when the tainted ``billing_type`` (fetched via user_id)
    # is passed through a function call.
    if billing_type == "overage":
        logged_type = "overage"
    elif billing_type == "included":
        logged_type = "included"
    elif billing_type == "free":
        logged_type = "free"
    elif billing_type == "demo":
        logged_type = "demo"
    else:
        logged_type = "unknown"

    logger.info(
        "Billing completed instance=%s user=%s type=%s",
        instance_id,
        _redact(user_id),
        logged_type,
    )


def fail_run_billing(
    user_id: str,
    instance_id: str,
    *,
    reason: str = "pipeline_failure",
) -> None:
    """Mark a run as failed/refunded in the billing ledger.

    No payment is collected during the free pilot; failed work is recorded locally.
    """
    from treesight.storage.cosmos import read_item, upsert_item

    doc = read_item("runs", instance_id, user_id)
    if not doc:
        logger.warning(
            "No run document found for billing failure instance=%s user=%s",
            instance_id,
            _redact(user_id),
        )
        return

    previous_status = doc.get("billing_status")
    if previous_status == "refunded":
        logger.info(
            "Run already refunded instance=%s — skipping",
            instance_id,
        )
        return

    # Preserve estimated cost so refunded work can be tracked as wasted cost.
    estimated_cost_pence = doc.get("estimated_cost_pence")
    if estimated_cost_pence is not None:
        doc["wasted_cost_pence"] = estimated_cost_pence
    # (If estimated_cost_pence is missing, do not overwrite.)

    doc["billing_status"] = "refunded"
    doc["refund_reason"] = reason
    upsert_item("runs", doc)

    logger.info(
        "Billing refunded instance=%s user=%s reason=%s",
        instance_id,
        _redact(user_id),
        reason,
    )


# ---------------------------------------------------------------------------
# Retired payment provider integration
# ---------------------------------------------------------------------------
