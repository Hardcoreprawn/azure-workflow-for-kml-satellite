"""Durable activity functions: Ingestion, Acquisition, Fulfilment, Enrichment.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
The Azure Functions v2 runtime inspects binding parameter annotations at
import time.  PEP 563 (stringified annotations) causes the runtime to fail
with ``FunctionLoadError: binding payload has invalid non-type annotation``.
For the same reason, activity trigger ``payload`` parameters use bare ``dict``
instead of ``dict[str, Any]`` — the runtime cannot resolve parameterised
generics on binding arguments.
"""

import json
import logging
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from treesight.constants import (
    DEFAULT_OUTPUT_CONTAINER,
    DEFAULT_PROVIDER,
    PAYLOAD_OFFLOAD_THRESHOLD_BYTES,
    PIPELINE_SUMMARY_DETAIL_FIELDS,
)

from . import worker_bp as bp

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    _Payload = dict[str, Any]
else:
    _Payload = dict


_ENRICHMENT_CLAIM_REF = "__claim_ref__"


def _claim_check_enrichment_result(
    payload: dict[str, Any], result: dict[str, Any], claim_id: str, storage: Any
) -> dict[str, Any]:
    if len(json.dumps(result, default=str).encode("utf-8")) <= PAYLOAD_OFFLOAD_THRESHOLD_BYTES:
        return result

    instance_id = payload.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("large enrichment results require an instance ID")

    from treesight.storage.offload import PayloadOffloader

    ref = PayloadOffloader(storage).store_claim(instance_id, claim_id, result)
    return {_ENRICHMENT_CLAIM_REF: ref}


def _resolve_enrichment_result(result: Any, storage: Any) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise TypeError("enrichment activity result must be an object")
    if _ENRICHMENT_CLAIM_REF not in result:
        return result
    if set(result) != {_ENRICHMENT_CLAIM_REF}:
        raise ValueError("enrichment claim reference must not include inline result data")

    ref = result[_ENRICHMENT_CLAIM_REF]
    if not isinstance(ref, str) or not ref:
        raise ValueError("enrichment claim reference must be a non-empty string")

    from treesight.storage.offload import PayloadOffloader

    value = PayloadOffloader(storage).load_claim(ref)
    if not isinstance(value, dict):
        raise ValueError("enrichment claim must contain an object")
    return value


# ---------------------------------------------------------------------------
# Ingestion activities
# ---------------------------------------------------------------------------


def _load_aoi(payload: dict[str, Any], storage: Any = None) -> Any:
    """Resolve AOI from claim-check ref or inline ``aoi`` dict."""
    from treesight.models.aoi import AOI
    from treesight.storage.client import BlobStorageClient
    from treesight.storage.offload import PayloadOffloader

    if payload.get("aoi_ref"):
        s = storage or BlobStorageClient()
        data = PayloadOffloader(s).load_claim(payload["aoi_ref"])
        return AOI.model_validate(data)
    return AOI.model_validate(payload["aoi"])


def _require_aoi_key(payload: dict[str, Any]) -> str:
    key = payload.get("aoi_key")
    if not isinstance(key, str) or not key:
        raise ValueError("Acquisition activity requires an AOI key")
    return key


def _finalize_and_release_admission(
    org_id: str,
    instance_id: str,
    *,
    status: Literal["completed", "failed"],
) -> None:
    """Finalize billing state and always attempt admission-slot release."""
    from treesight.billing.accounting import finalize_run
    from treesight.pipeline.concurrency import release_admission_slot

    finalize_error: Exception | None = None
    try:
        finalize_run(org_id=org_id, instance_id=instance_id, status=status)
    except Exception as exc:
        finalize_error = exc
        from treesight.billing.accounting import record_run_terminal_status

        try:
            record_run_terminal_status(org_id=org_id, instance_id=instance_id, status=status)
        except Exception:
            logger.exception(
                "Failed to record terminal status=%s org=%s instance=%s",
                status,
                org_id,
                instance_id,
            )
    try:
        release_admission_slot(instance_id)
    except Exception:
        logger.exception(
            "Failed to release admission slot status=%s org=%s instance=%s",
            status,
            org_id,
            instance_id,
        )
        # If billing finalization already failed, surface that original error
        # and keep slot-release failure as logged context.
        if finalize_error is None:
            raise
    if finalize_error is not None:
        raise finalize_error


