"""Tests for the unified org-pooled run accounting (issue #814 stage 1).

Stage 1 ships ``treesight.billing.accounting`` with no callers — these
tests are the contract. Wiring into ``/api/upload/token`` and the
orchestrator lands in stage 2 (#815/#816/#818).
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from treesight.billing.accounting import (
    AccountingError,
    ConcurrencyError,
    MemberCapExceededError,
    OrgNotFoundError,
    QuotaExhaustedError,
    Reservation,
    _current_period_bounds,
    compute_pool_allowance,
    finalize_run,
    get_pool_status,
    reserve_run,
)
from treesight.security.payment_provider import EudrMeteringResult

# ── Module-level patch targets ───────────────────────────────────────────

_READ_ETAG = "treesight.storage.cosmos.read_item_with_etag"
_REPLACE_ETAG = "treesight.storage.cosmos.replace_item_with_etag"
_GET_ORG = "treesight.security.orgs.get_org"
_GET_SUB = "treesight.security.billing.get_effective_subscription"


# ── Helpers ──────────────────────────────────────────────────────────────


def _org(
    *,
    org_id: str = "org-1",
    members: list[dict[str, Any]] | None = None,
    usage: dict[str, Any] | None = None,
    members_caps: dict[str, int] | None = None,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "id": org_id,
        "org_id": org_id,
        "doc_type": "org",
        "members": members if members is not None else [{"user_id": "u-pro", "role": "owner"}],
    }
    if usage is not None:
        doc["usage"] = usage
    if members_caps is not None:
        doc["members_caps"] = members_caps
    return doc


def _sub(tier: str, status: str = "active") -> dict[str, Any]:
    return {"tier": tier, "status": status, "emulated": False}


def _make_sub_lookup(by_user: dict[str, dict[str, Any]]):
    """Return a side_effect for get_effective_subscription."""

    def _lookup(user_id: str) -> dict[str, Any]:
        return by_user.get(user_id, _sub("free"))

    return _lookup


def _stub_storage(
    org: dict[str, Any],
    *,
    etag: str = "etag-1",
    conflict_then_succeed: int = 0,
):
    """Patch read_item_with_etag and replace_item_with_etag.

    Returns a dict tracking call counts; ``conflict_then_succeed`` controls
    how many times ``replace_item_with_etag`` raises before succeeding.
    """
    from treesight.storage import cosmos as cosmos_mod

    state = {"replace_calls": 0, "read_calls": 0, "conflicts_left": conflict_then_succeed}

    def _read(_container: str, _item_id: str, _pk: str):
        state["read_calls"] += 1
        return deepcopy(org), etag  # return a copy so the module mutates its own copy

    def _replace(_container: str, item: dict[str, Any], *, etag: str):
        del etag  # ETag conflicts are simulated via conflicts_left
        state["replace_calls"] += 1
        if state["conflicts_left"] > 0:
            state["conflicts_left"] -= 1
            raise cosmos_mod.EtagPreconditionFailedError("simulated conflict")
        # mutate the captured org so subsequent reads see the new state
        org.clear()
        org.update(item)
        return item

    return state, _read, _replace


def _stub_storage_live_etag(org: dict[str, Any], *, etag_version: int = 1):
    """Patch read/replace with real etag checks for parallel tests."""
    from treesight.storage import cosmos as cosmos_mod

    lock = threading.Lock()
    state = {"replace_calls": 0, "read_calls": 0}
    version = [etag_version]

    def _read(_container: str, _item_id: str, _pk: str):
        with lock:
            state["read_calls"] += 1
            return deepcopy(org), f"etag-{version[0]}"

    def _replace(_container: str, item: dict[str, Any], *, etag: str):
        with lock:
            state["replace_calls"] += 1
            expected = f"etag-{version[0]}"
            if etag != expected:
                raise cosmos_mod.EtagPreconditionFailedError("simulated conflict")
            org.clear()
            org.update(item)
            version[0] += 1
            return item

    return state, _read, _replace


# =========================================================================
# §1 — Pool allowance computation
# =========================================================================


class TestPoolAllowance:
    def test_sums_active_member_plans(self):
        """Pool = sum(member.plan.run_limit) for active members."""
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-free-1", "role": "member"},
                {"user_id": "u-free-2", "role": "member"},
            ]
        )
        with patch(
            _GET_SUB,
            side_effect=_make_sub_lookup(
                {
                    "u-pro": _sub("pro"),
                    "u-free-1": _sub("free"),
                    "u-free-2": _sub("free"),
                }
            ),
        ):
            assert compute_pool_allowance(org) == 50 + 5 + 5

    def test_inactive_paid_member_falls_back_to_free(self):
        """A member with status=inactive contributes only the free allowance."""
        org = _org(members=[{"user_id": "u-pro-cancelled", "role": "owner"}])
        with patch(
            _GET_SUB,
            side_effect=_make_sub_lookup(
                {
                    "u-pro-cancelled": _sub("pro", status="canceled"),
                }
            ),
        ):
            assert compute_pool_allowance(org) == 5

    def test_empty_org_has_zero_allowance(self):
        org = _org(members=[])
        with patch(_GET_SUB, return_value=_sub("free")):
            assert compute_pool_allowance(org) == 0


# =========================================================================
# §2 — reserve_run happy paths
# =========================================================================


class TestReserveRunHappyPath:
    def test_first_reservation_initialises_usage_block(self):
        org = _org(members=[{"user_id": "u-pro", "role": "owner"}])
        state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            res = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=10,
                is_eudr=True,
                instance_id="inst-1",
            )

        assert isinstance(res, Reservation)
        assert res.parcel_count == 10
        assert res.is_eudr is True
        assert res.pool_remaining == 40  # 50 - 10
        assert res.period_start.endswith("+00:00")
        assert state["replace_calls"] == 1

        # Persisted state
        assert org["usage"]["runs_reserved"] == 10
        assert "inst-1" in org["usage"]["reservations"]
        assert org["usage"]["reservations"]["inst-1"]["user_id"] == "u-pro"

    def test_pool_aggregates_across_members(self):
        """A 1-Pro + 2-Free org has a 60-parcel pool."""
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-free-1", "role": "member"},
                {"user_id": "u-free-2", "role": "member"},
            ]
        )
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                _GET_SUB,
                side_effect=_make_sub_lookup(
                    {
                        "u-pro": _sub("pro"),
                        "u-free-1": _sub("free"),
                        "u-free-2": _sub("free"),
                    }
                ),
            ),
        ):
            res = reserve_run(
                org_id="org-1",
                user_id="u-free-1",
                parcel_count=55,
                is_eudr=False,
                instance_id="inst-x",
            )
        assert res.pool_remaining == 5

    def test_idempotent_replay_returns_existing_reservation(self):
        """Calling reserve_run twice with the same instance_id is a no-op."""
        org = _org(members=[{"user_id": "u-pro", "role": "owner"}])
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            first = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=7,
                is_eudr=False,
                instance_id="inst-dup",
            )
            second = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=7,
                is_eudr=False,
                instance_id="inst-dup",
            )

        assert first.parcel_count == second.parcel_count == 7
        assert org["usage"]["runs_reserved"] == 7  # NOT 14
        assert _state["replace_calls"] == 1


# =========================================================================
# §3 — reserve_run rejections
# =========================================================================


class TestReserveRunRejections:
    def test_org_not_found_raises(self):
        with (
            patch(_READ_ETAG, return_value=None),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            with pytest.raises(OrgNotFoundError):
                reserve_run(
                    org_id="missing",
                    user_id="u",
                    parcel_count=1,
                    is_eudr=False,
                    instance_id="inst",
                )

    def test_quota_exhausted_when_pool_too_small(self):
        org = _org(members=[{"user_id": "u-free", "role": "owner"}])
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("free")),
        ):
            with pytest.raises(QuotaExhaustedError) as exc:
                reserve_run(
                    org_id="org-1",
                    user_id="u-free",
                    parcel_count=10,  # free pool is 5
                    is_eudr=False,
                    instance_id="inst",
                )
        assert exc.value.reason == "quota_exhausted"

    def test_member_cap_blocks_within_pool(self):
        """Per-member cap rejects even when org pool has room."""
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-junior", "role": "member"},
            ],
            members_caps={"u-junior": 5},
        )
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                _GET_SUB,
                side_effect=_make_sub_lookup(
                    {
                        "u-pro": _sub("pro"),
                        "u-junior": _sub("free"),
                    }
                ),
            ),
        ):
            with pytest.raises(MemberCapExceededError) as exc:
                reserve_run(
                    org_id="org-1",
                    user_id="u-junior",
                    parcel_count=6,  # pool has 50+5=55, but cap is 5
                    is_eudr=False,
                    instance_id="inst",
                )
        assert exc.value.reason == "member_cap_exceeded"

    def test_member_cap_unset_means_unlimited(self):
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            members_caps={},  # explicit empty map
        )
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            res = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=50,
                is_eudr=False,
                instance_id="inst",
            )
        assert res.pool_remaining == 0

    def test_member_cap_holds_across_finalize(self):
        """Caps must bind across the period, not just in-flight runs.

        Regression for the loophole where ``finalize_run`` deletes the
        reservation, allowing a capped user to repeatedly reserve+finalize
        beyond their cap as long as the org pool has room.
        """
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-junior", "role": "member"},
            ],
            members_caps={"u-junior": 5},
        )
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                _GET_SUB,
                side_effect=_make_sub_lookup({"u-pro": _sub("pro"), "u-junior": _sub("free")}),
            ),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-junior",
                parcel_count=5,
                is_eudr=False,
                instance_id="inst-a",
            )
            finalize_run(org_id="org-1", instance_id="inst-a", status="completed")
            with pytest.raises(MemberCapExceededError):
                reserve_run(
                    org_id="org-1",
                    user_id="u-junior",
                    parcel_count=1,
                    is_eudr=False,
                    instance_id="inst-b",
                )

    def test_failed_run_refunds_member_cap(self):
        """Failed runs return budget to the per-user counter."""
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-junior", "role": "member"},
            ],
            members_caps={"u-junior": 5},
        )
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                _GET_SUB,
                side_effect=_make_sub_lookup({"u-pro": _sub("pro"), "u-junior": _sub("free")}),
            ),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-junior",
                parcel_count=5,
                is_eudr=False,
                instance_id="inst-a",
            )
            finalize_run(org_id="org-1", instance_id="inst-a", status="failed")
            # Cap should have been refunded — second reservation succeeds.
            res = reserve_run(
                org_id="org-1",
                user_id="u-junior",
                parcel_count=5,
                is_eudr=False,
                instance_id="inst-b",
            )
        assert res.parcel_count == 5

    def test_invalid_parcel_count_raises_value_error(self):
        with pytest.raises(ValueError):
            reserve_run(
                org_id="org-1",
                user_id="u",
                parcel_count=0,
                is_eudr=False,
                instance_id="inst",
            )

    def test_all_rejections_are_accounting_errors(self):
        """Sanity: callers can catch a single base type."""
        for cls in (
            OrgNotFoundError,
            QuotaExhaustedError,
            MemberCapExceededError,
            ConcurrencyError,
        ):
            assert issubclass(cls, AccountingError)


# =========================================================================
# §4 — Period rollover
# =========================================================================


class TestPeriodRollover:
    def test_stale_usage_archived_on_new_month(self):
        """When the existing usage block belongs to a previous period, archive it."""
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2020-01-01T00:00:00+00:00",
                "period_end": "2020-02-01T00:00:00+00:00",
                "runs_reserved": 0,
                "runs_completed": 49,
                "runs_refunded": 1,
                "reservations": {},
                "finalized_instance_ids": ["old-inst"],
            },
        )
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-new",
            )

        assert org["usage"]["runs_reserved"] == 1
        assert org["usage"]["runs_completed"] == 0
        history = org["usage_history"]
        assert len(history) == 1
        assert history[0]["runs_completed"] == 49

    def test_history_is_capped_at_twelve(self):
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2020-01-01T00:00:00+00:00",
                "period_end": "2020-02-01T00:00:00+00:00",
                "runs_reserved": 0,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": [],
            },
        )
        org["usage_history"] = [{"period_end": f"2020-{m:02d}-01T00:00:00+00:00"} for m in range(2, 14)]
        org["pending_eudr_metering"] = {"unresolved-run": {"status": "manual_hold"}}
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-new",
            )
        assert len(org["usage_history"]) == 12
        assert org["pending_eudr_metering"]["unresolved-run"]["status"] == "manual_hold"

    def test_rollover_keeps_old_intent_and_holds_it_instead_of_retargeting(self):
        org = _org(
            usage={
                "period_start": "2020-01-01T00:00:00+00:00",
                "period_end": "2020-02-01T00:00:00+00:00",
                "runs_reserved": 0,
                "runs_completed": 1,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": [],
            }
        )
        org["usage_history"] = [{"period_end": f"2020-{month:02d}-01T00:00:00+00:00"} for month in range(2, 14)]
        org["pending_eudr_metering"] = {
            "old-run": {
                "org_id": "org-1",
                "instance_id": "old-run",
                "idempotency_key": "old-run",
                "quantity": 2,
                "subscription_item_id": "si_original",
                "event_timestamp": "2020-01-15T12:00:00+00:00",
                "period_start": "2020-01-01T00:00:00+00:00",
                "period_end": "2020-02-01T00:00:00+00:00",
                "status": "retryable_failure",
                "attempts": 1,
            }
        }
        org["eudr_metering_retryable"] = True
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="new-run",
            )

        assert len(org["usage_history"]) == 12
        assert org["pending_eudr_metering"]["old-run"]["period_start"] == "2020-01-01T00:00:00+00:00"
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as report,
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="old-run")

        report.assert_not_called()
        assert org["pending_eudr_metering"]["old-run"]["status"] == "manual_hold"
        assert org["pending_eudr_metering"]["old-run"]["last_error"] == "original_period_changed"


# =========================================================================
# §5 — ETag concurrency
# =========================================================================


class TestEtagConcurrency:
    def test_one_conflict_then_succeeds(self):
        org = _org(members=[{"user_id": "u-pro", "role": "owner"}])
        state, _read, _replace = _stub_storage(org, conflict_then_succeed=1)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            res = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst",
            )
        assert res.parcel_count == 1
        assert state["read_calls"] == 2
        assert state["replace_calls"] == 2

    def test_persistent_conflict_raises_concurrency_error(self):
        org = _org(members=[{"user_id": "u-pro", "role": "owner"}])
        state, _read, _replace = _stub_storage(org, conflict_then_succeed=10)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            with pytest.raises(ConcurrencyError):
                reserve_run(
                    org_id="org-1",
                    user_id="u-pro",
                    parcel_count=1,
                    is_eudr=False,
                    instance_id="inst",
                )
        assert state["replace_calls"] == 5  # MAX_ETAG_RETRIES

    def test_parallel_reservations_cap_successes_at_allowance(self):
        from treesight.security.billing import plan_capabilities

        org = _org(members=[{"user_id": "u-free", "role": "owner"}])
        _state, _read, _replace = _stub_storage_live_etag(org)
        attempts = 8
        allowance = int(plan_capabilities("free")["run_limit"])

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("free")),
        ):
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [
                    executor.submit(
                        reserve_run,
                        org_id="org-1",
                        user_id="u-free",
                        parcel_count=1,
                        is_eudr=False,
                        instance_id=f"inst-{i}",
                    )
                    for i in range(attempts)
                ]

        successes = 0
        for future in futures:
            try:
                future.result()
                successes += 1
            except QuotaExhaustedError as exc:
                assert "exhausted" in str(exc)

        assert successes == allowance
        assert org["usage"]["runs_reserved"] == allowance


# =========================================================================
# §6 — finalize_run
# =========================================================================


class TestFinalizeRun:
    def _seed(self):
        """Return an org doc with one in-flight reservation."""
        period_start, period_end = _current_period_bounds(datetime.now(UTC))
        return _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": period_start,
                "period_end": period_end,
                "runs_reserved": 7,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-1": {
                        "user_id": "u-pro",
                        "parcel_count": 7,
                        "is_eudr": True,
                        "ts": datetime.now(UTC).isoformat(),
                        "period_start": period_start,
                        "period_end": period_end,
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 7},
            },
        )

    def test_completed_moves_reserved_to_completed(self):
        org = self._seed()
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
        u = org["usage"]
        assert u["runs_reserved"] == 0
        assert u["runs_completed"] == 7
        assert u["runs_refunded"] == 0
        assert "inst-1" not in u["reservations"]
        assert "inst-1" in u["finalized_instance_ids"]

    def test_failed_moves_reserved_to_refunded(self):
        org = self._seed()
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="failed")
        u = org["usage"]
        assert u["runs_reserved"] == 0
        assert u["runs_completed"] == 0
        assert u["runs_refunded"] == 7
        # Failed runs refund the per-member counter so they don't burn caps.
        assert u["member_used"]["u-pro"] == 0
        assert org["eudr_assessments_used"] == 2
        assert org["billing"]["eudr_period_parcels"] == 5

    def test_completed_keeps_member_counter(self):
        """Successful runs must NOT refund the per-user counter.

        Otherwise per-member caps could be bypassed by submitting in batches.
        """
        org = self._seed()
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
        assert org["usage"]["member_used"]["u-pro"] == 7

    def test_completed_eudr_run_records_usage_and_reports_metering(self):
        org = self._seed()
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        persisted_at_report: list[dict[str, Any]] = []

        def _report(*_args, **_kwargs):
            persisted_at_report.append(deepcopy(org["pending_eudr_metering"]["inst-1"]))
            return EudrMeteringResult(status="reported", record_id="ur_1")

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage", side_effect=_report) as mock_report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
        assert org["eudr_assessments_used"] == 9
        assert org["billing"]["eudr_period_parcels"] == 12
        record = persisted_at_report[0]
        assert record["quantity"] == 7
        assert record["subscription_item_id"] == "si_123"
        assert record["idempotency_key"] == "inst-1"
        assert record["period_start"] == org["usage"]["period_start"]
        assert record["event_timestamp"]
        assert "inst-1" not in org.get("pending_eudr_metering", {})
        mock_report.assert_called_once()

    def test_completed_eudr_run_without_active_subscription_skips_period_and_metering(self):
        org = self._seed()
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "canceled",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as mock_report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["eudr_assessments_used"] == 9
        assert org["billing"]["eudr_period_parcels"] == 5
        mock_report.assert_not_called()

    def test_completed_active_eudr_without_original_item_stays_visible_as_permanent_failure(self):
        org = self._seed()
        org["billing"] = {"eudr_status": "active", "eudr_tier": "eudr_pro"}
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        report.assert_not_called()
        record = org["pending_eudr_metering"]["inst-1"]
        assert record["status"] == "permanent_failure"
        assert record["last_error"] == "missing_original_subscription_item"
        assert org["eudr_metering_retryable"] is False

    def test_completed_non_eudr_run_skips_eudr_usage_recording(self):
        org = self._seed()
        org["usage"]["reservations"]["inst-1"]["is_eudr"] = False
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as mock_report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["eudr_assessments_used"] == 2
        assert org["billing"]["eudr_period_parcels"] == 5
        mock_report.assert_not_called()

    def test_idempotent_replay_is_noop(self):
        org = self._seed()
        state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["usage"]["runs_completed"] == 7  # NOT 14
        assert state["replace_calls"] == 1

    def test_completed_eudr_replay_does_not_double_count_or_report(self):
        org = self._seed()
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="reported", record_id="ur_4"),
            ) as mock_report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["eudr_assessments_used"] == 9
        assert org["billing"]["eudr_period_parcels"] == 12
        mock_report.assert_called_once()
        assert "inst-1" not in org.get("pending_eudr_metering", {})

    def test_completed_eudr_metering_failure_retries_without_finalize_replay(self):
        org = self._seed()
        org["eudr_assessments_used"] = 2
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "eudr_period_parcels": 5,
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                side_effect=[
                    EudrMeteringResult(status="retryable_failure", reason="temporary"),
                    EudrMeteringResult(status="reported", record_id="ur_2"),
                ],
            ) as mock_report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        assert org["eudr_assessments_used"] == 9
        assert org["billing"]["eudr_period_parcels"] == 12
        assert "inst-1" not in org.get("pending_eudr_metering", {})
        assert mock_report.call_count == 2

    def test_repeated_metering_failures_keep_outbox_retryable(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_123",
        }
        _state, _read, _replace = _stub_storage(org)
        failure = EudrMeteringResult(status="retryable_failure", reason="stripe_unavailable")
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=failure,
            ) as report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")
            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        assert report.call_count == 3
        assert org["pending_eudr_metering"]["inst-1"]["status"] == "retryable_failure"
        assert org["pending_eudr_metering"]["inst-1"]["attempts"] == 3
        assert org["eudr_metering_retryable"] is True

    def test_completed_outbox_is_committed_before_provider_call(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        state, _read, _replace = _stub_storage(org, conflict_then_succeed=1)
        calls_after_commit: list[bool] = []

        def _report(*_args, **_kwargs):
            calls_after_commit.append("inst-1" in org.get("pending_eudr_metering", {}) and state["replace_calls"] == 2)
            return None

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage", side_effect=_report) as report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert calls_after_commit == [True]
        assert report.call_count == 1
        assert org["pending_eudr_metering"]["inst-1"]["subscription_item_id"] == "si_original"

    def test_exhausted_enqueue_etag_conflicts_never_call_provider(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        state, _read, _replace = _stub_storage(org, conflict_then_succeed=10)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as report,
        ):
            with pytest.raises(ConcurrencyError):
                finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert state["replace_calls"] == 5
        report.assert_not_called()
        assert org["usage"]["runs_completed"] == 0
        assert "pending_eudr_metering" not in org

    def test_post_commit_result_store_failure_does_not_fail_completed_run(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        state, _read, real_replace = _stub_storage(org)
        from treesight.storage.cosmos import EtagPreconditionFailedError

        def _replace(_container: str, item: dict[str, Any], *, etag: str):
            if state["replace_calls"] >= 1:
                state["replace_calls"] += 1
                raise EtagPreconditionFailedError("simulated repeated result-store conflict")
            return real_replace(_container, item, etag=etag)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="reported", record_id="ur_5"),
            ),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["usage"]["runs_completed"] == 7
        assert org["pending_eudr_metering"]["inst-1"]["status"] == "pending"
        assert state["replace_calls"] == 6

    def test_retry_uses_pinned_subscription_item_after_subscription_changes(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="retryable_failure", reason="temporary"),
            ),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        org["billing"]["eudr_status"] = "canceled"
        org["billing"]["stripe_subscription_item_id"] = "si_new"

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="reported", record_id="ur_3"),
            ) as report,
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        assert report.call_args.kwargs["subscription_item_id"] == "si_original"

    def test_retry_update_conflict_preserves_other_outbox_entries_and_org_writes(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="retryable_failure", reason="temporary"),
            ),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        org["operator_note"] = "concurrent write"
        org["pending_eudr_metering"]["inst-2"] = {
            "idempotency_key": "inst-2",
            "quantity": 1,
            "subscription_item_id": "si_other",
            "event_timestamp": org["pending_eudr_metering"]["inst-1"]["event_timestamp"],
            "period_start": org["pending_eudr_metering"]["inst-1"]["period_start"],
            "period_end": org["pending_eudr_metering"]["inst-1"]["period_end"],
            "status": "retryable_failure",
            "attempts": 0,
        }
        state["conflicts_left"] = 1
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="reported", record_id="ur_6"),
            ),
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        assert "inst-1" not in org["pending_eudr_metering"]
        assert org["pending_eudr_metering"]["inst-2"]["subscription_item_id"] == "si_other"
        assert org["operator_note"] == "concurrent write"
        assert org["eudr_metering_retryable"] is True

    def test_stale_retry_failure_does_not_overwrite_concurrent_manual_hold(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        _state, _read, _replace = _stub_storage(org)

        def _report(*_args, **_kwargs):
            entry = org["pending_eudr_metering"]["inst-1"]
            entry["status"] = "manual_hold"
            entry["last_error"] = "operator_review"
            org["eudr_metering_retryable"] = False
            return EudrMeteringResult(status="retryable_failure", reason="stale_result")

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage", side_effect=_report),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["pending_eudr_metering"]["inst-1"]["status"] == "manual_hold"
        assert org["pending_eudr_metering"]["inst-1"]["last_error"] == "operator_review"
        assert org["eudr_metering_retryable"] is False

    def test_success_racing_manual_hold_retains_hold_and_stripe_receipt(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        _state, _read, _replace = _stub_storage(org)

        def _report(*_args, **_kwargs):
            entry = org["pending_eudr_metering"]["inst-1"]
            entry["status"] = "manual_hold"
            entry["last_error"] = "operator_review"
            org["eudr_metering_retryable"] = False
            return EudrMeteringResult(status="reported", record_id="ur-confirmed")

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage", side_effect=_report),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        entry = org["pending_eudr_metering"]["inst-1"]
        assert entry["status"] == "manual_hold"
        assert entry["last_error"] == "operator_review"
        assert entry["reported_record_id"] == "ur-confirmed"
        assert entry["reported_at"]
        assert org["eudr_metering_retryable"] is False

    def test_same_instance_id_is_isolated_between_orgs(self):
        orgs = {
            "org-a": {
                "id": "org-a",
                "org_id": "org-a",
                "pending_eudr_metering": {
                    "shared-instance": {
                        "idempotency_key": "shared-instance",
                        "quantity": 2,
                        "subscription_item_id": "si_a",
                        "event_timestamp": datetime.now(UTC).isoformat(),
                        "period_start": _current_period_bounds(datetime.now(UTC))[0],
                        "period_end": _current_period_bounds(datetime.now(UTC))[1],
                        "status": "retryable_failure",
                        "attempts": 1,
                    }
                },
            },
            "org-b": {
                "id": "org-b",
                "org_id": "org-b",
                "pending_eudr_metering": {
                    "shared-instance": {
                        "idempotency_key": "shared-instance",
                        "quantity": 5,
                        "subscription_item_id": "si_b",
                        "event_timestamp": datetime.now(UTC).isoformat(),
                        "period_start": _current_period_bounds(datetime.now(UTC))[0],
                        "period_end": _current_period_bounds(datetime.now(UTC))[1],
                        "status": "retryable_failure",
                        "attempts": 1,
                    }
                },
            },
        }

        def _read(_container: str, org_id: str, _pk: str):
            return deepcopy(orgs[org_id]), "etag"

        def _replace(_container: str, item: dict[str, Any], *, etag: str):
            del etag
            orgs[item["org_id"]] = deepcopy(item)
            return item

        reported_orgs: list[str] = []

        def _report(org_id: str, **_kwargs):
            reported_orgs.append(org_id)
            return EudrMeteringResult(status="reported", record_id=f"ur-{org_id}")

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage", side_effect=_report),
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-a", instance_id="shared-instance")
            retry_pending_eudr_metering(org_id="org-b", instance_id="shared-instance")

        assert "shared-instance" not in orgs["org-a"].get("pending_eudr_metering", {})
        assert "shared-instance" not in orgs["org-b"].get("pending_eudr_metering", {})
        assert reported_orgs == ["org-a", "org-b"]

    def test_expired_idempotency_window_retains_manual_hold_without_reporting(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        _state, _read, _replace = _stub_storage(org)
        period_start = datetime.fromisoformat(org["usage"]["period_start"])
        initial_now = period_start + timedelta(days=10)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.billing.accounting._now", return_value=initial_now),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="retryable_failure", reason="temporary"),
            ) as report,
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert report.call_count == 1
        late_now = initial_now + timedelta(hours=25)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.billing.accounting._now", return_value=late_now),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as retry_report,
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        retry_report.assert_not_called()
        assert org["pending_eudr_metering"]["inst-1"]["status"] == "manual_hold"
        assert "window" in org["pending_eudr_metering"]["inst-1"]["last_error"]

    def test_timezone_naive_period_is_manual_hold_not_worker_error(self):
        org = self._seed()
        org["billing"] = {
            "eudr_tier": "eudr_pro",
            "eudr_status": "active",
            "stripe_subscription_item_id": "si_original",
        }
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(
                "treesight.security.eudr_billing.report_eudr_stripe_usage",
                return_value=EudrMeteringResult(status="retryable_failure", reason="temporary"),
            ),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        org["pending_eudr_metering"]["inst-1"]["period_start"] = "2026-12-01T00:00:00"
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch("treesight.security.eudr_billing.report_eudr_stripe_usage") as report,
        ):
            from treesight.billing.accounting import retry_pending_eudr_metering

            retry_pending_eudr_metering(org_id="org-1", instance_id="inst-1")

        report.assert_not_called()
        assert org["pending_eudr_metering"]["inst-1"]["status"] == "manual_hold"
        assert org["pending_eudr_metering"]["inst-1"]["last_error"] == "invalid_original_period_or_timestamp"

    def test_drain_continues_after_one_org_retry_raises(self):
        from treesight.billing.accounting import drain_pending_eudr_metering

        orgs = [
            {"org_id": "org-a", "pending_eudr_metering": {"a": {"status": "pending"}}},
            {"org_id": "org-b", "pending_eudr_metering": {"b": {"status": "pending"}}},
        ]
        retried: list[tuple[str, str]] = []

        def _retry(*, org_id: str, instance_id: str) -> bool:
            retried.append((org_id, instance_id))
            if org_id == "org-a":
                raise RuntimeError("simulated storage failure")
            return True

        with (
            patch("treesight.storage.cosmos.read_item", return_value=None),
            patch("treesight.storage.cosmos.query_items_page", return_value=(orgs, None)),
            patch("treesight.storage.cosmos.upsert_item"),
            patch("treesight.billing.accounting._advance_metering_fairness_cursor", return_value=True),
            patch("treesight.billing.accounting.retry_pending_eudr_metering", side_effect=_retry),
        ):
            attempted = drain_pending_eudr_metering(max_pages=1, page_size=2)

        assert attempted == 2
        assert retried == [("org-a", "a"), ("org-b", "b")]

    def test_drain_rotates_retry_selection_within_one_org(self):
        from treesight.billing.accounting import drain_pending_eudr_metering

        org = _org()
        org["eudr_metering_retryable"] = True
        org["pending_eudr_metering"] = {
            "instance-a": {"status": "retryable_failure"},
            "instance-b": {"status": "retryable_failure"},
        }
        _state, _read, _replace = _stub_storage(org)
        retried: list[str] = []

        def _query_page(*_args, **_kwargs):
            return [deepcopy(org)], None

        def _retry(*, org_id: str, instance_id: str) -> bool:
            del org_id
            retried.append(instance_id)
            raise RuntimeError("repeated provider/storage error")

        for _ in range(2):
            with (
                patch(_READ_ETAG, side_effect=_read),
                patch(_REPLACE_ETAG, side_effect=_replace),
                patch("treesight.storage.cosmos.read_item", return_value=None),
                patch("treesight.storage.cosmos.query_items_page", side_effect=_query_page),
                patch("treesight.storage.cosmos.upsert_item"),
                patch("treesight.billing.accounting.retry_pending_eudr_metering", side_effect=_retry),
            ):
                drain_pending_eudr_metering(max_pages=1, page_size=1)

        assert retried == ["instance-a", "instance-b"]
        assert org["eudr_metering_last_instance_id"] == "instance-b"

    def test_drain_resumes_from_durable_cosmos_continuation(self):
        from treesight.billing.accounting import drain_pending_eudr_metering

        cursor: dict[str, Any] = {}
        continuation_values: list[str | None] = []
        reached_orgs: list[str] = []
        pages = [
            ([{"org_id": "org-first", "pending_eudr_metering": {"first": {"status": "pending"}}}], "token-page-2"),
            ([{"org_id": "org-later", "pending_eudr_metering": {"later": {"status": "pending"}}}], None),
        ]

        def _read_cursor(*_args):
            return {"continuation_token": cursor["token"]} if "token" in cursor else None

        def _save_cursor(_container: str, item: dict[str, Any]):
            cursor["token"] = item["continuation_token"]

        def _query_page(*_args, continuation_token, **_kwargs):
            continuation_values.append(continuation_token)
            return pages.pop(0)

        def _retry(*, org_id: str, instance_id: str) -> bool:
            reached_orgs.append(org_id)
            return True

        with (
            patch("treesight.storage.cosmos.read_item", side_effect=_read_cursor),
            patch("treesight.storage.cosmos.query_items_page", side_effect=_query_page),
            patch("treesight.storage.cosmos.upsert_item", side_effect=_save_cursor),
            patch("treesight.billing.accounting._advance_metering_fairness_cursor", return_value=True),
            patch("treesight.billing.accounting.retry_pending_eudr_metering", side_effect=_retry),
        ):
            drain_pending_eudr_metering(max_pages=1, page_size=1)
            drain_pending_eudr_metering(max_pages=1, page_size=1)

        assert continuation_values == [None, "token-page-2"]
        assert cursor["token"] is None
        assert reached_orgs == ["org-first", "org-later"]

    def test_drain_enforces_hard_page_and_item_bounds(self):
        from treesight.billing.accounting import drain_pending_eudr_metering

        docs = [
            {"org_id": f"org-{index}", "pending_eudr_metering": {f"i-{index}": {"status": "pending"}}}
            for index in range(50)
        ]
        query_results = [(docs[:25], "page-two"), (docs[25:], None)]
        with (
            patch("treesight.storage.cosmos.read_item", return_value=None),
            patch("treesight.storage.cosmos.query_items_page", side_effect=query_results) as query_page,
            patch("treesight.storage.cosmos.upsert_item"),
            patch("treesight.billing.accounting._advance_metering_fairness_cursor", return_value=True),
            patch("treesight.billing.accounting.retry_pending_eudr_metering", return_value=True),
        ):
            attempted = drain_pending_eudr_metering(max_pages=100, page_size=100)

        assert attempted == 50
        assert query_page.call_count == 2
        assert all(call.kwargs["max_item_count"] == 25 for call in query_page.call_args_list)

    def test_unknown_reservation_is_noop(self):
        org = self._seed()
        state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="ghost", status="completed")
        assert state["replace_calls"] == 0
        assert org["usage"]["runs_reserved"] == 7

    def test_missing_org_is_noop(self):
        with patch(_READ_ETAG, return_value=None):
            finalize_run(org_id="ghost", instance_id="inst-1", status="completed")

    def test_invalid_status_raises_value_error(self):
        with pytest.raises(ValueError):
            finalize_run(org_id="org-1", instance_id="inst-1", status="weird")  # type: ignore[arg-type]


# =========================================================================
# §7 — get_pool_status
# =========================================================================


class TestGetPoolStatus:
    def test_returns_snapshot_with_per_member_breakdown(self):
        org = _org(
            members=[
                {"user_id": "u-pro", "role": "owner"},
                {"user_id": "u-free", "role": "member"},
            ],
            members_caps={"u-free": 3},
        )
        # Inject a current-period usage block.
        from treesight.billing.accounting import _current_period_bounds

        ps, pe = _current_period_bounds(datetime.now(UTC))
        org["usage"] = {
            "period_start": ps,
            "period_end": pe,
            "runs_reserved": 4,
            "runs_completed": 2,
            "runs_refunded": 0,
            "reservations": {
                "i-1": {"user_id": "u-pro", "parcel_count": 3, "is_eudr": True, "ts": ps},
                "i-2": {"user_id": "u-free", "parcel_count": 1, "is_eudr": False, "ts": ps},
            },
            "finalized_instance_ids": [],
            "member_used": {"u-pro": 5, "u-free": 1},  # u-pro has 3 in-flight + 2 completed
        }
        with (
            patch(_GET_ORG, return_value=org),
            patch(
                _GET_SUB,
                side_effect=_make_sub_lookup(
                    {
                        "u-pro": _sub("pro"),
                        "u-free": _sub("free"),
                    }
                ),
            ),
        ):
            snap = get_pool_status("org-1")

        assert snap["allowance"] == 55  # 50 + 5
        assert snap["reserved"] == 4
        assert snap["completed"] == 2
        assert snap["available"] == 49
        # u-pro is 5 (3 in-flight + 2 completed); u-free is 1.
        assert snap["per_member"]["u-pro"] == {"allowance": 50, "used": 5, "cap": None}
        assert snap["per_member"]["u-free"] == {"allowance": 5, "used": 1, "cap": 3}

    def test_org_not_found_raises(self):
        with patch(_GET_ORG, return_value=None):
            with pytest.raises(OrgNotFoundError):
                get_pool_status("missing")

    def test_stale_usage_block_reports_zero(self):
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2020-01-01T00:00:00+00:00",
                "period_end": "2020-02-01T00:00:00+00:00",
                "runs_reserved": 9,
                "runs_completed": 9,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": [],
            },
        )
        with (
            patch(_GET_ORG, return_value=org),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            snap = get_pool_status("org-1")
        assert snap["reserved"] == 0
        assert snap["completed"] == 0
        assert snap["available"] == 50
