"""Tests for EUDR per-parcel metered Stripe billing (#613).

EUDR billing is org-scoped:
- 2 lifetime free assessments per org (no card required)
- £49/month base subscription with 10 included parcels
- Graduated metered overage: £3 (11-100), £2.50 (101-500), £1.80 (501+)
- Only org owners can subscribe
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from treesight.billing.accounting import OrgNotFoundError
from treesight.constants import EUDR_FREE_ASSESSMENTS

_UPSERT_ITEM = "treesight.storage.cosmos.upsert_item"
_GET_ORG = "treesight.security.orgs.get_org"


# ---------------------------------------------------------------------------
# §1 — Free trial (org-scoped)
# ---------------------------------------------------------------------------


class TestEudrFreeTrial:
    """The free trial gives 2 lifetime parcel assessments per org."""

    @patch(_GET_ORG)
    def test_new_org_has_trial_remaining(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_trial_remaining

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "eudr_assessments_used": 0,
        }
        assert get_eudr_trial_remaining("org-1") == EUDR_FREE_ASSESSMENTS

    @patch(_GET_ORG)
    def test_one_used_has_one_remaining(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_trial_remaining

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "eudr_assessments_used": 1,
        }
        assert get_eudr_trial_remaining("org-1") == 1

    @patch(_GET_ORG)
    def test_two_used_has_zero_remaining(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_trial_remaining

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "eudr_assessments_used": 2,
        }
        assert get_eudr_trial_remaining("org-1") == 0

    @patch(_GET_ORG)
    def test_missing_counter_treated_as_zero(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_trial_remaining

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
        }
        assert get_eudr_trial_remaining("org-1") == EUDR_FREE_ASSESSMENTS

    @patch(_GET_ORG)
    def test_nonexistent_org_returns_zero(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_trial_remaining

        mock_get_org.return_value = None
        assert get_eudr_trial_remaining("missing") == 0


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


class TestConsumeEudrTrial:
    """Consuming a trial assessment increments the org counter."""

    @patch("treesight.security.orgs.update_org_with_etag")
    def test_consumes_one_assessment(self, mock_mutate_org):
        from treesight.security.eudr_billing import consume_eudr_trial

        updated: dict = {}

        def mutate(_org_id, operation):
            updated.update(operation({"id": "org-1", "org_id": "org-1", "eudr_assessments_used": 0}))
            return updated

        mock_mutate_org.side_effect = mutate
        consume_eudr_trial("org-1")
        assert updated["eudr_assessments_used"] == 1

    @patch("treesight.security.orgs.update_org_with_etag")
    def test_raises_when_trial_exhausted(self, mock_mutate_org):
        from treesight.security.eudr_billing import consume_eudr_trial

        mock_mutate_org.side_effect = lambda _org_id, operation: operation(
            {"id": "org-1", "org_id": "org-1", "eudr_assessments_used": EUDR_FREE_ASSESSMENTS}
        )
        with pytest.raises(ValueError, match=r"free.*exhausted"):
            consume_eudr_trial("org-1")
        mock_mutate_org.assert_called_once()

    @patch("treesight.security.orgs.update_org_with_etag", return_value=None)
    def test_raises_for_nonexistent_org(self, mock_mutate_org):
        from treesight.security.eudr_billing import consume_eudr_trial

        with pytest.raises(ValueError, match="not found"):
            consume_eudr_trial("missing")
        mock_mutate_org.assert_called_once()


# ---------------------------------------------------------------------------
# §2 — Assessment entitlement check
# ---------------------------------------------------------------------------


class TestCheckEudrEntitlement:
    """Check whether an org can submit an EUDR assessment."""

    @patch("treesight.billing.accounting.get_pool_status")
    def test_pool_availability_allows_assessment(self, mock_pool):
        from treesight.security.eudr_billing import check_eudr_entitlement

        mock_pool.return_value = {"available": 4}
        result = check_eudr_entitlement("org-1")
        assert result["allowed"] is True
        assert result["reason"] == "pool_available"

    @patch("treesight.billing.accounting.get_pool_status")
    def test_pool_exhausted_blocks_assessment(self, mock_pool):
        from treesight.security.eudr_billing import check_eudr_entitlement

        mock_pool.return_value = {"available": 0}
        result = check_eudr_entitlement("org-1")
        assert result["allowed"] is False
        assert result["reason"] == "pool_exhausted"

    @patch(
        "treesight.billing.accounting.get_pool_status",
        side_effect=OrgNotFoundError(),
    )
    def test_missing_org_is_blocked(self, mock_pool):
        from treesight.security.eudr_billing import check_eudr_entitlement

        result = check_eudr_entitlement("org-1")
        assert result["allowed"] is False
        assert result["reason"] == "org_not_found"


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
            "allowance": 12,
            "available": 5,
            "completed": 6,
            "reserved": 1,
        }
        status = get_eudr_billing_status("org-1")
        assert status["plan"] == "parcel_pool"
        assert status["assessments_used"] == 7
        assert status["trial_remaining"] == 5
        assert status["subscribed"] is False
        assert status["included_parcels"] == 12
        assert status["period_parcels_used"] == 7
        assert status["overage_parcels"] == 0
        assert status["stripe_customer_id"] == "cus_abc"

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
        }
        status = get_eudr_billing_status("org-1")
        assert status["period_parcels_used"] == 10
        assert status["overage_parcels"] == 2

    def test_status_uses_supplied_org_snapshot_without_refetching(self):
        from treesight.security.eudr_billing import get_eudr_billing_status

        org = {
            "org_id": "org-1",
            "billing": {"eudr_status": "active", "eudr_tier": "eudr_pro"},
        }
        with (
            patch(_GET_ORG) as mock_get_org,
            patch(
                "treesight.billing.accounting.get_pool_status",
                return_value={"allowance": 10, "available": 10, "completed": 0, "reserved": 0},
            ),
        ):
            status = get_eudr_billing_status("org-1", org=org)

        assert status["plan"] == "eudr_pro"
        mock_get_org.assert_not_called()

    @patch(_GET_ORG)
    def test_nonexistent_org_returns_empty(self, mock_get_org):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = None
        status = get_eudr_billing_status("missing")
        assert status["plan"] == "none"
        assert status["subscribed"] is False

    @patch(_GET_ORG)
    def test_empty_org_id_returns_empty_without_hitting_storage(self, mock_get_org):
        """Callers pass "" when the caller has no org (e.g. anonymous local
        dev users, #1260). Querying storage for an org_id that's known to
        be empty is always wasted work, and crashes in environments where
        storage isn't configured at all (COSMOS_ENDPOINT unset)."""
        from treesight.security.eudr_billing import get_eudr_billing_status

        status = get_eudr_billing_status("")
        assert status["plan"] == "none"
        assert status["subscribed"] is False
        mock_get_org.assert_not_called()

    @patch("treesight.billing.accounting.get_pool_status")
    @patch(_GET_ORG)
    def test_active_eudr_pro_subscription_sets_subscribed_and_plan(self, mock_get_org, mock_pool):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {
                "eudr_status": "active",
                "eudr_tier": "eudr_pro",
                "stripe_customer_id": "cus_eudr",
            },
        }
        mock_pool.return_value = {
            "allowance": 10,
            "available": 5,
            "completed": 5,
            "reserved": 0,
        }
        status = get_eudr_billing_status("org-1")
        assert status["plan"] == "eudr_pro"
        assert status["subscribed"] is True
        assert status["stripe_customer_id"] == "cus_eudr"

    @patch("treesight.billing.accounting.get_pool_status")
    @patch(_GET_ORG)
    def test_canceled_eudr_subscription_returns_subscribed_false(self, mock_get_org, mock_pool):
        from treesight.security.eudr_billing import get_eudr_billing_status

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {
                "eudr_status": "canceled",
                "eudr_tier": "eudr_pro",
            },
        }
        mock_pool.return_value = {
            "allowance": 10,
            "available": 0,
            "completed": 10,
            "reserved": 0,
        }
        status = get_eudr_billing_status("org-1")
        assert status["subscribed"] is False
        assert status["plan"] == "parcel_pool"


