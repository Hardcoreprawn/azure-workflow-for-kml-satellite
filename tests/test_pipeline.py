"""Tests for pipeline modules — orchestrator helpers (§3)."""

from __future__ import annotations

import contextlib
import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from blueprints.pipeline._helpers import (
    _acq_payload,
    _aggregate_aoi_results,
    _download_payload,
    _poll_payload,
    _post_process_payload,
)
from blueprints.pipeline.history import _parse_history_limit, _parse_history_offset
from treesight.pipeline.orchestrator import (
    build_pipeline_summary,
    derive_project_context,
    get_batch_config,
)
from treesight.storage.offload import PayloadOffloader

GEOMETRY = {
    "parts": [{"outer": [[36.8, -1.3], [36.81, -1.3], [36.81, -1.31], [36.8, -1.3]], "inners": []}],
    "crs": "EPSG:4326",
}


def test_kml_aoi_and_durable_payload_preserve_multiple_holes_and_island():
    from blueprints.pipeline._payloads import _collect_per_aoi_geometries
    from blueprints.pipeline.submission import _features_to_kml_bytes
    from treesight.geo import prepare_aoi
    from treesight.models.feature import Feature
    from treesight.models.geometry import PolygonGeometry, PolygonPart
    from treesight.parsers.lxml_parser import parse_kml_lxml

    geometry = PolygonGeometry(
        parts=(
            PolygonPart(
                outer=((0, 0), (5, 0), (5, 5), (0, 5), (0, 0)),
                inners=(
                    ((1, 1), (2, 1), (2, 2), (1, 2), (1, 1)),
                    ((3, 3), (4, 3), (4, 4), (3, 4), (3, 3)),
                ),
            ),
            PolygonPart(outer=((1.2, 1.2), (1.8, 1.2), (1.8, 1.8), (1.2, 1.8), (1.2, 1.2))),
        )
    )
    source = Feature(name="Holey plot", geometry=geometry)
    parsed = parse_kml_lxml(_features_to_kml_bytes([source]))
    assert len(parsed) == 1
    assert parsed[0].geometry == geometry

    prepared = prepare_aoi(parsed[0])
    payload = _collect_per_aoi_geometries([json.loads(prepared.model_dump_json())])
    restored = PolygonGeometry.model_validate(json.loads(json.dumps(payload))[0]["geometry"])
    assert restored == geometry
    assert payload[0]["area_ha"] == prepared.area_ha


class TestDeriveProjectContext:
    def test_extracts_stem(self):
        ctx = derive_project_context("uploads/my-farm.kml", datetime(2026, 9, 11, tzinfo=UTC))
        assert ctx["project_name"] == "my-farm"

    def test_timestamp_format(self):
        ctx = derive_project_context("test.kml", datetime(2026, 9, 11, tzinfo=UTC))
        assert "T" in ctx["timestamp"]
        assert ctx["timestamp"].endswith("Z")

    def test_nested_path(self):
        ctx = derive_project_context("a/b/c/orchard.kml", datetime(2026, 9, 11, tzinfo=UTC))
        assert ctx["project_name"] == "orchard"


class TestGetBatchConfig:
    def test_defaults(self):
        cfg = get_batch_config({})
        assert cfg["poll_batch_size"] == 10
        assert cfg["download_batch_size"] == 10
        assert cfg["post_process_batch_size"] == 10

    def test_overrides(self):
        cfg = get_batch_config(
            {
                "poll_batch_size": 5,
                "download_batch_size": "20",
                "post_process_batch_size": 4.0,
            }
        )
        assert cfg["poll_batch_size"] == 5
        assert cfg["download_batch_size"] == 20
        assert cfg["post_process_batch_size"] == 4


