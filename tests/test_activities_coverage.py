"""Coverage-hardening tests for blueprints/pipeline/activities.py.

Phase 1 of issue #886.  Uses mocks to exercise the activity functions
without real Azure storage, Cosmos, or Azure Batch connections.

All activities use lazy imports inside function bodies, so we patch the
source modules (e.g. treesight.storage.client.BlobStorageClient) rather
than the activities module itself.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_aoi_dict(**kwargs) -> dict:
    base = {
        "feature_name": "Block A",
        "source_file": "test.kml",
        "centroid": [36.8, -1.3],
        "bbox": [36.79, -1.31, 36.81, -1.29],
        "buffered_bbox": [36.78, -1.32, 36.82, -1.28],
        "area_ha": 10.0,
        "perimeter_km": 1.2,
        "geometry": {
            "parts": [
                {
                    "outer": [[36.79, -1.31], [36.81, -1.31], [36.81, -1.29], [36.79, -1.29], [36.79, -1.31]],
                    "inners": [],
                }
            ],
            "crs": "EPSG:4326",
        },
    }
    base.update(kwargs)
    return base


# ---------------------------------------------------------------------------
# parse_kml
# ---------------------------------------------------------------------------


class TestParseKml:
    def test_rejects_non_dict_payload(self):
        from blueprints.pipeline.activities import parse_kml

        with pytest.raises(TypeError, match="parse_kml expects dict payload"):
            parse_kml("not-a-dict")

    def test_rejects_list_payload(self):
        from blueprints.pipeline.activities import parse_kml

        with pytest.raises(TypeError, match="parse_kml expects dict payload"):
            parse_kml(["list"])

    def test_raises_on_too_many_features(self):
        from blueprints.pipeline.activities import parse_kml

        mock_feature = MagicMock()
        mock_feature.model_dump.return_value = {"feature_name": "x"}
        many_features = [mock_feature] * 2

        with (
            patch("treesight.models.blob_event.BlobEvent") as mock_blob_event,
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "treesight.pipeline.ingestion.parse_kml_from_blob",
                return_value=many_features,
            ),
            patch("treesight.storage.offload.PayloadOffloader"),
            patch("treesight.constants.MAX_FEATURES_PER_KML", 1),
        ):
            blob_evt = MagicMock()
            blob_evt.correlation_id = "cid-1"
            mock_blob_event.model_validate.return_value = blob_evt

            with pytest.raises(ValueError, match="exceeding the limit"):
                parse_kml({"container": "c", "blob_name": "b.kml", "correlation_id": "cid-1"})

    def test_returns_individual_claim_refs_for_large_geometry(self):
        from blueprints.pipeline.activities import parse_kml

        mock_feature = MagicMock()
        feature_dict = {
            "feature_name": "x",
            "geometry": {"type": "Polygon", "coordinates": "x" * (1024 * 1024)},
        }
        mock_feature.model_dump.return_value = feature_dict
        features = [mock_feature]

        with (
            patch("treesight.models.blob_event.BlobEvent") as mock_blob_event,
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "treesight.pipeline.ingestion.parse_kml_from_blob",
                return_value=features,
            ),
            patch("treesight.storage.offload.PayloadOffloader") as mock_offloader,
            patch("treesight.constants.MAX_FEATURES_PER_KML", 100),
        ):
            blob_evt = MagicMock()
            blob_evt.correlation_id = "cid-1"
            mock_blob_event.model_validate.return_value = blob_evt
            offloader_inst = mock_offloader.return_value
            offloader_inst.should_offload.return_value = True
            offloader_inst.store_claims_batch.return_value = [{"ref": "claims/cid-1/feature_0.json"}]

            result = parse_kml({"container": "c", "blob_name": "b.kml", "correlation_id": "cid-1"})

        assert result == {"feature_refs": ["claims/cid-1/feature_0.json"], "count": 1}
        offloader_inst.store_claims_batch.assert_called_once_with("cid-1", [feature_dict], key_field="feature_name")

    def test_returns_feature_list_when_small(self):
        from blueprints.pipeline.activities import parse_kml

        mock_feature = MagicMock()
        mock_feature.model_dump.return_value = {"feature_name": "Block A"}
        features = [mock_feature]

        with (
            patch("treesight.models.blob_event.BlobEvent") as mock_blob_event,
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "treesight.pipeline.ingestion.parse_kml_from_blob",
                return_value=features,
            ),
            patch("treesight.storage.offload.PayloadOffloader") as mock_offloader,
            patch("treesight.constants.MAX_FEATURES_PER_KML", 100),
        ):
            blob_evt = MagicMock()
            blob_evt.correlation_id = "cid-1"
            mock_blob_event.model_validate.return_value = blob_evt
            offloader_inst = mock_offloader.return_value
            offloader_inst.should_offload.return_value = False

            result = parse_kml({"container": "c", "blob_name": "b.kml", "correlation_id": "cid-1"})

        assert result == [{"feature_name": "Block A"}]

    def test_returns_and_logs_doctype_rejection_without_file_details(self, caplog):
        from blueprints.pipeline.activities import parse_kml
        from treesight.parsers import KmlDoctypeError

        with (
            patch("treesight.models.blob_event.BlobEvent") as mock_blob_event,
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "treesight.pipeline.ingestion.parse_kml_from_blob",
                side_effect=KmlDoctypeError("KML contains a DOCTYPE declaration"),
            ),
        ):
            blob_evt = MagicMock()
            blob_evt.correlation_id = "cid-1"
            blob_evt.container_name = "uploads"
            blob_evt.blob_name = "private-parcel.kml"
            mock_blob_event.model_validate.return_value = blob_evt

            with caplog.at_level(logging.INFO, logger="blueprints.pipeline.activities"):
                result = parse_kml(
                    {
                        "container": "uploads",
                        "blob_name": "private-parcel.kml",
                        "correlation_id": "cid-1",
                    }
                )

        assert result == {"status": "rejected", "failure_code": "unsupported_kml_doctype"}
        rejection_records = [record for record in caplog.records if record.getMessage() == "KML_DOCTYPE_REJECTED"]
        assert len(rejection_records) == 1
        assert rejection_records[0].custom_properties == {
            "event": "kml_input_rejected",
            "reason": "doctype",
        }
        assert "private-parcel.kml" not in rejection_records[0].getMessage()


# ---------------------------------------------------------------------------
# prepare_aoi
# ---------------------------------------------------------------------------


class TestStorePipelineSummaryDetail:
    def test_stores_only_paths_under_the_run_metadata_lifecycle(self, monkeypatch):
        from blueprints.pipeline.activities import store_pipeline_summary_detail

        storage = MagicMock()
        monkeypatch.setattr("treesight.storage.client.BlobStorageClient", MagicMock(return_value=storage))

        result = store_pipeline_summary_detail(
            {
                "instance_id": "run-1",
                "field": "download_results",
                "chunk_index": 0,
                "items": ["imagery/raw/aoi-0/scene-0.tif"],
                "output_container": "kml-output",
                "summary_prefix": "metadata/farm/20261216T000000Z/summary_details/run-1",
            }
        )

        storage.upload_json.assert_called_once_with(
            "kml-output",
            "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
            {"field": "download_results", "items": ["imagery/raw/aoi-0/scene-0.tif"]},
        )
        assert result == {
            "field": "download_results",
            "container": "kml-output",
            "ref": "metadata/farm/20261216T000000Z/summary_details/run-1/download_results_0.json",
            "count": 1,
        }

    @pytest.mark.parametrize(
        "payload",
        [
            {"field": "download_results", "chunk_index": 0, "items": []},
            {"instance_id": "run-1", "field": "other", "chunk_index": 0, "items": [{"x": 1}]},
            {"instance_id": "run-1", "field": "download_results", "chunk_index": -1, "items": [{"x": 1}]},
            {"instance_id": "run-1", "field": "download_results", "chunk_index": 0, "items": []},
        ],
    )
    def test_rejects_invalid_claim_payload(self, payload):
        from blueprints.pipeline.activities import store_pipeline_summary_detail

        with pytest.raises(ValueError, match="store_pipeline_summary_detail"):
            store_pipeline_summary_detail(payload)


class TestPrepareAoi:
    def test_loads_feature_and_claim_checks_large_aoi_output(self):
        from blueprints.pipeline.activities import prepare_aoi

        aoi_mock = MagicMock()
        aoi_dict = {
            "feature_name": "Field" + ("x" * (1024 * 1024)),
            "area_ha": 10.0,
            "centroid": [36.8, -1.3],
            "geometry": {"type": "Polygon", "coordinates": "x" * (1024 * 1024)},
        }
        aoi_mock.model_dump.return_value = aoi_dict

        feature_dict = {
            "name": "Field",
            "feature_name": "Field",
            "feature_index": 0,
            "source_file": "test.kml",
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[36.79, -1.31], [36.81, -1.31], [36.81, -1.29], [36.79, -1.29], [36.79, -1.31]]],
            },
            "metadata": {},
        }

        with (
            patch("treesight.models.feature.Feature") as mock_feature,
            patch("treesight.geo.prepare_aoi", return_value=aoi_mock),
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as mock_offloader,
        ):
            mock_feature.model_validate.return_value = MagicMock()
            mock_offloader.return_value.load_claim.return_value = feature_dict
            mock_offloader.return_value.store_claim.return_value = "claims/run-1/aoi_0.json"
            result = prepare_aoi({"feature_ref": "claims/run-1/feature_0.json", "instance_id": "run-1", "aoi_index": 0})

        mock_offloader.return_value.load_claim.assert_called_once_with("claims/run-1/feature_0.json")
        mock_offloader.return_value.store_claim.assert_called_once_with("run-1", "aoi_0", aoi_dict)
        assert result == {
            "ref": "claims/run-1/aoi_0.json",
            "key": "aoi_0",
            "area_ha": 10.0,
            "centroid": [36.8, -1.3],
        }


# ---------------------------------------------------------------------------
# write_metadata
# ---------------------------------------------------------------------------


class TestWriteMetadata:
    def test_returns_blob_paths_not_full_geometry_to_durable(self):
        from blueprints.pipeline.activities import write_metadata

        blob_refs = {
            "metadata_path": "metadata/run/plot.json",
            "kml_archive_path": "kml/run/plot.kml",
        }
        full_result = {
            **blob_refs,
            "metadata": {"geometry": {"source_geometry": {"coordinates": [[0, 0], [1, 1]]}}},
        }
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("blueprints.pipeline.activities._load_aoi", return_value=MagicMock()),
            patch("treesight.pipeline.ingestion.write_metadata", return_value=full_result),
        ):
            result = write_metadata(
                {
                    "aoi_ref": "claims/run/aoi_0.json",
                    "processing_id": "run",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "source_file": "plot.kml",
                    "output_container": "output",
                }
            )

        assert result == blob_refs

    def test_skips_kml_download_when_no_container(self):
        from blueprints.pipeline.activities import write_metadata

        expected = {"metadata_path": "output/meta.json"}
        aoi_mock = MagicMock()

        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("blueprints.pipeline.activities._load_aoi", return_value=aoi_mock),
            patch("treesight.pipeline.ingestion.write_metadata", return_value=expected),
        ):
            result = write_metadata(
                {
                    "aoi": _make_aoi_dict(),
                    "processing_id": "proc-1",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "source_file": "test.kml",
                    "output_container": "output",
                    "input_container": "",
                }
            )

        assert result == expected

    def test_kml_download_failure_is_tolerated(self):
        from blueprints.pipeline.activities import write_metadata

        aoi_mock = MagicMock()
        expected = {"metadata_path": "output/meta.json"}

        with (
            patch("treesight.storage.client.BlobStorageClient") as mock_storage,
            patch("blueprints.pipeline.activities._load_aoi", return_value=aoi_mock),
            patch("treesight.pipeline.ingestion.write_metadata", return_value=expected),
        ):
            storage_inst = mock_storage.return_value
            storage_inst.download_bytes.side_effect = RuntimeError("Network error")

            result = write_metadata(
                {
                    "aoi": _make_aoi_dict(),
                    "processing_id": "proc-1",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "source_file": "test.kml",
                    "output_container": "output",
                    "input_container": "kml-input",
                }
            )

        assert result == expected


class TestLoadAoiClaim:
    def test_loads_by_aoi_ref(self):
        from blueprints.pipeline.activities import load_aoi_claim

        expected = _make_aoi_dict()
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as mock_offloader,
        ):
            mock_offloader.return_value.load_claim.return_value = expected
            result = load_aoi_claim({"aoi_ref": "claims/inst/0.json"})

        assert result == expected

    def test_loads_by_ref_when_no_aoi_ref(self):
        from blueprints.pipeline.activities import load_aoi_claim

        expected = _make_aoi_dict()
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as mock_offloader,
        ):
            mock_offloader.return_value.load_claim.return_value = expected
            result = load_aoi_claim({"ref": "claims/inst/0.json"})

        assert result == expected


# ---------------------------------------------------------------------------
# acquire_imagery / acquire_composite
# ---------------------------------------------------------------------------


class TestAcquireImagery:
    def test_acquires_with_default_provider(self):
        from blueprints.pipeline.activities import acquire_imagery

        mock_result = {"order_id": "ord-1", "scene_id": "sc-1"}

        with (
            patch("blueprints.pipeline.activities._load_aoi") as mock_load,
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch("treesight.pipeline.acquisition.acquire_imagery", return_value=mock_result),
        ):
            mock_load.return_value = MagicMock()
            mock_get_prov.return_value = MagicMock()
            result = acquire_imagery({"aoi": _make_aoi_dict(), "aoi_key": "aoi_0"})

        assert result == {**mock_result, "aoi_key": "aoi_0"}

    def test_acquires_with_custom_imagery_filters(self):
        from blueprints.pipeline.activities import acquire_imagery

        mock_result = {"order_id": "ord-2", "scene_id": "sc-2"}

        with (
            patch("blueprints.pipeline.activities._load_aoi") as mock_load,
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch("treesight.pipeline.acquisition.acquire_imagery", return_value=mock_result),
        ):
            mock_load.return_value = MagicMock()
            mock_get_prov.return_value = MagicMock()

            result = acquire_imagery(
                {
                    "aoi": _make_aoi_dict(),
                    "aoi_key": "aoi_0",
                    "imagery_filters": {"max_cloud_cover_pct": 10.0},
                }
            )

        assert result == {**mock_result, "aoi_key": "aoi_0"}


class TestAcquireComposite:
    def test_composite_with_temporal_count(self):
        from blueprints.pipeline.activities import acquire_composite

        mock_result = [{"order_id": "ord-1"}]

        with (
            patch("blueprints.pipeline.activities._load_aoi") as mock_load,
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch("treesight.pipeline.acquisition.acquire_composite", return_value=mock_result),
        ):
            mock_load.return_value = MagicMock()
            mock_get_prov.return_value = MagicMock()
            result = acquire_composite(
                {
                    "aoi": _make_aoi_dict(),
                    "aoi_key": "aoi_0",
                    "temporal_count": 3,
                }
            )

        assert result == [{**mock_result[0], "aoi_key": "aoi_0"}]


# ---------------------------------------------------------------------------
# check_order_status
# ---------------------------------------------------------------------------


class TestCheckOrderStatus:
    def test_check_returns_status_dict(self):
        from blueprints.pipeline.activities import check_order_status

        with (
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch(
                "treesight.pipeline.acquisition.check_order_status",
                return_value={
                    "state": "ready",
                    "is_terminal": True,
                    "order_id": "ord-1",
                    "provider": "stub",
                    "error": None,
                },
            ),
        ):
            mock_get_prov.return_value = MagicMock()
            result = check_order_status(
                {
                    "order_id": "ord-1",
                    "scene_id": "sc-1",
                    "aoi_feature_name": "Block A",
                    "aoi_key": "aoi_0",
                }
            )

        assert result["state"] == "ready"
        assert result["is_terminal"] is True
        assert result["scene_id"] == "sc-1"
        assert result["aoi_feature_name"] == "Block A"
        assert result["aoi_key"] == "aoi_0"

    def test_check_propagates_order_id(self):
        from blueprints.pipeline.activities import check_order_status

        with (
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch(
                "treesight.pipeline.acquisition.check_order_status",
                return_value={
                    "state": "pending",
                    "is_terminal": False,
                    "order_id": "ord-2",
                    "provider": "stub",
                    "error": None,
                },
            ) as mock_check,
        ):
            mock_get_prov.return_value = MagicMock()
            check_order_status({"order_id": "ord-2", "aoi_key": "aoi_0"})

        assert mock_check.call_args.args[0] == "ord-2"


# ---------------------------------------------------------------------------
# download_imagery
# ---------------------------------------------------------------------------


class TestDownloadImagery:
    def test_download_with_inline_aoi_bbox(self):
        from blueprints.pipeline.activities import download_imagery

        with (
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "treesight.pipeline.fulfilment.download_imagery",
                return_value={"state": "completed"},
            ),
        ):
            mock_get_prov.return_value = MagicMock()
            result = download_imagery(
                {
                    "outcome": {"order_id": "ord-1"},
                    "aoi_key": "aoi_0",
                    "aoi_bbox": [36.78, -1.32, 36.82, -1.28],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "output_container": "output",
                }
            )

        assert result == {"state": "completed", "aoi_key": "aoi_0"}

    def test_download_resolves_aoi_bbox_from_claim(self):
        from blueprints.pipeline.activities import download_imagery

        aoi_mock = MagicMock()
        aoi_mock.buffered_bbox = [36.78, -1.32, 36.82, -1.28]

        with (
            patch("treesight.providers.registry.get_provider") as mock_get_prov,
            patch("treesight.storage.client.BlobStorageClient"),
            patch("blueprints.pipeline.activities._load_aoi", return_value=aoi_mock),
            patch(
                "treesight.pipeline.fulfilment.download_imagery",
                return_value={"state": "completed"},
            ),
        ):
            mock_get_prov.return_value = MagicMock()
            result = download_imagery(
                {
                    "outcome": {"order_id": "ord-1"},
                    "aoi_key": "aoi_0",
                    "aoi_ref": "claims/inst/0.json",
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "output_container": "output",
                }
            )

        assert result == {"state": "completed", "aoi_key": "aoi_0"}


# ---------------------------------------------------------------------------
# post_process_imagery
# ---------------------------------------------------------------------------


class TestPostProcessImagery:
    def test_delegates_to_post_process(self):
        from blueprints.pipeline.activities import post_process_imagery

        expected = {"state": "completed", "clipped": True}
        aoi_mock = MagicMock()

        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("blueprints.pipeline.activities._load_aoi", return_value=aoi_mock),
            patch(
                "treesight.pipeline.fulfilment.post_process_imagery",
                return_value=expected,
            ),
        ):
            result = post_process_imagery(
                {
                    "aoi": _make_aoi_dict(),
                    "download_result": {"blob_path": "imagery/raw/ord.tif"},
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                    "output_container": "output",
                }
            )

        assert result["clipped"] is True


# ---------------------------------------------------------------------------
# run_enrichment
# ---------------------------------------------------------------------------


class TestRunEnrichment:
    def test_missing_source_geometry_rejected_before_storage_or_enrichment(self):
        from blueprints.pipeline.activities import run_enrichment

        with (
            patch("treesight.storage.client.BlobStorageClient") as storage,
            patch("treesight.pipeline.enrichment.run_enrichment") as enrich,
            pytest.raises(ValueError, match="source geometry"),
        ):
            run_enrichment({"coords": [[36.8, -1.3]]})
        storage.assert_not_called()
        enrich.assert_not_called()

    def test_delegates_to_enrich(self):
        from blueprints.pipeline.activities import run_enrichment

        expected = {"ndvi": 0.6}
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.pipeline.enrichment.run_enrichment", return_value=expected),
        ):
            result = run_enrichment(
                {
                    "coords": [[36.8, -1.3]],
                    "geometry": _make_aoi_dict()["geometry"],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert result == expected


# ---------------------------------------------------------------------------
# enrich_data_sources
# ---------------------------------------------------------------------------


class TestEnrichDataSources:
    def test_safe_mode_skips_external_sources(self):
        from blueprints.pipeline.activities import enrich_data_sources

        with patch("treesight.config.SAFE_MODE", True):
            result = enrich_data_sources({"coords": [[36.8, -1.3]]})

        assert result["safe_mode"] is True
        assert "weather" in result["skipped"]

    def test_normal_mode_calls_enrich_ds(self):
        from blueprints.pipeline.activities import enrich_data_sources

        with (
            patch("treesight.config.SAFE_MODE", False),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([[36.8, -1.3]], [{"geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch(
                "treesight.pipeline.enrichment.enrich_data_sources",
                return_value={"weather": {}},
            ) as mock_ds,
        ):
            result = enrich_data_sources(
                {
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "eudr_mode": False,
                }
            )

        mock_ds.assert_called_once()
        assert "weather" in result

    def test_claim_checks_large_result(self):
        from blueprints.pipeline.activities import enrich_data_sources

        large_result = {"weather": {"geometry": "x" * 100_000}}
        with (
            patch("treesight.config.SAFE_MODE", False),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([[36.8, -1.3]], [{"geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch("treesight.pipeline.enrichment.enrich_data_sources", return_value=large_result),
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as offloader,
        ):
            offloader.return_value.store_claim.return_value = "claims/run-1/enrichment_data_sources.json"
            result = enrich_data_sources(
                {
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "instance_id": "run-1",
                }
            )

        offloader.return_value.store_claim.assert_called_once_with("run-1", "enrichment_data_sources", large_result)
        assert result == {"__claim_ref__": "claims/run-1/enrichment_data_sources.json"}

    def test_large_result_requires_instance_id(self):
        from blueprints.pipeline.activities import enrich_data_sources

        with (
            patch("treesight.config.SAFE_MODE", False),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([[36.8, -1.3]], [{"geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch(
                "treesight.pipeline.enrichment.enrich_data_sources",
                return_value={"weather": {"geometry": "x" * 100_000}},
            ),
            patch("treesight.storage.client.BlobStorageClient"),
        ):
            with pytest.raises(ValueError, match="large enrichment results require an instance ID"):
                enrich_data_sources({"aoi_refs": [{"ref": "claims/aoi/0.json"}]})


# ---------------------------------------------------------------------------
# enrich_imagery
# ---------------------------------------------------------------------------


class TestEnrichImagery:
    def test_delegates_to_enrich_img(self):
        from blueprints.pipeline.activities import enrich_imagery

        expected = {"mosaic": "registered"}
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([[36.8, -1.3]], [{"geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch("treesight.pipeline.enrichment.enrich_imagery", return_value=expected),
        ):
            result = enrich_imagery(
                {
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert result == expected

    def test_claim_checks_large_result(self):
        from blueprints.pipeline.activities import enrich_imagery

        large_result = {"ndvi_stats": [{"geometry": "x" * 100_000}]}
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([[36.8, -1.3]], [{"geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch("treesight.pipeline.enrichment.enrich_imagery", return_value=large_result),
            patch("treesight.storage.offload.PayloadOffloader") as offloader,
        ):
            offloader.return_value.store_claim.return_value = "claims/run-1/enrichment_imagery.json"
            result = enrich_imagery(
                {
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "instance_id": "run-1",
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        offloader.return_value.store_claim.assert_called_once_with("run-1", "enrichment_imagery", large_result)
        assert result == {"__claim_ref__": "claims/run-1/enrichment_imagery.json"}


# ---------------------------------------------------------------------------
# enrich_single_aoi
# ---------------------------------------------------------------------------


class TestEnrichSingleAoi:
    def test_claim_checks_aoi_result(self):
        from blueprints.pipeline.activities import enrich_single_aoi

        expected = {"ndvi_mean": 0.7}
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as offloader,
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([], [{"name": "Block A", "geometry": _make_aoi_dict()["geometry"]}]),
            ),
            patch(
                "treesight.pipeline.enrichment.enrich_single_aoi_step",
                return_value=expected,
            ),
        ):
            offloader.return_value.store_claim.return_value = "claims/run-1/enrichment_7.json"
            result = enrich_single_aoi(
                {
                    "aoi_ref": "claims/run-1/aoi_7.json",
                    "instance_id": "run-1",
                    "aoi_index": 7,
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        offloader.return_value.store_claim.assert_called_once_with("run-1", "enrichment_aoi_7", expected)
        assert result == {"aoi_index": 7, "ref": "claims/run-1/enrichment_7.json"}


# ---------------------------------------------------------------------------
# enrich_finalize
# ---------------------------------------------------------------------------


class TestEnrichFinalize:
    def test_delegates_to_finalize(self):
        from blueprints.pipeline.activities import enrich_finalize

        expected = {"manifest_path": "output/manifest.json"}
        per_aoi_geometries = [{"name": "Solo", "coords": [[1, 2]], "area_ha": 1}]
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([], per_aoi_geometries),
            ),
            patch("treesight.pipeline.enrichment.enrich_finalize", return_value=expected) as finalize,
        ):
            result = enrich_finalize(
                {
                    "data_sources": {},
                    "imagery": {},
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert result == {"manifest_path": "output/manifest.json", "enrichment_set": ["enrichment"]}
        assert finalize.call_args.kwargs["per_aoi_geometries"] == per_aoi_geometries

    def test_loads_claim_checked_aoi_results_before_finalizing(self):
        from blueprints.pipeline.activities import enrich_finalize

        per_aoi_results = [{"aoi_index": index, "name": f"Block {index}"} for index in range(2)]
        claim_refs = [{"aoi_index": index, "ref": f"claims/run-1/enrichment_aoi_{index}.json"} for index in range(2)]
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as offloader,
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([], [{"name": "Block 0"}, {"name": "Block 1"}]),
            ),
            patch(
                "treesight.pipeline.enrichment.enrich_finalize", return_value={"manifest_path": "output/m.json"}
            ) as finalize,
        ):
            offloader.return_value.load_claim.side_effect = per_aoi_results
            enrich_finalize(
                {
                    "data_sources": {},
                    "imagery": {},
                    "per_aoi_results": claim_refs,
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}, {"ref": "claims/aoi/1.json"}],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert [call.args[0] for call in offloader.return_value.load_claim.call_args_list] == [
            claim["ref"] for claim in claim_refs
        ]
        assert finalize.call_args.args[2] == per_aoi_results

    def test_resolves_large_data_source_and_imagery_claims_before_finalizing(self):
        from blueprints.pipeline.activities import enrich_finalize

        data_sources = {"weather": {"daily": [{"temperature": 21.0}]}}
        imagery = {"ndvi_stats": [{"mean": 0.7}]}
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch("treesight.storage.offload.PayloadOffloader") as offloader,
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([], [{"name": "Block 0"}]),
            ),
            patch(
                "treesight.pipeline.enrichment.enrich_finalize",
                return_value={"manifest_path": "output/m.json"},
            ) as finalize,
        ):
            offloader.return_value.load_claim.side_effect = [data_sources, imagery]
            enrich_finalize(
                {
                    "data_sources": {"__claim_ref__": "claims/run-1/enrichment_data_sources.json"},
                    "imagery": {"__claim_ref__": "claims/run-1/enrichment_imagery.json"},
                    "aoi_refs": [{"ref": "claims/run-1/aoi_0.json"}],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert [call.args[0] for call in offloader.return_value.load_claim.call_args_list] == [
            "claims/run-1/enrichment_data_sources.json",
            "claims/run-1/enrichment_imagery.json",
        ]
        assert finalize.call_args.args[:2] == (data_sources, imagery)

    def test_returns_small_claim_check_summary_for_large_manifest(self):
        import json

        from blueprints.pipeline.activities import enrich_finalize

        full_result = {
            "manifest_path": "enrichment/farm/run/timelapse_payload.json",
            "enrichment_duration_seconds": 12.5,
            "resource_usage": {"per_aoi_enrichments": 50},
            "estimated_cost_pence": 0.5,
            "ndvi_stats": [{"details": "x" * 1_100_000}],
            "weather_daily": {"dates": ["2026-01-01"]},
        }
        with (
            patch("treesight.storage.client.BlobStorageClient"),
            patch(
                "blueprints.pipeline.activities._load_enrichment_aoi_context",
                return_value=([], []),
            ),
            patch("treesight.pipeline.enrichment.enrich_finalize", return_value=full_result),
        ):
            result = enrich_finalize(
                {
                    "data_sources": {},
                    "imagery": {},
                    "aoi_refs": [{"ref": "claims/aoi/0.json"}],
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert result["manifest_path"] == full_result["manifest_path"]
        assert result["enrichment_duration_seconds"] == 12.5
        assert result["resource_usage"] == {"per_aoi_enrichments": 50}
        assert result["estimated_cost_pence"] == 0.5
        assert result["enrichment_set"] == ["ndvi", "weather"]
        assert "ndvi_stats" not in result
        assert len(json.dumps(result).encode("utf-8")) < 1_048_576


# ---------------------------------------------------------------------------
# submit_batch_fulfilment / poll_batch_fulfilment
# ---------------------------------------------------------------------------


class TestBatchActivities:
    def test_submit_batch_delegates(self):
        from blueprints.pipeline.activities import submit_batch_fulfilment

        expected = {"job_id": "job-1", "task_id": "task-1"}
        with patch("treesight.pipeline.batch.submit_batch_job", return_value=expected):
            result = submit_batch_fulfilment(
                {
                    "outcome": {"order_id": "ord-1", "aoi_feature_name": "Block A"},
                    "asset_url": "https://storage/img.tif",
                    "output_container": "output",
                    "project_name": "farm",
                    "timestamp": "2024-06-01T00:00:00Z",
                }
            )

        assert result == expected

    def test_poll_batch_delegates(self):
        from blueprints.pipeline.activities import poll_batch_fulfilment

        expected = {"state": "completed"}
        with patch("treesight.pipeline.batch.poll_batch_task", return_value=expected):
            result = poll_batch_fulfilment({"job_id": "job-1", "task_id": "task-1"})

        assert result == expected


# ---------------------------------------------------------------------------
# complete_billing / fail_billing
# ---------------------------------------------------------------------------


class TestBillingActivities:
    def test_complete_billing(self):
        from blueprints.pipeline.activities import complete_billing

        with patch("treesight.security.billing_ledger.complete_run_billing") as mock_fn:
            result = complete_billing({"user_id": "u1", "instance_id": "inst-1"})

        mock_fn.assert_called_once_with("u1", "inst-1")
        assert result == {"completed": True}

    def test_fail_billing_default_reason(self):
        from blueprints.pipeline.activities import fail_billing

        with patch("treesight.security.billing_ledger.fail_run_billing") as mock_fn:
            result = fail_billing({"user_id": "u1", "instance_id": "inst-1"})

        mock_fn.assert_called_once_with("u1", "inst-1", reason="pipeline_failure")
        assert result == {"refunded": True}

    def test_fail_billing_custom_reason(self):
        from blueprints.pipeline.activities import fail_billing

        with patch("treesight.security.billing_ledger.fail_run_billing") as mock_fn:
            result = fail_billing(
                {
                    "user_id": "u1",
                    "instance_id": "inst-1",
                    "reason": "timeout",
                }
            )

        mock_fn.assert_called_once_with("u1", "inst-1", reason="timeout")
        assert result == {"refunded": True}


# ---------------------------------------------------------------------------
# finalize_run_completed / finalize_run_failed
# ---------------------------------------------------------------------------


class TestFinalizeRun:
    def test_terminal_finalization_failure_reconciles_once_after_retention(self):
        from copy import deepcopy
        from datetime import UTC, datetime, timedelta

        from blueprints.pipeline.activities import finalize_run_completed
        from treesight.billing.accounting import finalize_run, reserve_run
        from treesight.constants import RESERVATION_RETENTION_DAYS
        from treesight.storage.cosmos import EtagPreconditionFailedError

        now = datetime(2026, 6, 15, tzinfo=UTC)
        org = {
            "id": "org-1",
            "org_id": "org-1",
            "members": [{"user_id": "u1", "role": "owner"}],
            "usage": {
                "period_start": "2026-06-01T00:00:00+00:00",
                "period_end": "2026-07-01T00:00:00+00:00",
                "runs_reserved": 1,
                "runs_completed": 0,
                "eudr_runs_completed": 0,
                "runs_refunded": 0,
                "reservations": {
                    "inst-terminal": {
                        "user_id": "u1",
                        "parcel_count": 1,
                        "is_eudr": True,
                        "ts": (now - timedelta(days=RESERVATION_RETENTION_DAYS + 1)).isoformat(),
                        "claimed": True,
                    }
                },
                "finalized_instance_ids": [],
                "member_used": {"u1": 1},
            },
        }
        version = 1

        def read_org(_container, _item_id, _partition_key):
            return deepcopy(org), f"etag-{version}"

        def replace_org(_container, updated_org, *, etag):
            nonlocal version
            if etag != f"etag-{version}":
                raise EtagPreconditionFailedError("stale test etag")
            org.clear()
            org.update(updated_org)
            version += 1

        with (
            patch("treesight.storage.cosmos.read_item_with_etag", side_effect=read_org),
            patch("treesight.storage.cosmos.replace_item_with_etag", side_effect=replace_org),
            patch("treesight.billing.accounting.finalize_run", side_effect=RuntimeError("Cosmos unavailable")),
            patch("treesight.pipeline.concurrency.release_admission_slot"),
            pytest.raises(RuntimeError, match="Cosmos unavailable"),
        ):
            finalize_run_completed({"org_id": "org-1", "instance_id": "inst-terminal"})

        reservation = org["usage"]["reservations"]["inst-terminal"]
        assert reservation["terminal_status"] == "completed"
        with (
            patch("treesight.storage.cosmos.read_item_with_etag", side_effect=read_org),
            patch("treesight.storage.cosmos.replace_item_with_etag", side_effect=replace_org),
            patch("treesight.billing.accounting._now", return_value=now),
            patch(
                "treesight.security.billing.get_effective_subscription",
                return_value={"tier": "pro", "status": "active"},
            ),
        ):
            reserve_run(
                org_id="org-1",
                user_id="u1",
                parcel_count=1,
                is_eudr=False,
                instance_id="inst-next",
            )

        assert org["usage"]["runs_reserved"] == 1
        assert org["usage"]["runs_completed"] == 1
        assert org["usage"]["eudr_runs_completed"] == 1
        assert set(org["usage"]["reservations"]) == {"inst-next"}

        with (
            patch("treesight.storage.cosmos.read_item_with_etag", side_effect=read_org),
            patch("treesight.storage.cosmos.replace_item_with_etag", side_effect=replace_org),
        ):
            finalize_run(org_id="org-1", instance_id="inst-terminal", status="completed")

        assert org["usage"]["runs_reserved"] == 1
        assert org["usage"]["runs_completed"] == 1
        assert org["usage"]["eudr_runs_completed"] == 1

    def test_terminal_intent_is_recorded_before_finalization(self):
        from blueprints.pipeline.activities import finalize_run_completed

        calls: list[str] = []
        with (
            patch(
                "treesight.billing.accounting.record_run_terminal_status",
                side_effect=lambda **_kwargs: calls.append("intent"),
            ),
            patch(
                "treesight.billing.accounting.finalize_run",
                side_effect=lambda **_kwargs: calls.append("finalize"),
            ),
            patch(
                "treesight.pipeline.concurrency.release_admission_slot",
                side_effect=lambda _instance_id: calls.append("release"),
            ),
        ):
            finalize_run_completed({"org_id": "org-1", "instance_id": "inst-1"})

        assert calls == ["intent", "finalize", "release"]

    def test_finalize_completed_success(self):
        from blueprints.pipeline.activities import finalize_run_completed

        with (
            patch("treesight.billing.accounting.record_run_terminal_status"),
            patch("treesight.billing.accounting.finalize_run") as mock_fn,
            patch("treesight.pipeline.concurrency.release_admission_slot") as release_mock,
        ):
            result = finalize_run_completed({"org_id": "org-1", "instance_id": "inst-1"})

        mock_fn.assert_called_once_with(org_id="org-1", instance_id="inst-1", status="completed")
        release_mock.assert_called_once_with("inst-1")
        assert result == {"finalized": True, "status": "completed"}

    def test_finalize_completed_raises_on_error(self):
        from blueprints.pipeline.activities import finalize_run_completed

        with (
            patch(
                "treesight.billing.accounting.finalize_run",
                side_effect=RuntimeError("boom"),
            ),
            patch("treesight.billing.accounting.record_run_terminal_status") as terminal_status,
            patch("treesight.pipeline.concurrency.release_admission_slot") as release_mock,
        ):
            with pytest.raises(RuntimeError, match="boom"):
                finalize_run_completed({"org_id": "org-1", "instance_id": "inst-1"})
        terminal_status.assert_called_once_with(org_id="org-1", instance_id="inst-1", status="completed")
        release_mock.assert_called_once_with("inst-1")

    def test_finalize_failed_success(self):
        from blueprints.pipeline.activities import finalize_run_failed

        with (
            patch("treesight.billing.accounting.record_run_terminal_status"),
            patch("treesight.billing.accounting.finalize_run") as mock_fn,
            patch("treesight.pipeline.concurrency.release_admission_slot") as release_mock,
        ):
            result = finalize_run_failed({"org_id": "org-1", "instance_id": "inst-1"})

        mock_fn.assert_called_once_with(org_id="org-1", instance_id="inst-1", status="failed")
        release_mock.assert_called_once_with("inst-1")
        assert result == {"finalized": True, "status": "failed"}

    def test_finalize_failed_raises_on_error(self):
        from blueprints.pipeline.activities import finalize_run_failed

        with (
            patch(
                "treesight.billing.accounting.finalize_run",
                side_effect=ValueError("db error"),
            ),
            patch("treesight.billing.accounting.record_run_terminal_status") as terminal_status,
            patch("treesight.pipeline.concurrency.release_admission_slot") as release_mock,
        ):
            with pytest.raises(ValueError, match="db error"):
                finalize_run_failed({"org_id": "org-1", "instance_id": "inst-1"})
        terminal_status.assert_called_once_with(org_id="org-1", instance_id="inst-1", status="failed")
        release_mock.assert_called_once_with("inst-1")


# ---------------------------------------------------------------------------
# write_pipeline_stats
# ---------------------------------------------------------------------------


class TestWritePipelineStats:
    def test_returns_not_written_when_cosmos_unavailable(self):
        from blueprints.pipeline.activities import write_pipeline_stats

        with patch("treesight.storage.cosmos.cosmos_available", return_value=False):
            result = write_pipeline_stats({"instance_id": "inst-1"})

        assert result == {"written": False, "reason": "cosmos_unavailable"}

    def test_returns_written_on_success(self):
        from blueprints.pipeline.activities import write_pipeline_stats

        doc = {"instance_id": "inst-1", "aoi_count": 2}
        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch("treesight.pipeline.telemetry.build_stats_document", return_value=doc),
            patch("treesight.storage.cosmos.upsert_item"),
        ):
            result = write_pipeline_stats(
                {
                    "instance_id": "inst-1",
                    "aoi_count": 2,
                    "user_id": "u1",
                    "tier": "pro",
                    "aoi_area_by_key": {},
                    "aoi_centroids": [],
                }
            )

        assert result == {"written": True, "instance_id": "inst-1"}

    def test_returns_not_written_on_exception(self):
        from blueprints.pipeline.activities import write_pipeline_stats

        with (
            patch("treesight.storage.cosmos.cosmos_available", return_value=True),
            patch(
                "treesight.pipeline.telemetry.build_stats_document",
                side_effect=RuntimeError("Cosmos down"),
            ),
        ):
            result = write_pipeline_stats({"instance_id": "inst-1"})

        assert result == {"written": False, "reason": "error"}
