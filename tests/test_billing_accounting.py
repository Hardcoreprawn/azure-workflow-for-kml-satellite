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
    compute_pool_allowance,
    finalize_run,
    get_pool_status,
    reserve_run,
)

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
        return dict(org), etag  # return a copy so the module mutates its own copy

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
    def test_claim_terminal_intent_finalizes_and_rejects_restart(self):
        from treesight.billing.accounting import claim_run

        now = datetime(2026, 6, 15, tzinfo=UTC)
        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "eudr_runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-terminal": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": now.isoformat(),
                        "claimed": True,
                        "claim_id": "old-attempt",
                        "claim_root_id": "old-attempt",
                        "terminal_status": "completed",
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            assert (
                claim_run(
                    org_id="org-1",
                    instance_id="inst-terminal",
                    claim_id="late-delivery",
                    previous_claim_id="old-attempt",
                )
                is False
            )

        assert org["usage"]["runs_reserved"] == 0
        assert org["usage"]["runs_completed"] == 1
        assert org["usage"]["eudr_runs_completed"] == 1
        assert org["usage"]["reservations"] == {}
        assert "inst-terminal" in org["usage"]["finalized_instance_ids"]
        assert state["replace_calls"] == 1

    def test_expired_claim_without_terminal_status_remains_reserved(self):
        from treesight.billing.accounting import claim_run
        from treesight.constants import RESERVATION_RETENTION_DAYS

        now = datetime(2026, 6, 15, tzinfo=UTC)
        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-expired-claim": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 2)).isoformat(),
                        "claimed": True,
                        "claim_id": "lost-attempt",
                        "claimed_at": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        _state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            assert claim_run(org_id="org-1", instance_id="inst-expired-claim", claim_id="late-attempt") is False

        assert "inst-expired-claim" in org["usage"]["reservations"]
        assert org["usage"]["runs_reserved"] == 1
        assert org["usage"]["runs_refunded"] == 0
        assert org["usage"]["member_used"]["u-pro"] == 1

    def test_finalized_instance_replay_after_rollover_does_not_reserve_again(self):
        from treesight.billing.accounting import ReservationAlreadyFinalizedError

        now = datetime(2026, 7, 5, tzinfo=UTC)
        org = _org(
            usage={
                "period_start": "2026-07-01T00:00:00+00:00",
                "period_end": "2026-08-01T00:00:00+00:00",
                "runs_reserved": 0,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": [],
                "member_used": {},
            },
        )
        org["usage_history"] = [
            {
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 0,
                "runs_completed": 2,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": ["inst-finalized"],
                "member_used": {"u-pro": 2},
            }
        ]
        _state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch(_GET_SUB, return_value=_sub("pro")),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            with pytest.raises(ReservationAlreadyFinalizedError):
                reserve_run(
                    org_id="org-1",
                    user_id="u-pro",
                    parcel_count=1,
                    is_eudr=True,
                    instance_id="inst-finalized",
                )

        assert org["usage"]["runs_reserved"] == 0
        assert org["usage"]["reservations"] == {}
        assert org["usage_history"][0]["finalized_instance_ids"] == ["inst-finalized"]

    def test_claim_transfer_and_release_are_owned_by_attempt(self):
        from treesight.billing.accounting import claim_run, release_run_claim

        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-owned": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": "2026-06-10T00:00:00+00:00",
                        "claimed": True,
                        "claim_id": "attempt-a",
                        "claim_generation": 1,
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        _state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch("treesight.billing.accounting._now", return_value=datetime(2026, 6, 15, tzinfo=UTC)),
        ):
            assert (
                claim_run(
                    org_id="org-1",
                    instance_id="inst-owned",
                    claim_id="attempt-b",
                    previous_claim_id="attempt-a",
                    claim_generation=2,
                )
                is True
            )
            assert release_run_claim(org_id="org-1", instance_id="inst-owned", claim_id="attempt-a") is False

        reservation = org["usage"]["reservations"]["inst-owned"]
        assert reservation["claim_id"] == "attempt-b"
        assert reservation["claimed"] is True

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch("treesight.billing.accounting._now", return_value=datetime(2026, 6, 15, tzinfo=UTC)),
        ):
            assert release_run_claim(org_id="org-1", instance_id="inst-owned", claim_id="attempt-b") is True

        assert "claimed" not in org["usage"]["reservations"]["inst-owned"]
        assert "claim_id" not in org["usage"]["reservations"]["inst-owned"]
        assert "claim_generation" not in org["usage"]["reservations"]["inst-owned"]

    def test_stale_claim_generation_cannot_take_ownership_back(self):
        from treesight.billing.accounting import claim_run, release_run_claim

        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-fenced": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": False,
                        "ts": "2026-06-10T00:00:00+00:00",
                        "claimed": True,
                        "claim_id": "attempt-c",
                        "claim_root_id": "attempt-a",
                        "claim_generation": 3,
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        _state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch("treesight.billing.accounting._now", return_value=datetime(2026, 6, 15, tzinfo=UTC)),
        ):
            assert (
                claim_run(
                    org_id="org-1",
                    instance_id="inst-fenced",
                    claim_id="attempt-b",
                    previous_claim_id="attempt-a",
                    claim_generation=2,
                )
                is False
            )
            assert release_run_claim(org_id="org-1", instance_id="inst-fenced", claim_id="attempt-b") is False

        reservation = org["usage"]["reservations"]["inst-fenced"]
        assert reservation["claim_id"] == "attempt-c"
        assert reservation["claim_generation"] == 3

    def test_record_terminal_status_updates_claimed_reservation(self):
        from treesight.billing.accounting import record_run_terminal_status

        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-terminal": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": "2026-06-10T00:00:00+00:00",
                        "claimed": True,
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        state, read, replace = _stub_storage(org)

        with patch(_READ_ETAG, side_effect=read), patch(_REPLACE_ETAG, side_effect=replace):
            assert record_run_terminal_status(org_id="org-1", instance_id="inst-terminal", status="completed") is True

        assert org["usage"]["reservations"]["inst-terminal"]["terminal_status"] == "completed"
        assert state["replace_calls"] == 1

    def test_expired_terminal_reservations_reconcile_completed_and_failed_work(self):
        from treesight.billing.accounting import _expire_orphaned_reservations
        from treesight.constants import RESERVATION_RETENTION_DAYS

        now = datetime(2026, 6, 15, tzinfo=UTC)
        usage = {
            "runs_reserved": 2,
            "runs_completed": 0,
            "eudr_runs_completed": 0,
            "runs_refunded": 0,
            "reservations": {
                "completed": {
                    "user_id": "u-pro",
                    "parcel_count": 1,
                    "is_eudr": True,
                    "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                    "claimed": True,
                    "terminal_status": "completed",
                },
                "failed": {
                    "user_id": "u-pro",
                    "parcel_count": 1,
                    "is_eudr": False,
                    "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                    "claimed": True,
                    "terminal_status": "failed",
                },
            },
            "finalized_instance_ids": [],
            "member_used": {"u-pro": 2},
        }

        _expire_orphaned_reservations(usage, now)

        assert usage["runs_reserved"] == 0
        assert usage["runs_completed"] == 1
        assert usage["eudr_runs_completed"] == 1
        assert usage["runs_refunded"] == 1
        assert usage["member_used"]["u-pro"] == 1
        assert usage["reservations"] == {}
        assert set(usage["finalized_instance_ids"]) == {"completed", "failed"}

    def test_expiry_winning_etag_conflict_prevents_claim(self):
        from copy import deepcopy

        from treesight.billing.accounting import _expire_orphaned_reservations, claim_run
        from treesight.constants import RESERVATION_RETENTION_DAYS
        from treesight.storage.cosmos import EtagPreconditionFailedError

        now = datetime(2026, 6, 15, tzinfo=UTC)
        org = _org(
            usage={
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-race": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": False,
                        "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        version = 1
        conflict_injected = False

        def read_org(_container, _item_id, _pk):
            return deepcopy(org), f"etag-{version}"

        def replace_org(_container, item, *, etag):
            nonlocal version, conflict_injected
            if not conflict_injected:
                assert etag == "etag-1"
                _expire_orphaned_reservations(org["usage"], now)
                version = 2
                conflict_injected = True
                raise EtagPreconditionFailedError("expiry won the ETag race")
            assert etag == "etag-2"
            org.clear()
            org.update(item)
            return item

        with (
            patch(_READ_ETAG, side_effect=read_org),
            patch(_REPLACE_ETAG, side_effect=replace_org),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            assert claim_run(org_id="org-1", instance_id="inst-race", claim_id="late-attempt") is False

        assert conflict_injected is True
        assert org["usage"]["reservations"] == {}
        assert org["usage"]["runs_reserved"] == 0
        assert org["usage"]["runs_refunded"] == 1

    def test_rollover_expires_old_orphans_but_preserves_recent_inflight_work(self):
        now = datetime(2026, 12, 28, tzinfo=UTC)
        stale_reservations = {
            f"orphan-{index}": {
                "user_id": "u-pro",
                "parcel_count": 1,
                "is_eudr": False,
                "ts": "2026-10-01T00:00:00+00:00",
            }
            for index in range(15)
        }
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2026-11-01T00:00:00+00:00",
                "period_end": "2026-12-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "recent-inflight": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": False,
                        "ts": "2026-12-27T00:00:00+00:00",
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            },
        )
        org["usage_history"] = [
            {
                "period_start": f"2025-{index:02d}-01T00:00:00+00:00",
                "period_end": f"2025-{index:02d}-28T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {instance_id: reservation},
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
            for index, (instance_id, reservation) in enumerate(stale_reservations.items(), start=1)
        ]
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
            patch("treesight.billing.accounting._now", return_value=now),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="current-run",
            )

        history = org["usage_history"]
        assert len(history) == 13
        assert sum(len(block["reservations"]) for block in history) == 1
        retained = next(block for block in history if "recent-inflight" in block["reservations"])
        assert retained["runs_reserved"] == 1
        assert retained["member_used"]["u-pro"] == 1
        assert all(block["runs_refunded"] == 1 for block in history if block is not retained)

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

    def test_release_run_claim_clears_only_the_claim_with_etag(self):
        from treesight.billing.accounting import _expire_orphaned_reservations, claim_run, release_run_claim
        from treesight.constants import RESERVATION_RETENTION_DAYS

        org = _org(
            usage={
                "period_start": "2026-04-01T00:00:00+00:00",
                "period_end": "2026-05-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-start-failed": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": False,
                        "ts": "2026-04-10T00:00:00+00:00",
                        "claimed": True,
                        "claim_id": "failed-attempt",
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        )
        state, read, replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
        ):
            assert release_run_claim(org_id="org-1", instance_id="inst-start-failed", claim_id="failed-attempt") is True

        reservation = org["usage"]["reservations"]["inst-start-failed"]
        assert "claimed" not in reservation
        assert org["usage"]["runs_reserved"] == 1
        assert org["usage"]["runs_refunded"] == 0
        assert state["replace_calls"] == 1

        with (
            patch(_READ_ETAG, side_effect=read),
            patch(_REPLACE_ETAG, side_effect=replace),
            patch(
                "treesight.billing.accounting._now",
                return_value=datetime(2026, 4, 10, tzinfo=UTC),
            ),
        ):
            assert claim_run(org_id="org-1", instance_id="inst-start-failed", claim_id="retry-attempt") is True
            assert release_run_claim(org_id="org-1", instance_id="inst-start-failed", claim_id="retry-attempt") is True

        _expire_orphaned_reservations(
            org["usage"],
            datetime(2026, 4, 10, tzinfo=UTC) + timedelta(days=RESERVATION_RETENTION_DAYS + 1),
        )
        assert org["usage"]["reservations"] == {}
        assert org["usage"]["runs_reserved"] == 0
        assert org["usage"]["runs_refunded"] == 1
        assert org["usage"]["member_used"]["u-pro"] == 0
        assert state["replace_calls"] == 3

    def test_claimed_historical_reservation_survives_expiry_and_finalizes(self):
        from treesight.billing.accounting import claim_run
        from treesight.constants import RESERVATION_RETENTION_DAYS

        claim_time = datetime(2026, 5, 31, tzinfo=UTC)
        cleanup_time = claim_time + timedelta(days=RESERVATION_RETENTION_DAYS + 1)
        org = _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2026-05-01T00:00:00+00:00",
                "period_end": "2026-06-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {},
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            },
        )
        org["usage_history"] = [
            {
                "period_start": "2026-04-01T00:00:00+00:00",
                "period_end": "2026-05-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-claimed": {
                        "user_id": "u-pro",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": (claim_time - timedelta(days=1)).isoformat(),
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u-pro": 1},
            }
        ]
        _state, _read, _replace = _stub_storage(org)

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
            patch("treesight.billing.accounting._now", return_value=claim_time),
        ):
            assert claim_run(org_id="org-1", instance_id="inst-claimed", claim_id="delivery-a") is True
            assert claim_run(org_id="org-1", instance_id="inst-claimed", claim_id="delivery-a") is True

        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
            patch("treesight.billing.accounting._now", return_value=cleanup_time),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-current",
            )
            finalize_run(org_id="org-1", instance_id="inst-claimed", status="completed")

        archived = org["usage_history"][0]
        assert archived["runs_completed"] == 1
        assert archived["eudr_runs_completed"] == 1
        assert archived["runs_refunded"] == 0
        assert archived["reservations"] == {}
        assert "inst-claimed" in archived["finalized_instance_ids"]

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

    def test_reservation_retry_preserves_concurrent_membership_suppression(self):
        org = _org(members=[{"user_id": "u-pro", "role": "owner", "email": "shared@example.com"}])
        current = deepcopy(org)
        version = [1]
        calls = {"reads": 0, "replaces": 0}

        def read_latest(_container: str, _item_id: str, _partition_key: str):
            calls["reads"] += 1
            return deepcopy(current), f"etag-{version[0]}"

        def replace_latest(_container: str, item: dict[str, Any], *, etag: str):
            calls["replaces"] += 1
            if calls["replaces"] == 1:
                current["members"][0]["_email_recovery_disabled"] = True
                version[0] += 1
                from treesight.storage.cosmos import EtagPreconditionFailedError

                raise EtagPreconditionFailedError("concurrent member removal")
            if etag != f"etag-{version[0]}":
                from treesight.storage.cosmos import EtagPreconditionFailedError

                raise EtagPreconditionFailedError("stale reservation etag")
            current.clear()
            current.update(item)
            version[0] += 1
            return item

        with (
            patch(_READ_ETAG, side_effect=read_latest),
            patch(_REPLACE_ETAG, side_effect=replace_latest),
            patch(_GET_SUB, return_value=_sub("pro")),
        ):
            reservation = reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-preserve-member-state",
            )

        assert reservation.parcel_count == 1
        assert current["members"][0]["_email_recovery_disabled"] is True
        assert current["usage"]["runs_reserved"] == 1
        assert calls == {"reads": 2, "replaces": 2}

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
        return _org(
            members=[{"user_id": "u-pro", "role": "owner"}],
            usage={
                "period_start": "2026-05-01T00:00:00+00:00",
                "period_end": "2026-06-01T00:00:00+00:00",
                "runs_reserved": 7,
                "runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-1": {
                        "user_id": "u-pro",
                        "parcel_count": 7,
                        "is_eudr": True,
                        "ts": "2026-05-14T10:00:00+00:00",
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
        assert u.get("eudr_runs_completed", 0) == 0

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

    def test_completed_eudr_run_records_usage_locally(self):
        org = self._seed()
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
        assert org["usage"]["eudr_runs_completed"] == 7
        assert org["usage"]["runs_completed"] == 7
        assert "pending_eudr_metering" not in org["usage"]

    def test_late_eudr_completion_updates_its_archived_period(self):
        org = self._seed()
        state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
            patch(_GET_SUB, return_value=_sub("pro")),
            patch("treesight.billing.accounting._now", return_value=datetime(2026, 6, 5, tzinfo=UTC)),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u-pro",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-2",
            )
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        archived = org["usage_history"][-1]
        assert archived["period_start"] == "2026-05-01T00:00:00+00:00"
        assert archived["runs_completed"] == 7
        assert archived["eudr_runs_completed"] == 7
        assert "inst-1" not in archived["reservations"]
        assert "inst-1" in archived["finalized_instance_ids"]
        assert org["usage"]["runs_reserved"] == 1
        assert "inst-2" in org["usage"]["reservations"]
        assert state["replace_calls"] == 2

    def test_completed_non_eudr_run_skips_eudr_usage_recording(self):
        org = self._seed()
        org["usage"]["reservations"]["inst-1"]["is_eudr"] = False
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["usage"].get("eudr_runs_completed", 0) == 0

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

    def test_completed_eudr_replay_does_not_double_count_local_usage(self):
        org = self._seed()
        _state, _read, _replace = _stub_storage(org)
        with (
            patch(_READ_ETAG, side_effect=_read),
            patch(_REPLACE_ETAG, side_effect=_replace),
        ):
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")
            finalize_run(org_id="org-1", instance_id="inst-1", status="completed")

        assert org["usage"]["eudr_runs_completed"] == 7
        assert org["usage"]["runs_completed"] == 7
        assert "pending_eudr_metering" not in org["usage"]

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
            "eudr_runs_completed": 1,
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
        assert snap["eudr_reserved"] == 3
        assert snap["eudr_completed"] == 1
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
