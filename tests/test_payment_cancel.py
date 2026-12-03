"""Ticket 226: cancel an unpaid payment whose page is open; a late payment reopens it."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from payfund_app.main import app
from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.ports import ProviderResult
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.application.reconciliation import PaymentReconciliationUseCases
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
)
from payfund_app.modules.payments.infra.models import FinancialJournalRecord, PaymentOutboxRecord
from payfund_app.modules.payments.infra.pawapay_processor import PawapayPaymentProcessor
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    ProviderEventRepository,
)
from payfund_app.modules.payments.infra.sandbox_processor import SandboxPaymentProcessor
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork
from payfund_app.modules.payments.presentation.deps import get_webhook_processor_resolver

BASE = "/payfund/v1/payment-intents"
DIDDIGO = {"X-Client-ID": "diddigo", "X-Service-Key": "test-service-key"}
DEPOSIT_URL = "/payfund/v1/webhooks/pawapay/deposits"


def _open_page_payment(session, *, created_hours_ago=0):
    created = datetime.now(UTC) - timedelta(hours=created_hours_ago)
    intent = PaymentIntent(
        client_id="diddigo",
        business_reference=f"topup:{uuid.uuid4()}",
        money=Money(5_000),
        idempotency_key=str(uuid.uuid4()),
        request_fingerprint="a" * 64,
        status=PaymentIntentStatus.REQUIRES_ACTION,
    )
    attempt = PaymentAttempt(
        payment_intent_id=intent.id,
        processor="pawapay",
        money=intent.money,
        attempt_number=1,
        status=AttemptStatus.REQUIRES_ACTION,
        provider_reference=str(uuid.uuid4()),
        created_at=created,
        updated_at=created,
    )
    PaymentIntentRepository(session).add(intent)
    PaymentAttemptRepository(session).add(attempt)
    session.commit()
    return intent, attempt


def _event_types(session):
    rows = session.scalars(select(PaymentOutboxRecord).order_by(PaymentOutboxRecord.created_at))
    return [row.event_type for row in rows]


def _cancel(client, intent):
    return client.post(f"{BASE}/{intent.id}/cancel", headers=DIDDIGO)


def test_cancel_with_open_page_cancels_and_notifies_once(client, session):
    intent, _ = _open_page_payment(session)

    response = _cancel(client, intent)
    again = _cancel(client, intent)

    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert again.status_code == 409
    assert _event_types(session) == ["payment.cancelled"]


def test_cannot_cancel_a_paid_payment(client, session):
    intent, attempt = _open_page_payment(session)
    attempt.transition_to(AttemptStatus.SUCCEEDED)
    intent.transition_to(PaymentIntentStatus.SUCCEEDED)
    PaymentAttemptRepository(session).save(attempt)
    PaymentIntentRepository(session).save(intent)
    session.commit()

    response = _cancel(client, intent)

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "PAYMENT_OPERATION_CONFLICT"


def test_late_payment_callback_after_cancel_reopens_as_succeeded(client, session):
    intent, attempt = _open_page_payment(session)
    assert _cancel(client, intent).status_code == 200
    app.dependency_overrides[get_webhook_processor_resolver] = lambda: (
        lambda name, kind: PawapayPaymentProcessor(
            api_token="t", base_url="https://api.pawapay.test"
        )
    )

    paid = client.post(
        DEPOSIT_URL,
        json={
            "depositId": attempt.provider_reference,
            "status": "COMPLETED",
            "depositedAmount": "5000",
            "currency": "XOF",
            "country": "CIV",
        },
    )

    assert paid.status_code == 200 and paid.json()["status"] == "processed"
    session.expire_all()
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.SUCCEEDED
    assert _event_types(session) == ["payment.cancelled", "payment.succeeded"]
    assert session.scalar(select(FinancialJournalRecord)) is not None


def test_late_callback_with_wrong_amount_does_not_reopen(client, session):
    intent, attempt = _open_page_payment(session)
    assert _cancel(client, intent).status_code == 200
    app.dependency_overrides[get_webhook_processor_resolver] = lambda: (
        lambda name, kind: PawapayPaymentProcessor(
            api_token="t", base_url="https://api.pawapay.test"
        )
    )

    client.post(
        DEPOSIT_URL,
        json={
            "depositId": attempt.provider_reference,
            "status": "COMPLETED",
            "depositedAmount": "4000",
            "currency": "XOF",
            "country": "CIV",
        },
    )

    session.expire_all()
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.CANCELLED
    assert _event_types(session) == ["payment.cancelled"]


class _Verify(SandboxPaymentProcessor):
    name = "pawapay"

    def __init__(self, status):
        super().__init__()
        self.status = status
        self.calls = 0

    def verify_payment(self, provider_reference):
        self.calls += 1
        return ProviderResult(
            provider_reference, self.status, str(self.status), amount=5_000, currency="XOF"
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


def test_reconciliation_finds_a_late_payment_after_cancel(client, session):
    intent, _ = _open_page_payment(session)
    assert _cancel(client, intent).status_code == 200

    _reconcile(session, _Verify(AttemptStatus.SUCCEEDED)).run(minimum_age_seconds=0)

    session.expire_all()
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.SUCCEEDED
    assert _event_types(session) == ["payment.cancelled", "payment.succeeded"]


def test_unpaid_cancelled_payment_is_rechecked_rarely_and_stays_cancelled(client, session):
    intent, _ = _open_page_payment(session)
    assert _cancel(client, intent).status_code == 200
    unpaid = _Verify(AttemptStatus.FAILED)
    use_cases = _reconcile(session, unpaid)

    use_cases.run(minimum_age_seconds=0)
    use_cases.run(minimum_age_seconds=300)  # just checked: not again before 5 minutes

    session.expire_all()
    assert unpaid.calls == 1
    assert PaymentIntentRepository(session).get(intent.id).status == PaymentIntentStatus.CANCELLED
    assert _event_types(session) == ["payment.cancelled"]


def test_cancelled_payment_older_than_the_window_is_not_rechecked(client, session):
    intent, _ = _open_page_payment(session, created_hours_ago=3)
    assert _cancel(client, intent).status_code == 200
    paid = _Verify(AttemptStatus.SUCCEEDED)

    _reconcile(session, paid).run(minimum_age_seconds=0)

    assert paid.calls == 0
