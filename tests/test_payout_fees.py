"""Ticket 419: DiddiPay owns the payout fee (rate + minimum per client, quote before)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from payfund_app.core.config import get_settings
from payfund_app.modules.payments.application.payouts import CreatePayoutCommand, PayoutUseCases
from payfund_app.modules.payments.application.processor_router import ProcessorRegistry
from payfund_app.modules.payments.domain import InvalidAmount, Money, Payout
from payfund_app.modules.payments.domain.payout_fees import PayoutFeeRule, quote_payout_fee
from payfund_app.modules.payments.infra.models import (
    FinancialEntryRecord,
    FinancialJournalRecord,
    PaymentOutboxRecord,
    PayoutRecord,
    ProviderEventRecord,
)
from payfund_app.modules.payments.infra.pawapay_processor import PawapayPaymentProcessor
from payfund_app.modules.payments.infra.repositories import (
    PaymentOutboxRepository,
    PayoutRepository,
)
from payfund_app.modules.payments.infra.sandbox_processor import SandboxPaymentProcessor
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork
from payfund_app.modules.payments.presentation.deps import (
    get_processor_registry,
    get_webhook_processor_resolver,
)

BASE = "/payfund/v1/payouts"
READ_HEADERS = {"X-Client-ID": "diddifood", "X-Service-Key": "food-service-key"}
FEES = {
    "default": {"rate_bps": 50, "minimum": 0},
    "diddifood": {"rate_bps": 100, "minimum": 100},
}


@pytest.fixture
def payout_fees(monkeypatch):
    def configure(fees: dict) -> None:
        monkeypatch.setenv("PAYMENT_PAYOUT_FEES", json.dumps(fees))
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


def _headers(key: str) -> dict:
    return {**READ_HEADERS, "Idempotency-Key": f"diddifood:fee-test:{key}"}


def _payload(key: str, **overrides) -> dict:
    value = {
        "business_reference": f"diddifood:order:{key}:restaurant-payout:v1",
        "beneficiary_reference": "restaurant:rest-7",
        "amount": 10_000,
        "currency": "XOF",
    }
    value.update(overrides)
    return value


def _stored(key: str, session) -> PayoutRecord | None:
    return session.scalar(
        select(PayoutRecord).where(
            PayoutRecord.business_reference == _payload(key)["business_reference"]
        )
    )


# -- Rule -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rate_bps", "minimum", "amount", "fee"),
    [
        (0, 0, 10_000, 0),  # no rule = no fee
        (100, 100, 10_000, 100),  # 1 %
        (100, 100, 50_000, 500),
        (100, 100, 5_000, 100),  # 1 % = 50, the minimum wins
        (50, 0, 100, 1),  # 0.5 exactly -> 1 (.5 up, ticket 144)
        (50, 0, 99, 0),  # 0.495 -> 0
        (150, 0, 333, 5),  # 4.995 -> 5
        (0, 250, 10_000, 250),  # minimum only
    ],
)
def test_fee_is_rate_or_minimum_rounded_half_up(rate_bps, minimum, amount, fee):
    quote = quote_payout_fee(PayoutFeeRule(rate_bps=rate_bps, minimum=minimum), amount)

    assert quote.fee == fee
    assert quote.net_amount == amount - fee


def test_fee_rule_refuses_impossible_values():
    with pytest.raises(ValueError):
        PayoutFeeRule(rate_bps=10_001)
    with pytest.raises(ValueError):
        PayoutFeeRule(rate_bps=-1)
    with pytest.raises(ValueError):
        PayoutFeeRule(minimum=-1)


def test_payout_entity_refuses_a_fee_that_eats_the_amount():
    common = dict(
        client_id="diddifood",
        business_reference="r",
        beneficiary_reference="b",
        money=Money(100, "XOF"),
        idempotency_key="k",
        request_fingerprint="f",
        processor="sandbox",
    )
    with pytest.raises(InvalidAmount):
        Payout(**common, fee=100)
    with pytest.raises(InvalidAmount):
        Payout(**common, fee=-1)
    assert Payout(**common, fee=99).net_money == Money(1, "XOF")


# -- Quote ------------------------------------------------------------------------------


def test_quote_uses_the_client_rule(client, payout_fees):
    payout_fees(FEES)

    response = client.get(f"{BASE}/fee-quote", params={"amount": 10_000}, headers=READ_HEADERS)

    assert response.status_code == 200
    assert response.json() == {
        "amount": 10_000,
        "fee": 100,
        "net_amount": 9_900,
        "currency": "XOF",
        "rate_bps": 100,
        "minimum": 100,
    }


def test_quote_falls_back_to_default_rule(client, payout_fees):
    payout_fees(FEES)

    response = client.get(
        f"{BASE}/fee-quote",
        params={"amount": 10_000},
        headers={"X-Client-ID": "diddigo", "X-Service-Key": "test-service-key"},
    )

    assert response.status_code == 200
    assert response.json()["fee"] == 50
    assert response.json()["rate_bps"] == 50


def test_quote_without_config_is_free(client, payout_fees):
    payout_fees({})

    response = client.get(f"{BASE}/fee-quote", params={"amount": 4_500}, headers=READ_HEADERS)

    assert response.status_code == 200
    assert response.json()["fee"] == 0
    assert response.json()["net_amount"] == 4_500


def test_quote_validates_amount_and_needs_auth(client):
    assert (
        client.get(f"{BASE}/fee-quote", params={"amount": 0}, headers=READ_HEADERS).status_code
        == 422
    )
    assert client.get(f"{BASE}/fee-quote", headers=READ_HEADERS).status_code == 422
    assert client.get(f"{BASE}/fee-quote", params={"amount": 1_000}).status_code == 401


# -- Payout -----------------------------------------------------------------------------


def test_payout_takes_the_fee_from_the_amount(client, session, payout_fees):
    payout_fees(FEES)

    response = client.post(BASE, headers=_headers("net-1"), json=_payload("net-1"))

    assert response.status_code == 201
    body = response.json()
    assert (body["amount"], body["fee"], body["net_amount"]) == (10_000, 100, 9_900)
    assert session.get(PayoutRecord, uuid.UUID(body["id"])).fee == 100

    event = session.scalar(
        select(PaymentOutboxRecord).where(PaymentOutboxRecord.aggregate_id == uuid.UUID(body["id"]))
    )
    assert event.event_type == "payout.succeeded"
    assert (event.payload["amount"], event.payload["fee"], event.payload["net_amount"]) == (
        10_000,
        100,
        9_900,
    )

    journals = {
        journal.event_type: journal
        for journal in session.scalars(
            select(FinancialJournalRecord).where(FinancialJournalRecord.payout_id == body["id"])
        )
    }
    assert {name: journal.amount for name, journal in journals.items()} == {
        "payout": 10_000,
        "payout_fee": 100,
    }
    fee_entries = {
        (entry.account, entry.direction, entry.amount)
        for entry in session.scalars(
            select(FinancialEntryRecord).where(
                FinancialEntryRecord.journal_id == journals["payout_fee"].id
            )
        )
    }
    assert fee_entries == {
        ("processor_balance:sandbox", "debit", 100),
        ("payout_fee_revenue", "credit", 100),
    }

    summary = client.get(f"{BASE}/{body['id']}/financial-summary", headers=READ_HEADERS)
    assert summary.json()["paid_out"] == 10_000
    assert summary.json()["fee"] == 100


def test_payout_without_fee_keeps_todays_behaviour(client, session, payout_fees):
    payout_fees({})

    body = client.post(BASE, headers=_headers("free-1"), json=_payload("free-1")).json()

    assert (body["amount"], body["fee"], body["net_amount"]) == (10_000, 0, 10_000)
    journals = list(
        session.scalars(
            select(FinancialJournalRecord).where(FinancialJournalRecord.payout_id == body["id"])
        )
    )
    assert [journal.event_type for journal in journals] == ["payout"]


def test_expected_fee_matching_is_accepted(client, payout_fees):
    payout_fees(FEES)

    response = client.post(
        BASE, headers=_headers("expected-ok"), json=_payload("expected-ok", expected_fee=100)
    )

    assert response.status_code == 201
    assert response.json()["fee"] == 100


def test_expected_fee_changed_refuses_and_sends_nothing(client, session, payout_fees):
    payout_fees(FEES)

    response = client.post(
        BASE, headers=_headers("expected-ko"), json=_payload("expected-ko", expected_fee=50)
    )

    assert response.status_code == 409
    error = response.json()["error"]
    assert error["code"] == "PAYOUT_FEE_CHANGED"
    assert error["details"] == {"expected_fee": 50, "fee": 100}
    assert _stored("expected-ko", session) is None


def test_amount_not_covering_the_fee_is_refused(client, session, payout_fees):
    payout_fees(FEES)

    response = client.post(BASE, headers=_headers("below"), json=_payload("below", amount=100))

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PAYOUT_AMOUNT_BELOW_FEE"
    assert response.json()["error"]["details"] == {"amount": 100, "fee": 100}
    assert _stored("below", session) is None


def test_replay_returns_the_stored_fee_even_if_config_changed(client, payout_fees):
    payout_fees(FEES)
    first = client.post(BASE, headers=_headers("replay"), json=_payload("replay")).json()

    payout_fees({"diddifood": {"rate_bps": 300, "minimum": 0}})
    replay = client.post(BASE, headers=_headers("replay"), json=_payload("replay"))

    assert replay.status_code == 201
    assert replay.json()["id"] == first["id"]
    assert replay.json()["fee"] == 100


def test_provider_receives_the_net_amount(session):
    sent: list[Money] = []

    class SpyProcessor(SandboxPaymentProcessor):
        def create_payout(self, request):
            sent.append(request.money)
            return super().create_payout(request)

    processors = ProcessorRegistry()
    processors.register(SpyProcessor())
    use_cases = PayoutUseCases(
        PayoutRepository(session),
        PaymentOutboxRepository(session),
        processors,
        SqlAlchemyUnitOfWork(session),
        allow_simulated_payouts=True,
        fee_rules=lambda client_id: PayoutFeeRule(rate_bps=100, minimum=100),
    )

    view = use_cases.create(
        CreatePayoutCommand(
            client_id="diddifood",
            business_reference="diddifood:order:spy:restaurant-payout:v1",
            beneficiary_reference="restaurant:rest-7",
            amount=20_000,
            currency="XOF",
            idempotency_key="spy-1",
        )
    )

    assert sent == [Money(19_800, "XOF")]
    assert view.payout.fee == 200


# -- Provider callback ------------------------------------------------------------------


def _processing_row(payout_id: uuid.UUID) -> PayoutRecord:
    now = datetime.now(UTC)
    return PayoutRecord(
        id=payout_id,
        client_id="diddifood",
        business_reference="diddifood:order:cb:restaurant-payout:v1",
        beneficiary_reference="restaurant:rest-7",
        amount=5_000,
        fee=100,
        currency="XOF",
        status="processing",
        idempotency_key=f"payout-fee-webhook:{payout_id}",
        request_fingerprint="a" * 64,
        processor="pawapay",
        provider_reference=str(payout_id),
        provider_status="accepted",
        metadata_json={},
        destination={"type": "mobile_money", "network": "mtn"},
        created_at=now - timedelta(minutes=1),
        updated_at=now,
    )


def _pawapay(payout_id: uuid.UUID) -> PawapayPaymentProcessor:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": "FOUND",
                "data": {
                    "payoutId": str(payout_id),
                    "status": "COMPLETED",
                    "providerTransactionId": "provider-tx-1",
                },
            },
        )

    return PawapayPaymentProcessor(
        api_token="test-token",
        base_url="https://api.pawapay.test",
        client=httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://api.pawapay.test"
        ),
    )


@pytest.mark.parametrize(
    ("callback_amount", "outcome"), [("4900", "processed"), ("5000", "failed")]
)
def test_provider_callback_is_checked_against_the_net_amount(
    client, session, callback_amount, outcome
):
    payout_id = uuid.uuid4()
    session.add(_processing_row(payout_id))
    session.commit()
    client.app.dependency_overrides[get_webhook_processor_resolver] = lambda: (
        lambda name, kind: _pawapay(payout_id)
    )
    client.app.dependency_overrides[get_processor_registry] = ProcessorRegistry

    response = client.post(
        "/payfund/v1/webhooks/pawapay/payouts",
        json={
            "payoutId": str(payout_id),
            "status": "COMPLETED",
            "amount": callback_amount,
            "currency": "XOF",
            "country": "CIV",
            "providerTransactionId": "provider-tx-1",
        },
    )

    assert response.status_code == 200
    assert response.json()["status"] == outcome
    stored_event = session.scalar(
        select(ProviderEventRecord).where(ProviderEventRecord.payout_id == payout_id)
    )
    assert stored_event is not None and stored_event.status == outcome
    journals = {
        journal.event_type: journal.amount
        for journal in session.scalars(
            select(FinancialJournalRecord).where(FinancialJournalRecord.payout_id == payout_id)
        )
    }
    if outcome == "processed":
        assert journals == {"payout": 5_000, "payout_fee": 100}
    else:
        assert journals == {}
