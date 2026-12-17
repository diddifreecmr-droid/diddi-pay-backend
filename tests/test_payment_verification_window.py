"""Ticket 656: a payment is checked with its provider on a schedule, only inside 2 hours."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.ports import ProviderResult
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.reconciliation import (
    PAYMENT_VERIFICATION_TIMEOUT,
    PaymentReconciliationUseCases,
)
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
)
from payfund_app.modules.payments.infra.models import PaymentAttemptRecord, PaymentOutboxRecord
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    ProviderEventRepository,
)
from payfund_app.modules.payments.infra.sandbox_processor import SandboxPaymentProcessor
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork


def _payment(session, *, age, last_check, status=AttemptStatus.REQUIRES_ACTION):
    now = datetime.now(UTC)
    intent = PaymentIntent(
        client_id="diddigo",
        business_reference=f"ride:{uuid.uuid4()}",
        money=Money(5_000),
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="a" * 64,
        status=PaymentIntentStatus.REQUIRES_ACTION,
    )
    attempt = PaymentAttempt(
        payment_intent_id=intent.id,
        processor="cinetpay",
        money=intent.money,
        attempt_number=1,
        status=status,
        provider_reference=str(uuid.uuid4()),
        created_at=now - age,
        updated_at=now - last_check,
    )
    PaymentIntentRepository(session).add(intent)
    PaymentAttemptRepository(session).add(attempt)
    session.commit()
    return intent, attempt


class _Counting(SandboxPaymentProcessor):
    """Answers "still unknown" (like CinetPay 422) and counts the calls."""

    name = "cinetpay"

    def __init__(self):
        super().__init__()
        self.calls = []

    def verify_payment(self, provider_reference):
        self.calls.append(provider_reference)
        return ProviderResult(provider_reference, AttemptStatus.UNKNOWN, "http_422")


def _run(session, processor):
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
    ).run()


def _events(session, intent):
    rows = session.scalars(
        select(PaymentOutboxRecord).where(PaymentOutboxRecord.aggregate_id == intent.id)
    )
    return [(row.event_type, row.payload) for row in rows]


def test_after_two_hours_the_payment_fails_without_calling_the_provider(session):
    intent, attempt = _payment(session, age=timedelta(days=20), last_check=timedelta(days=20))
    processor = _Counting()

    summary = _run(session, processor)

    assert processor.calls == []
    assert summary.timed_out == (str(attempt.id),)
    session.expire_all()
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.FAILED
    assert session.get(PaymentAttemptRecord, attempt.id).failure_code == (
        PAYMENT_VERIFICATION_TIMEOUT
    )
    [(event_type, payload)] = _events(session, intent)
    assert event_type == "payment.failed"
    assert payload["failure_code"] == PAYMENT_VERIFICATION_TIMEOUT
    assert payload["failure_reason"] == "expired"


def test_given_up_payment_is_never_checked_again(session):
    _payment(session, age=timedelta(hours=3), last_check=timedelta(hours=3))
    processor = _Counting()
    _run(session, processor)

    summary = _run(session, processor)

    assert processor.calls == []
    assert summary.scanned == 0


@pytest.mark.parametrize(
    ("age", "last_check", "checked"),
    [
        # First 5 minutes: every minute.
        (timedelta(minutes=3), timedelta(seconds=70), True),
        (timedelta(minutes=3), timedelta(seconds=30), False),
        # Up to 30 minutes: every 10 minutes.
        (timedelta(minutes=20), timedelta(minutes=5), False),
        (timedelta(minutes=20), timedelta(minutes=11), True),
        # Up to 2 hours: every 30 minutes.
        (timedelta(minutes=70), timedelta(minutes=20), False),
        (timedelta(minutes=70), timedelta(minutes=31), True),
    ],
)
def test_checks_follow_the_schedule(session, age, last_check, checked):
    _payment(session, age=age, last_check=last_check)
    processor = _Counting()

    _run(session, processor)

    assert bool(processor.calls) is checked


def test_an_answer_that_is_not_final_spaces_the_next_check(session):
    # The CinetPay 422 loop: an "unknown" answer used to leave updated_at as it was.
    _payment(session, age=timedelta(minutes=20), last_check=timedelta(minutes=11))
    processor = _Counting()

    _run(session, processor)
    _run(session, processor)

    assert len(processor.calls) == 1


def test_at_most_a_dozen_checks_in_two_hours(session):
    intent, attempt = _payment(session, age=timedelta(0), last_check=timedelta(0))
    processor = _Counting()
    for _ in range(125):
        # One minute passes: move the payment (creation and last check) one minute back.
        row = session.get(PaymentAttemptRecord, attempt.id)
        row.created_at -= timedelta(minutes=1)
        row.updated_at -= timedelta(minutes=1)
        session.commit()
        _run(session, processor)
        session.expire_all()

    assert 5 <= len(processor.calls) <= 12
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.FAILED
