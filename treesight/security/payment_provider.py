"""Payment provider abstraction — pluggable billing backend.

The billing ledger records runs internally.  When a billable event occurs
(overage completion, refund), it delegates to a ``PaymentProvider``.
Stripe is one implementation; others can be swapped in without touching
the ledger.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

EudrMeteringStatus = Literal["reported", "not_applicable", "retryable_failure", "permanent_failure"]


@dataclass(frozen=True)
class EudrMeteringResult:
    """Explicit outcome for an EUDR usage-record attempt."""

    status: EudrMeteringStatus
    record_id: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"reported", "not_applicable", "retryable_failure", "permanent_failure"}:
            raise ValueError(f"unsupported EUDR metering status: {self.status!r}")
        if self.status == "reported" and not (isinstance(self.record_id, str) and self.record_id.strip()):
            raise ValueError("reported EUDR metering result requires a nonempty record_id")


@runtime_checkable
class EudrMeteringProvider(Protocol):
    """Required-result interface for org-owned EUDR metered billing."""

    def report_eudr_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        event_timestamp: str,
    ) -> EudrMeteringResult: ...


@runtime_checkable
class PaymentProvider(Protocol):
    """Minimal interface for a payment/billing backend."""

    def report_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> str | None:
        """Report metered usage (e.g. overage runs).

        Parameters
        ----------
        subscription_item_id:
            Stripe subscription *item* ID (``si_...``), not the subscription
            ID (``sub_...``).

        Returns an external record ID (e.g. Stripe UsageRecord ID) or None.
        """
        return None

    def credit_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        reason: str = "",
    ) -> str | None:
        """Credit/refund metered usage (e.g. failed overage run).

        Sends a negative usage record to reverse a previous charge.

        Returns an external record ID or None.
        """
        return None


class NullProvider:
    """No-op provider for free tiers, tests, and when billing is unconfigured."""

    def report_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> str | None:
        logger.debug(
            "NullProvider.report_usage user=%s qty=%d key=%s",
            user_id,
            quantity,
            idempotency_key,
        )
        return None

    def credit_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        reason: str = "",
    ) -> str | None:
        logger.debug(
            "NullProvider.credit_usage user=%s qty=%d key=%s reason=%s",
            user_id,
            quantity,
            idempotency_key,
            reason,
        )
        return None

    def report_eudr_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        event_timestamp: str,
    ) -> EudrMeteringResult:
        del user_id, subscription_item_id, quantity, idempotency_key, event_timestamp
        return EudrMeteringResult(status="retryable_failure", reason="provider_unconfigured")


class StripeProvider:
    """Stripe metered billing provider.

    Reports overage usage via Stripe Usage Records on metered subscription
    items.  Credits are reported as negative usage records.
    """

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def _get_stripe(self) -> Any:
        import stripe

        stripe.api_key = self._api_key
        return stripe

    def report_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        metadata: dict[str, str] | None = None,
    ) -> str | None:
        stripe = self._get_stripe()
        try:
            record = stripe.SubscriptionItem.create_usage_record(
                subscription_item_id,
                quantity=quantity,
                action="increment",
                idempotency_key=idempotency_key,
            )
            logger.info(
                "Stripe usage reported user=%s qty=%d record=%s",
                user_id,
                quantity,
                record.id,
            )
            return record.id
        except Exception:
            logger.exception(
                "Stripe usage report failed user=%s qty=%d",
                user_id,
                quantity,
            )
            return None

    def report_eudr_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        event_timestamp: str,
    ) -> EudrMeteringResult:
        from stripe import AuthenticationError, InvalidRequestError
        from stripe import PermissionError as StripePermissionError

        stripe = self._get_stripe()
        if not hasattr(stripe.SubscriptionItem, "create_usage_record"):
            reason = "stripe_usage_record_api_unavailable"
            logger.error("Stripe EUDR usage API unavailable org=%s", user_id)
            return EudrMeteringResult(status="permanent_failure", reason=reason)

        try:
            timestamp = int(datetime.fromisoformat(event_timestamp).timestamp())
            record = stripe.SubscriptionItem.create_usage_record(
                subscription_item_id,
                quantity=quantity,
                action="increment",
                timestamp=timestamp,
                idempotency_key=idempotency_key,
            )
            record_id = getattr(record, "id", None)
            if not isinstance(record_id, str) or not record_id.strip():
                return EudrMeteringResult(
                    status="permanent_failure",
                    reason="Stripe usage response did not contain a record ID",
                )
            logger.info("Stripe EUDR usage reported org=%s qty=%d record=%s", user_id, quantity, record_id)
            return EudrMeteringResult(status="reported", record_id=record_id)
        except Exception as exc:
            if isinstance(exc, AuthenticationError):
                logger.error("Stripe EUDR usage rejected org=%s error_type=%s", user_id, type(exc).__name__)
                return EudrMeteringResult(status="permanent_failure", reason="stripe_authentication_failed")
            if isinstance(exc, InvalidRequestError):
                logger.error("Stripe EUDR usage rejected org=%s error_type=%s", user_id, type(exc).__name__)
                return EudrMeteringResult(status="permanent_failure", reason="stripe_invalid_request")
            if isinstance(exc, StripePermissionError):
                logger.error("Stripe EUDR usage rejected org=%s error_type=%s", user_id, type(exc).__name__)
                return EudrMeteringResult(status="permanent_failure", reason="stripe_permission_failed")
            logger.error("Stripe EUDR usage unavailable org=%s error_type=%s", user_id, type(exc).__name__)
            return EudrMeteringResult(status="retryable_failure", reason="stripe_transient_failure")

    def credit_usage(
        self,
        *,
        user_id: str,
        subscription_item_id: str,
        quantity: int,
        idempotency_key: str,
        reason: str = "",
    ) -> str | None:
        stripe = self._get_stripe()
        try:
            record = stripe.SubscriptionItem.create_usage_record(
                subscription_item_id,
                quantity=-abs(quantity),
                action="increment",
                idempotency_key=idempotency_key,
            )
            logger.info(
                "Stripe credit reported user=%s qty=%d reason=%s record=%s",
                user_id,
                quantity,
                reason,
                record.id,
            )
            return record.id
        except Exception:
            logger.exception(
                "Stripe credit failed user=%s qty=%d reason=%s",
                user_id,
                quantity,
                reason,
            )
            return None


_provider: PaymentProvider | None = None


def get_payment_provider() -> PaymentProvider:
    """Return the configured payment provider (singleton)."""
    global _provider
    if _provider is not None:
        return _provider

    from treesight.config import STRIPE_API_KEY

    if STRIPE_API_KEY:
        _provider = StripeProvider(STRIPE_API_KEY)
        logger.info("Payment provider: Stripe")
    else:
        _provider = NullProvider()
        logger.info("Payment provider: Null (no STRIPE_API_KEY)")
    return _provider


def set_payment_provider(provider: PaymentProvider | None) -> None:
    """Override the cached payment provider.

    Pass ``None`` to reset the singleton so the next
    ``get_payment_provider()`` call reloads from configuration.
    """
    global _provider
    _provider = provider
