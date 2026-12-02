"""Durable and idempotent processing of provider refund callbacks."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass

from payfund_app.modules.payments.application.errors import PersistenceConflict
from payfund_app.modules.payments.application.ports import (
    ProviderEventRepositoryPort,
    RefundProviderEvent,
    RefundRepositoryPort,
    RefundWebhookPort,
    UnitOfWorkPort,
    WebhookKind,
)
from payfund_app.modules.payments.application.processor_router import require_webhook
from payfund_app.modules.payments.application.refunds import _enqueue_refund_event
from payfund_app.modules.payments.domain import Money, Refund, RefundStatus
from payfund_app.modules.payments.domain.errors import InvalidStateTransition


@dataclass(frozen=True, slots=True)
class RefundWebhookOutcome:
    status: str
    event_key: str
    refund_id: str | None = None


class RefundWebhookUseCases:
    """Apply a signed refund callback exactly once and post its accounting effect."""

    def __init__(
        self,
        refunds: RefundRepositoryPort,
        intents,
        attempts,
        events: ProviderEventRepositoryPort,
        uow: UnitOfWorkPort,
        accounting=None,
        outbox=None,
    ) -> None:
        self.refunds = refunds
        self.intents = intents
        self.attempts = attempts
        self.events = events
        self.uow = uow
        self.accounting = accounting
        self.outbox = outbox

    def process(
        self,
        processor: RefundWebhookPort,
        raw_body: bytes,
        headers: Mapping[str, str],
        *,
        callback_url: str | None = None,
    ) -> RefundWebhookOutcome:
        require_webhook(processor, WebhookKind.REFUND)
        event: RefundProviderEvent = processor.parse_refund_webhook(
            raw_body, headers, callback_url=callback_url
        )
        return self.process_event(processor.name, raw_body, event)

    def process_event(
        self, processor_name: str, raw_body: bytes, event: RefundProviderEvent
    ) -> RefundWebhookOutcome:
        """Apply an already validated refund result through the inbox, exactly once.

        Used by provider callbacks and by refund reconciliation (ticket 023), so both paths
        share the same amount checks, state transitions, accounting and module event.
        """
        row, duplicate = self._inbox_row(processor_name, raw_body, event)
        if duplicate is not None:
            return duplicate
        if not event.provider_reference:
            return self._close(row, event, "ignored", "missing provider reference")

        refund_row = self.refunds.get_by_provider_reference(
            processor_name, event.provider_reference, for_update=True
        )
        if refund_row is None:
            return self._close(row, event, "ignored", "unknown provider reference")
        problem = _event_problem(event, refund_row)
        if problem is not None:
            return self._close(row, event, "failed", problem, refund_row.id)

        refund = _to_domain(refund_row)
        previous_status = refund.status
        try:
            self._apply_transition(refund, event.status)
        except (InvalidStateTransition, LookupError, ValueError) as exc:
            return self._close(row, event, "failed", str(exc)[:255], refund_row.id)

        refund.provider_status = event.provider_status
        self.refunds.save(refund)
        if event.status in _FINAL and previous_status != event.status:
            self._publish(refund, refund_row.client_id, event.status, processor_name)
        self.events.mark(row, status="processed", refund_id=refund_row.id)
        self.uow.commit()
        return RefundWebhookOutcome("processed", event.event_key, str(refund_row.id))

    def _inbox_row(self, processor_name: str, raw_body: bytes, event: RefundProviderEvent):
        """Store the event once in the provider inbox. Returns (row, duplicate outcome)."""
        row = self.events.get(processor_name, event.event_key)
        if row is not None and row.status in {"processed", "ignored"}:
            return row, RefundWebhookOutcome("duplicate", event.event_key, _row_refund_id(row))
        if row is not None:
            return row, None
        try:
            row = self.events.add(
                processor=processor_name,
                event_key=event.event_key,
                event_type=event.event_type,
                payload_hash=hashlib.sha256(raw_body).hexdigest(),
                payload=dict(event.sanitized_payload),
            )
            self.uow.commit()
        except PersistenceConflict:
            # A concurrent delivery stored the same event first: continue from its row.
            self.uow.rollback()
            row = self.events.get(processor_name, event.event_key)
            if row is None:
                raise
            if row.status in {"processed", "ignored"}:
                return row, RefundWebhookOutcome(
                    "duplicate", event.event_key, _row_refund_id(row)
                )
        return row, None

    def _close(self, row, event, status: str, message: str, refund_id=None) -> RefundWebhookOutcome:
        """Mark the inbox row as ignored/failed with a reason, and answer the same way."""
        self.events.mark(row, status=status, refund_id=refund_id, error_message=message)
        self.uow.commit()
        return RefundWebhookOutcome(
            status, event.event_key, str(refund_id) if refund_id is not None else None
        )

    def _apply_transition(self, refund: Refund, status: RefundStatus) -> None:
        """Move the refund to the provider's state; a success also posts the money effect."""
        if status == RefundStatus.PROCESSING:
            refund.transition_to(RefundStatus.PROCESSING)
        elif status == RefundStatus.FAILED:
            if refund.status == RefundStatus.SUCCEEDED:
                raise InvalidStateTransition("refund", refund.status, RefundStatus.FAILED)
            if self.intents.get(refund.payment_intent_id, for_update=True) is None:
                raise LookupError("refund payment intent is missing")
            refund.transition_to(RefundStatus.FAILED)
        elif status == RefundStatus.SUCCEEDED:
            if refund.status != RefundStatus.SUCCEEDED:
                self._apply_success(refund)
        else:
            raise InvalidStateTransition("refund", refund.status, status)

    def _apply_success(self, refund: Refund) -> None:
        intent = self.intents.get(refund.payment_intent_id, for_update=True)
        attempt = self.attempts.get(refund.payment_attempt_id, for_update=True)
        if intent is None or attempt is None:
            raise LookupError("refund payment records are missing")
        refund.transition_to(RefundStatus.SUCCEEDED)
        intent.apply_refund(refund.money.amount)
        self.intents.save(intent)
        if self.accounting is not None:
            self.accounting.record_refund(intent, attempt, refund)

    def _publish(self, refund: Refund, owner_client_id: str, status, processor_name: str) -> None:
        intent = self.intents.get(refund.payment_intent_id, for_update=True)
        if intent is not None:
            _enqueue_refund_event(
                self.outbox,
                owner_client_id=owner_client_id,
                intent=intent,
                refund=refund,
                status=str(status),
                processor=processor_name,
            )


_FINAL = {RefundStatus.SUCCEEDED, RefundStatus.FAILED}


def _event_problem(event: RefundProviderEvent, refund_row) -> str | None:
    """Why this provider result cannot be applied to this refund, if anything."""
    if event.amount is not None and event.amount != refund_row.amount:
        return "provider amount mismatch"
    if event.currency is not None and event.currency != refund_row.currency:
        return "provider currency mismatch"
    if event.status is None:
        return "missing refund status"
    return None


def _to_domain(row) -> Refund:
    return Refund(
        id=row.id,
        payment_intent_id=row.payment_intent_id,
        payment_attempt_id=row.payment_attempt_id,
        money=Money(row.amount, row.currency),
        idempotency_key=row.idempotency_key,
        request_fingerprint=row.request_fingerprint,
        reason=row.reason,
        status=RefundStatus(row.status),
        provider_reference=row.provider_reference,
        provider_status=row.provider_status,
        recover_from_payee=bool(row.recover_from_payee),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row_refund_id(row) -> str | None:
    return str(row.refund_id) if getattr(row, "refund_id", None) else None
