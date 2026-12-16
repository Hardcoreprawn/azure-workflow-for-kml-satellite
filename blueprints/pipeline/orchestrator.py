"""Durable orchestrator: four-phase sequential pipeline with fan-out parallelism.

Uses claim checks to keep AOI geometry and oversized activity results out of
Durable messages. AOI references are bounded by the 500-feature input cap;
the maximum-count enrichment activity payloads stay below DTS's 1 MiB limit.

Each phase is a generator function that yields Durable Functions tasks
and returns a result dict.  Phase implementations live in sibling
``_phase_*`` modules (#1292); this module keeps the top-level coordinator
flow (``treesight_orchestrator``) and the progressive per-AOI dispatch.

NOTE: Do NOT add ``from __future__ import annotations`` to this module.
See blueprints/pipeline/__init__.py for details.
"""

import json
import logging
from collections.abc import Generator
from typing import Any, cast

import azure.durable_functions as df

from treesight.constants import (
    DEFAULT_OUTPUT_CONTAINER,
    DTS_MESSAGE_LIMIT_BYTES,
    PIPELINE_SUMMARY_DETAIL_FANOUT,
)
from treesight.pipeline.orchestrator import (
    build_pipeline_summary,
    compact_pipeline_summary,
    derive_project_context,
)

from . import worker_bp as bp
from ._aggregation import _aggregate_aoi_results, _validate_aoi_results
from ._phase_acquisition import _phase_acquisition
from ._phase_enrichment import _phase_enrichment, _safe_finalize_run, _safe_write_pipeline_stats

# _fulfil_batch/_fulfil_download/_fulfil_post_process aren't called directly in
# this module anymore, but aoi_orchestrator.py imports them from here — keep
# the re-export (declared in __all__ below so it isn't flagged as dead code).
from ._phase_fulfilment import (
    _fulfil_batch,
    _fulfil_download,
    _fulfil_post_process,
    _phase_fulfilment,
)
from ._phase_ingestion import _phase_ingestion

# Declares the fulfilment re-exports as intentional public API so static
# analysis (CodeQL, in addition to ruff's F401) doesn't flag them as unused.
__all__ = [
    "_fulfil_batch",
    "_fulfil_download",
    "_fulfil_post_process",
    "treesight_orchestrator",
]

logger = logging.getLogger(__name__)

# Type alias for phase generator functions.  Each yields Durable tasks
# to the orchestrator runtime and returns a result dict.
_PhaseGen = Generator[Any, Any, dict[str, Any]]


# ---------------------------------------------------------------------------
# Progressive delivery — sub-orchestrator fan-out (#585)
# ---------------------------------------------------------------------------


def _progressive_pipeline(
    context: df.DurableOrchestrationContext,
    inp: dict[str, Any],
    ctx: dict[str, str],
    ing: dict[str, Any],
    instance_id: str,
) -> _PhaseGen:
    """Fan out per-AOI sub-orchestrators for parallel acquisition + fulfilment.

    Each sub-orchestrator handles acquire → download → post-process for one
    AOI independently.  Returns a list of per-AOI result dicts.
    """
    aoi_refs: list[dict[str, str]] = ing["aoi_refs"]
    aoi_area_by_key: dict[str, float] = ing["aoi_area_by_key"]
    total = len(aoi_refs)

    context.set_custom_status(
        {
            "phase": "per_aoi_pipeline",
            "completed_aois": 0,
            "total_aois": total,
        }
    )

    sub_tasks = []
    for i, ref in enumerate(aoi_refs):
        task = context.call_sub_orchestrator(
            "aoi_pipeline",
            input_={
                "aoi_ref": ref,
                "aoi_area_ha": aoi_area_by_key.get(ref["key"], 0.0),
                "pipeline_input": inp,
                "project_context": ctx,
            },
            instance_id=f"{instance_id}:aoi-{i}",
        )
        sub_tasks.append(task)

    # Progressive: task_any loop updates status after each AOI completes
    pending = list(sub_tasks)
    all_results: list[dict[str, Any]] = []
    while pending:
        failed_child_instance_id = None
        try:
            winner = yield context.task_any(pending)
            child_index = sub_tasks.index(winner)
            failed_child_instance_id = f"{instance_id}:aoi-{child_index}"
            _validate_aoi_results([winner.result], [aoi_refs[child_index]])
        except Exception:
            context.set_custom_status(
                {
                    "phase": "failed",
                    "step": "aoi_pipeline",
                    "instance_id": instance_id,
                    "failed_child_instance_id": failed_child_instance_id,
                    "completed_aois": len(all_results),
                    "total_aois": total,
                    "recovery_action": "inspect_failure_then_resubmit",
                }
            )
            raise
        all_results.append(winner.result)
        pending.remove(winner)
        context.set_custom_status(
            {
                "phase": "per_aoi_pipeline",
                "completed_aois": len(all_results),
                "total_aois": total,
            }
        )

    return {"aoi_results": all_results}


