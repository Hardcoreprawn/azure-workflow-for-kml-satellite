from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from treesight.constants import EUDR_INCLUDED_PARCELS, EUDR_OVERAGE_TIERS
from treesight.security.eudr_billing import eudr_graduated_overage_gbp

ROOT = Path(__file__).resolve().parents[1]
APP_EUDR_JS = ROOT / "website" / "js" / "app-eudr.js"
APP_PREFLIGHT_JS = ROOT / "website" / "js" / "app-analysis-preflight.js"
APP_SHELL_JS = ROOT / "website" / "js" / "app-shell.js"

_NODE = shutil.which("node")
_SKIP_NO_NODE = pytest.mark.skipif(_NODE is None, reason="node runtime required")


def _compute_eudr_cost_estimate(parcel_count: int, billing: dict | None) -> str:
    if _NODE is None:
        pytest.skip("node runtime required for frontend estimator regression tests")
    script = f"""
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync({json.dumps(str(APP_EUDR_JS))}, 'utf8');
const context = {{
  window: {{}},
  document: {{ getElementById: () => null }},
  console,
}};
vm.createContext(context);
const fixedNow = Date.parse('2026-12-15T12:00:00+00:00');
context.Date = class extends Date {{
    static now() {{ return fixedNow; }}
}};
vm.runInContext(source, context);
const profile = {{ enableParcelCostEstimate: true }};
const billing = {json.dumps(billing)};
const result = context.window.CanopexEudr.computeCostEstimate({parcel_count}, profile, billing);
process.stdout.write(JSON.stringify(result));
"""
    proc = subprocess.run(
        [_NODE, "-e", script],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def _pilot_billing(**fields: object) -> dict:
    return {
        "billing_mode": "free_pilot",
        "chargeable": False,
        "usage_verified": True,
        "period_end": "2027-01-01T00:00:00+00:00",
        **fields,
    }


class TestEudrCostEstimate:
    def test_fully_included_submission(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=6,
            billing=_pilot_billing(period_parcels_used=4, included_parcels=10),
        )
        assert result == (
            "Within proposed 10-parcel tariff inclusion · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_included_edge_exact_fills_quota(self) -> None:
        # Submitting exactly as many parcels as remain in quota → 0 remaining
        result = _compute_eudr_cost_estimate(
            parcel_count=10,
            billing=_pilot_billing(period_parcels_used=0, included_parcels=10),
        )
        assert result == (
            "Within proposed 10-parcel tariff inclusion · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_submission_partially_exceeds_included_quota(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=8,
            billing=_pilot_billing(period_parcels_used=6, included_parcels=10),
        )
        assert result == (
            "£12 shadow overage (4 × £3/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_submission_crosses_100_parcel_threshold(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=20,
            billing=_pilot_billing(period_parcels_used=96, included_parcels=10),
        )
        assert result == (
            "£52 shadow overage (20 × £2.60 avg/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_submission_99_to_101_crosses_first_threshold(self) -> None:
        # used=99, submit 2 → parcel 100 at £3, parcel 101 at £2.50 → £5.50
        result = _compute_eudr_cost_estimate(
            parcel_count=2,
            billing=_pilot_billing(period_parcels_used=99, included_parcels=10),
        )
        assert result == (
            "£5.50 shadow overage (2 × £2.75 avg/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_submission_crosses_500_parcel_threshold(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=20,
            billing=_pilot_billing(period_parcels_used=495, included_parcels=10),
        )
        assert result == (
            "£39.50 shadow overage (20 × £1.98 avg/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_submission_490_to_510_crosses_second_threshold(self) -> None:
        # used=490, submit 20 → 10 at £2.50 (491-500) + 10 at £1.80 (501-510) → £25+£18=£43
        result = _compute_eudr_cost_estimate(
            parcel_count=20,
            billing=_pilot_billing(period_parcels_used=490, included_parcels=10),
        )
        assert result == (
            "£43 shadow overage (20 × £2.15 avg/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_browser_estimate_matches_backend_pricing_across_quota_and_tiers(self) -> None:
        scenarios = [
            (0, EUDR_INCLUDED_PARCELS),
            (max(EUDR_INCLUDED_PARCELS - 1, 0), 2),
        ]
        for threshold, _ in EUDR_OVERAGE_TIERS:
            scenarios.extend(
                [
                    (threshold - 1, 2),
                    (threshold - 2, 4),
                    (threshold + 1, 3),
                ]
            )

        for period_used, parcel_count in scenarios:
            result = _compute_eudr_cost_estimate(
                parcel_count=parcel_count,
                billing=_pilot_billing(
                    period_parcels_used=period_used,
                    included_parcels=EUDR_INCLUDED_PARCELS,
                ),
            )
            previous_charge = eudr_graduated_overage_gbp(period_used, EUDR_INCLUDED_PARCELS)
            final_charge = eudr_graduated_overage_gbp(period_used + parcel_count, EUDR_INCLUDED_PARCELS)
            expected = round(final_charge - previous_charge, 2)

            if expected == 0:
                assert result.startswith("Within proposed ")
                assert "organisation quota still applies" in result
            else:
                displayed = float(result.split(" shadow overage (", 1)[0].removeprefix("£"))
                assert displayed == pytest.approx(expected), (period_used, parcel_count, result)

    def test_already_above_100_threshold(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=3,
            billing=_pilot_billing(period_parcels_used=140, included_parcels=10),
        )
        assert result == (
            "£7.50 shadow overage (3 × £2.50/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_already_above_500_threshold(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=3,
            billing=_pilot_billing(period_parcels_used=520, included_parcels=10),
        )
        assert result == (
            "£5.40 shadow overage (3 × £1.80/parcel) · excludes proposed £49 monthly base · "
            "no charge during pilot; organisation quota still applies"
        )

    def test_chargeable_pilot_mode_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=1,
            billing={
                "billing_mode": "free_pilot",
                "chargeable": True,
                "usage_verified": True,
                "period_parcels_used": 0,
                "included_parcels": 10,
            },
        )
        assert result == "—"

    def test_unverified_pilot_mode_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=1,
            billing={
                "billing_mode": "free_pilot",
                "chargeable": False,
                "period_parcels_used": 0,
                "included_parcels": 10,
            },
        )
        assert result == "—"

    def test_expired_explicit_snapshot_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=1,
            billing=_pilot_billing(period_parcels_used=0, included_parcels=10, period_end="2026-12-01T00:00:00+00:00"),
        )
        assert result == "—"

    def test_verified_snapshot_without_tariff_counts_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=1,
            billing=_pilot_billing(),
        )
        assert result == "—"

    def test_unknown_billing_mode_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(
            parcel_count=5,
            billing={"billing_mode": "unavailable"},
        )
        assert result == "—"

    def test_missing_billing_snapshot_hides_estimate(self) -> None:
        result = _compute_eudr_cost_estimate(parcel_count=4, billing=None)
        assert result == "—"


class TestPreflightEstimatorIntegration:
    def test_preflight_delegates_estimator_to_canopex_eudr_module(self) -> None:
        preflight_content = APP_PREFLIGHT_JS.read_text()
        shell_content = APP_SHELL_JS.read_text()
        assert "computeEudrCostEstimate: eudrModule.computeCostEstimate" in shell_content
        assert "period_parcels_used" not in preflight_content
        assert "included_parcels" not in preflight_content

    def test_pricing_docs_state_the_base_fee_is_excluded(self) -> None:
        adr = (ROOT / "docs/adr/0010-eudr-free-pilot-and-billing-boundary.md").read_text()
        journey = (ROOT / "docs/EUDR_USER_JOURNEYS.md").read_text()

        assert "excludes the proposed £49 monthly base" in adr
        assert "excludes the proposed £49 monthly base" in journey