class TestBuildPipelineSummary:
    def test_completed_summary(self):
        result = build_pipeline_summary(
            instance_id="inst-1",
            blob_name="test.kml",
            blob_url="https://storage/kml-input/test.kml",
            ingestion={
                "feature_count": 2,
                "aoi_count": 2,
                "metadata_count": 2,
                "metadata_results": [{"metadata_path": f"meta-{index}.json"} for index in range(2)],
            },
            acquisition={"ready_count": 2, "failed_count": 0, "imagery_outcomes": [{"state": "ready"}] * 2},
            fulfilment={
                "downloads_completed": 2,
                "downloads_succeeded": 2,
                "downloads_failed": 0,
                "download_results": [{"state": "completed", "blob_path": f"raw/{index}.tif"} for index in range(2)],
                "pp_completed": 2,
                "pp_clipped": 2,
                "pp_reprojected": 1,
                "pp_failed": 0,
                "post_process_results": [
                    {"source_blob_path": f"raw/{index}.tif", "clipped_blob_path": f"clip/{index}.tif"}
                    for index in range(2)
                ],
            },
        )
        assert result["status"] == "completed"
        assert result["feature_count"] == 2
        assert result["imagery_ready"] == 2
        assert result["artifacts"] == {
            "metadataPaths": ["meta-0.json", "meta-1.json"],
            "rawImageryPaths": ["raw/0.tif", "raw/1.tif"],
            "clippedImageryPaths": ["clip/0.tif", "clip/1.tif"],
        }
        assert (
            not {
                "metadata_results",
                "imagery_outcomes",
                "download_results",
                "post_process_results",
                "per_aoi_summaries",
            }
            & result.keys()
        )

    def test_partial_summary(self):
        result = build_pipeline_summary(
            instance_id="inst-2",
            blob_name="test.kml",
            blob_url="",
            ingestion={
                "feature_count": 3,
                "aoi_count": 3,
                "metadata_count": 3,
                "metadata_results": [],
            },
            acquisition={"ready_count": 2, "failed_count": 1, "imagery_outcomes": []},
            fulfilment={
                "downloads_completed": 2,
                "downloads_succeeded": 2,
                "downloads_failed": 0,
                "download_results": [],
                "pp_completed": 2,
                "pp_clipped": 1,
                "pp_reprojected": 0,
                "pp_failed": 0,
                "post_process_results": [],
            },
        )
        assert result["status"] == "partial_imagery"

    def test_maximum_pipeline_summary_is_chunked_below_dts_payload_limit(self):
        from treesight.constants import DTS_MESSAGE_LIMIT_BYTES, PAYLOAD_OFFLOAD_THRESHOLD_BYTES
        from treesight.pipeline.orchestrator import compact_pipeline_summary

        aoi_count = 500
        assets_per_aoi = 7
        result_count = aoi_count * assets_per_aoi
        metadata_results = [
            {"metadata_path": f"metadata/run/aoi-{index}.json", "kml_archive_path": f"source/run/aoi-{index}.kmz"}
            for index in range(aoi_count)
        ]
        imagery_outcomes = [
            {
                "state": "ready",
                "order_id": f"order-{index}",
                "scene_id": f"scene-{index}",
                "provider": "stub",
                "aoi_feature_name": f"aoi-{index // assets_per_aoi}",
                "poll_count": 1,
                "elapsed_seconds": 0.1,
                "error": "",
                "cloud_cover_pct": 0.0,
                "acquisition_date": "2026-01-01",
                "spatial_resolution_m": 10.0,
                "asset_url": "https://example.test/a.tif",
                "role": "data",
                "collection": "s2",
            }
            for index in range(result_count)
        ]
        download_results = [
            {
                "order_id": f"order-{index}",
                "scene_id": f"scene-{index}",
                "provider": "stub",
                "aoi_feature_name": f"aoi-{index // assets_per_aoi}",
                "blob_path": f"imagery/raw/run/aoi-{index // assets_per_aoi}/scene-{index}.tif",
                "adapter_blob_path": "",
                "container": "kml-output",
                "size_bytes": 1024,
                "content_type": "image/tiff",
                "download_duration_seconds": 0.1,
                "retry_count": 0,
                "state": "completed",
                "error": "",
            }
            for index in range(result_count)
        ]
        post_process_results = [
            {
                "order_id": f"order-{index}",
                "source_blob_path": download_results[index]["blob_path"],
                "clipped_blob_path": f"imagery/framed/run/aoi-{index // assets_per_aoi}/scene-{index}.tif",
                "container": "kml-output",
                "clipped": True,
                "reprojected": False,
                "source_crs": "EPSG:4326",
                "target_crs": "EPSG:4326",
                "source_size_bytes": 1024,
                "output_size_bytes": 1024,
                "processing_duration_seconds": 0.1,
                "state": "completed",
                "error": "",
                "clip_error": "",
            }
            for index in range(result_count)
        ]
        summary = build_pipeline_summary(
            instance_id="run-500",
            blob_name="maximum.kml",
            blob_url="",
            ingestion={
                "feature_count": aoi_count,
                "aoi_count": aoi_count,
                "metadata_count": aoi_count,
                "metadata_results": metadata_results,
            },
            acquisition={"ready_count": result_count, "imagery_outcomes": imagery_outcomes},
            fulfilment={
                "downloads_completed": result_count,
                "downloads_succeeded": result_count,
                "download_results": download_results,
                "pp_completed": result_count,
                "pp_clipped": result_count,
                "post_process_results": post_process_results,
            },
        )
        internal_details_size = len(
            json.dumps(
                {
                    "metadata_results": metadata_results,
                    "imagery_outcomes": imagery_outcomes,
                    "download_results": download_results,
                    "post_process_results": post_process_results,
                    "per_aoi_summaries": [{"feature_name": f"aoi-{i}"} for i in range(aoi_count)],
                },
                separators=(",", ":"),
                default=str,
            ).encode()
        )
        assert internal_details_size >= DTS_MESSAGE_LIMIT_BYTES

        bounded, chunks = compact_pipeline_summary(
            summary,
            output_container="kml-output",
            summary_prefix="metadata/maximum/20261216T000000Z/summary_details/run-500",
        )

        assert bounded["status"] == "completed"
        assert set(bounded["artifacts"]) == {"metadataPaths", "rawImageryPaths", "clippedImageryPaths"}
        assert not any(bounded["artifacts"].values())
        assert (
            not {
                "metadata_results",
                "imagery_outcomes",
                "download_results",
                "post_process_results",
                "per_aoi_summaries",
            }
            & bounded.keys()
        )
        assert chunks

        refs = [
            {
                "field": chunk["field"],
                "container": "kml-output",
                "ref": (
                    "metadata/maximum/20261216T000000Z/summary_details/run-500/"
                    f"{chunk['field']}_{chunk['chunk_index']}.json"
                ),
                "count": len(chunk["items"]),
            }
            for chunk in chunks
        ]
        bounded_with_refs = {**bounded, "details_refs": refs}
        assert len(json.dumps(bounded_with_refs, separators=(",", ":"), default=str).encode()) < DTS_MESSAGE_LIMIT_BYTES

        restored = {"metadata_results": [], "download_results": [], "post_process_results": []}
        for chunk in chunks:
            activity_input = {
                "instance_id": "run-500",
                "output_container": "kml-output",
                "summary_prefix": "metadata/maximum/20261216T000000Z/summary_details/run-500",
                **chunk,
            }
            assert len(json.dumps(activity_input, separators=(",", ":"), default=str).encode()) < (
                PAYLOAD_OFFLOAD_THRESHOLD_BYTES
            )
            assert all(isinstance(item, str) for item in chunk["items"])
            restored[chunk["field"]].extend(chunk["items"])
        for field, expected in (
            ("metadata_results", summary["artifacts"]["metadataPaths"]),
            ("download_results", summary["artifacts"]["rawImageryPaths"]),
            ("post_process_results", summary["artifacts"]["clippedImageryPaths"]),
        ):
            assert restored[field] == expected

    def test_summary_rejects_a_detail_item_larger_than_one_activity_message(self):
        from treesight.constants import PAYLOAD_OFFLOAD_THRESHOLD_BYTES
        from treesight.pipeline.orchestrator import compact_pipeline_summary

        summary = {
            "instance_id": "run-500",
            "status": "partial_imagery",
            "artifacts": {
                "metadataPaths": ["x" * PAYLOAD_OFFLOAD_THRESHOLD_BYTES],
                "rawImageryPaths": [],
                "clippedImageryPaths": [],
            },
        }

        with pytest.raises(ValueError, match="artifact path exceeds"):
            compact_pipeline_summary(summary)

    def test_small_summary_stays_inline(self):
        from treesight.pipeline.orchestrator import compact_pipeline_summary

        summary = {
            "status": "completed",
            "artifacts": {"metadataPaths": [], "rawImageryPaths": ["raw.tif"], "clippedImageryPaths": []},
        }

        bounded, chunks = compact_pipeline_summary(summary)

        assert bounded == summary
        assert chunks == []

    def test_status_reshape_restores_artifact_paths_from_summary_claims(self, monkeypatch):
        from types import SimpleNamespace

        from blueprints.pipeline._status import _durable_status_payload, _reshape_output

        claims = {
            "metadata/farm/20261216T000000Z/summary_details/run-1/metadata_results_0.json": {
                "field": "metadata_results",
                "items": ["metadata/aoi-0.json"],
            },
            "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json": {
                "field": "download_results",
                "items": ["imagery/raw/aoi-0/scene-0.tif"],
            },
            "metadata/farm/20261216T000000Z/summary_details/run-1/post_process_results_0.json": {
                "field": "post_process_results",
                "items": ["imagery/framed/aoi-0/scene-0.tif"],
            },
        }

        def load_inventory(_container, ref):
            return claims[ref]

        storage = MagicMock()
        storage.download_json.side_effect = load_inventory
        monkeypatch.setattr("treesight.storage.client.BlobStorageClient", MagicMock(return_value=storage))

        raw_output = {
            "instance_id": "run-1",
            "status": "completed",
            "details_refs": [
                {"field": field, "container": "kml-output", "ref": ref, "count": 1}
                for field, ref in (
                    (
                        "metadata_results",
                        "metadata/farm/20261216T000000Z/summary_details/run-1/metadata_results_0.json",
                    ),
                    (
                        "download_results",
                        "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
                    ),
                    (
                        "post_process_results",
                        "metadata/farm/20261216T000000Z/summary_details/run-1/post_process_results_0.json",
                    ),
                )
            ],
            "artifacts": {"metadataPaths": [], "rawImageryPaths": [], "clippedImageryPaths": []},
        }
        pure_output = _reshape_output(raw_output)
        assert pure_output["artifacts"] == {
            "metadataPaths": [],
            "rawImageryPaths": [],
            "clippedImageryPaths": [],
        }
        storage.download_json.assert_not_called()

        status = SimpleNamespace(
            instance_id="run-1",
            name="treesight_orchestrator",
            runtime_status=SimpleNamespace(value="Completed"),
            created_time=datetime.now(UTC),
            last_updated_time=datetime.now(UTC),
            custom_status=None,
            output=raw_output,
        )
        payload = _durable_status_payload(status)
        output = payload["output"]

        assert output["artifacts"] == {
            "metadataPaths": ["metadata/aoi-0.json"],
            "rawImageryPaths": ["imagery/raw/aoi-0/scene-0.tif"],
            "clippedImageryPaths": ["imagery/framed/aoi-0/scene-0.tif"],
        }

    @pytest.mark.parametrize(("raw_output", "expected_status"), [("{}", ""), ("null", "unknown")])
    def test_status_preserves_decoded_empty_json_output(self, raw_output, expected_status):
        from types import SimpleNamespace

        from blueprints.pipeline._status import _durable_status_payload

        status = SimpleNamespace(
            instance_id="run-1",
            name="treesight_orchestrator",
            runtime_status=SimpleNamespace(value="Completed"),
            created_time=datetime.now(UTC),
            last_updated_time=datetime.now(UTC),
            custom_status=None,
            output=raw_output,
        )

        output = _durable_status_payload(status)["output"]

        assert isinstance(output, dict)
        assert output["status"] == expected_status

    @pytest.mark.parametrize("refs", [None, {}])
    def test_status_rejects_malformed_falsey_inventory_references(self, refs):
        from types import SimpleNamespace

        from blueprints.pipeline._status import _durable_status_payload

        status = SimpleNamespace(
            instance_id="run-1",
            name="treesight_orchestrator",
            runtime_status=SimpleNamespace(value="Completed"),
            created_time=datetime.now(UTC),
            last_updated_time=datetime.now(UTC),
            custom_status=None,
            output={"instance_id": "run-1", "details_refs": refs},
        )

        with pytest.raises(ValueError, match="detail references must be a list"):
            _durable_status_payload(status)


class TestParseHistoryLimit:
    def test_valid_limit(self):
        assert _parse_history_limit("5") == 5

    def test_empty_returns_default(self):
        assert _parse_history_limit("") == 8

    def test_clamps_to_max(self):
        assert _parse_history_limit("100") == 20

    def test_clamps_to_min(self):
        assert _parse_history_limit("0") == 1

    def test_non_numeric(self):
        assert _parse_history_limit("abc") == 8


class TestParseHistoryOffset:
    def test_valid_offset(self):
        assert _parse_history_offset("10") == 10

    def test_empty_returns_zero(self):
        assert _parse_history_offset("") == 0

    def test_negative_clamps_to_zero(self):
        assert _parse_history_offset("-5") == 0

    def test_clamps_to_max(self):
        assert _parse_history_offset("9999") == 200

    def test_non_numeric(self):
        assert _parse_history_offset("abc") == 0


# ---------------------------------------------------------------------------
# §3.1 — Claim Check Pattern
# ---------------------------------------------------------------------------


