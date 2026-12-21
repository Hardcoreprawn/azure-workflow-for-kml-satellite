"""Tests for treesight.security.billing_ledger — run-level billing (#589)."""

import logging
from unittest.mock import MagicMock, patch

import pytest

from treesight.security.billing_ledger import (
    billing_fields_for_submission,
    classify_run,
    complete_run_billing,
    fail_run_billing,
)

# Shared patch targets — billing_ledger does lazy imports from these modules.
_COSMOS_READ = "treesight.storage.cosmos.read_item"
_COSMOS_UPSERT = "treesight.storage.cosmos.upsert_item"
_GET_SUB = "treesight.security.billing.get_effective_subscription"
_GET_USER_ORG_STRICT = "treesight.security.orgs.get_user_org_strict"
_COMPUTE_POOL_ALLOWANCE = "treesight.billing.accounting.compute_pool_allowance"
_GET_PROVIDER = "treesight.security.payment_provider.get_payment_provider"


# ---------------------------------------------------------------------------
# classify_run
# ---------------------------------------------------------------------------


class TestClassifyRun:
    def test_demo_tier(self):
        result = classify_run("demo", 0, 3)
        assert result == {"billing_type": "demo", "overage_unit_price": None}

    def test_free_tier(self):
        result = classify_run("free", 5, 10)
        assert result == {"billing_type": "free", "overage_unit_price": None}

    def test_paid_included_run(self):
        """A Pro user on their 20th of 50 included runs."""
        result = classify_run("pro", 19, 50)
        assert result["billing_type"] == "included"
        assert result["overage_unit_price"] is None

    def test_paid_last_included_run(self):
        """A Pro user on their 50th run (index 49) — still included."""
        result = classify_run("pro", 49, 50)
        assert result["billing_type"] == "included"

    def test_paid_first_overage_run(self):
        """A Pro user on run 51 (50 used before this one) — overage."""
        result = classify_run("pro", 50, 50)
        assert result["billing_type"] == "overage"
        assert result["overage_unit_price"] == 0.80

    def test_starter_overage_rate(self):
        result = classify_run("starter", 20, 20)
        assert result["billing_type"] == "overage"
        assert result["overage_unit_price"] == 1.50

    def test_team_overage_rate(self):
        result = classify_run("team", 200, 200)
        assert result["billing_type"] == "overage"
        assert result["overage_unit_price"] == 0.50

    def test_enterprise_overage_has_no_rate(self):
        """Enterprise has no overage rate (unlimited included)."""
        result = classify_run("enterprise", 999, 1000)
        assert result["billing_type"] == "included"
        assert result["overage_unit_price"] is None

    def test_unknown_tier_falls_back_to_free(self):
        result = classify_run("nonexistent", 0, 10)
        assert result["billing_type"] == "free"


# ---------------------------------------------------------------------------
# billing_fields_for_submission
# ---------------------------------------------------------------------------


