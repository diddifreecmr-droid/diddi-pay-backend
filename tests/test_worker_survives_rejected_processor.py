"""Ticket 615: one provider that refuses calls must not stop the payment worker."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select

from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.errors import ProcessorRequestRejected
from payfund_app.modules.payments.application.ports import PAGE_NOT_YET_COMPLETED, ProviderResult
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.reconciliation import PaymentReconciliationUseCases
from payfund_app.modules.payments.application.refund_reconciliation import (
    RefundReconciliationUseCases,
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
from payfund_app.ops.__main__ import _worker_step


def _payment(session, *, processor, status, minutes_ago):
    created = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    intent = PaymentIntent(
        client_id="diddigo",
        business_reference=f"ride:{uuid.uuid4()}",
        money=Money(5_000),
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="a" * 64,
        status=PaymentIntentStatus.PROCESSING,
    )
    attempt = PaymentAttempt(
        payment_intent_id=intent.id,
        processor=processor,
        money=intent.money,
        attempt_number=1,
        status=status,
        provider_reference=str(uuid.uuid4()),
        created_at=created,
        updated_at=created,
    )
    PaymentIntentRepository(session).add(intent)
    PaymentAttemptRepository(session).add(attempt)
    session.commit()
    return intent, attempt


class _Cinetpay(SandboxPaymentProcessor):
    name = "cinetpay"

    def verify_payment(self, provider_reference):
        raise ProcessorRequestRejected("cinetpay login rejected: http_403")


class _Pawapay(SandboxPaymentProcessor):
    name = "pawapay"

    def __init__(self, status, provider_status):
        super().__init__()
        self.status, self.provider_status = status, provider_status

    def verify_payment(self, provider_reference):
        return ProviderResult(
            provider_reference, self.status, self.provider_status, amount=5_000, currency="XOF"
        )


def _reconcile(session, pawapay):
    registry = ProcessorRegistry()
    registry.register(_Cinetpay())
    registry.register(pawapay)
    return PaymentReconciliationUseCases(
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


def _event_types(session, intent):
    rows = session.scalars(
        select(PaymentOutboxRecord).where(PaymentOutboxRecord.aggregate_id == intent.id)
    )
    return [row.event_type for row in rows]


def test_rejected_provider_does_not_stop_a_paid_pawapay_payment(session):
    # The CinetPay attempt is the oldest, so it comes first in the batch (as on staging).
    rejected, _ = _payment(
        session, processor="cinetpay", status=AttemptStatus.REQUIRES_ACTION, minutes_ago=60 * 24
    )
    paid, _ = _payment(
        session, processor="pawapay", status=AttemptStatus.REQUIRES_ACTION, minutes_ago=10
    )

    summary = _reconcile(session, _Pawapay(AttemptStatus.SUCCEEDED, "completed"))

    assert summary.scanned == 2
    assert summary.succeeded == 1
    assert _status(session, paid) == PaymentIntentStatus.SUCCEEDED
    assert _event_types(session, paid) == ["payment.succeeded"]
    # The refused one is left as it is: no guess, no event.
    assert _status(session, rejected) == PaymentIntentStatus.PROCESSING
    assert _event_types(session, rejected) == []


def test_rejected_attempt_goes_to_the_back_of_the_queue(session):
    _, attempt = _payment(
        session, processor="cinetpay", status=AttemptStatus.REQUIRES_ACTION, minutes_ago=60 * 24
    )
    before = datetime.now(UTC) - timedelta(seconds=5)

    _reconcile(session, _Pawapay(AttemptStatus.SUCCEEDED, "completed"))

    session.expire_all()
    row = session.get(PaymentAttemptRecord, attempt.id)
    assert row.status == AttemptStatus.REQUIRES_ACTION
    # Re-checked after minimum_age, not every cycle, and it no longer fills every batch first.
    assert row.updated_at >= before


def test_rejected_attempt_does_not_block_the_page_expiry(session):
    _payment(
        session, processor="cinetpay", status=AttemptStatus.REQUIRES_ACTION, minutes_ago=60 * 24
    )
    unpaid, _ = _payment(
        session, processor="pawapay", status=AttemptStatus.PROCESSING, minutes_ago=61
    )

    _reconcile(session, _Pawapay(AttemptStatus.PROCESSING, PAGE_NOT_YET_COMPLETED))

    assert _status(session, unpaid) == PaymentIntentStatus.FAILED
    assert _event_types(session, unpaid) == ["payment.failed"]


def test_refund_check_refused_by_the_provider_stays_pending():
    processor = SimpleNamespace(
        capabilities=SimpleNamespace(refund_verification=True),
        verify_refund=lambda reference: (_ for _ in ()).throw(
            ProcessorRequestRejected("login rejected")
        ),
    )
    use_cases = RefundReconciliationUseCases(
        refunds=None,
        processors=SimpleNamespace(get=lambda name: processor),
        webhook_use_cases=None,
        uow=None,
    )

    assert use_cases._reconcile_one("cinetpay", "ref-1") == ("pending", "rejected")


class _Session:
    def __init__(self):
        self.rolled_back = False

    def rollback(self):
        self.rolled_back = True


def test_a_failing_worker_step_does_not_stop_the_next_steps():
    session, errors = _Session(), []

    def broken(_session):
        raise RuntimeError("boom")

    summary = _worker_step(session, "payments", broken, errors)

    assert session.rolled_back
    assert errors == ["payments: RuntimeError"]
    assert summary.scanned == 0
    assert _worker_step(session, "payouts", lambda _s: "ok", errors) == "ok"
