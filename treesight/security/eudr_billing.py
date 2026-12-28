"""EUDR org usage status and local shadow-pricing calculations."""

from __future__ import annotations

from typing import Any

from treesight.constants import (
    EUDR_INCLUDED_PARCELS,
    EUDR_OVERAGE_BASE_RATE_GBP,
    EUDR_OVERAGE_TIERS,
)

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
    """Compute the graduated shadow overage estimate for the current period.

    Splits overage parcels correctly across tier boundaries so that earlier
    parcels are charged at the higher base rate and later parcels at the
    discounted tier rates.  This matches the JS ``estimateTieredEudrOverage``
    behaviour and the EUDR pricing schedule documented in
    :data:`treesight.constants.EUDR_OVERAGE_TIERS`.

    For example, with 10 included parcels and 120 used:
    - overage = 110
    - parcels 11–100 (90 parcels) at £3.00 = £270 estimated
    - parcels 101–120 (20 parcels) at £2.50 = £50 estimated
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
            "org_id": "",
            "billing_mode": "free_pilot",
            "chargeable": False,
            "period_start": None,
            "period_end": None,
            "period_parcels_used": 0,
            "included_parcels": EUDR_INCLUDED_PARCELS,
            "quota_allowance": 0,
            "quota_remaining": 0,
            "overage_parcels": 0,
            "quota_overage_parcels": 0,
        }

    org = org if org is not None else get_org(org_id)
    if not org:
        return {
            "plan": "none",
            "org_id": org_id,
            "billing_mode": "free_pilot",
            "chargeable": False,
            "period_start": None,
            "period_end": None,
            "period_parcels_used": 0,
            "included_parcels": EUDR_INCLUDED_PARCELS,
            "quota_allowance": 0,
            "quota_remaining": 0,
            "overage_parcels": 0,
            "quota_overage_parcels": 0,
        }

    try:
        pool = get_pool_status(org_id)
    except OrgNotFoundError:
        pool = {
            "allowance": 0,
            "available": 0,
            "completed": 0,
            "reserved": 0,
            "eudr_completed": 0,
            "eudr_reserved": 0,
        }

    allowance = int(pool.get("allowance", 0) or 0)
    available = int(pool.get("available", 0) or 0)
    total_period_parcels = int(pool.get("completed", 0) or 0) + int(pool.get("reserved", 0) or 0)
    period_parcels = int(pool.get("eudr_completed", 0) or 0) + int(pool.get("eudr_reserved", 0) or 0)
    overage = max(period_parcels - EUDR_INCLUDED_PARCELS, 0)
    quota_overage = max(total_period_parcels - allowance, 0)

    return {
        "plan": "free_pilot",
        "org_id": str(org.get("org_id", org_id)),
        "billing_mode": "free_pilot",
        "chargeable": False,
        "period_start": str(pool.get("period_start", "")),
        "period_end": str(pool.get("period_end", "")),
        "period_parcels_used": period_parcels,
        "included_parcels": EUDR_INCLUDED_PARCELS,
        "quota_allowance": allowance,
        "quota_remaining": available,
        "overage_parcels": overage,
        "quota_overage_parcels": quota_overage,
    }
