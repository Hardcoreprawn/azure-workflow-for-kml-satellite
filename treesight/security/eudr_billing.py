"""EUDR per-parcel metered billing (#613).

Org-scoped billing for EUDR compliance assessments:
- 2 lifetime free assessments per org (no card required)
- £49/month base subscription + £3/parcel metered overage
- Graduated tiers: 100+ £2.50, 500+ £1.80
- Only org owners can subscribe

Subscription state lives on the org document in the ``billing`` sub-dict.
The free-trial usage counter is stored separately at top level as
``org["eudr_assessments_used"]``.
"""

from __future__ import annotations

import logging
from typing import Any

from treesight.constants import (
    EUDR_FREE_ASSESSMENTS,
    EUDR_INCLUDED_PARCELS,
    EUDR_OVERAGE_BASE_RATE_GBP,
    EUDR_OVERAGE_TIERS,
)
from treesight.security.payment_provider import (
    EudrMeteringProvider,
    EudrMeteringResult,
    NullProvider,
    get_payment_provider,
)

logger = logging.getLogger(__name__)

_EUDR_EMULATION_TIERS: frozenset[str] = frozenset({"eudr_pro", "pro", "team", "enterprise"})


# ---------------------------------------------------------------------------
# Tier helpers
# ---------------------------------------------------------------------------


def eudr_unit_price_gbp(period_parcels_used: int) -> float:
    """Return the marginal £/parcel rate that applies at the given usage.

    Returns the base rate for usage below the first tier threshold and the
    discounted rate once the user has crossed each subsequent threshold.
    Tiers are defined in :data:`treesight.constants.EUDR_OVERAGE_TIERS`.
    """
    rate = EUDR_OVERAGE_BASE_RATE_GBP
    for threshold, tier_rate in EUDR_OVERAGE_TIERS:
        if period_parcels_used >= threshold:
            rate = tier_rate
    return rate


def eudr_next_tier(
    period_parcels_used: int,
) -> tuple[int, float] | tuple[None, None]:
    """Return ``(threshold, rate)`` for the next discount tier, or ``(None, None)``.

    The "next" tier is the lowest threshold the user has not yet crossed.
    Used by the usage payload to surface upgrade-incentive guidance.
    """
    for threshold, rate in EUDR_OVERAGE_TIERS:
        if period_parcels_used < threshold:
            return threshold, rate
    return None, None


def eudr_graduated_overage_gbp(period_parcels_used: int, included_parcels: int) -> float:
    """Compute the graduated overage charge for the current period.

    Splits overage parcels correctly across tier boundaries so that earlier
    parcels are charged at the higher base rate and later parcels at the
    discounted tier rates.  This matches the JS ``estimateTieredEudrOverage``
    behaviour and the EUDR pricing schedule documented in
    :data:`treesight.constants.EUDR_OVERAGE_TIERS`.

    For example, with 10 included parcels and 120 used:
    - overage = 110
    - parcels 11–100 (90 parcels) at £3.00 = £270
    - parcels 101–120 (20 parcels) at £2.50 = £50
    - total = £320  (not £275 which would wrongly apply £2.50 to all 110)
    """
    overage = max(period_parcels_used - included_parcels, 0)
    if overage <= 0:
        return 0.0

    # Overage begins after the included quota is exhausted.
    cursor = included_parcels
    remaining = overage
    total = 0.0

    # Walk the band boundaries: base rate up to the first tier threshold,
    # then each subsequent tier rate.
    thresholds: list[tuple[int | None, float]] = [(threshold, rate) for threshold, rate in EUDR_OVERAGE_TIERS]
    upper_limits = [t for t, _ in thresholds] + [None]
    rates = [EUDR_OVERAGE_BASE_RATE_GBP] + [r for _, r in thresholds]

    for upper, rate in zip(upper_limits, rates, strict=False):
        if remaining <= 0:
            break
        band = remaining if upper is None else max(min(upper - cursor, remaining), 0)
        total += band * rate
        cursor += band
        remaining -= band

    return round(total, 2)


# ---------------------------------------------------------------------------
# Free trial
# ---------------------------------------------------------------------------


