"""Phase 1 — Ingestion logic (§3.1).

Pure business logic, no Azure Functions dependencies.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from treesight import __version__
from treesight.constants import AOI_METADATA_SCHEMA, AOI_METADATA_SCHEMA_VERSION
from treesight.geo import prepare_aoi
from treesight.log import log_phase
from treesight.models.aoi import AOI
from treesight.models.blob_event import BlobEvent
from treesight.models.feature import Feature
from treesight.storage.client import BlobStorageClient

logger = logging.getLogger(__name__)


def parse_kml_from_blob(blob_event: BlobEvent, storage: BlobStorageClient) -> list[Feature]:
    """Download KML/KMZ from blob storage and parse it."""
    if not blob_event.container_name:
        raise ValueError("blob_event.container_name must not be empty")
    if not blob_event.blob_name:
        raise ValueError("blob_event.blob_name must not be empty")

    logger.info(
        "parse_kml_from_blob: downloading container=%s blob=%s",
        blob_event.container_name,
        blob_event.blob_name,
    )
    raw_bytes = storage.download_bytes(blob_event.container_name, blob_event.blob_name)
    logger.info(
        "parse_kml_from_blob: downloaded bytes=%d blob=%s",
        len(raw_bytes),
        blob_event.blob_name,
    )
    source_file = PurePosixPath(blob_event.blob_name).name
    return parse_kml_bytes(raw_bytes, source_file=source_file)


def parse_kml_bytes(raw_bytes: bytes, *, source_file: str = "") -> list[Feature]:
    """Validate and parse KML/KMZ bytes through the canonical parser fallback."""
    from treesight.parsers import maybe_unzip, validate_kml_bytes

    kml_bytes = maybe_unzip(raw_bytes)

    validate_kml_bytes(kml_bytes)
    logger.info(
        "parse_kml_from_blob: KML validated, dispatching Fiona parser blob=%s",
        source_file,
    )

    # Try Fiona first, fall back to lxml
    try:
        from treesight.parsers.fiona_parser import parse_kml_fiona

        features = parse_kml_fiona(kml_bytes, source_file=source_file)
        logger.info(
            "parse_kml_from_blob: Fiona parsed features=%d blob=%s",
            len(features),
            source_file,
        )
    except Exception:
        logger.warning(
            "parse_kml_from_blob: Fiona failed for %s, falling back to lxml",
            source_file,
            exc_info=True,
        )
        from treesight.parsers.lxml_parser import parse_kml_lxml

        features = parse_kml_lxml(kml_bytes, source_file=source_file)
        logger.info(
            "parse_kml_from_blob: lxml parsed features=%d blob=%s",
            len(features),
            source_file,
        )

    log_phase("ingestion", "parse_kml", feature_count=len(features), blob_name=source_file)
    return features


def enforce_aoi_limit(feature_count: int, tier: str | None) -> None:
    """Raise ValueError if feature_count exceeds the tier's aoi_limit."""
    from treesight.security.billing import PLAN_CATALOG, normalize_tier

    normalized = normalize_tier(tier)
    plan = PLAN_CATALOG.get(normalized, PLAN_CATALOG["free"])
    label = plan.get("label", normalized.title())
    aoi_limit = plan.get("aoi_limit")

    # None means unlimited (enterprise)
    if aoi_limit is None:
        return

    if feature_count > aoi_limit:
        suggestion = _suggest_tier(feature_count, PLAN_CATALOG)
        raise ValueError(
            f"This file contains {feature_count} AOIs but your "
            f"{label} plan allows {aoi_limit} per submission. "
            f"{suggestion}"
        )


def _suggest_tier(feature_count: int, catalog: dict[str, dict]) -> str:
    """Return a human-readable suggestion for the cheapest tier that fits."""
    for plan in catalog.values():
        limit = plan.get("aoi_limit")
        if limit is None:
            return f"The {plan['label']} plan supports unlimited AOIs per submission."
        if feature_count <= limit:
            return f"The {plan['label']} plan supports up to {limit} AOIs per submission."
    return "Upgrade your plan for higher limits."


def prepare_aois(features: list[Feature], buffer_m: float | None = None) -> list[AOI]:
    """Fan-out: prepare AOI for each feature."""
    aois = [prepare_aoi(f, buffer_m=buffer_m) for f in features]
    log_phase("ingestion", "prepare_aois", aoi_count=len(aois))
    return aois


def write_metadata(
    aoi: AOI,
    processing_id: str,
    timestamp: str,
    tenant_id: str,
    source_file: str,
    output_container: str,
    storage: BlobStorageClient,
    kml_bytes: bytes | None = None,
) -> dict[str, Any]:
    """Write AOI metadata JSON and archive KML."""
    project_name = PurePosixPath(source_file).stem
    ts = timestamp or datetime.now(UTC).isoformat()

    metadata_doc: dict[str, Any] = {
        "$schema": AOI_METADATA_SCHEMA,
        "schema_version": AOI_METADATA_SCHEMA_VERSION,
        "processing_id": processing_id,
        "timestamp": ts,
        "tenant_id": tenant_id,
        "feature": {
            "name": aoi.feature_name,
            "source_file": aoi.source_file,
            "feature_index": aoi.feature_index,
            "description": "",
        },
        "geometry": {
            "crs": aoi.crs,
            "source_geometry": aoi.geometry.to_geojson(),
            "bbox": aoi.bbox,
            "buffered_bbox": aoi.buffered_bbox,
            "centroid": aoi.centroid,
            "area_ha": aoi.area_ha,
            "buffer_m": aoi.buffer_m,
            "part_count": len(aoi.geometry.parts),
            "exterior_ring_vertex_count": sum(len(part.outer) for part in aoi.geometry.parts),
            "interior_ring_count": sum(len(part.inners) for part in aoi.geometry.parts),
            "area_warning": aoi.area_warning,
        },
        "extended_data": aoi.metadata,
        "analysis": {
            "source": "kml_satellite",
            "pipeline_version": __version__,
        },
    }

    safe_name = aoi.feature_name.replace(" ", "_").replace("/", "_")
    metadata_path = f"metadata/{project_name}/{ts}/{safe_name}.json"
    storage.upload_json(output_container, metadata_path, metadata_doc)

    kml_archive_path = f"kml/{project_name}/{ts}/{source_file}"
    if kml_bytes:
        storage.upload_bytes(
            output_container,
            kml_archive_path,
            kml_bytes,
            content_type="application/vnd.google-earth.kml+xml",
        )

    log_phase("ingestion", "write_metadata", metadata_path=metadata_path)
    return {
        "metadata": metadata_doc,
        "metadata_path": metadata_path,
        "kml_archive_path": kml_archive_path,
    }