@bp.activity_trigger(input_name="payload")
def parse_kml(payload: _Payload) -> list[dict[str, Any]] | dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError(f"parse_kml expects dict payload, got {type(payload).__name__}")

    from treesight.models.blob_event import BlobEvent
    from treesight.parsers import KmlDoctypeError
    from treesight.pipeline.ingestion import parse_kml_from_blob
    from treesight.storage.client import BlobStorageClient
    from treesight.storage.offload import PayloadOffloader

    logger.info(
        "parse_kml: started correlation_id=%s",
        payload.get("correlation_id", "unknown"),
    )
    blob_event = BlobEvent.model_validate(payload)
    storage = BlobStorageClient()
    logger.info(
        "parse_kml: parsing container=%s blob=%s",
        blob_event.container_name,
        blob_event.blob_name,
    )
    try:
        features = parse_kml_from_blob(blob_event, storage)
    except KmlDoctypeError:
        logger.warning(
            "KML_DOCTYPE_REJECTED",
            extra={"custom_properties": {"event": "kml_input_rejected", "reason": "doctype"}},
        )
        return {"status": "rejected", "failure_code": KmlDoctypeError.code}
    logger.info("parse_kml: got features=%d", len(features))

    from treesight.constants import MAX_FEATURES_PER_KML

    if len(features) > MAX_FEATURES_PER_KML:
        raise ValueError(f"KML contains {len(features)} features, exceeding the limit of {MAX_FEATURES_PER_KML}")

    feature_dicts = [f.model_dump() for f in features]

    offloader = PayloadOffloader(storage)
    if offloader.should_offload(feature_dicts):
        feature_claims = offloader.store_claims_batch(
            blob_event.correlation_id,
            feature_dicts,
            key_field="feature_name",
        )
        return {
            "feature_refs": [claim["ref"] for claim in feature_claims],
            "count": len(feature_claims),
        }

    return feature_dicts


@bp.activity_trigger(input_name="payload")
def prepare_aoi(payload: _Payload) -> dict[str, Any]:
    """Prepare an AOI and return a claim-check reference, not its geometry."""
    from treesight.geo import prepare_aoi as _prepare
    from treesight.models.feature import Feature
    from treesight.storage.client import BlobStorageClient
    from treesight.storage.offload import PayloadOffloader

    storage = BlobStorageClient()
    offloader = PayloadOffloader(storage)
    if payload.get("feature_ref"):
        feature_data = offloader.load_claim(payload["feature_ref"])
    else:
        feature_data = payload.get("feature")
    if not isinstance(feature_data, dict):
        raise TypeError("prepare_aoi requires a feature dict or feature_ref")
    instance_id = payload.get("instance_id")
    aoi_index = payload.get("aoi_index")
    if not isinstance(instance_id, str) or not instance_id or type(aoi_index) is not int or aoi_index < 0:
        raise ValueError("prepare_aoi requires an instance ID and non-negative AOI index")

    feature = Feature.model_validate(feature_data)
    aoi = _prepare(feature, buffer_m=payload.get("buffer_m"))
    aoi_data = aoi.model_dump()
    ref = offloader.store_claim(instance_id, f"aoi_{aoi_index}", aoi_data)
    return {
        "ref": ref,
        "key": f"aoi_{aoi_index}",
        "area_ha": aoi_data.get("area_ha", 0.0),
        "centroid": aoi_data.get("centroid", [0.0, 0.0]),
    }


@bp.activity_trigger(input_name="payload")
def write_metadata(payload: _Payload) -> dict[str, Any]:
    from treesight.pipeline.ingestion import write_metadata as _write
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    aoi = _load_aoi(payload, storage)

    kml_bytes: bytes | None = None
    input_container = payload.get("input_container", "")
    source_file = payload["source_file"]
    if input_container and source_file:
        try:
            kml_bytes = storage.download_bytes(input_container, source_file)
        except Exception:
            logger.warning(
                "Failed to download source KML %s/%s for metadata",
                input_container,
                source_file,
                exc_info=True,
            )

    result = _write(
        aoi=aoi,
        processing_id=payload["processing_id"],
        timestamp=payload["timestamp"],
        tenant_id=payload.get("tenant_id", ""),
        source_file=source_file,
        output_container=payload["output_container"],
        storage=storage,
        kml_bytes=kml_bytes,
    )
    return {key: result[key] for key in ("metadata_path", "kml_archive_path") if key in result}