class TestBillingFieldsForSubmission:
    @patch(_COMPUTE_POOL_ALLOWANCE, return_value=10)
    @patch(_GET_USER_ORG_STRICT, return_value={"org_id": "org-1", "usage": {"runs_reserved": 1}})
    @patch(_GET_SUB)
    def test_free_user_classification_after_reservation(self, mock_sub, _mock_org, _mock_allowance):
        mock_sub.return_value = {"tier": "free", "status": "none"}

        fields = billing_fields_for_submission("u-free")

        assert fields["tier_at_submission"] == "free"
        assert fields["billing_type"] == "free"
        assert fields["overage_unit_price"] is None
        assert fields["billing_status"] == "pending"

    @patch(_COMPUTE_POOL_ALLOWANCE, return_value=50)
    @patch(_GET_USER_ORG_STRICT, return_value={"org_id": "org-1", "usage": {"runs_reserved": 10}})
    @patch(_GET_SUB)
    def test_pro_included_run(self, mock_sub, _mock_org, _mock_allowance):
        mock_sub.return_value = {"tier": "pro", "status": "active"}

        fields = billing_fields_for_submission("u-pro")

        assert fields["tier_at_submission"] == "pro"
        assert fields["billing_type"] == "included"
        assert fields["billing_status"] == "pending"

    @patch(_COMPUTE_POOL_ALLOWANCE, return_value=50)
    @patch(_GET_USER_ORG_STRICT, return_value={"org_id": "org-1", "usage": {"runs_reserved": 51}})
    @patch(_GET_SUB)
    def test_pro_overage_run(self, mock_sub, _mock_org, _mock_allowance):
        mock_sub.return_value = {"tier": "pro", "status": "active"}

        fields = billing_fields_for_submission("u-pro-over")

        assert fields["billing_type"] == "overage"
        assert fields["overage_unit_price"] == 0.80

    @patch(_GET_USER_ORG_STRICT, return_value=None)
    @patch(_GET_SUB)
    def test_orgless_pipeline_billing_is_rejected(self, mock_sub, _mock_org):
        mock_sub.return_value = {"tier": "pro", "status": "active"}

        with pytest.raises(ValueError, match="Organization membership required"):
            billing_fields_for_submission("u-orgless")

    @patch(_GET_USER_ORG_STRICT, side_effect=RuntimeError("membership store unavailable"))
    @patch(_GET_SUB)
    def test_membership_lookup_failure_stops_billing_classification(self, mock_sub, _mock_org):
        mock_sub.return_value = {"tier": "pro", "status": "active"}

        with pytest.raises(RuntimeError, match="membership store unavailable"):
            billing_fields_for_submission("u-pro")

    @patch(_COMPUTE_POOL_ALLOWANCE, return_value=50)
    @patch(_GET_USER_ORG_STRICT, return_value={"org_id": "org-1", "usage": [1, 2, 3]})
    @patch(_GET_SUB)
    def test_malformed_usage_falls_back_to_zeroed(self, mock_sub, _mock_org, _mock_allowance, caplog):
        """Non-dict ``usage`` must not crash — zeroed fallback plus a warning."""
        mock_sub.return_value = {"tier": "pro", "status": "active"}

        with caplog.at_level(logging.WARNING):
            fields = billing_fields_for_submission("u-bad-usage")

        assert fields["billing_type"] == "included"
        assert any("Unexpected org usage shape" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# complete_run_billing
# ---------------------------------------------------------------------------


class TestCompleteRunBilling:
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_marks_included_run_as_charged(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-1",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "pending",
        }

        complete_run_billing("u1", "inst-1")

        mock_upsert.assert_called_once()
        doc = mock_upsert.call_args[0][1]
        assert doc["billing_status"] == "charged"

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_skips_already_charged(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-1",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "charged",
            "payment_ref": None,
        }

        complete_run_billing("u1", "inst-1")

        mock_upsert.assert_not_called()

    @patch("treesight.security.billing_ledger._report_overage")
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_reports_overage_to_provider(self, mock_read, mock_upsert, mock_report):
        doc = {
            "id": "inst-2",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "pending",
            "tier_at_submission": "pro",
        }
        mock_read.return_value = doc
        # Simulate _report_overage setting payment_ref (provider succeeded)
        mock_report.side_effect = lambda uid, iid, d: d.__setitem__("payment_ref", "ur_123")

        complete_run_billing("u1", "inst-2")

        mock_report.assert_called_once_with("u1", "inst-2", doc)
        mock_upsert.assert_called_once()
        saved_doc = mock_upsert.call_args[0][1]
        assert saved_doc["billing_status"] == "charged"

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_handles_missing_document(self, mock_read, mock_upsert):
        mock_read.return_value = None

        complete_run_billing("u1", "inst-missing")

        mock_upsert.assert_not_called()

    @patch("treesight.security.billing_ledger._report_overage")
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_overage_raises_when_provider_fails(self, mock_read, mock_upsert, mock_report):
        """If _report_overage doesn't set payment_ref, RuntimeError raised for retry."""
        mock_read.return_value = {
            "id": "inst-fail",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "pending",
            "tier_at_submission": "pro",
        }
        # Provider returns None — no payment_ref set
        mock_report.side_effect = lambda uid, iid, d: None

        with pytest.raises(RuntimeError, match="Overage billing not confirmed"):
            complete_run_billing("u1", "inst-fail")

        mock_report.assert_called_once()
        mock_upsert.assert_not_called()


# ---------------------------------------------------------------------------
# fail_run_billing
# ---------------------------------------------------------------------------


class TestFailRunBilling:
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_sets_wasted_cost_on_refund(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-2",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "pending",
            "resource_summary": {"api_calls": 5},
            "estimated_cost_pence": 123.4,
        }

        fail_run_billing("u1", "inst-2", reason="manual_refund")

        mock_upsert.assert_called_once()
        doc = mock_upsert.call_args[0][1]
        assert doc["billing_status"] == "refunded"
        assert doc["refund_reason"] == "manual_refund"
        assert doc["wasted_cost_pence"] == 123.4
        assert doc["resource_summary"] == {"api_calls": 5}

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_does_not_set_wasted_cost_if_missing(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-3",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "pending",
        }

        fail_run_billing("u1", "inst-3", reason="manual_refund")

        mock_upsert.assert_called_once()
        doc = mock_upsert.call_args[0][1]
        assert doc["billing_status"] == "refunded"
        assert doc["refund_reason"] == "manual_refund"
        assert "wasted_cost_pence" not in doc

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_marks_pending_run_as_refunded(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-1",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "pending",
        }

        fail_run_billing("u1", "inst-1", reason="pipeline_failure")

        mock_upsert.assert_called_once()
        doc = mock_upsert.call_args[0][1]
        assert doc["billing_status"] == "refunded"
        assert doc["refund_reason"] == "pipeline_failure"

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_skips_already_refunded(self, mock_read, mock_upsert):
        mock_read.return_value = {
            "id": "inst-1",
            "user_id": "u1",
            "billing_type": "included",
            "billing_status": "refunded",
        }

        fail_run_billing("u1", "inst-1")

        mock_upsert.assert_not_called()

    @patch("treesight.security.billing_ledger._credit_overage")
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_credits_charged_overage_run(self, mock_read, mock_upsert, mock_credit):
        mock_read.return_value = {
            "id": "inst-3",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "charged",
            "tier_at_submission": "pro",
        }
        mock_credit.side_effect = lambda uid, iid, d, r: d.__setitem__("payment_ref", "cr_789")

        snapshots = []
        mock_upsert.side_effect = lambda coll, doc: snapshots.append(dict(doc))

        fail_run_billing("u1", "inst-3", reason="timeout")

        assert len(snapshots) == 2
        assert snapshots[0]["billing_status"] == "credit_pending"
        assert snapshots[1]["billing_status"] == "refunded"
        mock_credit.assert_called_once()

    @patch("treesight.security.billing_ledger._credit_overage")
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_no_credit_for_pending_overage(self, mock_read, mock_upsert, mock_credit):
        """Overage run that failed before being charged — no credit needed."""
        mock_read.return_value = {
            "id": "inst-4",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "pending",
        }

        fail_run_billing("u1", "inst-4", reason="pipeline_failure")

        mock_upsert.assert_called_once()
        mock_credit.assert_not_called()

    @patch("treesight.security.billing_ledger._credit_overage")
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_credit_failure_raises_for_retry(self, mock_read, mock_upsert, mock_credit):
        """If _credit_overage doesn't set payment_ref, RuntimeError for retry."""
        mock_read.return_value = {
            "id": "inst-5",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "charged",
            "tier_at_submission": "pro",
        }
        mock_credit.side_effect = lambda uid, iid, d, r: None

        with pytest.raises(RuntimeError, match="Overage credit not confirmed"):
            fail_run_billing("u1", "inst-5", reason="pipeline_failure")

        interim_doc = mock_upsert.call_args_list[0][0][1]
        assert interim_doc["billing_status"] == "credit_pending"

    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_handles_missing_document(self, mock_read, mock_upsert):
        mock_read.return_value = None

        fail_run_billing("u1", "inst-missing")

        mock_upsert.assert_not_called()


# ---------------------------------------------------------------------------
# Provider integration (_report_overage / _credit_overage)
# ---------------------------------------------------------------------------


class TestOverageProviderIntegration:
    @patch(_GET_PROVIDER)
    @patch(_GET_SUB)
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_report_overage_calls_provider(self, mock_read, mock_upsert, mock_sub, mock_provider_fn):
        mock_read.return_value = {
            "id": "inst-over",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "pending",
            "tier_at_submission": "pro",
        }
        mock_sub.return_value = {
            "tier": "pro",
            "status": "active",
            "stripe_subscription_item_id": "si_abc",
        }
        mock_provider = MagicMock()
        mock_provider.report_usage.return_value = "ur_123"
        mock_provider_fn.return_value = mock_provider

        complete_run_billing("u1", "inst-over")

        mock_provider.report_usage.assert_called_once_with(
            user_id="u1",
            subscription_item_id="si_abc",
            quantity=1,
            idempotency_key="overage-inst-over",
            metadata={"instance_id": "inst-over", "tier": "pro"},
        )
        # Verify payment_ref was saved
        final_doc = mock_upsert.call_args_list[-1][0][1]
        assert final_doc["payment_ref"] == "ur_123"

    @patch(_GET_PROVIDER)
    @patch(_GET_SUB)
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_credit_overage_calls_provider(self, mock_read, mock_upsert, mock_sub, mock_provider_fn):
        mock_read.return_value = {
            "id": "inst-credit",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "charged",
            "tier_at_submission": "pro",
        }
        mock_sub.return_value = {
            "tier": "pro",
            "status": "active",
            "stripe_subscription_item_id": "si_abc",
        }
        mock_provider = MagicMock()
        mock_provider.credit_usage.return_value = "cr_456"
        mock_provider_fn.return_value = mock_provider

        fail_run_billing("u1", "inst-credit", reason="timeout")

        mock_provider.credit_usage.assert_called_once_with(
            user_id="u1",
            subscription_item_id="si_abc",
            quantity=1,
            idempotency_key="credit-inst-credit",
            reason="timeout",
        )
        # credit_pending → refunded; payment_ref saved
        final_doc = mock_upsert.call_args_list[-1][0][1]
        assert final_doc["billing_status"] == "refunded"
        assert final_doc["payment_ref"] == "cr_456"

    @patch(_GET_PROVIDER)
    @patch(_GET_SUB)
    @patch(_COSMOS_UPSERT)
    @patch(_COSMOS_READ)
    def test_no_provider_call_without_stripe_sub(self, mock_read, mock_upsert, mock_sub, mock_provider_fn):
        mock_read.return_value = {
            "id": "inst-nosub",
            "user_id": "u1",
            "billing_type": "overage",
            "billing_status": "pending",
            "tier_at_submission": "pro",
        }
        mock_sub.return_value = {
            "tier": "pro",
            "status": "active",
            # No stripe_subscription_item_id
        }

        with pytest.raises(RuntimeError, match="Overage billing not confirmed"):
            complete_run_billing("u1", "inst-nosub")

        mock_provider_fn.assert_not_called()


# ---------------------------------------------------------------------------
# Shared redact helper
# ---------------------------------------------------------------------------


class TestRedactUserId:
    def test_returns_hash_prefix(self):
        from treesight.security.redact import redact_user_id

        result = redact_user_id("abcdefghij")
        assert result.startswith("u#")
        assert len(result) == 14  # "u#" + 12 hex chars
        # No raw PII leaks
        assert "abcdefgh" not in result

    def test_deterministic(self):
        from treesight.security.redact import redact_user_id

        assert redact_user_id("abc") == redact_user_id("abc")

    def test_different_ids_produce_different_hashes(self):
        from treesight.security.redact import redact_user_id

        assert redact_user_id("user-a") != redact_user_id("user-b")

    def test_empty_string(self):
        from treesight.security.redact import redact_user_id

        result = redact_user_id("")
        assert result.startswith("u#")
        assert len(result) == 14