# ---------------------------------------------------------------------------
# §4 — Save EUDR subscription on org
# ---------------------------------------------------------------------------


class TestSaveEudrSubscription:
    """Saving an EUDR subscription updates the org billing fields."""

    @patch("treesight.security.orgs.update_org_with_etag")
    def test_saves_subscription_fields(self, mock_mutate_org):
        from treesight.security.eudr_billing import save_eudr_subscription

        updated: dict = {}

        def mutate(_org_id, operation):
            updated.update(operation({"id": "org-1", "org_id": "org-1", "billing": {}}))
            return updated

        mock_mutate_org.side_effect = mutate
        save_eudr_subscription(
            "org-1",
            tier="eudr_pro",
            status="active",
            stripe_customer_id="cus_abc",
            stripe_subscription_id="sub_123",
        )
        doc = updated
        assert doc["billing"]["eudr_tier"] == "eudr_pro"
        assert doc["billing"]["eudr_status"] == "active"
        assert doc["billing"]["stripe_customer_id"] == "cus_abc"
        assert doc["billing"]["stripe_subscription_id"] == "sub_123"

    @patch("treesight.security.orgs.update_org_with_etag", return_value=None)
    def test_raises_for_nonexistent_org(self, mock_mutate_org):
        from treesight.security.eudr_billing import save_eudr_subscription

        with pytest.raises(ValueError, match="not found"):
            save_eudr_subscription("missing", tier="eudr_pro", status="active")
        mock_mutate_org.assert_called_once()