@bp.activity_trigger(input_name="payload")
def load_aoi_claim(payload: _Payload) -> dict[str, Any]:
    """Claim-check: retrieve a single AOI by blob ref."""
    from treesight.storage.client import BlobStorageClient
    from treesight.storage.offload import PayloadOffloader

    offloader = PayloadOffloader(BlobStorageClient())
    return offloader.load_claim(payload.get("aoi_ref") or payload["ref"])


@bp.activity_trigger(input_name="payload")
def store_pipeline_summary_detail(payload: _Payload) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError("store_pipeline_summary_detail expects a dict payload")

    instance_id = payload.get("instance_id")
    field = payload.get("field")
    chunk_index = payload.get("chunk_index")
    items = payload.get("items")
    output_container = payload.get("output_container")
    summary_prefix = payload.get("summary_prefix")
    prefix_parts = PurePosixPath(summary_prefix).parts if isinstance(summary_prefix, str) else ()
    if (
        not isinstance(instance_id, str)
        or not instance_id
        or field not in PIPELINE_SUMMARY_DETAIL_FIELDS
        or type(chunk_index) is not int
        or chunk_index < 0
        or not isinstance(items, list)
        or not items
        or not all(isinstance(item, str) and item for item in items)
        or not isinstance(output_container, str)
        or not output_container
        or len(prefix_parts) < 5
        or prefix_parts[0] != "metadata"
        or prefix_parts[-2:] != ("summary_details", instance_id)
        or ".." in prefix_parts
    ):
        raise ValueError("store_pipeline_summary_detail requires a valid artifact-path chunk")
    if len(json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")) >= PAYLOAD_OFFLOAD_THRESHOLD_BYTES:
        raise ValueError("store_pipeline_summary_detail payload exceeds the Durable history limit")

    from treesight.storage.client import BlobStorageClient

    ref = f"{summary_prefix}/{field}_{chunk_index}.json"
    BlobStorageClient().upload_json(
        output_container,
        ref,
        {"field": field, "items": items},
    )
    return {"field": field, "container": output_container, "ref": ref, "count": len(items)}


# ---------------------------------------------------------------------------
# Acquisition activities
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def acquire_imagery(payload: _Payload) -> dict[str, Any]:
    from treesight.models.imagery import ImageryFilters
    from treesight.pipeline.acquisition import acquire_imagery as _acquire
    from treesight.providers.registry import get_provider

    aoi_key = _require_aoi_key(payload)
    aoi = _load_aoi(payload)
    provider = get_provider(
        payload.get("provider_name", DEFAULT_PROVIDER),
        payload.get("provider_config"),
    )
    filters = (
        ImageryFilters.model_validate(payload["imagery_filters"])
        if payload.get("imagery_filters")
        else ImageryFilters()
    )
    result = _acquire(aoi, provider, filters)
    return {**result, "aoi_key": aoi_key}


@bp.activity_trigger(input_name="payload")
def acquire_composite(payload: _Payload) -> list[dict[str, Any]]:
    from treesight.models.imagery import ImageryFilters
    from treesight.pipeline.acquisition import acquire_composite as _composite
    from treesight.providers.registry import get_provider

    aoi_key = _require_aoi_key(payload)
    aoi = _load_aoi(payload)
    provider = get_provider(
        payload.get("provider_name", DEFAULT_PROVIDER),
        payload.get("provider_config"),
    )
    filters = (
        ImageryFilters.model_validate(payload["imagery_filters"])
        if payload.get("imagery_filters")
        else ImageryFilters()
    )
    results = _composite(
        aoi,
        provider,
        filters,
        temporal_count=int(payload.get("temporal_count", 6)),
    )
    return [{**result, "aoi_key": aoi_key} for result in results]


@bp.activity_trigger(input_name="payload")
def check_order_status(payload: _Payload) -> dict[str, Any]:
    from treesight.pipeline.acquisition import check_order_status as _check
    from treesight.providers.registry import get_provider

    aoi_key = _require_aoi_key(payload)
    provider = get_provider(
        payload.get("provider_name", DEFAULT_PROVIDER),
        payload.get("provider_config"),
    )
    result = _check(payload["order_id"], provider)
    return {
        **result,
        "scene_id": payload.get("scene_id", ""),
        "aoi_feature_name": payload.get("aoi_feature_name", ""),
        "aoi_key": aoi_key,
    }


# ---------------------------------------------------------------------------
# Fulfilment activities
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def download_imagery(payload: _Payload) -> dict[str, Any]:
    from treesight.pipeline.fulfilment import download_imagery as _download
    from treesight.providers.registry import get_provider
    from treesight.storage.client import BlobStorageClient

    provider = get_provider(
        payload.get("provider_name", DEFAULT_PROVIDER),
        payload.get("provider_config"),
    )
    storage = BlobStorageClient()

    # Resolve aoi_bbox from claim check or inline payload
    aoi_bbox = payload.get("aoi_bbox")
    if not aoi_bbox and payload.get("aoi_ref"):
        aoi = _load_aoi(payload, storage)
        aoi_bbox = aoi.buffered_bbox

    result = _download(
        outcome=payload["outcome"],
        provider=provider,
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        output_container=payload["output_container"],
        storage=storage,
        asset_url=payload.get("asset_url", ""),
        aoi_bbox=aoi_bbox,
        role=payload.get("role", ""),
        collection=payload.get("collection", ""),
    )
    return {**result, "aoi_key": payload["aoi_key"]}


@bp.activity_trigger(input_name="payload")
def post_process_imagery(payload: _Payload) -> dict[str, Any]:
    from treesight.pipeline.fulfilment import post_process_imagery as _post_process
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    aoi = _load_aoi(payload, storage)
    return _post_process(
        download_result=payload["download_result"],
        aoi=aoi,
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        target_crs=payload.get("target_crs", "EPSG:4326"),
        enable_clipping=payload.get("enable_clipping", True),
        enable_reprojection=payload.get("enable_reprojection", True),
        output_container=payload["output_container"],
        storage=storage,
        square_frame=payload.get("square_frame", True),
        frame_padding_pct=payload.get("frame_padding_pct", 10.0),
    )


# ---------------------------------------------------------------------------
# Enrichment activity
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def run_enrichment(payload: _Payload) -> dict[str, Any]:
    """Phase 4 activity: fetch weather, register mosaics, sample NDVI, store manifest."""
    from treesight.models.geometry import PolygonGeometry
    from treesight.pipeline.enrichment import run_enrichment as _enrich
    from treesight.storage.client import BlobStorageClient

    geometry = PolygonGeometry.model_validate(payload["geometry"]) if payload.get("geometry") is not None else None
    per_aoi_geometries = payload.get("per_aoi_geometries")
    if geometry is None and not per_aoi_geometries:
        raise ValueError("Enrichment activity requires source geometry")
    for entry in per_aoi_geometries or []:
        PolygonGeometry.model_validate(entry.get("geometry"))
    storage = BlobStorageClient()
    return _enrich(
        coords=payload["coords"],
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        output_container=payload.get("output_container", DEFAULT_OUTPUT_CONTAINER),
        storage=storage,
        per_aoi_geometries=per_aoi_geometries,
        geometry=geometry,
        eudr_mode=payload.get("eudr_mode", False),
        date_start=payload.get("date_start"),
        date_end=payload.get("date_end"),
        cadence=payload.get("cadence", "maximum"),
        max_history_years=payload.get("max_history_years"),
    )


# ---------------------------------------------------------------------------
# Enrichment sub-step activities (#574 — parallel fan-out)
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def enrich_data_sources(payload: _Payload) -> dict[str, Any]:
    """Enrichment sub-step 1: weather, flood/fire, EUDR datasets.

    When SAFE_MODE is enabled (#759), skip non-critical external data sources
    (weather, flood/fire, EUDR datasets) and return an empty dict so the
    determination pipeline still runs to completion.
    """
    from treesight import config

    if config.SAFE_MODE:
        logger.info("SAFE_MODE: skipping enrich_data_sources")
        return {"safe_mode": True, "skipped": ["weather", "flood_fire", "eudr_datasets"]}

    from treesight.models.geometry import PolygonGeometry
    from treesight.pipeline.enrichment import enrich_data_sources as _enrich_ds
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    coords, geometries = _load_enrichment_aoi_context(payload, storage)
    result = _enrich_ds(
        coords,
        geometry=PolygonGeometry.model_validate(geometries[0]["geometry"]) if len(geometries) == 1 else None,
        eudr_mode=payload.get("eudr_mode", False),
        date_start=payload.get("date_start"),
        date_end=payload.get("date_end"),
        cadence=payload.get("cadence", "maximum"),
        max_history_years=payload.get("max_history_years"),
    )
    return _claim_check_enrichment_result(payload, result, "enrichment_data_sources", storage)


@bp.activity_trigger(input_name="payload")
def enrich_imagery(payload: _Payload) -> dict[str, Any]:
    """Enrichment sub-step 2: mosaic registration, NDVI, change detection."""
    from treesight.models.geometry import PolygonGeometry
    from treesight.pipeline.enrichment import enrich_imagery as _enrich_img
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    coords, geometries = _load_enrichment_aoi_context(payload, storage)
    result = _enrich_img(
        coords,
        geometry=PolygonGeometry.model_validate(geometries[0]["geometry"]) if len(geometries) == 1 else None,
        eudr_mode=payload.get("eudr_mode", False),
        date_start=payload.get("date_start"),
        date_end=payload.get("date_end"),
        cadence=payload.get("cadence", "maximum"),
        max_history_years=payload.get("max_history_years"),
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        output_container=payload.get("output_container", DEFAULT_OUTPUT_CONTAINER),
        storage=storage,
    )
    return _claim_check_enrichment_result(payload, result, "enrichment_imagery", storage)


@bp.activity_trigger(input_name="payload")
def enrich_single_aoi(payload: _Payload) -> dict[str, Any]:
    """Enrichment sub-step 3a: per-AOI enrichment (fan-out one per AOI)."""
    from treesight.pipeline.enrichment import enrich_single_aoi_step as _enrich_aoi
    from treesight.storage.client import BlobStorageClient
    from treesight.storage.offload import PayloadOffloader

    instance_id = payload.get("instance_id")
    aoi_index = payload.get("aoi_index")
    if not isinstance(instance_id, str) or not instance_id or type(aoi_index) is not int or aoi_index < 0:
        raise ValueError("per-AOI enrichment requires an instance ID and non-negative AOI index")

    storage = BlobStorageClient()
    _, geometries = _load_enrichment_aoi_context({"aoi_refs": [{"ref": payload.get("aoi_ref")}]}, storage)
    if len(geometries) != 1:
        raise ValueError("per-AOI enrichment requires exactly one AOI claim")
    result = _enrich_aoi(
        geometries[0],
        date_start=payload.get("date_start"),
        date_end=payload.get("date_end"),
        cadence=payload.get("cadence", "maximum"),
        max_history_years=payload.get("max_history_years"),
        eudr_mode=payload.get("eudr_mode", False),
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        output_container=payload.get("output_container", DEFAULT_OUTPUT_CONTAINER),
        storage=storage,
        aoi_index=aoi_index,
    )
    ref = PayloadOffloader(storage).store_claim(instance_id, f"enrichment_aoi_{aoi_index}", result)
    return {"aoi_index": aoi_index, "ref": ref}


def _load_enrichment_claims(payload: _Payload, storage: Any) -> list[dict[str, Any]]:
    """Resolve per-AOI result claims before building the full manifest in an activity."""
    claim_refs = payload.get("per_aoi_results", [])
    geometries = payload.get("per_aoi_geometries") or []
    if not isinstance(claim_refs, list) or not isinstance(geometries, list):
        raise ValueError("per-AOI enrichment claims and geometries must be lists")
    if len(geometries) <= 1:
        if claim_refs:
            raise ValueError("per-AOI enrichment claims require multiple AOI geometries")
        return []
    if len(claim_refs) != len(geometries):
        raise ValueError("per-AOI enrichment claim count does not match geometry count")

    from treesight.storage.offload import PayloadOffloader

    offloader = PayloadOffloader(storage)
    results = []
    for index, claim in enumerate(claim_refs):
        if (
            not isinstance(claim, dict)
            or claim.get("aoi_index") != index
            or not isinstance(claim.get("ref"), str)
            or not claim["ref"]
        ):
            raise ValueError("per-AOI enrichment claim identity is invalid")
        result = offloader.load_claim(claim["ref"])
        if not isinstance(result, dict):
            raise ValueError("per-AOI enrichment claim did not contain an object")
        results.append(result)
    return results


def _load_enrichment_aoi_context(payload: _Payload, storage: Any) -> tuple[list[list[float]], list[dict[str, Any]]]:
    """Resolve AOI claims inside activities so geometry never crosses Durable history."""
    refs = payload.get("aoi_refs")
    if not isinstance(refs, list) or not refs:
        raise ValueError("enrichment requires at least one AOI claim")

    from treesight.storage.offload import PayloadOffloader

    offloader = PayloadOffloader(storage)
    aois: list[dict[str, Any]] = []
    for index, ref in enumerate(refs):
        if not isinstance(ref, dict) or not isinstance(ref.get("ref"), str) or not ref["ref"]:
            raise ValueError(f"AOI claim reference {index} is invalid")
        aoi = offloader.load_claim(ref["ref"])
        if not isinstance(aoi, dict):
            raise ValueError(f"AOI claim {index} did not contain an object")
        aois.append(aoi)

    from blueprints.pipeline._payloads import _collect_enrichment_coords, _collect_per_aoi_geometries

    return _collect_enrichment_coords(aois), _collect_per_aoi_geometries(aois)


@bp.activity_trigger(input_name="payload")
def enrich_finalize(payload: _Payload) -> dict[str, Any]:
    """Enrichment sub-step 4: merge parallel results + store manifest."""
    from treesight.pipeline.enrichment import enrich_finalize as _finalize
    from treesight.pipeline.telemetry import compact_enrichment_result
    from treesight.storage.client import BlobStorageClient

    storage = BlobStorageClient()
    _, per_aoi_geometries = _load_enrichment_aoi_context(payload, storage)
    claims_payload = {**payload, "per_aoi_geometries": per_aoi_geometries}
    per_aoi_results = _load_enrichment_claims(claims_payload, storage)
    result = _finalize(
        _resolve_enrichment_result(payload["data_sources"], storage),
        _resolve_enrichment_result(payload["imagery"], storage),
        per_aoi_results,
        per_aoi_geometries=per_aoi_geometries,
        eudr_mode=payload.get("eudr_mode", False),
        date_start=payload.get("date_start"),
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
        output_container=payload.get("output_container", DEFAULT_OUTPUT_CONTAINER),
        storage=storage,
    )
    return compact_enrichment_result(result)


# ---------------------------------------------------------------------------
# Azure Batch fallback activities (#315)
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def submit_batch_fulfilment(payload: _Payload) -> dict[str, Any]:
    """Submit an oversized-AOI fulfilment job to Azure Batch Spot VMs."""
    from treesight.pipeline.batch import submit_batch_job

    outcome = payload["outcome"]
    return submit_batch_job(
        aoi_ref=outcome.get("aoi_feature_name", ""),
        claim_key=outcome.get("order_id", ""),
        asset_url=payload.get("asset_url", ""),
        output_container=payload["output_container"],
        project_name=payload["project_name"],
        timestamp=payload["timestamp"],
    )


@bp.activity_trigger(input_name="payload")
def poll_batch_fulfilment(payload: _Payload) -> dict[str, Any]:
    """Poll an Azure Batch task for completion."""
    from treesight.pipeline.batch import poll_batch_task

    return poll_batch_task(payload["job_id"], payload["task_id"])


@bp.activity_trigger(input_name="payload")
def complete_billing(payload: _Payload) -> dict[str, Any]:
    """Mark a run as charged in the billing ledger (#589)."""
    from treesight.security.billing_ledger import complete_run_billing

    user_id: str = payload["user_id"]
    instance_id: str = payload["instance_id"]
    complete_run_billing(user_id, instance_id)
    return {"completed": True}


@bp.activity_trigger(input_name="payload")
def fail_billing(payload: _Payload) -> dict[str, Any]:
    """Mark a run as refunded in the billing ledger (#589)."""
    from treesight.security.billing_ledger import fail_run_billing

    user_id: str = payload["user_id"]
    instance_id: str = payload["instance_id"]
    reason: str = payload.get("reason", "pipeline_failure")
    fail_run_billing(user_id, instance_id, reason=reason)
    return {"refunded": True}


# ---------------------------------------------------------------------------
# Org-pooled run accounting (Stage 2 of #814)
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def finalize_run_completed(payload: _Payload) -> dict[str, Any]:
    """Finalize a completed run in org-pooled accounting (#814).

    Moves runs from reserved → completed in org.usage, emits Stripe metered event.
    """
    org_id: str = payload["org_id"]
    instance_id: str = payload["instance_id"]

    try:
        _finalize_and_release_admission(org_id, instance_id, status="completed")
        logger.info(
            "Run finalized (completed) org=%s instance=%s",
            org_id,
            instance_id,
        )
        return {"finalized": True, "status": "completed"}
    except Exception:
        logger.exception(
            "Failed to finalize run (completed) org=%s instance=%s",
            org_id,
            instance_id,
        )
        raise


@bp.activity_trigger(input_name="payload")
def finalize_run_failed(payload: _Payload) -> dict[str, Any]:
    """Finalize a failed run in org-pooled accounting (#814).

    Moves runs from reserved → refunded in org.usage, refunds member per-period cap.
    """
    org_id: str = payload["org_id"]
    instance_id: str = payload["instance_id"]

    try:
        _finalize_and_release_admission(org_id, instance_id, status="failed")
        logger.info(
            "Run finalized (failed) org=%s instance=%s",
            org_id,
            instance_id,
        )
        return {"finalized": True, "status": "failed"}
    except Exception:
        logger.exception(
            "Failed to finalize run (failed) org=%s instance=%s",
            org_id,
            instance_id,
        )
        raise


# ---------------------------------------------------------------------------
# Pipeline telemetry (#400)
# ---------------------------------------------------------------------------


@bp.activity_trigger(input_name="payload")
def write_pipeline_stats(payload: _Payload) -> dict[str, Any]:
    """Write per-run telemetry to the ``pipeline_stats`` Cosmos container (#400).

    Best-effort: the orchestrator already wraps this call in a try/except
    (a Cosmos failure must never block the pipeline result), but this
    function also catches its own errors and returns ``{"written": False}``
    rather than raising, so a malformed payload or transient Cosmos error
    never surfaces as a Durable activity failure.
    """
    from treesight.constants import COSMOS_CONTAINER_PIPELINE_STATS
    from treesight.pipeline.telemetry import build_stats_document
    from treesight.storage import cosmos as _cosmos

    if not _cosmos.cosmos_available():
        logger.info("write_pipeline_stats: Cosmos not configured, skipping")
        return {"written": False, "reason": "cosmos_unavailable"}

    try:
        doc = build_stats_document(
            instance_id=payload["instance_id"],
            user_id=payload.get("user_id", ""),
            tier=payload.get("tier", ""),
            aoi_count=payload.get("aoi_count", 0),
            aoi_area_by_key=payload.get("aoi_area_by_key", {}),
            aoi_centroids=payload.get("aoi_centroids", []),
            image_count=payload.get("image_count", 0),
            batch_used=bool(payload.get("batch_used", False)),
            enrichment=payload.get("enrichment", {}),
            started_at=payload.get("started_at"),
            completed_at=payload.get("completed_at"),
            status=payload.get("status", "completed"),
        )
        _cosmos.upsert_item(COSMOS_CONTAINER_PIPELINE_STATS, doc)
    except Exception:
        logger.exception("write_pipeline_stats: failed to write stats")
        return {"written": False, "reason": "error"}

    logger.info(
        "write_pipeline_stats: wrote stats for instance=%s aoi_count=%s",
        doc["instance_id"],
        doc["aoi_count"],
    )
    return {"written": True, "instance_id": doc["instance_id"]}