def get_eudr_trial_remaining(org_id: str) -> int:
    """Return how many free EUDR assessments this org has left."""
    from treesight.security.orgs import get_org

    org = get_org(org_id)
    if not org:
        return 0
    used = org.get("eudr_assessments_used", 0)
    return max(EUDR_FREE_ASSESSMENTS - used, 0)


def consume_eudr_trial(org_id: str) -> None:
    """Consume one free EUDR trial assessment for the org.

    Raises ValueError if the org doesn't exist or the trial is exhausted.
    """
    from treesight.security.orgs import get_org
    from treesight.storage.cosmos import upsert_item

    org = get_org(org_id)
    if not org:
        raise ValueError(f"Org {org_id} not found")

    used = org.get("eudr_assessments_used", 0)
    if used >= EUDR_FREE_ASSESSMENTS:
        raise ValueError(f"Org {org_id} free trial exhausted ({used}/{EUDR_FREE_ASSESSMENTS})")

    org["eudr_assessments_used"] = used + 1
    upsert_item("orgs", org)
    logger.info("EUDR trial consumed org=%s used=%d", org_id, used + 1)


# ---------------------------------------------------------------------------
# Entitlement check
# ---------------------------------------------------------------------------


def _has_active_eudr_subscription(billing: dict[str, Any]) -> bool:
    """Return True when org billing has an active EUDR Pro subscription."""
    return billing.get("eudr_status") == "active" and billing.get("eudr_tier") == "eudr_pro"


def _has_emulated_eudr_access(user_id: str | None) -> bool:
    """Return True when user has active paid-tier emulation for EUDR testing."""
    if not user_id:
        return False

    from treesight.security.billing import get_effective_subscription

    sub = get_effective_subscription(user_id)
    tier = str(sub.get("tier", "")).strip().lower()
    status = str(sub.get("status", "")).strip().lower()
    return bool(sub.get("emulated")) and status == "active" and tier in _EUDR_EMULATION_TIERS


def check_eudr_entitlement(org_id: str, *, user_id: str | None = None) -> dict[str, Any]:
    """Check whether an org can submit an EUDR assessment.

    Returns a dict with ``allowed`` (bool) and ``reason`` (str).
    """
    del user_id  # Reserved for compatibility with existing call sites.

    from treesight.billing.accounting import OrgNotFoundError, get_pool_status

    try:
        status = get_pool_status(org_id)
    except OrgNotFoundError:
        return {"allowed": False, "reason": "org_not_found"}

    available = int(status.get("available", 0) or 0)
    if available > 0:
        return {"allowed": True, "reason": "pool_available"}
    return {"allowed": False, "reason": "pool_exhausted"}


# ---------------------------------------------------------------------------
# Billing status
# ---------------------------------------------------------------------------


