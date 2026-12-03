"""Ticket 022: an unpaid Paystack page is not failed early, and a late payment is never lost."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.ports import ProviderEvent, ProviderResult
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.reconciliation import PaymentReconciliationUseCases
from payfund_app.modules.payments.application.webhooks import PaymentWebhookUseCases
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
)
from payfund_app.modules.payments.infra.models import FinancialJournalRecord, PaymentOutboxRecord
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    ProviderEventRepository,
)
from payfund_app.modules.payments.infra.sandbox_processor import SandboxPaymentProcessor
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork


def _page_payment(session, *, minutes_ago):
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    intent = PaymentIntent(
        client_id="diddigo",
        business_reference=f"ride:{uuid.uuid4()}",
        money=Money(1_000),
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="a" * 64,
        status=PaymentIntentStatus.REQUIRES_ACTION,
    )
    attempt = PaymentAttempt(
        payment_intent_id=intent.id,
        processor="paystack",
        money=intent.money,
        attempt_number=1,
        status=AttemptStatus.REQUIRES_ACTION,
        provider_reference=f"dpi_{uuid.uuid4().hex}",
        created_at=created,
        updated_at=created,
    )
    PaymentIntentRepository(session).add(intent)
    PaymentAttemptRepository(session).add(attempt)
    session.commit()
    return intent, attempt


class _Paystack(SandboxPaymentProcessor):
    name = "paystack"

    def __init__(self, status, provider_status):
        super().__init__()
        self.status, self.provider_status, self.calls = status, provider_status, 0

    def verify_payment(self, provider_reference):
        self.calls += 1
        return ProviderResult(
            provider_reference, self.status, self.provider_status, amount=1_000, currency="XOF"
        )


def _reconcile(session, processor):
    registry = ProcessorRegistry()
    registry.register(processor)
    return PaymentReconciliationUseCases(
        PaymentIntentRepository(session),
        PaymentAttemptRepository(session),
        ProviderEventRepository(session),
        registry,
        SqlAlchemyUnitOfWork(session),
        PaymentOutboxRepository(session),
        PaymentAccountingService(FinancialLedgerRepository(session)),
    )


def _status(session, intent):
    session.expire_all()
    return PaymentIntentRepository(session).get(intent.id).status


def _events(session):
    rows = session.scalars(select(PaymentOutboxRecord).order_by(PaymentOutboxRecord.created_at))
    return [(row.event_type, row.payload) for row in rows]


def test_abandoned_page_inside_its_life_stays_waiting(session):
    intent, _ = _page_payment(session, minutes_ago=6)

    _reconcile(session, _Paystack(AttemptStatus.REQUIRES_ACTION, "abandoned")).run(
        minimum_age_seconds=0
    )

    assert _status(session, intent) == PaymentIntentStatus.REQUIRES_ACTION
    assert _events(session) == []


def test_unpaid_page_after_its_life_fails_as_expired(session):
    intent, _ = _page_payment(session, minutes_ago=61)

    _reconcile(session, _Paystack(AttemptStatus.REQUIRES_ACTION, "abandoned")).run(
        minimum_age_seconds=0
    )

    assert _status(session, intent) == PaymentIntentStatus.FAILED
    [(event_type, payload)] = _events(session)
    assert event_type == "payment.failed"
    assert payload["failure_code"] == "PAYMENT_PAGE_EXPIRED"
    assert payload["failure_reason"] == "expired"


def test_payment_after_the_page_was_given_up_is_recorded(session):
    intent, attempt = _page_payment(session, minutes_ago=61)
    _reconcile(session, _Paystack(AttemptStatus.REQUIRES_ACTION, "abandoned")).run(
        minimum_age_seconds=0
    )
    assert _status(session, intent) == PaymentIntentStatus.FAILED

    # charge.success webhook arrives late
    outcome = PaymentWebhookUseCases(
        PaymentIntentRepository(session),
        PaymentAttemptRepository(session),
        ProviderEventRepository(session),
        SqlAlchemyUnitOfWork(session),
        PaymentOutboxRepository(session),
        PaymentAccountingService(FinancialLedgerRepository(session)),
    ).process_event(
        _Paystack(AttemptStatus.SUCCEEDED, "success"),
        b"{}",
        ProviderEvent(
            event_key=f"charge.success:{attempt.provider_reference}",
            event_type="charge.success",
            provider_reference=attempt.provider_reference,
            status=AttemptStatus.SUCCEEDED,
            amount=1_000,
            currency="XOF",
            sanitized_payload={"status": "success"},
        ),
    )

    assert outcome.status == "processed"
    assert _status(session, intent) == PaymentIntentStatus.SUCCEEDED
    assert [event_type for event_type, _ in _events(session)] == [
        "payment.failed",
        "payment.succeeded",
    ]
    assert session.scalar(select(FinancialJournalRecord)) is not None


def test_reconciliation_finds_a_late_payment_on_a_failed_intent(session):
    intent, _ = _page_payment(session, minutes_ago=61)
    _reconcile(session, _Paystack(AttemptStatus.REQUIRES_ACTION, "abandoned")).run(
        minimum_age_seconds=0
    )

    _reconcile(session, _Paystack(AttemptStatus.SUCCEEDED, "success")).run(minimum_age_seconds=0)

    assert _status(session, intent) == PaymentIntentStatus.SUCCEEDED


def test_failed_payment_still_unpaid_is_rechecked_silently(session):
    intent, _ = _page_payment(session, minutes_ago=61)
    _reconcile(session, _Paystack(AttemptStatus.REQUIRES_ACTION, "abandoned")).run(
        minimum_age_seconds=0
    )
    still_unpaid = _Paystack(AttemptStatus.FAILED, "failed")
    use_cases = _reconcile(session, still_unpaid)

    use_cases.run(minimum_age_seconds=0)
    use_cases.run(minimum_age_seconds=300)

    assert still_unpaid.calls == 1
    assert _status(session, intent) == PaymentIntentStatus.FAILED
    assert [event_type for event_type, _ in _events(session)] == ["payment.failed"]
