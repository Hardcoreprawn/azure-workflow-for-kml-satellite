"""Direct unit coverage for orchestrator phase generator functions.

_phase_ingestion / _phase_acquisition / _fulfil_batch / _fulfil_download /
_fulfil_post_process / _phase_fulfilment / _phase_enrichment /
_safe_finalize_run / _safe_write_pipeline_stats are pure Durable Functions
generators extracted from orchestrator.py (#1292). Existing orchestration
tests (tests/test_aoi_orchestrator_coverage.py) mock these functions
wholesale to test aoi_orchestrator.py's own glue logic, so their real
bodies were never directly exercised. Closes the gap exposed by the #1292
extraction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from blueprints.pipeline._phase_acquisition import _phase_acquisition
from blueprints.pipeline._phase_enrichment import (
    _phase_enrichment,
    _safe_finalize_run,
    _safe_write_pipeline_stats,
)
from blueprints.pipeline._phase_fulfilment import (
    _fulfil_batch,
    _fulfil_download,
    _fulfil_post_process,
    _phase_fulfilment,
)
from blueprints.pipeline._phase_ingestion import _phase_ingestion


def _drain(gen, responses):
    """Drive a Durable Functions generator to completion.

    ``responses`` supplies the value each pending ``yield`` resolves to, in
    order. The first ``.send(None)`` merely starts the generator.
    """
    responses_iter = iter(responses)
    send_value = None
    while True:
        try:
            gen.send(send_value)
        except StopIteration as exc:
            return exc.value
        send_value = next(responses_iter, None)


CTX = {"project_name": "proj", "timestamp": "2024-01-01T00-00-00"}


class TestPhaseIngestion:
    def test_offloaded_features_path(self):
        """Offloaded feature refs are sent directly to AOI preparation."""
        context = MagicMock()

        # Yields: parse_kml, prepare_aoi task_all, then write_metadata task_all.
        responses = [
            {"feature_refs": ["claims/kml-ref.json"], "count": 1},
            [
                {
                    "ref": "claims/aoi-0.json",
                    "key": "A",
                    "feature_name": "A",
                    "area_ha": 1.0,
                    "centroid": [0.5, 0.5],
                }
            ],
            [{"status": "ok"}],  # write_metadata
        ]

        gen = _phase_ingestion(context, {"blob_name": "x.kml"}, "inst-1", CTX)
        result = _drain(gen, responses)

        assert result["ingestion"]["offloaded"] is True
        assert result["ingestion"]["feature_count"] == 1
        preparation_call = next(call for call in context.call_activity.call_args_list if call.args[0] == "prepare_aoi")
        assert preparation_call.args[1]["feature_ref"] == "claims/kml-ref.json"
        assert "feature" not in preparation_call.args[1]


class TestPhaseAcquisition:
    def test_composite_full_drain_returns_ready_and_routing(self):
        context = MagicMock()
        aoi_refs = [{"key": "A", "ref": "claims/aoi-0.json"}]
        # Yields: task_all(acq_tasks) then task_all(poll_tasks).
        responses = [
            [[{"order_id": "ord-1", "aoi_feature_name": "A", "aoi_key": "A"}]],
            [{"order_id": "ord-1", "state": "ready", "aoi_feature_name": "A", "is_terminal": True}],
        ]

        gen = _phase_acquisition(context, {"composite_search": True}, aoi_refs, {"A": 1.0})
        result = _drain(gen, responses)

        assert result["acquisition"]["ready_count"] == 1
        assert "serverless_ready" in result
        assert "batch_ready" in result


class TestFulfilBatch:
    def test_polls_until_all_complete(self):
        """Covers the pending -> create_timer -> re-poll -> resolved loop."""
        context = MagicMock()
        context.current_utc_datetime = datetime(2024, 1, 1, tzinfo=UTC)
        submit_result = [{"job_id": "j1", "task_id": "t1", "state": "submitted"}]
        poll_still_pending = [{"job_id": "j1", "task_id": "t1", "state": "submitted"}]
        poll_resolved = [{"job_id": "j1", "task_id": "t1", "state": "completed"}]

        gen = _fulfil_batch(
            context,
            [{"order_id": "ord-1", "aoi_feature_name": "A"}],
            {"ord-1": "https://example.test/asset"},
            "output",
            CTX,
        )
        # Yields: submit_tasks, poll(1st), create_timer, poll(2nd)
        result = _drain(gen, [submit_result, poll_still_pending, None, poll_resolved])

        assert result["batch_tracking"][0]["state"] == "completed"
        context.create_timer.assert_called_once()


class TestFulfilDownloadAndPostProcess:
    def test_fulfil_download_returns_all_results(self):
        context = MagicMock()
        download_results = [{"state": "completed", "aoi_feature_name": "A", "aoi_key": "A"}]

        gen = _fulfil_download(
            context,
            [{"order_id": "ord-1", "aoi_feature_name": "A", "aoi_key": "A"}],
            {},
            CTX,
            {},
            {},
            {"A": "claims/aoi-0.json"},
            "output",
        )
        result = _drain(gen, [download_results])

        assert result["download_results"] == download_results

    def test_fulfil_post_process_returns_all_results(self):
        context = MagicMock()
        pp_results = [{"state": "completed", "clipped": True}]

        gen = _fulfil_post_process(
            context,
            [{"state": "completed", "aoi_feature_name": "A", "aoi_key": "A"}],
            {},
            CTX,
            {"A": "claims/aoi-0.json"},
            "output",
        )
        result = _drain(gen, [pp_results])

        assert result["pp_results"] == pp_results


class TestPhaseFulfilment:
    def test_batch_and_serverless_paths_combined(self):
        """Covers the batch_ready branch plus the download/post-process glue."""
        context = MagicMock()
        batch_submit_result = [{"job_id": "j1", "task_id": "t1", "state": "completed"}]
        download_results = [{"state": "completed", "aoi_feature_name": "B", "aoi_key": "B"}]
        pp_results = [{"state": "completed", "clipped": True}]

        acq_result = {
            "serverless_ready": [{"order_id": "ord-2", "aoi_feature_name": "B", "aoi_key": "B"}],
            "batch_ready": [{"order_id": "ord-1", "aoi_feature_name": "A"}],
            "asset_urls": {},
            "order_meta": {},
            "aoi_ref_lookup": {"A": "claims/0.json", "B": "claims/1.json"},
        }

        gen = _phase_fulfilment(context, {}, CTX, acq_result)
        result = _drain(gen, [batch_submit_result, download_results, pp_results])

        f = result["fulfilment"]
        assert f["batch_submitted"] == 1
        assert f["batch_succeeded"] == 1
        # 1 serverless download (B) + 1 completed batch item (A).
        assert f["downloads_succeeded"] == 2
        assert f["pp_clipped"] == 1


class TestPhaseEnrichment:
    def test_no_aoi_refs_short_circuits(self):
        context = MagicMock()

        gen = _phase_enrichment(context, {}, CTX, [], "output")
        result = _drain(gen, [])

        assert result == {}

    def test_maximum_aoi_reference_fanout_fits_dts_message_limit(self):
        import json

        from treesight.constants import DTS_MESSAGE_LIMIT_BYTES, MAX_FEATURES_PER_KML

        context = MagicMock()
        context.instance_id = "00000000-0000-4000-8000-000000000000"
        aoi_refs = [
            {
                "ref": f"claims/{context.instance_id}/aoi_{index}.json",
                "key": f"aoi_{index}",
                "area_ha": 1.7976931348623157e308,
                "centroid": [179.99999999999997, -89.99999999999997],
            }
            for index in range(MAX_FEATURES_PER_KML)
        ]
        data_sources_and_imagery = [{"weather": {}}, {"imagery": []}]
        per_aoi_results = [
            {"aoi_index": index, "ref": f"claims/{context.instance_id}/enrichment_aoi_{index}.json"}
            for index in range(MAX_FEATURES_PER_KML)
        ]
        context.task_all.side_effect = [data_sources_and_imagery, per_aoi_results]

        gen = _phase_enrichment(context, {}, CTX, aoi_refs, "output")
        _drain(gen, [data_sources_and_imagery, per_aoi_results, {"manifest_path": "manifest.json"}])

        activity_payloads = [
            call.args[2]
            for call in context.call_activity_with_retry.call_args_list
            if call.args[0] in {"enrich_data_sources", "enrich_imagery", "enrich_single_aoi", "enrich_finalize"}
        ]
        serialized_sizes = [
            len(json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8"))
            for payload in activity_payloads
        ]
        assert len(aoi_refs) == MAX_FEATURES_PER_KML
        assert len(activity_payloads) == MAX_FEATURES_PER_KML + 3
        assert max(serialized_sizes) < DTS_MESSAGE_LIMIT_BYTES

    def test_full_drain_with_per_aoi_fanout(self):
        context = MagicMock()
        context.instance_id = "run-1"
        data_sources_and_imagery = [{"weather": {}}, {"imagery": []}]
        per_aoi_results = [
            {"aoi_index": 0, "ref": "claims/run-1/enrichment_aoi_0.json"},
            {"aoi_index": 1, "ref": "claims/run-1/enrichment_aoi_1.json"},
        ]
        enrichment_manifest = {"manifest": True}
        context.task_all.side_effect = [data_sources_and_imagery, per_aoi_results]

        gen = _phase_enrichment(
            context,
            {},
            CTX,
            [{"ref": "claims/aoi/A.json", "key": "A"}, {"ref": "claims/aoi/B.json", "key": "B"}],
            "output",
        )
        result = _drain(gen, [data_sources_and_imagery, per_aoi_results, enrichment_manifest])

        assert result == enrichment_manifest
        enrichment_calls = [
            call for call in context.call_activity_with_retry.call_args_list if call.args[0] == "enrich_single_aoi"
        ]
        assert len(enrichment_calls) == 2
        assert all(call.args[2]["instance_id"] == "run-1" for call in enrichment_calls)
        parallel_calls = [
            call
            for call in context.call_activity_with_retry.call_args_list
            if call.args[0] in {"enrich_data_sources", "enrich_imagery"}
        ]
        assert len(parallel_calls) == 2
        assert all(call.args[2]["instance_id"] == "run-1" for call in parallel_calls)
        assert context.call_activity_with_retry.call_args.args[2]["aoi_refs"] == [
            {"ref": "claims/aoi/A.json", "key": "A"},
            {"ref": "claims/aoi/B.json", "key": "B"},
        ]


class TestSafeFinalizeRun:
    def test_success(self):
        context = MagicMock()

        gen = _safe_finalize_run(context, "org-1", "inst-1", "completed")
        result = _drain(gen, [{"ok": True}])

        assert result is None
        call_args = context.call_activity_with_retry.call_args
        assert call_args.args[0] == "finalize_run_completed"

    def test_exception_is_swallowed(self):
        """Best-effort finalization must not propagate activity failures."""
        context = MagicMock()

        gen = _safe_finalize_run(context, "org-1", "inst-1", "failed")
        gen.send(None)
        with pytest.raises(StopIteration):
            gen.throw(RuntimeError("activity failed"))


class TestSafeWritePipelineStats:
    def test_success(self):
        context = MagicMock()
        context.call_activity_with_retry.return_value = {"ok": True}
        ing = {"ingestion": {"aoi_count": 1}}

        gen = _safe_write_pipeline_stats(context, {"user_id": "u1", "tier": "free"}, ing, {}, {}, {}, "inst-1")
        result = _drain(gen, [{"ok": True}])

        assert result is None
        call_args = context.call_activity_with_retry.call_args
        assert call_args.args[0] == "write_pipeline_stats"

    def test_exception_is_swallowed(self):
        """Best-effort telemetry write must not propagate activity failures."""
        context = MagicMock()
        ing = {"ingestion": {"aoi_count": 1}}

        gen = _safe_write_pipeline_stats(context, {}, ing, {}, {}, {}, "inst-1")
        gen.send(None)
        with pytest.raises(StopIteration):
            gen.throw(RuntimeError("cosmos write failed"))


class TestOrgDemoFinalization:
    @staticmethod
    def _gen_return(value):
        if False:
            yield None
        return value

    @staticmethod
    def _context():
        context = MagicMock()
        context.instance_id = "demo-org-run"
        context.current_utc_datetime = datetime(2026, 12, 28, tzinfo=UTC)
        context.get_input.return_value = {
            "user_id": "demo-user",
            "tier": "demo",
            "org_id": "org-1",
            "blob_name": "uploads/sample.kml",
        }
        return context

    def test_completed_demo_run_finalizes_org_reservation(self):
        from blueprints.pipeline import orchestrator

        context = self._context()
        with (
            patch.object(
                orchestrator,
                "derive_project_context",
                return_value={"project_name": "sample", "timestamp": "20261228T000000Z"},
            ),
            patch.object(
                orchestrator,
                "_phase_ingestion",
                side_effect=lambda *_args: self._gen_return({"aoi_refs": [], "aoi_area_by_key": {}, "ingestion": {}}),
            ),
            patch.object(orchestrator, "_dispatch_acq_ful", side_effect=lambda *_args: self._gen_return(({}, {}))),
            patch.object(orchestrator, "_phase_enrichment", side_effect=lambda *_args: self._gen_return({})),
            patch.object(orchestrator, "build_pipeline_summary", return_value={"summary": True}),
            patch.object(
                orchestrator,
                "_store_summary_details",
                side_effect=lambda _context, summary, *_args: self._gen_return(summary),
            ),
            patch.object(
                orchestrator,
                "_safe_finalize_run",
                side_effect=lambda *_args: self._gen_return(None),
            ) as finalize,
            patch.object(
                orchestrator,
                "_safe_write_pipeline_stats",
                side_effect=lambda *_args: self._gen_return(None),
            ),
        ):
            _drain(orchestrator.treesight_orchestrator._function._func.orchestrator_function(context), [])

        finalize.assert_called_once_with(context, "org-1", "demo-org-run", "completed")

    def test_failed_demo_run_refunds_org_reservation(self):
        from blueprints.pipeline import orchestrator

        context = self._context()

        def fail_ingestion(*_args):
            raise RuntimeError("demo pipeline failed")

        with (
            patch.object(
                orchestrator,
                "derive_project_context",
                return_value={"project_name": "sample", "timestamp": "20261228T000000Z"},
            ),
            patch.object(orchestrator, "_phase_ingestion", side_effect=fail_ingestion),
            patch.object(
                orchestrator,
                "_safe_finalize_run",
                side_effect=lambda *_args: self._gen_return(None),
            ) as finalize,
        ):
            with pytest.raises(RuntimeError, match="demo pipeline failed"):
                _drain(orchestrator.treesight_orchestrator._function._func.orchestrator_function(context), [])

        finalize.assert_called_once_with(context, "org-1", "demo-org-run", "failed")
