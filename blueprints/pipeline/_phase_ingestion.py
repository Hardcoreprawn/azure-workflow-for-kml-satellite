"""Orchestrator phase 1 — ingestion: parse KML, fan-out AOI prep, claim-check store.

Extracted from orchestrator.py (#1292). No behavior change from the extraction.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
See blueprints/pipeline/__init__.py for details.
"""

from collections.abc import Generator
from typing import Any

import azure.durable_functions as df

from treesight.constants import (
    DEFAULT_INPUT_CONTAINER,
    DEFAULT_OUTPUT_CONTAINER,
    KML_DOCTYPE_REJECTION_CODE,
)
from treesight.pipeline.contracts import (
    ensure_list_of_dicts,
    ensure_nonempty_str_field,
    ensure_parse_kml_output,
)

_PhaseGen = Generator[Any, Any, dict[str, Any]]
_KML_DOCTYPE_USER_MESSAGE = (
    "We couldn't process this KML because it contains a DOCTYPE/DTD declaration, "
    "which isn't supported. Re-export it without a DTD or custom XML entities, then try again."
)


def _phase_ingestion(
    context: df.DurableOrchestrationContext,
    inp: dict[str, Any],
    instance_id: str,
    ctx: dict[str, str],
) -> _PhaseGen:
    """Parse KML, fan-out AOI preparation, store claims, write metadata."""
    blob_name = inp.get("blob_name", "")

    context.set_custom_status({"phase": "ingestion", "step": "parsing_kml"})
    parse_result = yield context.call_activity("parse_kml", inp)
    if (
        isinstance(parse_result, dict)
        and parse_result.get("status") == "rejected"
        and parse_result.get("failure_code") == KML_DOCTYPE_REJECTION_CODE
    ):
        context.set_custom_status(
            {
                "phase": "ingestion",
                "step": "input_rejected",
                "failure_code": KML_DOCTYPE_REJECTION_CODE,
                "user_message": _KML_DOCTYPE_USER_MESSAGE,
            }
        )
        raise ValueError(f"KML input rejected: {KML_DOCTYPE_REJECTION_CODE}")

    features = ensure_parse_kml_output(parse_result)

    feature_count = len(features) if isinstance(features, list) else features["count"]
    offloaded = not isinstance(features, list)

    # Gate: enforce tier's aoi_limit before expensive fan-out
    from treesight.pipeline.ingestion import enforce_aoi_limit

    enforce_aoi_limit(feature_count=feature_count, tier=inp.get("tier"))

    # Fan-out: prepare AOIs
    context.set_custom_status({"phase": "ingestion", "step": "preparing_aois", "features": feature_count})
    feature_inputs = (
        [{"feature": feature} for feature in features]
        if isinstance(features, list)
        else [{"feature_ref": ref} for ref in features["feature_refs"]]
    )
    aoi_tasks = [
        context.call_activity(
            "prepare_aoi",
            {
                **feature_input,
                "buffer_m": inp.get("buffer_m"),
                "instance_id": instance_id,
                "aoi_index": index,
            },
        )
        for index, feature_input in enumerate(feature_inputs)
    ]
    aoi_refs = ensure_list_of_dicts(
        (yield context.task_all(aoi_tasks)),
        name="prepare_aoi",
        required_item_keys=("ref", "key", "area_ha", "centroid"),
    )
    for index, ref in enumerate(aoi_refs):
        ensure_nonempty_str_field(ref["ref"], name="prepare_aoi", field="ref", index=index)
        ensure_nonempty_str_field(ref["key"], name="prepare_aoi", field="key", index=index)

    # Extract area_ha per AOI for batch routing (before claim-check offload)
    aoi_area_by_key: dict[str, float] = {a["key"]: a.get("area_ha", 0.0) for a in aoi_refs}

    # Extract centroids for pipeline telemetry spread calculation (#400).
    # [0.0, 0.0] is treesight.geo.centroid's placeholder for a missing/empty
    # polygon (see blueprints/monitoring.py's identical check) -- including it
    # would wildly inflate max_spread_km with a fake distance to Null Island.
    aoi_centroids: list[list[float]] = [
        a["centroid"]
        for a in aoi_refs
        if a.get("centroid") and len(a["centroid"]) == 2 and a["centroid"] != [0.0, 0.0]
    ]

    # Fan-out: write metadata (activities retrieve AOI from claim check)
    meta_tasks = [
        context.call_activity(
            "write_metadata",
            {
                "aoi_ref": ref["ref"],
                "processing_id": instance_id,
                "timestamp": ctx["timestamp"],
                "tenant_id": inp.get("tenant_id", ""),
                "source_file": blob_name,
                "output_container": inp.get("output_container", DEFAULT_OUTPUT_CONTAINER),
                "input_container": inp.get("container_name", DEFAULT_INPUT_CONTAINER),
            },
        )
        for ref in aoi_refs
    ]
    metadata_results = ensure_list_of_dicts(
        (yield context.task_all(meta_tasks)),
        name="write_metadata",
    )

    return {
        "ingestion": {
            "feature_count": feature_count,
            "offloaded": offloaded,
            "aoi_refs": aoi_refs,
            "aoi_count": len(aoi_refs),
            "metadata_results": metadata_results,
            "metadata_count": len(metadata_results),
        },
        "aoi_refs": aoi_refs,
        "aoi_area_by_key": aoi_area_by_key,
        "aoi_centroids": aoi_centroids,
    }
