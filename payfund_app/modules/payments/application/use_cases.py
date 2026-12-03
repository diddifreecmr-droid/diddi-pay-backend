"""Provider-neutral PaymentIntent orchestration."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

from payfund_app.modules.payments.application.errors import (
    IdempotencyConflict,
    PaymentNotFound,
    PaymentOperationConflict,
    PaymentVerificationFailed,
    PersistenceConflict,
    ProcessorCallUncertain,
    ProcessorRequestRejected,
)
from payfund_app.modules.payments.application.fingerprints import request_fingerprint
from payfund_app.modules.payments.application.ports import (
    PaymentOutboxRepositoryPort,
    InitializePaymentRequest,
    PaymentAttemptRepositoryPort,
    PaymentDirection,
    PaymentIntentRepositoryPort,
    ProviderResult,
    UnitOfWorkPort,
)
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.success import record_payment_outcome
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
)


@dataclass(frozen=True, slots=True)
class CreatePaymentIntentCommand:
    client_id: str
    business_reference: str
    amount: int
    currency: str
    idempotency_key: str
    processor: str | None = None
    payer_user_id: uuid.UUID | None = None
    payee_user_id: uuid.UUID | None = None
    channel: str | None = None
    network: str | None = None
    customer_email: str | None = None
    customer_phone: str | None = None
    callback_url: str | None = None
    description: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        return request_fingerprint(
            {
                "client_id": self.client_id,
                "business_reference": self.business_reference,
                "processor": self.processor,
                "amount": self.amount,
                "currency": self.currency.upper(),
                "payer_user_id": self.payer_user_id,
                "payee_user_id": self.payee_user_id,
                "channel": self.channel,
                "network": self.network,
                "callback_url": self.callback_url,
                "description": self.description,
                "metadata": self.metadata,
            }
        )


@dataclass(frozen=True, slots=True)
class PaymentView:
    intent: PaymentIntent
    attempts: tuple[PaymentAttempt, ...]
    created: bool = False


class PaymentUseCases:
    def __init__(
        self,
        intents: PaymentIntentRepositoryPort,
        attempts: PaymentAttemptRepositoryPort,
        processors: ProcessorRegistry,
        uow: UnitOfWorkPort,
        default_processor: str | None = None,
        outbox: PaymentOutboxRepositoryPort | None = None,
    ) -> None:
        self.intents = intents
        self.attempts = attempts
        self.processors = processors
        self.uow = uow
        # Needed by cancel() to tell the module (payment.cancelled), ticket 226.
        self.outbox = outbox
        # Which processor NEW intents prefer (typically PAYMENT_PROCESSOR_MODE). Distinct from
        # what the registry has *registered* — the registry may hold several processors at once
        # so that reconciliation can still resolve an attempt's own processor after this setting
        # changes; this value only steers the choice for intents created from now on.
        self.default_processor = default_processor

    def create(self, command: CreatePaymentIntentCommand) -> PaymentView:
        fingerprint = command.fingerprint()
        existing = self.intents.get_by_idempotency(command.client_id, command.idempotency_key)
        if existing:
            return self._idempotent_view(existing, fingerprint)

        # The configured mode is the policy default. A request-level processor is the only
        # override. Network is a capability constraint, never an implicit processor switch.
        preferred_processor = command.processor or self.default_processor
        processor = self.processors.select(
            currency=command.currency,
            direction=PaymentDirection.COLLECTION,
            channel=command.channel,
            network=command.network,
            preferred_processor=preferred_processor,
        )
        intent = PaymentIntent(
            client_id=command.client_id,
            business_reference=command.business_reference,
            payer_user_id=command.payer_user_id,
            payee_user_id=command.payee_user_id,
            money=Money(command.amount, command.currency),
            idempotency_key=command.idempotency_key,
            request_fingerprint=fingerprint,
            description=command.description,
            metadata=command.metadata,
        )
        attempt = PaymentAttempt(
            payment_intent_id=intent.id,
            processor=processor.name,
            channel=command.channel,
            network=command.network,
            money=intent.money,
            attempt_number=1,
        )
        try:
            self.intents.add(intent)
            self.attempts.add(attempt)
            # The intent and pending attempt survive a process crash before the network call.
            self.uow.commit()
        except PersistenceConflict:
            existing = self.intents.get_by_idempotency(command.client_id, command.idempotency_key)
            if existing is None:
                raise
            return self._idempotent_view(existing, fingerprint)

        result = self._initialize(processor, command, intent, attempt)
        self._apply_provider_result(intent, attempt, result)
        self.intents.save(intent)
        self.attempts.save(attempt)
        self.uow.commit()
        return PaymentView(intent, (attempt,), created=True)

    def get(self, client_id: str, intent_id: uuid.UUID) -> PaymentView:
        intent = self.intents.get(intent_id)
        if intent is None or intent.client_id != client_id:
            raise PaymentNotFound()
        return PaymentView(intent, tuple(self.attempts.list_for_intent(intent.id)))

    def verify(
        self,
        intent_id: uuid.UUID,
        *,
        allowed_owner_client_ids: Collection[str],
        expected_amount: int,
        expected_currency: str,
        expected_business_reference: str,
    ) -> PaymentView:
        """Verify one owned PaymentIntent without granting collection access.

        The owner allowlist is supplied by the S2S boundary. An intent outside that
        allowlist is deliberately indistinguishable from an unknown intent.
        """
        intent = self.intents.get(intent_id)
        if intent is None or intent.client_id not in set(allowed_owner_client_ids):
            raise PaymentNotFound()
        if intent.status != PaymentIntentStatus.SUCCEEDED:
            raise PaymentVerificationFailed("status_not_succeeded")
        if intent.money.currency != expected_currency.upper():
            raise PaymentVerificationFailed("currency_mismatch")
        if intent.money.amount != expected_amount:
            raise PaymentVerificationFailed("amount_mismatch")
        if intent.business_reference != expected_business_reference:
            raise PaymentVerificationFailed("business_reference_mismatch")
        return PaymentView(intent, tuple(self.attempts.list_for_intent(intent.id)))

    def verify_coverage(
        self,
        intent_id: uuid.UUID,
        *,
        allowed_owner_client_ids: Collection[str],
        required_amount: int,
        expected_currency: str,
        expected_business_reference: str,
    ) -> PaymentView:
        """Verify that a succeeded PaymentIntent covers a required amount.

        This is intentionally read-only. It does not create a payment, capture
        funds, or mutate the PaymentIntent. The strict ``verify`` method above
        remains available for consumers that require exact amount equality.
        """
        intent = self.intents.get(intent_id)
        if intent is None or intent.client_id not in set(allowed_owner_client_ids):
            raise PaymentNotFound()
        if intent.status != PaymentIntentStatus.SUCCEEDED:
            raise PaymentVerificationFailed("status_not_succeeded")
        if intent.money.currency != expected_currency.upper():
            raise PaymentVerificationFailed("currency_mismatch")
        if intent.money.amount < required_amount:
            raise PaymentVerificationFailed("payment_amount_insufficient")
        if intent.business_reference != expected_business_reference:
            raise PaymentVerificationFailed("business_reference_mismatch")
        return PaymentView(intent, tuple(self.attempts.list_for_intent(intent.id)))

    def list(self, client_id: str, *, limit: int = 50) -> list[PaymentView]:
        return [
            PaymentView(intent, tuple(self.attempts.list_for_intent(intent.id)))
            for intent in self.intents.list_for_client(client_id, limit=limit)
        ]

    def cancel(self, client_id: str, intent_id: uuid.UUID) -> PaymentView:
        """Cancel an unpaid payment, including one whose payment page is open (ticket 226).

        Only while the customer has not acted yet: intent requires_action (or processing with
        an attempt still waiting) and latest attempt pending / requires_action. If the customer
        still pays on the provider page, the provider-confirmed success reopens the intent
        (cancelled -> succeeded) through the normal webhook / reconciliation path.
        """
        if self.outbox is None:
            raise RuntimeError("PaymentUseCases.cancel needs an outbox to notify the module")
        view = self.get(client_id, intent_id)
        attempt = view.attempts[-1] if view.attempts else None
        if (
            intent_id != view.intent.id
            or attempt is None
            or attempt.status not in {AttemptStatus.PENDING, AttemptStatus.REQUIRES_ACTION}
            or view.intent.status
            not in {PaymentIntentStatus.REQUIRES_ACTION, PaymentIntentStatus.PROCESSING}
        ):
            raise PaymentOperationConflict(
                "only an unpaid payment still waiting for the customer can be cancelled"
            )
        previous_status = view.intent.status
        attempt.transition_to(AttemptStatus.CANCELLED)
        view.intent.transition_to(PaymentIntentStatus.CANCELLED)
        self.attempts.save(attempt)
        self.intents.save(view.intent)
        record_payment_outcome(
            view.intent,
            attempt,
            previous_status=previous_status,
            event_key=f"cancel:{attempt.id}",
            outbox=self.outbox,
        )
        self.uow.commit()
        return PaymentView(view.intent, view.attempts)

    def _idempotent_view(self, intent: PaymentIntent, fingerprint: str) -> PaymentView:
        if intent.request_fingerprint != fingerprint:
            raise IdempotencyConflict()
        return PaymentView(intent, tuple(self.attempts.list_for_intent(intent.id)))

    def _initialize(self, processor, command, intent, attempt) -> ProviderResult:
        try:
            return processor.initialize_payment(
                InitializePaymentRequest(
                    payment_intent_id=intent.id,
                    attempt_id=attempt.id,
                    business_reference=intent.business_reference,
                    money=intent.money,
                    idempotency_key=command.idempotency_key,
                    channel=command.channel,
                    network=command.network,
                    customer_email=command.customer_email,
                    customer_phone=command.customer_phone,
                    callback_url=command.callback_url,
                    metadata=command.metadata,
                )
            )
        except ProcessorRequestRejected as exc:
            return ProviderResult(
                provider_reference=f"rejected-{attempt.id}",
                status=AttemptStatus.FAILED,
                provider_status="rejected_before_call",
                failure_code="PROCESSOR_REQUEST_REJECTED",
                failure_message=str(exc)[:255],
            )
        except ProcessorCallUncertain as exc:
            return ProviderResult(
                provider_reference=exc.provider_reference,
                status=AttemptStatus.UNKNOWN,
                provider_status="network_error",
                failure_code="PROCESSOR_UNCERTAIN",
                failure_message=str(exc)[:255],
            )
        except Exception as exc:  # noqa: BLE001 - unknown provider outcome must be reconciled
            # The processor may have accepted the request before the connection failed.
            return ProviderResult(
                provider_reference=f"unknown-{attempt.id}",
                status=AttemptStatus.UNKNOWN,
                provider_status="network_error",
                failure_code="PROCESSOR_UNCERTAIN",
                failure_message=str(exc)[:255],
            )

    @staticmethod
    def _apply_provider_result(
        intent: PaymentIntent, attempt: PaymentAttempt, result: ProviderResult
    ) -> None:
        attempt.provider_reference = result.provider_reference
        attempt.provider_status = result.provider_status
        attempt.next_action = result.next_action
        attempt.failure_code = result.failure_code
        attempt.failure_message = result.failure_message
        attempt.provider_metadata.update(result.provider_metadata)
        attempt.transition_to(result.status)
        targets = {
            AttemptStatus.REQUIRES_ACTION: PaymentIntentStatus.REQUIRES_ACTION,
            AttemptStatus.SUCCEEDED: PaymentIntentStatus.SUCCEEDED,
            AttemptStatus.FAILED: PaymentIntentStatus.FAILED,
            AttemptStatus.CANCELLED: PaymentIntentStatus.CANCELLED,
        }
        target = targets.get(result.status)
        if target is not None:
            intent.transition_to(target)