class TestPayloadOffloaderClaimCheck:
    """Tests for individual claim check operations on PayloadOffloader."""

    def _make_offloader(self):
        storage = MagicMock()
        return PayloadOffloader(storage), storage

    def test_store_claim_uploads_json(self):
        offloader, storage = self._make_offloader()
        data = {"feature_name": "farm_1", "bbox": [1.0, 2.0, 3.0, 4.0]}
        ref = offloader.store_claim("inst-1", "aoi_0", data)
        assert ref == "claims/inst-1/aoi_0.json"
        storage.upload_bytes.assert_called_once()
        call_args = storage.upload_bytes.call_args
        assert call_args[0][0] == "pipeline-payloads"
        assert call_args[0][1] == "claims/inst-1/aoi_0.json"
        payload = json.loads(call_args[0][2])
        assert payload["feature_name"] == "farm_1"

    def test_load_claim_returns_dict(self):
        offloader, storage = self._make_offloader()
        expected = {"feature_name": "farm_1", "bbox": [1.0, 2.0, 3.0, 4.0]}
        storage.download_bytes.return_value = json.dumps(expected).encode()
        result = offloader.load_claim("claims/inst-1/aoi_0.json")
        assert result == expected

    def test_store_claims_batch_returns_refs(self):
        offloader, storage = self._make_offloader()
        items = [
            {"feature_name": "aoi_a", "area_ha": 10.0},
            {"feature_name": "aoi_b", "area_ha": 20.0},
        ]
        refs = offloader.store_claims_batch("inst-2", items)
        assert len(refs) == 2
        assert refs[0]["key"] == "aoi_a"
        assert refs[1]["key"] == "aoi_b"
        assert "ref" in refs[0]
        assert "ref" in refs[1]
        assert storage.upload_bytes.call_count == 2

    def test_store_claims_batch_uses_key_field(self):
        offloader, _storage = self._make_offloader()
        items = [{"id": "x", "val": 1}]
        refs = offloader.store_claims_batch("inst-3", items, key_field="id")
        assert refs[0]["key"] == "x"
        assert "id_0_" in refs[0]["claim_id"]


class TestClaimCheckBulkRoundtrip:
    """Integration-style test verifying bulk claim store → load cycle."""

    def test_roundtrip(self):
        storage = MagicMock()
        _stored: dict[str, bytes] = {}

        def _upload(container, path, data, **kw):
            _stored[path] = data

        def _download(container, path):
            return _stored[path]

        storage.upload_bytes.side_effect = _upload
        storage.download_bytes.side_effect = _download

        offloader = PayloadOffloader(storage)
        aoi = {"feature_name": "orchard", "bbox": [10.0, 20.0, 10.1, 20.1], "area_ha": 5.0}
        ref = offloader.store_claim("inst-rt", "orchard_0", aoi)
        loaded = offloader.load_claim(ref)
        assert loaded == aoi


# ---------------------------------------------------------------------------
# §3.2 — Orchestrator Payload Builders
# ---------------------------------------------------------------------------


class TestAcqPayload:
    def test_composite_includes_temporal_count(self):
        ref = {"ref": "claims/inst/aoi_0.json", "key": "aoi_a"}
        inp = {"provider_name": "pc", "temporal_count": 4}
        p = _acq_payload(ref, inp, composite=True)
        assert p["aoi_ref"] == "claims/inst/aoi_0.json"
        assert p["aoi_key"] == "aoi_a"
        assert p["temporal_count"] == 4

    def test_non_composite_omits_temporal_count(self):
        ref = {"ref": "claims/inst/aoi_0.json", "key": "aoi_a"}
        inp = {}
        p = _acq_payload(ref, inp, composite=False)
        assert "temporal_count" not in p
        assert p["provider_name"] == "planetary_computer"


class TestPollPayload:
    def test_builds_from_order(self):
        order = {"order_id": "o1", "scene_id": "s1", "aoi_feature_name": "farm", "aoi_key": "aoi_0"}
        inp = {"provider_name": "pc"}
        p = _poll_payload(order, inp)
        assert p["order_id"] == "o1"
        assert p["aoi_feature_name"] == "farm"
        assert p["aoi_key"] == "aoi_0"
        assert p["overrides"] == inp


class TestDownloadPayload:
    def test_includes_aoi_ref(self):
        outcome = {"order_id": "o1", "aoi_feature_name": "farm", "aoi_key": "aoi_0"}
        inp = {}
        ctx = {"project_name": "proj", "timestamp": "20260402T000000Z"}
        asset_urls = {"o1": "https://example.com/img.tif"}
        order_meta = {"o1": {"role": "visual", "collection": "naip"}}
        aoi_ref_lookup = {"aoi_0": "claims/inst/farm.json"}
        p = _download_payload(outcome, inp, ctx, asset_urls, order_meta, aoi_ref_lookup, "output")
        assert p["aoi_ref"] == "claims/inst/farm.json"
        assert p["asset_url"] == "https://example.com/img.tif"
        assert p["role"] == "visual"


class TestPostProcessPayload:
    def test_includes_aoi_ref_and_defaults(self):
        dl = {"aoi_feature_name": "farm", "aoi_key": "aoi_0"}
        inp = {}
        ctx = {"project_name": "proj", "timestamp": "20260402T000000Z"}
        aoi_ref_lookup = {"aoi_0": "claims/inst/farm.json"}
        p = _post_process_payload(dl, inp, ctx, aoi_ref_lookup, "output")
        assert p["aoi_ref"] == "claims/inst/farm.json"
        assert p["enable_clipping"] is True
        assert p["square_frame"] is True


# ---------------------------------------------------------------------------
# §3.3 — Activity AOI Loading
# ---------------------------------------------------------------------------


class TestLoadAoi:
    def test_loads_from_claim_ref(self):
        from blueprints.pipeline.activities import _load_aoi

        aoi_data = {
            "feature_name": "farm",
            "geometry": GEOMETRY,
            "bbox": [1.0, 2.0, 3.0, 4.0],
            "buffered_bbox": [0.9, 1.9, 3.1, 4.1],
        }
        mock_storage = MagicMock()
        mock_storage.download_bytes.return_value = json.dumps(aoi_data).encode()

        result = _load_aoi({"aoi_ref": "claims/inst/farm.json"}, mock_storage)
        assert result.feature_name == "farm"
        assert result.bbox == [1.0, 2.0, 3.0, 4.0]

    def test_loads_from_inline_aoi(self):
        from blueprints.pipeline.activities import _load_aoi

        result = _load_aoi({"aoi": {"feature_name": "inline", "geometry": GEOMETRY}})
        assert result.feature_name == "inline"


# ---------------------------------------------------------------------------
# §3.4 — Constants
# ---------------------------------------------------------------------------


class TestAcquisitionBatchConstant:
    def test_default_acquisition_batch_size(self):
        from treesight.constants import DEFAULT_ACQUISITION_BATCH_SIZE

        assert DEFAULT_ACQUISITION_BATCH_SIZE == 25


# ---------------------------------------------------------------------------
# §11 — Bulk AOI (#311)
# ---------------------------------------------------------------------------


class TestMaxFeaturesConstant:
    def test_max_features_exists(self):
        from treesight.constants import MAX_FEATURES_PER_KML

        assert MAX_FEATURES_PER_KML == 500


# ---------------------------------------------------------------------------
# Orchestrator phase decomposition (§Q.1 — #452)
# ---------------------------------------------------------------------------


class TestOrchestratorPhaseFunctions:
    """Verify the orchestrator is decomposed into phase generator functions."""

    def test_phase_ingestion_exists(self):
        from blueprints.pipeline.orchestrator import _phase_ingestion

        assert callable(_phase_ingestion)

    def test_phase_acquisition_exists(self):
        from blueprints.pipeline.orchestrator import _phase_acquisition

        assert callable(_phase_acquisition)

    def test_phase_fulfilment_exists(self):
        from blueprints.pipeline.orchestrator import _phase_fulfilment

        assert callable(_phase_fulfilment)

    def test_phase_enrichment_exists(self):
        from blueprints.pipeline.orchestrator import _phase_enrichment

        assert callable(_phase_enrichment)

    def test_phase_ingestion_is_generator(self):
        import inspect

        from blueprints.pipeline.orchestrator import _phase_ingestion

        assert inspect.isgeneratorfunction(_phase_ingestion)

    def test_phase_acquisition_is_generator(self):
        import inspect

        from blueprints.pipeline.orchestrator import _phase_acquisition

        assert inspect.isgeneratorfunction(_phase_acquisition)

    def test_phase_fulfilment_is_generator(self):
        import inspect

        from blueprints.pipeline.orchestrator import _phase_fulfilment

        assert inspect.isgeneratorfunction(_phase_fulfilment)

    def test_phase_enrichment_is_generator(self):
        import inspect

        from blueprints.pipeline.orchestrator import _phase_enrichment

        assert inspect.isgeneratorfunction(_phase_enrichment)


