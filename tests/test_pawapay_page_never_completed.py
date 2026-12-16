"""Ticket 606: a PawaPay page the customer never paid is given up, not left "processing"."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.ports import (
    PAGE_NOT_YET_COMPLETED,
    ProviderResult,
)
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.reconciliation import PaymentReconciliationUseCases
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
)
from payfund_app.modules.payments.infra.models import PaymentOutboxRecord
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    ProviderEventRepository,
)
from payfund_app.modules.payments.infra.sandbox_processor import SandboxPaymentProcessor
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork


def _processing_payment(session, *, minutes_ago):
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    intent = PaymentIntent(
        client_id="diddishop-staging-diddipay",
        business_reference=f"order:{uuid.uuid4()}",
        money=Money(5_000),
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="a" * 64,
        status=PaymentIntentStatus.PROCESSING,
    )
    attempt = PaymentAttempt(
        payment_intent_id=intent.id,
        processor="pawapay",
        money=intent.money,
        attempt_number=1,
        status=AttemptStatus.PROCESSING,
        provider_reference=str(uuid.uuid4()),
        created_at=created,
        updated_at=created,
    )
    PaymentIntentRepository(session).add(intent)
    PaymentAttemptRepository(session).add(attempt)
    session.commit()
    return intent


class _Pawapay(SandboxPaymentProcessor):
    name = "pawapay"

    def __init__(self, status, provider_status):
        super().__init__()
        self.status, self.provider_status = status, provider_status

    def verify_payment(self, provider_reference):
        return ProviderResult(
            provider_reference, self.status, self.provider_status, amount=5_000, currency="XOF"
        )


_NOT_PAID = (AttemptStatus.PROCESSING, PAGE_NOT_YET_COMPLETED)


def _reconcile(session, status, provider_status):
    registry = ProcessorRegistry()
    registry.register(_Pawapay(status, provider_status))
    PaymentReconciliationUseCases(
        PaymentIntentRepository(session),
        PaymentAttemptRepository(session),
        ProviderEventRepository(session),
        registry,
        SqlAlchemyUnitOfWork(session),
        PaymentOutboxRepository(session),
        PaymentAccountingService(FinancialLedgerRepository(session)),
    ).run(minimum_age_seconds=0)


def _status(session, intent):
    session.expire_all()
    return PaymentIntentRepository(session).get(intent.id).status


def _events(session, intent):
    rows = session.scalars(
        select(PaymentOutboxRecord)
        .where(PaymentOutboxRecord.aggregate_id == intent.id)
        .order_by(PaymentOutboxRecord.created_at)
    )
    return [(row.event_type, row.payload) for row in rows]


def test_page_never_paid_inside_its_life_stays_processing(session):
    intent = _processing_payment(session, minutes_ago=30)

    _reconcile(session, *_NOT_PAID)

    assert _status(session, intent) == PaymentIntentStatus.PROCESSING
    assert _events(session, intent) == []


def test_page_never_paid_after_its_life_fails_as_expired(session):
    intent = _processing_payment(session, minutes_ago=61)

    _reconcile(session, *_NOT_PAID)

    assert _status(session, intent) == PaymentIntentStatus.FAILED
    [(event_type, payload)] = _events(session, intent)
    assert event_type == "payment.failed"
    assert payload["failure_code"] == "PAYMENT_PAGE_EXPIRED"
    assert payload["failure_reason"] == "expired"


def test_weeks_old_stuck_payment_is_closed(session):
    intent = _processing_payment(session, minutes_ago=60 * 24 * 18)

    _reconcile(session, *_NOT_PAID)

    assert _status(session, intent) == PaymentIntentStatus.FAILED


def test_deposit_known_and_processing_is_never_cut_short(session):
    # PawaPay knows the deposit and is still working on it: not a page left unpaid.
    intent = _processing_payment(session, minutes_ago=61)

    _reconcile(session, AttemptStatus.PROCESSING, "processing")

    assert _status(session, intent) == PaymentIntentStatus.PROCESSING
    assert _events(session, intent) == []


def test_late_success_after_give_up_still_reaches_the_module(session):
    intent = _processing_payment(session, minutes_ago=61)
    _reconcile(session, *_NOT_PAID)
    assert _status(session, intent) == PaymentIntentStatus.FAILED

    _reconcile(session, AttemptStatus.SUCCEEDED, "completed")

    assert _status(session, intent) == PaymentIntentStatus.SUCCEEDED
    assert [event_type for event_type, _ in _events(session, intent)] == [
        "payment.failed",
        "payment.succeeded",
    ]