@pytest.mark.parametrize("operation", ["consume_trial", "save_subscription"])
def test_eudr_org_updates_retry_and_preserve_concurrent_membership_state(operation):
    from copy import deepcopy

    from treesight.security.eudr_billing import consume_eudr_trial, save_eudr_subscription
    from treesight.storage.cosmos import EtagPreconditionFailedError

    class OrgContainer:
        def __init__(self):
            self.document = {
                "id": "org-race",
                "org_id": "org-race",
                "eudr_assessments_used": 0,
                "billing": {},
                "members": [{"user_id": "alias", "email": "shared@example.com"}],
            }
            self.version = 1
            self.race_triggered = False
            self.upsert_calls = 0
            self.replace_calls = 0

        def read_item(self, *, item, partition_key):
            document = deepcopy(self.document)
            document["_etag"] = str(self.version)
            return document

        def upsert_item(self, document):
            self.upsert_calls += 1
            self.document["members"][0]["_email_recovery_disabled"] = True
            self.version += 1
            self.document = deepcopy(document)
            self.version += 1
            return self.document

    container = OrgContainer()

    def read_item_with_etag(_container_name, _item_id, _partition_key):
        document = deepcopy(container.document)
        document["_etag"] = str(container.version)
        return document, str(container.version)

    def replace_item_with_etag(_container_name, document, *, etag):
        container.replace_calls += 1
        if not container.race_triggered:
            container.race_triggered = True
            container.document["members"][0]["_email_recovery_disabled"] = True
            container.version += 1
        if etag != str(container.version):
            raise EtagPreconditionFailedError("Concurrent membership update won")
        container.document = deepcopy(document)
        container.version += 1
        return container.document

    with (
        patch("treesight.storage.cosmos.get_container", return_value=container),
        patch("treesight.storage.cosmos.read_item_with_etag", side_effect=read_item_with_etag),
        patch("treesight.storage.cosmos.replace_item_with_etag", side_effect=replace_item_with_etag),
    ):
        if operation == "consume_trial":
            consume_eudr_trial("org-race")
        else:
            save_eudr_subscription("org-race", tier="eudr_pro", status="active")

    assert container.document["members"][0]["_email_recovery_disabled"] is True
    assert container.upsert_calls == 0
    assert container.replace_calls == 2
    if operation == "consume_trial":
        assert container.document["eudr_assessments_used"] == 1
    else:
        assert container.document["billing"]["eudr_tier"] == "eudr_pro"