class TestPhaseIngestionAoiLimitGate:
    """Verify _phase_ingestion enforces aoi_limit before fan-out."""

    def test_doctype_rejection_sets_user_facing_failure_status(self):
        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        rejected = {"status": "rejected", "failure_code": "unsupported_kml_doctype"}
        gen = _phase_ingestion(ctx, {"blob_name": "private-parcel.kml", "tier": "free"}, "inst-1", {})
        gen.send(None)

        with pytest.raises(ValueError, match="unsupported_kml_doctype"):
            gen.send(rejected)

        ctx.set_custom_status.assert_any_call(
            {
                "phase": "ingestion",
                "step": "input_rejected",
                "failure_code": "unsupported_kml_doctype",
                "user_message": (
                    "We couldn't process this KML because it contains a DOCTYPE/DTD declaration, "
                    "which isn't supported. Re-export it without a DTD or custom XML entities, then try again."
                ),
            }
        )

    def test_over_limit_raises_before_prepare_aoi(self):
        """Over-limit input fails before scheduling prepare_aoi tasks."""
        from unittest.mock import MagicMock

        import pytest

        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        # parse_kml returns a list of features (inline, not offloaded)
        six_features = [{"geometry": {"type": "Point", "coordinates": [0, 0]}}] * 6
        ctx.call_activity.return_value = "parse_kml_sentinel"

        inp = {"blob_name": "test.kml", "tier": "free"}  # free allows 5
        gen = _phase_ingestion(ctx, inp, "inst-1", {"tid": "t1"})

        # First yield: call_activity("parse_kml", ...)
        gen.send(None)
        # Send back 6 features (exceeds free tier limit of 5)
        with pytest.raises(ValueError, match=r"6 AOIs.*Free.*allows 5"):
            gen.send(six_features)

    def test_within_limit_proceeds_to_fan_out(self):
        """Within-limit input reaches the prepare_aoi fan-out step."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        three_features = [{"geometry": {"type": "Point", "coordinates": [0, 0]}}] * 3
        ctx.call_activity.return_value = "activity_sentinel"
        ctx.task_all.return_value = "task_all_sentinel"

        inp = {"blob_name": "test.kml", "tier": "free"}  # free allows 5
        gen = _phase_ingestion(ctx, inp, "inst-1", {"tid": "t1"})

        # First yield: parse_kml
        gen.send(None)
        # Send back 3 features (within limit) — should proceed, not raise
        gen.send(three_features)
        # If we got here, enforce_aoi_limit passed and the generator continued
        # to the prepare_aoi fan-out step (task_all yield)
        ctx.set_custom_status.assert_any_call({"phase": "ingestion", "step": "preparing_aois", "features": 3})


class TestAcquisitionActivityRetry:
    """Verify _phase_acquisition uses call_activity_with_retry for search activities."""

    def test_acquisition_uses_call_activity_with_retry(self):
        """Acquisition search activities must use DF retry options."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_acquisition
        from treesight.constants import (
            ACTIVITY_RETRY_FIRST_INTERVAL_MS,
            ACTIVITY_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        ctx.task_all.return_value = [[]]  # single batch, composite returns list of lists

        inp = {"composite_search": True}
        aoi_refs = [{"ref": "blob://aoi/1", "key": "aoi-1"}]
        aoi_area_by_key = {"aoi-1": 10.0}

        gen = _phase_acquisition(ctx, inp, aoi_refs, aoi_area_by_key)
        # First yield: task_all for acquisition batch
        gen.send(None)

        # Verify call_activity_with_retry was used (not call_activity)
        ctx.call_activity_with_retry.assert_called()
        ctx.call_activity.assert_not_called()

        # Verify retry options were passed
        call_args = ctx.call_activity_with_retry.call_args
        retry_opts = call_args[0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == ACTIVITY_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == ACTIVITY_RETRY_MAX_ATTEMPTS

    def test_acquisition_retry_applies_to_non_composite(self):
        """Non-composite (single acquire_imagery) also uses retry."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_acquisition

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        ctx.task_all.return_value = [{"order_id": "o1"}]

        inp = {"composite_search": False}
        aoi_refs = [{"ref": "blob://aoi/1", "key": "aoi-1"}]
        aoi_area_by_key = {"aoi-1": 10.0}

        gen = _phase_acquisition(ctx, inp, aoi_refs, aoi_area_by_key)
        gen.send(None)

        activity_name = ctx.call_activity_with_retry.call_args[0][0]
        assert activity_name == "acquire_imagery"

    def test_check_order_status_uses_retry(self):
        """check_order_status should use transient retry (talks to external APIs)."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_acquisition
        from treesight.constants import (
            ACTIVITY_RETRY_FIRST_INTERVAL_MS,
            ACTIVITY_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        # First yield: acquisition batch. Second yield: poll status check (terminal).
        ctx.task_all.side_effect = [
            [{"order_id": "o1", "aoi_key": "aoi-1"}],  # acquisition
            [{"state": "ready", "order_id": "o1", "is_terminal": True}],  # polling
        ]

        inp = {"composite_search": False}
        aoi_refs = [{"ref": "blob://aoi/1", "key": "aoi-1"}]
        aoi_area_by_key = {"aoi-1": 10.0}

        gen = _phase_acquisition(ctx, inp, aoi_refs, aoi_area_by_key)
        gen.send(None)  # acquisition yield
        with contextlib.suppress(StopIteration):
            gen.send([{"order_id": "o1", "aoi_key": "aoi-1"}])  # poll yield

        # check_order_status should be called with retry
        poll_calls = [c for c in ctx.call_activity_with_retry.call_args_list if c[0][0] == "check_order_status"]
        assert len(poll_calls) >= 1
        assert poll_calls[0].args[2]["aoi_key"] == "aoi-1"
        retry_opts = poll_calls[0][0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == ACTIVITY_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == ACTIVITY_RETRY_MAX_ATTEMPTS


class TestFulfilmentRetry:
    """Verify fulfilment activities use call_activity_with_retry."""

    def test_download_imagery_uses_transient_retry(self):
        """download_imagery should use transient retry options."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _fulfil_download
        from treesight.constants import (
            ACTIVITY_RETRY_FIRST_INTERVAL_MS,
            ACTIVITY_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "dl_sentinel"
        ctx.task_all.return_value = [{"state": "ok", "blob_path": "path"}]

        gen = _fulfil_download(
            ctx,
            serverless_ready=[{"order_id": "o1", "aoi_key": "aoi-1"}],
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            asset_urls={"o1": "http://example.com"},
            order_meta={"o1": {"provider": "test"}},
            aoi_ref_lookup={"aoi-1": "blob://aoi/1"},
            output_container="out",
        )
        gen.send(None)

        ctx.call_activity_with_retry.assert_called()
        call_args = ctx.call_activity_with_retry.call_args
        assert call_args[0][0] == "download_imagery"
        retry_opts = call_args[0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == ACTIVITY_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == ACTIVITY_RETRY_MAX_ATTEMPTS

    def test_post_process_uses_long_retry(self):
        """post_process_imagery should use long-running retry options."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _fulfil_post_process
        from treesight.constants import (
            LONG_RETRY_FIRST_INTERVAL_MS,
            LONG_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "pp_sentinel"
        ctx.task_all.return_value = [{"state": "ok"}]

        gen = _fulfil_post_process(
            ctx,
            successful_downloads=[{"blob_path": "path", "aoi_key": "aoi-1"}],
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_ref_lookup={"aoi-1": "blob://aoi/1"},
            output_container="out",
        )
        gen.send(None)

        ctx.call_activity_with_retry.assert_called()
        call_args = ctx.call_activity_with_retry.call_args
        assert call_args[0][0] == "post_process_imagery"
        retry_opts = call_args[0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == LONG_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == LONG_RETRY_MAX_ATTEMPTS

    def test_submit_batch_fulfilment_uses_long_retry(self):
        """submit_batch_fulfilment should use long-running retry options."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _fulfil_batch
        from treesight.constants import (
            LONG_RETRY_FIRST_INTERVAL_MS,
            LONG_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "submit_sentinel"
        ctx.task_all.return_value = [{"state": "completed", "job_id": "j1", "task_id": "t1"}]

        gen = _fulfil_batch(
            ctx,
            batch_ready=[{"order_id": "o1"}],
            asset_urls={"o1": "http://example.com"},
            output_container="out",
            ctx={"project_name": "p", "timestamp": "t"},
        )
        gen.send(None)

        submit_calls = [c for c in ctx.call_activity_with_retry.call_args_list if c[0][0] == "submit_batch_fulfilment"]
        assert len(submit_calls) == 1
        retry_opts = submit_calls[0][0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == LONG_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == LONG_RETRY_MAX_ATTEMPTS


class TestEnrichmentParallelFanOut:
    """Verify enrichment phase uses parallel fan-out via task_all (#574)."""

    def test_data_sources_and_imagery_fan_out_in_parallel(self):
        """enrich_data_sources and enrich_imagery should execute via task_all."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_enrichment
        from treesight.constants import (
            LONG_RETRY_FIRST_INTERVAL_MS,
            LONG_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        task_all_sentinel = MagicMock()
        ctx.task_all.return_value = task_all_sentinel

        gen = _phase_enrichment(
            ctx,
            inp={"eudr_mode": False},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=[{"ref": "claims/aoi/1.json", "key": "a"}],
            output_container="out",
        )
        # First yield: task_all for data_sources + imagery
        yielded = gen.send(None)
        assert yielded is task_all_sentinel

        # Verify task_all was called with two activities
        ctx.task_all.assert_called_once()
        task_all_args = ctx.task_all.call_args[0][0]
        assert len(task_all_args) == 2

        # Verify both activities use long retry
        calls = ctx.call_activity_with_retry.call_args_list
        activity_names = [c[0][0] for c in calls]
        assert "enrich_data_sources" in activity_names
        assert "enrich_imagery" in activity_names
        for c in calls:
            retry_opts = c[0][1]
            assert retry_opts.first_retry_interval_in_milliseconds == LONG_RETRY_FIRST_INTERVAL_MS
            assert retry_opts.max_number_of_attempts == LONG_RETRY_MAX_ATTEMPTS

    def test_per_aoi_fan_out(self):
        """Per-AOI enrichment should fan-out one activity per AOI via task_all."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()
        # First task_all: data_sources + imagery
        parallel_sentinel = MagicMock()
        # Second task_all: per-AOI
        per_aoi_sentinel = MagicMock()
        # Third yield: enrich_finalize
        finalize_sentinel = MagicMock()

        ctx.task_all.side_effect = [parallel_sentinel, per_aoi_sentinel]
        ctx.call_activity_with_retry.return_value = finalize_sentinel

        aoi_refs = [
            {"ref": "claims/aoi/a.json", "key": "a"},
            {"ref": "claims/aoi/b.json", "key": "b"},
            {"ref": "claims/aoi/c.json", "key": "c"},
        ]

        gen = _phase_enrichment(
            ctx,
            inp={"eudr_mode": False},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=aoi_refs,
            output_container="out",
        )

        # Yield 1: parallel task_all (data_sources + imagery)
        gen.send(None)
        # Send back results for data_sources + imagery
        gen.send([{"frame_plan": []}, {"ndvi": {}}])
        # Yield 2: per-AOI task_all — verify 3 AOI activities
        assert ctx.task_all.call_count == 2
        aoi_tasks = ctx.task_all.call_args_list[1][0][0]
        assert len(aoi_tasks) == 3

    def test_single_aoi_is_passed_to_finalize_without_per_aoi_activity(self):
        """Single AOI should get v2 model projection without duplicate per-AOI activity work."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()
        parallel_sentinel = MagicMock()
        finalize_sentinel = MagicMock()
        ctx.task_all.return_value = parallel_sentinel
        ctx.call_activity_with_retry.return_value = finalize_sentinel

        aoi_refs = [{"ref": "claims/aoi/solo.json", "key": "solo"}]

        gen = _phase_enrichment(
            ctx,
            inp={"eudr_mode": False},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=aoi_refs,
            output_container="out",
        )

        gen.send(None)
        gen.send([{"frame_plan": []}, {"ndvi": {}}])

        assert ctx.task_all.call_count == 1
        activity_names = [call.args[0] for call in ctx.call_activity_with_retry.call_args_list]
        assert "enrich_single_aoi" not in activity_names
        finalize_payload = ctx.call_activity_with_retry.call_args_list[-1].args[2]
        assert finalize_payload["aoi_refs"] == aoi_refs

    def test_enrichment_reports_substep_status(self):
        """Orchestrator should set customStatus with enrichment sub-steps."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()
        ctx.task_all.return_value = MagicMock()

        gen = _phase_enrichment(
            ctx,
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=[{"ref": "claims/aoi/1.json", "key": "a"}],
            output_container="out",
        )
        gen.send(None)

        # Should have set customStatus with phase + step
        ctx.set_custom_status.assert_called()
        first_status = ctx.set_custom_status.call_args_list[0][0][0]
        assert first_status["phase"] == "enrichment"
        assert first_status["step"] == "data_sources_and_imagery"

    def test_enrichment_skipped_when_no_aoi_refs(self):
        """Enrichment should return empty dict when there are no AOI claims."""
        from unittest.mock import MagicMock

        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()

        gen = _phase_enrichment(
            ctx,
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=[],
            output_container="out",
        )
        try:
            gen.send(None)
        except StopIteration as e:
            result = e.value
        else:
            result = None

        assert result == {}
        ctx.call_activity_with_retry.assert_not_called()


class TestOrchestratorCoordinatorSize:
    """The main orchestrator should be a thin coordinator ≤42 lines."""

    def test_orchestrator_body_within_limit(self):
        import ast
        from pathlib import Path

        from blueprints.pipeline import orchestrator as orch_mod

        src_path = Path(orch_mod.__file__)
        src = src_path.read_text()
        tree = ast.parse(src)

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "treesight_orchestrator":
                body_lines = node.end_lineno - node.lineno + 1  # type: ignore[operator]
                assert body_lines <= 42, f"Orchestrator has {body_lines} lines (max 42)"
                return

        raise AssertionError("treesight_orchestrator not found in source")


# ---------------------------------------------------------------------------
# Progressive delivery — sub-orchestrator per AOI (#585)
# ---------------------------------------------------------------------------


def _make_aoi_result(
    name: str,
    ready: int = 1,
    failed: int = 0,
    dl_succeeded: int = 1,
    dl_failed: int = 0,
    pp_completed: int = 1,
    pp_clipped: int = 0,
    pp_reprojected: int = 0,
    pp_failed: int = 0,
) -> dict:
    """Build a minimal per-AOI sub-orchestrator result for test helpers."""
    return {
        "aoi_name": name,
        "aoi_ref": {"ref": f"claims/{name}", "key": name},
        "acquisition": {
            "imagery_outcomes": [{"aoi": name}] * (ready + failed),
            "ready_count": ready,
            "failed_count": failed,
        },
        "fulfilment": {
            "download_results": [{"aoi": name}] * (dl_succeeded + dl_failed),
            "downloads_completed": dl_succeeded + dl_failed,
            "downloads_succeeded": dl_succeeded,
            "downloads_failed": dl_failed,
            "batch_submitted": 0,
            "batch_succeeded": 0,
            "batch_failed": 0,
            "post_process_results": [{"aoi": name}] * pp_completed,
            "pp_completed": pp_completed,
            "pp_clipped": pp_clipped,
            "pp_reprojected": pp_reprojected,
            "pp_failed": pp_failed,
        },
    }


class TestAggregateAoiResults:
    """Verify _aggregate_aoi_results merges per-AOI sub-orchestrator results."""

    def test_sums_acquisition_ready_counts(self):
        results = [
            _make_aoi_result("A", ready=3, failed=1),
            _make_aoi_result("B", ready=2, failed=0),
        ]
        acq, _ful = _aggregate_aoi_results(results, expected_refs=[result["aoi_ref"] for result in results])
        assert acq["ready_count"] == 5
        assert acq["failed_count"] == 1
        assert len(acq["imagery_outcomes"]) == 6

    def test_sums_fulfilment_counts(self):
        results = [
            _make_aoi_result("A", dl_succeeded=3, dl_failed=1, pp_completed=3, pp_clipped=2),
            _make_aoi_result(
                "B",
                dl_succeeded=2,
                dl_failed=0,
                pp_completed=2,
                pp_clipped=1,
                pp_failed=1,
            ),
        ]
        _acq, ful = _aggregate_aoi_results(results, expected_refs=[result["aoi_ref"] for result in results])
        assert ful["downloads_succeeded"] == 5
        assert ful["downloads_failed"] == 1
        assert ful["downloads_completed"] == 6
        assert ful["pp_completed"] == 5
        assert ful["pp_clipped"] == 3
        assert ful["pp_failed"] == 1

    def test_handles_empty_results(self):
        acq, ful = _aggregate_aoi_results([], expected_refs=[])
        assert acq["ready_count"] == 0
        assert ful["downloads_completed"] == 0
        assert ful["pp_completed"] == 0

    def test_handles_missing_keys(self):
        with pytest.raises(ValueError, match="reference"):
            _aggregate_aoi_results([{"aoi_name": "A"}], expected_refs=[{"ref": "claims/A", "key": "A"}])


class TestAoiPipelineSubOrchestrator:
    """Verify per-AOI sub-orchestrator exists and has correct structure."""

    def test_aoi_pipeline_module_imports(self):
        from blueprints.pipeline import aoi_orchestrator

        assert hasattr(aoi_orchestrator, "aoi_pipeline")

    def test_aoi_acquire_is_generator(self):
        import inspect

        from blueprints.pipeline.aoi_orchestrator import _aoi_acquire

        assert inspect.isgeneratorfunction(_aoi_acquire)

    def test_aoi_fulfil_is_generator(self):
        import inspect

        from blueprints.pipeline.aoi_orchestrator import _aoi_fulfil

        assert inspect.isgeneratorfunction(_aoi_fulfil)

    def test_aoi_acquire_calls_composite_search(self):
        from blueprints.pipeline.aoi_orchestrator import _aoi_acquire

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        ctx.task_all.return_value = [{"order_id": "o1", "state": "ready"}]

        pipeline_inp = {"composite_search": True}
        aoi_ref = {"ref": "blob://aoi/1", "key": "Farm A"}

        gen = _aoi_acquire(ctx, pipeline_inp, aoi_ref)
        gen.send(None)  # First yield: acquire activity

        ctx.call_activity_with_retry.assert_called()
        activity_name = ctx.call_activity_with_retry.call_args[0][0]
        assert activity_name == "acquire_composite"

    def test_aoi_acquire_uses_retry(self):
        from blueprints.pipeline.aoi_orchestrator import _aoi_acquire
        from treesight.constants import (
            ACTIVITY_RETRY_FIRST_INTERVAL_MS,
            ACTIVITY_RETRY_MAX_ATTEMPTS,
        )

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        ctx.task_all.return_value = []

        gen = _aoi_acquire(ctx, {"composite_search": True}, {"ref": "r", "key": "k"})
        gen.send(None)

        retry_opts = ctx.call_activity_with_retry.call_args[0][1]
        assert retry_opts.first_retry_interval_in_milliseconds == ACTIVITY_RETRY_FIRST_INTERVAL_MS
        assert retry_opts.max_number_of_attempts == ACTIVITY_RETRY_MAX_ATTEMPTS

    def test_aoi_acquire_non_composite(self):
        from blueprints.pipeline.aoi_orchestrator import _aoi_acquire

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "acq_sentinel"
        ctx.task_all.return_value = [{"order_id": "o1", "state": "ready"}]

        gen = _aoi_acquire(ctx, {"composite_search": False}, {"ref": "r", "key": "k"})
        gen.send(None)

        activity_name = ctx.call_activity_with_retry.call_args[0][0]
        assert activity_name == "acquire_imagery"


class TestProgressivePipeline:
    """Verify progressive pipeline fans out sub-orchestrators."""

    def test_progressive_pipeline_is_generator(self):
        import inspect

        from blueprints.pipeline.orchestrator import _progressive_pipeline

        assert inspect.isgeneratorfunction(_progressive_pipeline)

    def test_progressive_pipeline_calls_sub_orchestrator(self):
        from blueprints.pipeline.orchestrator import _progressive_pipeline

        ctx = MagicMock()
        task_a = MagicMock()
        task_a.result = _make_aoi_result("A")
        task_b = MagicMock()
        task_b.result = _make_aoi_result("B")
        ctx.call_sub_orchestrator.side_effect = [task_a, task_b]
        ctx.task_any.return_value = "any_sentinel"

        inp = {"composite_search": True}
        project_ctx = {"project_name": "test", "timestamp": "20260416T000000Z"}
        ing = {
            "aoi_refs": [{"ref": "blob://1", "key": "A"}, {"ref": "blob://2", "key": "B"}],
            "per_aoi_geometries": [
                {"name": "A", "coords": [[0, 0]], "area_ha": 10, "cluster": 0},
                {"name": "B", "coords": [[1, 1]], "area_ha": 20, "cluster": 0},
            ],
            "aoi_area_by_key": {"A": 10.0, "B": 20.0},
        }

        gen = _progressive_pipeline(ctx, inp, project_ctx, ing, "test-inst")
        gen.send(None)  # First yield: task_any

        assert ctx.call_sub_orchestrator.call_count == 2

    def test_progressive_pipeline_passes_deterministic_instance_ids(self):
        from blueprints.pipeline.orchestrator import _progressive_pipeline

        ctx = MagicMock()
        task_a = MagicMock()
        task_a.result = _make_aoi_result("A")
        task_b = MagicMock()
        task_b.result = _make_aoi_result("B")
        ctx.call_sub_orchestrator.side_effect = [task_a, task_b]
        ctx.task_any.return_value = "any_sentinel"

        ing = {
            "aoi_refs": [{"ref": "blob://1", "key": "A"}, {"ref": "blob://2", "key": "B"}],
            "per_aoi_geometries": [{"name": "A", "coords": [[0, 0]], "cluster": 0}],
            "aoi_area_by_key": {"A": 10.0, "B": 20.0},
        }

        gen = _progressive_pipeline(
            ctx,
            {},
            {"project_name": "t", "timestamp": "ts"},
            ing,
            "parent-id",
        )
        gen.send(None)

        calls = ctx.call_sub_orchestrator.call_args_list
        ids = [c[1]["instance_id"] for c in calls]
        assert ids == ["parent-id:aoi-0", "parent-id:aoi-1"]

    def test_progressive_pipeline_sets_custom_status(self):
        from blueprints.pipeline.orchestrator import _progressive_pipeline

        ctx = MagicMock()
        task_a = MagicMock()
        task_a.result = {**_make_aoi_result("A"), "aoi_ref": {"ref": "blob://1", "key": "A"}}
        ctx.call_sub_orchestrator.return_value = task_a
        ctx.task_any.return_value = "any_sentinel"

        ing = {
            "aoi_refs": [{"ref": "blob://1", "key": "A"}],
            "per_aoi_geometries": [{"name": "A", "coords": [[0, 0]], "cluster": 0}],
            "aoi_area_by_key": {"A": 10.0},
        }

        gen = _progressive_pipeline(
            ctx,
            {},
            {"project_name": "t", "timestamp": "ts"},
            ing,
            "parent-id",
        )
        with contextlib.suppress(StopIteration):
            gen.send(None)  # first yield: task_any
            gen.send(task_a)  # winner is task_a, loop ends

        status_calls = ctx.set_custom_status.call_args_list
        assert any(c[0][0].get("phase") == "per_aoi_pipeline" for c in status_calls)
        # Should have status after completion
        assert any(c[0][0].get("completed_aois") == 1 for c in status_calls)

    def test_progressive_pipeline_omits_aoi_entry(self):
        """Sub-orchestrator payload must NOT include aoi_entry (claim-check, 48 KiB limit)."""
        from blueprints.pipeline.orchestrator import _progressive_pipeline

        ctx = MagicMock()
        task_a = MagicMock()
        task_a.result = _make_aoi_result("A")
        ctx.call_sub_orchestrator.return_value = task_a
        ctx.task_any.return_value = "any_sentinel"

        ing = {
            "aoi_refs": [{"ref": "blob://1", "key": "A"}],
            "per_aoi_geometries": [{"name": "A", "coords": [[0, 0]], "cluster": 0}],
            "aoi_area_by_key": {"A": 10.0},
        }

        gen = _progressive_pipeline(ctx, {}, {"project_name": "t", "timestamp": "ts"}, ing, "p")
        gen.send(None)

        payload = ctx.call_sub_orchestrator.call_args[1]["input_"]
        assert "aoi_entry" not in payload


class TestAoiPollOrderRetry:
    """Verify check_order_status uses call_activity_with_retry (DF-level retry)."""

    def test_check_order_status_uses_call_activity_with_retry(self):
        from blueprints.pipeline.aoi_orchestrator import _aoi_acquire

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = [{"order_id": "o1", "aoi_key": "k"}]
        # First task_all: acquire result. Second task_all: status check (terminal).
        ctx.task_all.side_effect = [
            [{"order_id": "o1", "aoi_key": "k"}],
            [{"order_id": "o1", "state": "ready", "is_terminal": True}],
        ]

        gen = _aoi_acquire(ctx, {"composite_search": True}, {"ref": "r", "key": "k"})
        gen.send(None)  # first yield: acquire (with retry)

        with contextlib.suppress(StopIteration):
            gen.send([{"order_id": "o1", "aoi_key": "k"}])  # resume with acquire result

        # check_order_status should use call_activity_with_retry
        retry_calls = [c for c in ctx.call_activity_with_retry.call_args_list if c[0][0] == "check_order_status"]
        assert len(retry_calls) >= 1


# ---------------------------------------------------------------------------
# §5 — Orchestrator helpers edge cases (second-run flakiness regression)
# ---------------------------------------------------------------------------


class TestAggregateAoiResultsEdgeCases:
    """Guards against aggregation crashes on empty or minimal input."""

    def test_empty_list_returns_default_summaries(self):
        from blueprints.pipeline._helpers import _aggregate_aoi_results

        acq, ful = _aggregate_aoi_results([], expected_refs=[])
        assert acq["ready_count"] == 0
        assert acq["failed_count"] == 0
        assert acq["imagery_outcomes"] == []
        assert ful["downloads_completed"] == 0
        assert ful["pp_completed"] == 0

    def test_single_aoi_result_aggregated(self):
        from blueprints.pipeline._helpers import _aggregate_aoi_results

        aoi_result = {
            "aoi_name": "farm",
            "aoi_ref": {"ref": "claims/farm", "key": "farm"},
            "acquisition": {
                "ready_count": 1,
                "failed_count": 0,
                "imagery_outcomes": [{"aoi_feature_name": "farm", "state": "ready"}],
            },
            "fulfilment": {
                "download_results": [{"aoi_feature_name": "farm", "state": "completed"}],
                "downloads_completed": 1,
                "downloads_succeeded": 1,
                "downloads_failed": 0,
                "batch_submitted": 0,
                "batch_succeeded": 0,
                "batch_failed": 0,
                "post_process_results": [],
                "pp_completed": 0,
                "pp_clipped": 0,
                "pp_reprojected": 0,
                "pp_failed": 0,
            },
        }
        acq, ful = _aggregate_aoi_results([aoi_result], expected_refs=[aoi_result["aoi_ref"]])
        assert acq["ready_count"] == 1
        assert len(acq["imagery_outcomes"]) == 1
        assert ful["downloads_completed"] == 1
        assert ful["downloads_succeeded"] == 1


class TestCollectEnrichmentCoordsEdgeCases:
    """Guards against coord-collection failures with unusual AOI shapes."""

    def test_empty_aois_returns_empty(self):
        from blueprints.pipeline._helpers import _collect_enrichment_coords

        result = _collect_enrichment_coords([])
        assert result == []

    def test_bbox_cannot_replace_geometry(self):
        from blueprints.pipeline._helpers import _collect_enrichment_coords

        aois = [{"feature_name": "farm", "bbox": [36.8, -1.31, 36.81, -1.3], "exterior_coords": []}]
        with pytest.raises(ValueError, match="source geometry"):
            _collect_enrichment_coords(aois)

    def test_missing_geometry_is_rejected(self):
        from blueprints.pipeline._helpers import _collect_enrichment_coords

        aois = [{"feature_name": "unknown"}]
        with pytest.raises(ValueError, match="source geometry"):
            _collect_enrichment_coords(aois)


class TestCollectPerAoiCoordsEdgeCases:
    """Guards against per-AOI coord collection with missing/empty coordinates."""

    def test_aoi_without_geometry_is_rejected(self):
        from blueprints.pipeline._helpers import _collect_per_aoi_geometries

        aois = [{"feature_name": "ghost"}]  # no exterior_coords, no bbox
        with pytest.raises(ValueError, match="source geometry"):
            _collect_per_aoi_geometries(aois)

    def test_bbox_only_aoi_is_rejected(self):
        from blueprints.pipeline._helpers import _collect_per_aoi_geometries

        aois = [
            {
                "feature_name": "field",
                "exterior_coords": [],
                "bbox": [36.8, -1.31, 36.81, -1.3],
                "area_ha": 5.0,
            }
        ]
        with pytest.raises(ValueError, match="source geometry"):
            _collect_per_aoi_geometries(aois)

    def test_single_aoi_assigned_cluster_zero(self):
        from blueprints.pipeline._helpers import _collect_per_aoi_geometries

        aois = [
            {
                "feature_name": "solo",
                "geometry": GEOMETRY,
                "area_ha": 3.0,
            }
        ]
        result = _collect_per_aoi_geometries(aois)
        assert result[0]["cluster"] == 0


class TestBuildOrderLookupsEdgeCases:
    """Guards against lookup-dict collisions with malformed order data."""

    def test_empty_orders(self):
        from blueprints.pipeline._helpers import _build_order_lookups

        asset_urls, order_meta = _build_order_lookups([])
        assert asset_urls == {}
        assert order_meta == {}

    def test_orders_missing_order_id_are_skipped(self):
        """Orders without an order_id are skipped — inserting under '' causes collisions."""
        from blueprints.pipeline._helpers import _build_order_lookups

        orders = [{"asset_url": "https://example.com/img.tif"}]  # no order_id
        asset_urls, _ = _build_order_lookups(orders)
        assert asset_urls == {}

    def test_duplicate_order_ids_last_write_wins(self):
        """Duplicate order IDs are a provider anomaly — last value wins in lookup."""
        from blueprints.pipeline._helpers import _build_order_lookups

        orders = [
            {"order_id": "o1", "asset_url": "https://first.com/img.tif", "role": "visual"},
            {"order_id": "o1", "asset_url": "https://second.com/img.tif", "role": "visual"},
        ]
        asset_urls, _ = _build_order_lookups(orders)
        assert asset_urls["o1"] == "https://second.com/img.tif"


class TestOffloadedFeaturesPath:
    """Verify the ingestion phase correctly handles both inline and offloaded features."""

    def test_phase_ingestion_inline_features_branch(self):
        """Inline features are passed directly into AOI prep activities."""
        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        # parse_kml returns a list (inline, not offloaded)
        one_feature = [{"feature_name": "farm", "geometry": GEOMETRY}]
        ctx.call_activity.return_value = "sentinel"
        ctx.task_all.return_value = [{"feature_name": "farm", "geometry": GEOMETRY, "bbox": [36.8, -1.31, 36.81, -1.3]}]

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "inst-1", {})
        gen.send(None)  # first yield: parse_kml

        # Resume with inline list — must NOT call load_offloaded_features
        gen.send(one_feature)

        activity_names = [c[0][0] for c in ctx.call_activity.call_args_list]
        assert "load_offloaded_features" not in activity_names
        prepare_payload = ctx.call_activity.call_args.args[1]
        assert prepare_payload["feature"] == one_feature[0]
        assert "feature_ref" not in prepare_payload

    def test_phase_ingestion_offloaded_features_branch(self):
        """Offloaded feature geometry remains a Blob ref through AOI preparation."""
        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"
        ctx.task_all.return_value = [{"feature_name": "farm", "geometry": GEOMETRY, "bbox": [36.8, -1.31, 36.81, -1.3]}]

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "inst-2", {})
        gen.send(None)  # first yield: parse_kml

        gen.send({"feature_refs": ["claims/inst-2/feature_0.json"], "count": 1})

        activity_names = [c[0][0] for c in ctx.call_activity.call_args_list]
        assert "load_offloaded_features" not in activity_names
        prepare_payload = ctx.call_activity.call_args.args[1]
        assert prepare_payload["feature_ref"] == "claims/inst-2/feature_0.json"
        assert "feature" not in prepare_payload


class TestOrchestratorActivityOutputContracts:
    """Verify ingestion fails fast on malformed activity outputs."""

    def test_phase_ingestion_rejects_non_list_non_dict_parse_output(self):
        from unittest.mock import MagicMock

        import pytest

        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "inst-3", {})
        gen.send(None)  # first yield: parse_kml

        with pytest.raises(
            TypeError,
            match=r"parse_kml activity output must be list\[dict\] or dict with feature_refs and count",
        ):
            gen.send("malformed")

    def test_phase_ingestion_rejects_prepare_aoi_refs_without_ref_key(self):
        from unittest.mock import MagicMock

        import pytest

        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"
        ctx.task_all.return_value = "task_all_sentinel"

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "inst-4", {})
        gen.send(None)  # yield parse_kml activity call
        gen.send([{"feature_name": "farm", "geometry": GEOMETRY}])

        with pytest.raises(ValueError, match=r"prepare_aoi activity output item 0 missing required keys: ref"):
            gen.send([{"key": "farm"}])


class TestPhaseIngestionCentroidTelemetry:
    """aoi_centroids feeds pipeline_stats max_spread_km (#400) — a
    treesight.geo.centroid placeholder for a missing polygon must not be
    mistaken for a real location (see blueprints/monitoring.py's identical
    [0.0, 0.0] check)."""

    def test_null_island_placeholder_centroid_is_excluded(self):
        from unittest.mock import MagicMock

        import pytest

        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "inst-6", {"timestamp": "t1"})
        gen.send(None)  # yield parse_kml
        gen.send(
            [
                {"feature_name": "farm", "geometry": GEOMETRY},
                {"feature_name": "empty", "exterior_coords": []},
            ]
        )  # resolve parse_kml; yield prepare_aoi fan-out
        gen.send(
            [
                {
                    "ref": "r1",
                    "key": "farm",
                    "feature_name": "farm",
                    "area_ha": 1.0,
                    "centroid": [36.8, -1.3],
                },
                {
                    "ref": "r2",
                    "key": "empty",
                    "feature_name": "empty",
                    "area_ha": 0.0,
                    "centroid": [0.0, 0.0],
                },
            ]
        )  # resolve prepare_aoi; yield write_metadata fan-out
        with pytest.raises(StopIteration) as exc_info:
            gen.send([{"status": "ok"}, {"status": "ok"}])  # resolve write_metadata

        result = exc_info.value.value
        assert result["aoi_centroids"] == [[36.8, -1.3]]


# ---------------------------------------------------------------------------
# Phase customStatus reporting — each phase sets status authoritatively (#943)
# ---------------------------------------------------------------------------


class TestPhaseCustomStatusReporting:
    """Verify each orchestrator phase sets customStatus at its phase boundary."""

    def test_ingestion_sets_parsing_kml_status(self):
        """Phase ingestion must set customStatus with phase=ingestion at the start."""
        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"
        ctx.task_all.return_value = []

        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "i1", {})
        gen.send(None)  # first yield: parse_kml

        ctx.set_custom_status.assert_called()
        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "ingestion" and s.get("step") == "parsing_kml" for s in statuses)

    def test_ingestion_sets_preparing_aois_status(self):
        """Phase ingestion sets status when fan-out to prepare_aoi begins."""
        from blueprints.pipeline.orchestrator import _phase_ingestion

        ctx = MagicMock()
        ctx.call_activity.return_value = "sentinel"
        ctx.task_all.return_value = []

        features = [{"feature_name": "f", "geometry": GEOMETRY}] * 2
        gen = _phase_ingestion(ctx, {"blob_name": "test.kml", "tier": "enterprise"}, "i2", {})
        gen.send(None)
        with contextlib.suppress(StopIteration):
            gen.send(features)

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "ingestion" and s.get("step") == "preparing_aois" for s in statuses)

    def test_acquisition_sets_searching_status(self):
        """Phase acquisition must set customStatus with step=searching."""
        from blueprints.pipeline.orchestrator import _phase_acquisition

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "sentinel"
        ctx.task_all.return_value = [[]]

        aoi_refs = [{"ref": "blob://aoi/1", "key": "farm-a"}]
        gen = _phase_acquisition(ctx, {"composite_search": True}, aoi_refs, {"farm-a": 5.0})
        gen.send(None)

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "acquisition" and s.get("step") == "searching" for s in statuses)

    def test_acquisition_sets_polling_status(self):
        """Phase acquisition sets status when polling begins."""
        from blueprints.pipeline.orchestrator import _phase_acquisition

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "sentinel"
        ctx.task_all.side_effect = [
            [{"order_id": "o1", "aoi_key": "farm-a"}],  # acquisition
            [{"state": "ready", "order_id": "o1"}],  # polling
        ]

        aoi_refs = [{"ref": "blob://aoi/1", "key": "farm-a"}]
        gen = _phase_acquisition(ctx, {"composite_search": False}, aoi_refs, {"farm-a": 5.0})
        gen.send(None)  # acquisition yield
        with contextlib.suppress(StopIteration):
            gen.send([{"order_id": "o1", "aoi_key": "farm-a"}])  # poll yield

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "acquisition" and s.get("step") == "polling" for s in statuses)

    def test_fulfilment_sets_downloading_status(self):
        """Phase fulfilment sets customStatus with step=downloading before download loop."""
        from blueprints.pipeline.orchestrator import _phase_fulfilment

        ctx = MagicMock()
        ctx.call_activity_with_retry.return_value = "sentinel"
        ctx.task_all.return_value = [{"state": "ok", "blob_path": "p"}]

        acq_result = {
            "serverless_ready": [{"order_id": "o1", "aoi_feature_name": "f", "aoi_key": "aoi_0"}],
            "batch_ready": [],
            "asset_urls": {"o1": "https://img.example"},
            "order_meta": {"o1": {"role": "visual", "collection": "S2"}},
            "aoi_ref_lookup": {"aoi_0": "blob://aoi/1"},
        }
        gen = _phase_fulfilment(ctx, {}, {"project_name": "p", "timestamp": "t"}, acq_result)
        gen.send(None)

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "fulfilment" and s.get("step") == "downloading" for s in statuses)

    def test_enrichment_sets_data_sources_status(self):
        """Phase enrichment sets customStatus for data_sources_and_imagery step."""
        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()
        ctx.task_all.return_value = MagicMock()

        gen = _phase_enrichment(
            ctx,
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=[{"ref": "claims/aoi/1.json", "key": "a"}],
            output_container="out",
        )
        gen.send(None)

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "enrichment" and s.get("step") == "data_sources_and_imagery" for s in statuses)

    def test_enrichment_sets_finalizing_status(self):
        """Phase enrichment sets customStatus with step=finalizing before enrich_finalize."""
        from blueprints.pipeline.orchestrator import _phase_enrichment

        ctx = MagicMock()
        ctx.task_all.return_value = [{"frame_plan": []}, {"ndvi": {}}]
        ctx.call_activity_with_retry.return_value = "finalize_sentinel"

        gen = _phase_enrichment(
            ctx,
            inp={},
            ctx={"project_name": "p", "timestamp": "t"},
            aoi_refs=[{"ref": "claims/aoi/1.json", "key": "a"}],
            output_container="out",
        )
        gen.send(None)  # data_sources_and_imagery yield
        with contextlib.suppress(StopIteration):
            gen.send([{"frame_plan": []}, {"ndvi": {}}])  # resume after parallel

        statuses = [c[0][0] for c in ctx.set_custom_status.call_args_list]
        assert any(s.get("phase") == "enrichment" and s.get("step") == "finalizing" for s in statuses)

    def test_coordinator_sets_completed_status(self):
        """Main orchestrator must call set_custom_status with phase='completed' after all phases.

        Verified via AST: walk the treesight_orchestrator function body and
        confirm a set_custom_status call passes a dict containing phase='completed'.
        """
        import ast
        from pathlib import Path

        from blueprints.pipeline import orchestrator as orch_mod

        src = Path(orch_mod.__file__).read_text()
        tree = ast.parse(src)

        def _has_completed_status_call(func_node: ast.FunctionDef) -> bool:
            # Return True if the function contains set_custom_status({"phase": "completed", ...})
            for node in ast.walk(func_node):
                if not isinstance(node, ast.Call):
                    continue
                # Match ctx.set_custom_status(...) or context.set_custom_status(...)
                func = node.func
                if not (isinstance(func, ast.Attribute) and func.attr == "set_custom_status"):
                    continue
                if not node.args:
                    continue
                arg = node.args[0]
                if not isinstance(arg, ast.Dict):
                    continue
                for i in range(len(arg.keys)):
                    key, val = arg.keys[i], arg.values[i]
                    if (
                        isinstance(key, ast.Constant)
                        and key.value == "phase"
                        and isinstance(val, ast.Constant)
                        and val.value == "completed"
                    ):
                        return True
            return False

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "treesight_orchestrator":
                assert _has_completed_status_call(node), (
                    "treesight_orchestrator must call set_custom_status({'phase': 'completed', ...})"
                )
                return

        raise AssertionError("treesight_orchestrator not found in source")


