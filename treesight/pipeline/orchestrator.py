"""Durable Functions orchestrator — three-phase pipeline (§3).

This module defines the orchestration logic. The actual Azure Functions
bindings (triggers, activities) live in blueprints/pipeline.py.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from treesight.config import config_get_int
from treesight.constants import (
    DEFAULT_DOWNLOAD_BATCH_SIZE,
    DEFAULT_POLL_BATCH_SIZE,
    DEFAULT_POST_PROCESS_BATCH_SIZE,
    DTS_MESSAGE_LIMIT_BYTES,
    PAYLOAD_OFFLOAD_THRESHOLD_BYTES,
    PIPELINE_SUMMARY_DETAIL_FIELDS,
)
from treesight.log import log_phase
from treesight.models.outcomes import AoiSummary, PipelineSummary


def _group_per_aoi(
    acquisition: dict[str, Any],
    fulfilment: dict[str, Any],
) -> list[AoiSummary]:
    """Group imagery/download/post-process results by ``aoi_feature_name``."""
    from collections import defaultdict

    buckets: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "imagery_ready": 0,
            "imagery_failed": 0,
            "downloads_succeeded": 0,
            "downloads_failed": 0,
            "post_process_completed": 0,
            "post_process_failed": 0,
        }
    )

    for o in acquisition.get("imagery_outcomes", []):
        name = o.get("aoi_feature_name", "")
        if not name:
            continue
        if o.get("state") == "ready":
            buckets[name]["imagery_ready"] += 1
        else:
            buckets[name]["imagery_failed"] += 1

    for d in fulfilment.get("download_results", []):
        name = d.get("aoi_feature_name", "")
        if not name:
            continue
        if d.get("state") == "failed":
            buckets[name]["downloads_failed"] += 1
        else:
            buckets[name]["downloads_succeeded"] += 1

    for p in fulfilment.get("post_process_results", []):
        name = p.get("aoi_feature_name", "")
        if not name:
            continue
        if p.get("clip_error"):
            buckets[name]["post_process_failed"] += 1
        else:
            buckets[name]["post_process_completed"] += 1

    return [AoiSummary(feature_name=name, **counts) for name, counts in sorted(buckets.items())]


def build_pipeline_summary(
    instance_id: str,
    blob_name: str,
    blob_url: str,
    ingestion: dict[str, Any],
    acquisition: dict[str, Any],
    fulfilment: dict[str, Any],
) -> dict[str, Any]:
    """Aggregate phase results into a PipelineSummary."""
    summary = PipelineSummary(
        instance_id=instance_id,
        blob_name=blob_name,
        blob_url=blob_url,
        feature_count=ingestion.get("feature_count", 0),
        aoi_count=ingestion.get("aoi_count", 0),
        metadata_count=ingestion.get("metadata_count", 0),
        metadata_results=ingestion.get("metadata_results", []),
        imagery_ready=acquisition.get("ready_count", 0),
        imagery_failed=acquisition.get("failed_count", 0),
        imagery_outcomes=acquisition.get("imagery_outcomes", []),
        downloads_completed=fulfilment.get("downloads_completed", 0),
        downloads_succeeded=fulfilment.get("downloads_succeeded", 0),
        downloads_failed=fulfilment.get("downloads_failed", 0),
        download_results=fulfilment.get("download_results", []),
        post_process_completed=fulfilment.get("pp_completed", 0),
        post_process_clipped=fulfilment.get("pp_clipped", 0),
        post_process_reprojected=fulfilment.get("pp_reprojected", 0),
        post_process_failed=fulfilment.get("pp_failed", 0),
        post_process_results=fulfilment.get("post_process_results", []),
        per_aoi_summaries=_group_per_aoi(acquisition, fulfilment),
    )
    summary.compute_status(batch_succeeded=fulfilment.get("batch_succeeded", 0))

    log_phase(
        "pipeline",
        "summary",
        instance=instance_id,
        status=summary.status,
        features=summary.feature_count,
        ready=summary.imagery_ready,
        failed=summary.imagery_failed,
    )

    return summary.model_dump()


def _serialized_payload_size(payload: Any) -> int:
    return len(json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8"))


def _summary_detail_chunks(
    instance_id: str,
    field: str,
    items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    chunks: list[dict[str, Any]] = []
    current: list[dict[str, Any]] = []
    chunk_index = 0

    for item in items:
        candidate = [*current, item]
        activity_input = {
            "instance_id": instance_id,
            "field": field,
            "chunk_index": chunk_index,
            "items": candidate,
        }
        if _serialized_payload_size(activity_input) < PAYLOAD_OFFLOAD_THRESHOLD_BYTES:
            current = candidate
            continue
        if not current:
            raise ValueError(f"Pipeline summary detail item exceeds the {PAYLOAD_OFFLOAD_THRESHOLD_BYTES}-byte limit")
        chunks.append({**activity_input, "items": current})
        chunk_index += 1
        current = [item]
        single_item_input = {**activity_input, "chunk_index": chunk_index, "items": current}
        if _serialized_payload_size(single_item_input) >= PAYLOAD_OFFLOAD_THRESHOLD_BYTES:
            raise ValueError(f"Pipeline summary detail item exceeds the {PAYLOAD_OFFLOAD_THRESHOLD_BYTES}-byte limit")

    if current:
        chunks.append(
            {
                "instance_id": instance_id,
                "field": field,
                "chunk_index": chunk_index,
                "items": current,
            }
        )
    return chunks


def compact_pipeline_summary(summary: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Move detailed result arrays behind Blob claims before Durable output."""
    full_size = _serialized_payload_size(summary)
    if full_size < PAYLOAD_OFFLOAD_THRESHOLD_BYTES:
        return summary, []

    detail_fields = [field for field in PIPELINE_SUMMARY_DETAIL_FIELDS if summary.get(field)]
    if not detail_fields:
        if full_size >= DTS_MESSAGE_LIMIT_BYTES:
            raise ValueError(f"Pipeline summary output exceeds the {DTS_MESSAGE_LIMIT_BYTES}-byte DTS limit")
        return summary, []

    instance_id = summary.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("Pipeline summary detail claims require an instance ID")

    compact = {
        key: value for key, value in summary.items() if key not in PIPELINE_SUMMARY_DETAIL_FIELDS and key != "artifacts"
    }
    chunks = [chunk for field in detail_fields for chunk in _summary_detail_chunks(instance_id, field, summary[field])]
    compact["details_refs"] = []
    if _serialized_payload_size(compact) >= DTS_MESSAGE_LIMIT_BYTES:
        raise ValueError(f"Pipeline summary output exceeds the {DTS_MESSAGE_LIMIT_BYTES}-byte DTS limit")
    return compact, chunks


def get_batch_config(overrides: dict[str, Any]) -> dict[str, int]:
    """Extract batch configuration from orchestrator input."""
    return {
        "poll_batch_size": config_get_int(
            overrides,
            "poll_batch_size",
            DEFAULT_POLL_BATCH_SIZE,
        ),
        "download_batch_size": config_get_int(
            overrides,
            "download_batch_size",
            DEFAULT_DOWNLOAD_BATCH_SIZE,
        ),
        "post_process_batch_size": config_get_int(
            overrides,
            "post_process_batch_size",
            DEFAULT_POST_PROCESS_BATCH_SIZE,
        ),
    }


def derive_project_context(blob_name: str, started_at: datetime) -> dict[str, str]:
    """Derive project_name and timestamp from blob name."""
    return {
        "project_name": PurePosixPath(blob_name).stem,
        "timestamp": started_at.strftime("%Y%m%dT%H%M%SZ"),
    }
