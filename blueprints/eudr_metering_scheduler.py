"""Compute-only scheduled recovery for durable EUDR Stripe metering intents."""

import logging

import azure.functions as func

logger = logging.getLogger(__name__)

bp = func.Blueprint()


@bp.timer_trigger(
    schedule="0 */15 * * * *",
    arg_name="timer",
    run_on_startup=False,
    use_monitor=True,
)
def eudr_metering_retry_scheduler(timer: func.TimerRequest) -> None:
    """Retry a bounded slice of durable metering intents every 15 minutes."""
    del timer
    from treesight.storage.cosmos import cosmos_available

    if not cosmos_available():
        logger.info("Cosmos not configured — EUDR metering retry skipped")
        return

    from treesight.billing.accounting import drain_pending_eudr_metering

    drain_pending_eudr_metering()