# ---------------------------------------------------------------------------
# Module split verification — each concern lives in its own focused module (#943)
# ---------------------------------------------------------------------------


class TestHelpersModuleSplit:
    """Verify _helpers.py has been split into focused modules."""

    def test_blob_url_module_exists(self):
        from blueprints.pipeline import _blob_url

        assert hasattr(_blob_url, "_validate_blob_event")
        assert hasattr(_blob_url, "_extract_container")
        assert hasattr(_blob_url, "_extract_blob_name")
        assert hasattr(_blob_url, "_is_trusted_blob_host")
        assert hasattr(_blob_url, "_expected_blob_host")

    def test_status_module_exists(self):
        from blueprints.pipeline import _status

        assert hasattr(_status, "_durable_status_payload")
        assert hasattr(_status, "_reshape_output")

    def test_payloads_module_exists(self):
        from blueprints.pipeline import _payloads

        assert hasattr(_payloads, "_acq_payload")
        assert hasattr(_payloads, "_poll_payload")
        assert hasattr(_payloads, "_download_payload")
        assert hasattr(_payloads, "_post_process_payload")
        assert hasattr(_payloads, "_collect_enrichment_coords")
        assert hasattr(_payloads, "_collect_per_aoi_geometries")
        assert hasattr(_payloads, "_build_order_lookups")
        assert hasattr(_payloads, "_split_batch_routing")

    def test_aggregation_module_exists(self):
        from blueprints.pipeline import _aggregation

        assert hasattr(_aggregation, "_aggregate_aoi_results")

    def test_helpers_shim_re_exports_all_symbols(self):
        """_helpers.py must still export all symbols for backward compatibility."""
        from blueprints.pipeline import _helpers

        for sym in [
            "_acq_payload",
            "_aggregate_aoi_results",
            "_build_order_lookups",
            "_collect_enrichment_coords",
            "_collect_per_aoi_geometries",
            "_download_payload",
            "_durable_status_payload",
            "_expected_blob_host",
            "_extract_blob_name",
            "_extract_container",
            "_is_trusted_blob_host",
            "_poll_payload",
            "_post_process_payload",
            "_reshape_output",
            "_split_batch_routing",
            "_validate_blob_event",
        ]:
            assert hasattr(_helpers, sym), f"_helpers.py missing re-export: {sym}"

    def test_blob_trigger_imports_from_blob_url(self):
        """blob URL helpers used by blob_trigger must be defined in _blob_url, not _helpers."""
        import inspect

        from blueprints.pipeline._blob_url import (
            _extract_blob_name,
            _extract_container,
            _validate_blob_event,
        )

        for fn in (_validate_blob_event, _extract_container, _extract_blob_name):
            mod = inspect.getmodule(fn)
            assert mod is not None
            assert mod.__name__ == "blueprints.pipeline._blob_url", (
                f"{fn.__name__} should be defined in _blob_url, got {mod.__name__}"
            )

    def test_diagnostics_imports_from_status(self):
        """Durable status helpers used by diagnostics must be defined in _status."""
        import inspect

        from blueprints.pipeline._status import _durable_status_payload, _reshape_output

        for fn in (_durable_status_payload, _reshape_output):
            mod = inspect.getmodule(fn)
            assert mod is not None
            assert mod.__name__ == "blueprints.pipeline._status", (
                f"{fn.__name__} should be defined in _status, got {mod.__name__}"
            )

    def test_orchestrator_imports_from_payloads(self):
        """Payload builders used by orchestrator must be defined in _payloads."""
        import inspect

        from blueprints.pipeline._aggregation import _aggregate_aoi_results
        from blueprints.pipeline._payloads import (
            _acq_payload,
            _build_order_lookups,
            _poll_payload,
        )

        for fn in (_acq_payload, _build_order_lookups, _poll_payload):
            mod = inspect.getmodule(fn)
            assert mod is not None
            assert mod.__name__ == "blueprints.pipeline._payloads", (
                f"{fn.__name__} should be defined in _payloads, got {mod.__name__}"
            )
        mod = inspect.getmodule(_aggregate_aoi_results)
        assert mod is not None
        assert mod.__name__ == "blueprints.pipeline._aggregation"