def _dispatch_acq_ful(
    context: df.DurableOrchestrationContext,
    inp: dict[str, Any],
    ctx: dict[str, str],
    ing: dict[str, Any],
    instance_id: str,
) -> Generator[Any, Any, tuple[dict[str, Any], dict[str, Any]]]:
    """Route acquisition + fulfilment: sub-orchestrators for multi-AOI, direct for single."""
    if len(ing["aoi_refs"]) > 1:
        prog = yield from _progressive_pipeline(context, inp, ctx, ing, instance_id)
        return _aggregate_aoi_results(prog["aoi_results"], expected_refs=ing["aoi_refs"])
    acq = yield from _phase_acquisition(context, inp, ing["aoi_refs"], ing["aoi_area_by_key"])
    ful = yield from _phase_fulfilment(context, inp, ctx, acq)
    return acq["acquisition"], ful["fulfilment"]


# ---------------------------------------------------------------------------
# Coordinator
# ---------------------------------------------------------------------------


def _apply_enrichment_to_summary(summary: dict[str, Any], enrichment: dict[str, Any]) -> None:
    """Copy enrichment outputs into the pipeline summary."""
    if enrichment.get("manifest_path"):
        summary["enrichment_manifest"] = enrichment["manifest_path"]
        summary["enrichment_duration"] = enrichment.get("enrichment_duration_seconds")
    for k in ("resource_usage", "estimated_cost_pence"):
        if enrichment.get(k) is not None:
            summary[k] = enrichment[k]


def _store_summary_details(
    context: df.DurableOrchestrationContext,
    summary: dict[str, Any],
    instance_id: str,
    output_container: str,
    project_context: dict[str, str],
) -> _PhaseGen:
    summary_prefix = (
        f"metadata/{project_context['project_name']}/{project_context['timestamp']}/summary_details/{instance_id}"
    )
    bounded, chunks = compact_pipeline_summary(
        summary,
        output_container=output_container,
        summary_prefix=summary_prefix,
    )
    refs: list[dict[str, Any]] = []
    for offset in range(0, len(chunks), PIPELINE_SUMMARY_DETAIL_FANOUT):
        batch = chunks[offset : offset + PIPELINE_SUMMARY_DETAIL_FANOUT]
        tasks = [context.call_activity("store_pipeline_summary_detail", chunk) for chunk in batch]
        refs.extend((yield context.task_all(tasks)))

    if refs:
        bounded = {**bounded, "details_refs": refs}
    encoded = json.dumps(bounded, default=str, separators=(",", ":")).encode("utf-8")
    if len(encoded) >= DTS_MESSAGE_LIMIT_BYTES:
        raise ValueError(f"Pipeline summary output exceeds the {DTS_MESSAGE_LIMIT_BYTES}-byte DTS limit")
    return bounded


@bp.orchestration_trigger(context_name="context")
def treesight_orchestrator(context: df.DurableOrchestrationContext):  # type: ignore[return-type]
    """Orchestrator with per-AOI progressive delivery (#585).

    Single AOI: Ingestion → Acquisition → Fulfilment → Enrichment.
    Multi-AOI:  Ingestion → Per-AOI sub-orchestrators → Enrichment.
    """
    inp = cast("dict[str, Any]", context.get_input() or {})
    instance_id = context.instance_id
    ctx = derive_project_context(inp.get("blob_name", ""), context.current_utc_datetime)
    user_id, tier = inp.get("user_id", ""), inp.get("tier", "")
    output_container = inp.get("output_container", DEFAULT_OUTPUT_CONTAINER)
    started_at = context.current_utc_datetime.isoformat()
    try:
        ing = yield from _phase_ingestion(context, inp, instance_id, ctx)
        acq_s, ful_s = yield from _dispatch_acq_ful(context, inp, ctx, ing, instance_id)
        enrichment = yield from _phase_enrichment(
            context,
            inp,
            ctx,
            ing["aoi_refs"],
            output_container,
        )
        summary = build_pipeline_summary(
            instance_id=instance_id,
            blob_name=inp.get("blob_name", ""),
            blob_url=inp.get("blob_url", ""),
            ingestion=ing["ingestion"],
            acquisition=acq_s,
            fulfilment=ful_s,
        )
        _apply_enrichment_to_summary(summary, enrichment)
        summary = yield from _store_summary_details(context, summary, instance_id, output_container, ctx)
        context.set_custom_status({"phase": "completed", "step": "done"})
        if user_id and tier != "demo" and inp.get("org_id"):
            yield from _safe_finalize_run(context, inp["org_id"], instance_id, "completed")
        yield from _safe_write_pipeline_stats(context, inp, ing, acq_s, ful_s, enrichment, instance_id, started_at)
        return summary
    except Exception:
        if user_id and tier != "demo" and inp.get("org_id"):
            yield from _safe_finalize_run(context, inp["org_id"], instance_id, "failed")
        raise
