"""Tests for EUDR org quotas and local shadow pricing during the free pilot.

EUDR billing is org-scoped:
- Org pool usage controls monthly quota.
- Shadow prices use 10 included parcels and graduated overage.
- No payment is collected during the pilot.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

_GET_ORG = "treesight.security.orgs.get_org"


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# §1.5 — Graduated overage tier helpers (#793)
# ---------------------------------------------------------------------------


class TestEudrUnitPriceGbp:
    """Marginal £/parcel rate selection across tier boundaries."""

    @pytest.mark.parametrize(
        "usage,expected_rate",
        [
            (0, 3.0),  # No usage → base rate applies
            (50, 3.0),  # Below first tier
            (99, 3.0),  # Just below first tier threshold
            (100, 2.50),  # At first tier threshold
            (250, 2.50),  # Mid first tier
            (499, 2.50),  # Just below second tier
            (500, 1.80),  # At second tier threshold
            (5000, 1.80),  # Well above all tiers
        ],
    )
    def test_returns_rate_for_usage_level(self, usage, expected_rate):
        from treesight.security.eudr_billing import eudr_unit_price_gbp

        assert eudr_unit_price_gbp(usage) == expected_rate


class TestEudrNextTier:
    """Next tier guidance returns the lowest unmet threshold."""

    def test_below_first_tier_returns_first_tier(self):
        from treesight.security.eudr_billing import eudr_next_tier

        assert eudr_next_tier(0) == (100, 2.50)
        assert eudr_next_tier(99) == (100, 2.50)

    def test_at_first_tier_returns_second_tier(self):
        from treesight.security.eudr_billing import eudr_next_tier

        assert eudr_next_tier(100) == (500, 1.80)
        assert eudr_next_tier(499) == (500, 1.80)

    def test_at_or_above_top_tier_returns_none(self):
        from treesight.security.eudr_billing import eudr_next_tier

        assert eudr_next_tier(500) == (None, None)
        assert eudr_next_tier(10_000) == (None, None)


class TestEudrGraduatedOverage:
    """Graduated overage computation splits charges across tier boundaries."""

    def test_no_overage_returns_zero(self):
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(10, 10) == 0.0
        assert eudr_graduated_overage_gbp(5, 10) == 0.0

    def test_all_in_base_band(self):
        # 47 used, 10 included → 37 overage, all below threshold 100 → 37 × £3 = £111
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(47, 10) == 111.0

    def test_crosses_100_threshold(self):
        # 120 used, 10 included → 110 overage: 90 × £3 (11-100) + 20 × £2.50 (101-120) = £320
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(120, 10) == 320.0

    def test_already_above_100(self):
        # 140 used, 10 included → 130 overage; already above 100 so all at £2.50
        # 90 × £3.00 (11-100) + 40 × £2.50 (101-140) = 270 + 100 = £370
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(140, 10) == 370.0

    def test_crosses_500_threshold(self):
        # 510 used, 10 included → 500 overage
        # parcels 11-100 (90 × £3.00) + 101-500 (400 × £2.50) + 501-510 (10 × £1.80)
        # = 270 + 1000 + 18 = £1288
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(510, 10) == 1288.0

    def test_already_above_500(self):
        # 520 used, 10 included → 510 overage; 500 parcels above threshold
        # 90 × £3.00 + 400 × £2.50 + 20 × £1.80 = 270 + 1000 + 36 = £1306
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(520, 10) == 1306.0

    def test_included_edge_exact(self):
        # Exactly at the included quota — no overage
        from treesight.security.eudr_billing import eudr_graduated_overage_gbp

        assert eudr_graduated_overage_gbp(10, 10) == 0.0


# ---------------------------------------------------------------------------
# §3 — EUDR billing status
# ---------------------------------------------------------------------------


class TestGetEudrBillingStatus:
    """Billing status payload for the EUDR frontend."""

    @patch("treesight.billing.accounting.get_pool_status")
    @patch(_GET_ORG)
    def test_status_uses_pool_counters(self, mock_get_org, mock_pool):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {"stripe_customer_id": "cus_abc"},
        }
        mock_pool.return_value = {
            "period_start": "2026-12-01T00:00:00+00:00",
            "period_end": "2027-01-01T00:00:00+00:00",
            "allowance": 12,
            "available": 5,
            "completed": 6,
            "reserved": 1,
            "eudr_completed": 2,
            "eudr_reserved": 1,
        }
        status = get_eudr_billing_status("org-1")
        assert status["plan"] == "free_pilot"
        assert status["org_id"] == "org-1"
        assert status["period_start"] == "2026-12-01T00:00:00+00:00"
        assert status["period_end"] == "2027-01-01T00:00:00+00:00"
        assert status["quota_remaining"] == 5
        assert status["included_parcels"] == 10
        assert status["quota_allowance"] == 12
        assert status["quota_remaining"] == 5
        assert status["period_parcels_used"] == 3
        assert status["overage_parcels"] == 0
        assert status["billing_mode"] == "free_pilot"
        assert status["chargeable"] is False

    @patch("treesight.billing.accounting.get_pool_status")
    @patch(_GET_ORG)
    def test_status_reports_overage_when_reserved_plus_completed_exceeds_allowance(self, mock_get_org, mock_pool):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {},
        }
        mock_pool.return_value = {
            "allowance": 8,
            "available": 0,
            "completed": 7,
            "reserved": 3,
            "eudr_completed": 7,
            "eudr_reserved": 3,
        }
        status = get_eudr_billing_status("org-1")
        assert status["period_parcels_used"] == 10
        assert status["overage_parcels"] == 0
        assert status["quota_overage_parcels"] == 2

    def test_status_uses_supplied_org_snapshot_without_refetching(self):
        from treesight.security.eudr_billing import get_eudr_billing_status

        org = {
            "org_id": "org-1",
            "billing": {},
        }
        with (
            patch(_GET_ORG) as mock_get_org,
            patch(
                "treesight.billing.accounting.get_pool_status",
                return_value={"allowance": 10, "available": 10, "completed": 0, "reserved": 0},
            ),
        ):
            status = get_eudr_billing_status("org-1", org=org)

        assert status["plan"] == "free_pilot"
        mock_get_org.assert_not_called()

    @patch("treesight.billing.accounting.get_pool_status")
    @patch(_GET_ORG)
    def test_status_is_free_pilot_and_contains_no_provider_identity(self, mock_get_org, mock_pool):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {},
        }
        mock_pool.return_value = {
            "allowance": 5,
            "available": 3,
            "completed": 2,
            "reserved": 0,
        }

        status = get_eudr_billing_status("org-1")

        assert status["billing_mode"] == "free_pilot"
        assert status["chargeable"] is False
        assert status["quota_remaining"] == 3
        assert "stripe_customer_id" not in status

    @patch(_GET_ORG)
    def test_nonexistent_org_returns_empty(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = None
        status = get_eudr_billing_status("missing")
        assert status["plan"] == "none"
        assert status["billing_mode"] == "free_pilot"
        assert status["chargeable"] is False

    @patch(_GET_ORG)
    def test_empty_org_id_returns_empty_without_hitting_storage(self, mock_get_org):
        """Callers pass "" when the caller has no org (e.g. anonymous local
        dev users, #1260). Querying storage for an org_id that's known to
        be empty is always wasted work, and crashes in environments where
        storage isn't configured at all (COSMOS_ENDPOINT unset)."""
        from treesight.security.eudr_billing import get_eudr_billing_status

        status = get_eudr_billing_status("")
        assert status["plan"] == "none"
        assert status["billing_mode"] == "free_pilot"
        assert status["chargeable"] is False
        mock_get_org.assert_not_called()


# ---------------------------------------------------------------------------