# ---------------------------------------------------------------------------
# §5 — EUDR Stripe usage reporting
# ---------------------------------------------------------------------------


class TestReportEudrStripeUsage:
    """Metered usage reported to Stripe after parcel enrichment completes."""

    @patch("treesight.security.payment_provider.get_payment_provider")
    @patch(_UPSERT_ITEM)
    @patch(_GET_ORG)
    def test_reports_metered_usage_to_stripe(self, mock_get_org, mock_upsert, mock_provider):
        from treesight.security.eudr_billing import report_eudr_stripe_usage

        provider = MagicMock()
        provider.report_usage.return_value = "ur_123"
        mock_provider.return_value = provider

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {
                "eudr_tier": "eudr_pro",
                "eudr_status": "active",
                "stripe_subscription_item_id": "si_123",
            },
        }

        result = report_eudr_stripe_usage(
            "org-1",
            parcel_count=3,
            idempotency_key="run-abc",
        )
        assert result == "ur_123"
        provider.report_usage.assert_called_once_with(
            user_id="org-1",
            subscription_item_id="si_123",
            quantity=3,
            idempotency_key="run-abc",
        )

    @patch("treesight.security.payment_provider.get_payment_provider")
    @patch(_GET_ORG)
    def test_skips_reporting_for_free_trial(self, mock_get_org, mock_provider):
        from treesight.security.eudr_billing import report_eudr_stripe_usage

        provider = MagicMock()
        mock_provider.return_value = provider

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {},
        }

        result = report_eudr_stripe_usage(
            "org-1",
            parcel_count=1,
            idempotency_key="run-abc",
        )
        assert result is None
        provider.report_usage.assert_not_called()

    @patch("treesight.security.payment_provider.get_payment_provider")
    @patch(_GET_ORG)
    def test_skips_reporting_without_subscription_item(self, mock_get_org, mock_provider):
        from treesight.security.eudr_billing import report_eudr_stripe_usage

        provider = MagicMock()
        mock_provider.return_value = provider

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "billing": {
                "eudr_tier": "eudr_pro",
                "eudr_status": "active",
            },
        }

        result = report_eudr_stripe_usage(
            "org-1",
            parcel_count=1,
            idempotency_key="run-abc",
        )
        assert result is None
        provider.report_usage.assert_not_called()


# ---------------------------------------------------------------------------
# §6 — Owner-only guard
# ---------------------------------------------------------------------------


class TestIsOrgOwner:
    """Subscribe is restricted to org owners."""

    @patch(_GET_ORG)
    def test_owner_is_recognised(self, mock_get_org):
        from treesight.security.eudr_billing import is_org_owner

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "members": [
                {"user_id": "u-owner", "role": "owner"},
                {"user_id": "u-member", "role": "member"},
            ],
        }
        assert is_org_owner("org-1", "u-owner") is True

    @patch(_GET_ORG)
    def test_member_is_not_owner(self, mock_get_org):
        from treesight.security.eudr_billing import is_org_owner

        mock_get_org.return_value = {
            "id": "org-1",
            "org_id": "org-1",
            "members": [
                {"user_id": "u-owner", "role": "owner"},
                {"user_id": "u-member", "role": "member"},
            ],
        }
        assert is_org_owner("org-1", "u-member") is False

    @patch(_GET_ORG)
    def test_nonexistent_org_returns_false(self, mock_get_org):
        from treesight.security.eudr_billing import is_org_owner

        mock_get_org.return_value = None
        assert is_org_owner("missing", "u-anyone") is False