def get_eudr_billing_status(
    org_id: str,
    *,
    user_id: str | None = None,
    org: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return EUDR billing status for the frontend."""
    del user_id  # Reserved for compatibility with existing call sites.

    from treesight.billing.accounting import OrgNotFoundError, get_pool_status
    from treesight.security.orgs import get_org

    if not org_id:
        # No org to look up (e.g. an anonymous caller with no org
        # membership) — an empty id can never resolve to a real org, so
        # skip the storage round-trip rather than querying for it (#1260).
        return {
            "plan": "none",
            "subscribed": False,
            "assessments_used": 0,
            "trial_remaining": 0,
            "period_parcels_used": 0,
            "included_parcels": EUDR_INCLUDED_PARCELS,
            "overage_parcels": 0,
        }

    org = org if org is not None else get_org(org_id)
    if not org:
        return {
            "plan": "none",
            "subscribed": False,
            "assessments_used": 0,
            "trial_remaining": 0,
            "period_parcels_used": 0,
            "included_parcels": EUDR_INCLUDED_PARCELS,
            "overage_parcels": 0,
        }

    try:
        pool = get_pool_status(org_id)
    except OrgNotFoundError:
        pool = {
            "allowance": 0,
            "available": 0,
            "completed": 0,
            "reserved": 0,
        }

    billing = org.get("billing", {})
    allowance = int(pool.get("allowance", 0) or 0)
    available = int(pool.get("available", 0) or 0)
    used = max(allowance - available, 0)
    period_parcels = int(pool.get("completed", 0) or 0) + int(pool.get("reserved", 0) or 0)
    overage = max(period_parcels - allowance, 0)

    has_active_sub = _has_active_eudr_subscription(billing)
    return {
        "plan": "eudr_pro" if has_active_sub else "parcel_pool",
        "subscribed": has_active_sub,
        "assessments_used": used,
        "trial_remaining": available,
        "period_parcels_used": period_parcels,
        "included_parcels": allowance,
        "overage_parcels": overage,
        "stripe_customer_id": billing.get("stripe_customer_id"),
    }


# ---------------------------------------------------------------------------
# Subscription management
# ---------------------------------------------------------------------------


def save_eudr_subscription(
    org_id: str,
    *,
    tier: str,
    status: str,
    stripe_customer_id: str | None = None,
    stripe_subscription_id: str | None = None,
    stripe_subscription_item_id: str | None = None,
) -> None:
    """Persist EUDR subscription state on the org document."""
    from treesight.security.orgs import get_org
    from treesight.storage.cosmos import upsert_item

    org = get_org(org_id)
    if not org:
        raise ValueError(f"Org {org_id} not found")

    billing = org.get("billing", {})
    billing["eudr_tier"] = tier
    billing["eudr_status"] = status
    if stripe_customer_id:
        billing["stripe_customer_id"] = stripe_customer_id
    if stripe_subscription_id:
        billing["stripe_subscription_id"] = stripe_subscription_id
    if stripe_subscription_item_id:
        billing["stripe_subscription_item_id"] = stripe_subscription_item_id
    org["billing"] = billing
    upsert_item("orgs", org)
    logger.info(
        "EUDR subscription saved org=%s tier=%s status=%s",
        org_id,
        tier,
        status,
    )


# ---------------------------------------------------------------------------
# Stripe usage reporting
# ---------------------------------------------------------------------------


def report_eudr_stripe_usage(
    org_id: str,
    *,
    subscription_item_id: str | None,
    parcel_count: int,
    idempotency_key: str,
    event_timestamp: str,
) -> EudrMeteringResult:
    """Report metered parcel usage to Stripe.

    EUDR outbox callers pass the original subscription item and event time;
    this required-billing facade never consults current billing state to
    retarget a retry. Non-billable completions do not call it.
    """
    provider = get_payment_provider()
    if not isinstance(subscription_item_id, str) or not subscription_item_id.strip():
        return EudrMeteringResult(status="permanent_failure", reason="missing_original_subscription_item")
    if parcel_count <= 0 or not idempotency_key or not event_timestamp:
        return EudrMeteringResult(status="permanent_failure", reason="invalid_pinned_metering_payload")
    if isinstance(provider, NullProvider):
        result = provider.report_eudr_usage(
            user_id=org_id,
            subscription_item_id=subscription_item_id,
            quantity=parcel_count,
            idempotency_key=idempotency_key,
            event_timestamp=event_timestamp,
        )
    elif not isinstance(provider, EudrMeteringProvider):
        return EudrMeteringResult(status="permanent_failure", reason="provider_lacks_eudr_metering_support")
    else:
        result = provider.report_eudr_usage(
            user_id=org_id,
            subscription_item_id=subscription_item_id,
            quantity=parcel_count,
            idempotency_key=idempotency_key,
            event_timestamp=event_timestamp,
        )
    if not isinstance(result, EudrMeteringResult):
        return EudrMeteringResult(status="permanent_failure", reason="invalid_provider_result")
    return result


# ---------------------------------------------------------------------------
# Owner check
# ---------------------------------------------------------------------------


def is_org_owner(org_id: str, user_id: str) -> bool:
    """Return True if user_id is an owner of the org."""
    from treesight.security.orgs import get_org

    org = get_org(org_id)
    if not org:
        return False
    members = org.get("members", [])
    return any(m.get("user_id") == user_id and m.get("role") == "owner" for m in members)
