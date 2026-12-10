"""Ticket 227: network required for mobile money and E.164 phones, behind
PAYMENT_STRICT_PAYER_FIELDS (off = accepted and logged, on = 422)."""

import uuid

import pytest
from sqlalchemy import select

from payfund_app.core.config import get_settings
from payfund_app.core.errors import UnprocessableEntity
from payfund_app.modules.payments.infra.models import PaymentIntentRecord
from payfund_app.modules.payments.presentation import payer_fields

INTENTS = "/payfund/v1/payment-intents"
PAYOUTS = "/payfund/v1/payouts"
GO = {"X-Client-ID": "diddigo", "X-Service-Key": "test-service-key"}
FOOD = {"X-Client-ID": "diddifood", "X-Service-Key": "food-service-key"}


@pytest.fixture
def logged(monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(
        payer_fields,
        "emit",
        lambda level, message, **fields: events.append(
            {"level": level, "message": message, **fields}
        ),
    )
    return events


@pytest.fixture
def strict(monkeypatch):
    monkeypatch.setenv("PAYMENT_STRICT_PAYER_FIELDS", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _check(**overrides):
    values = {
        "flow": "payment_intent",
        "client_id": "diddigo",
        "business_reference": "ride:1",
        "channel": "mobile_money",
        "network": "orange",
        "phone": "+2250700000000",
        "phone_field": "customer_phone",
    }
    values.update(overrides)
    payer_fields.enforce_payer_fields(**values)


@pytest.mark.parametrize("phone", ["+2250700000000", "+12025550123", "+33612345678", None])
def test_valid_fields_pass_silently_even_when_strict(strict, logged, phone):
    _check(phone=phone)
    assert logged == []


@pytest.mark.parametrize(
    "phone",
    ["0700000000", "2250700000000", "+225 07 00 00 00 00", "+0225070000000", "+1234567", ""],
)
def test_bad_phone_is_refused_when_strict(strict, logged, phone):
    with pytest.raises(UnprocessableEntity) as error:
        _check(phone=phone)
    assert error.value.code == "PHONE_INVALID_FORMAT"
    assert error.value.details == {"field": "customer_phone"}
    assert logged[0]["codes"] == ["PHONE_INVALID_FORMAT"]


def test_missing_network_on_mobile_money_is_refused_when_strict(strict, logged):
    with pytest.raises(UnprocessableEntity) as error:
        _check(network=None)
    assert error.value.code == "NETWORK_REQUIRED"


@pytest.mark.parametrize("channel", ["card", None])
def test_network_is_not_needed_outside_mobile_money(strict, logged, channel):
    _check(channel=channel, network=None)
    assert logged == []


def test_default_is_off_accepts_and_logs_without_the_phone(logged):
    get_settings.cache_clear()
    assert get_settings().payment_strict_payer_fields is False

    _check(network=None, phone="0700000000")

    assert len(logged) == 1
    event = logged[0]
    assert event["level"] == "warning"
    assert event["message"] == "payment.payer_fields_missing"
    assert event["client_id"] == "diddigo"
    assert event["fields"] == ["network", "customer_phone"]
    assert event["strict"] is False
    assert "0700000000" not in repr(event)


def _intent(key: str, **overrides) -> dict:
    body = {
        "business_reference": f"ride:{key}",
        "amount": 1_000,
        "currency": "XOF",
        "channel": "mobile_money",
        "network": "orange",
        "customer_phone": "+2250700000000",
    }
    body.update(overrides)
    return {key: value for key, value in body.items() if value is not None}


def test_api_strict_refuses_intent_without_network_before_anything_is_created(
    strict, client, session
):
    key = f"227-{uuid.uuid4()}"

    response = client.post(
        INTENTS, headers={**GO, "Idempotency-Key": key}, json=_intent(key, network=None)
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "NETWORK_REQUIRED"
    assert (
        session.scalars(
            select(PaymentIntentRecord).where(
                PaymentIntentRecord.business_reference == f"ride:{key}"
            )
        ).all()
        == []
    )


def test_api_strict_refuses_local_phone(strict, client):
    key = f"227-{uuid.uuid4()}"

    response = client.post(
        INTENTS,
        headers={**GO, "Idempotency-Key": key},
        json=_intent(key, customer_phone="0700000000"),
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "PHONE_INVALID_FORMAT"


def test_api_strict_accepts_valid_intent(strict, client):
    key = f"227-{uuid.uuid4()}"

    response = client.post(INTENTS, headers={**GO, "Idempotency-Key": key}, json=_intent(key))

    assert response.status_code == 201, response.text


def test_api_off_accepts_intent_without_network_and_logs(client, logged):
    key = f"227-{uuid.uuid4()}"

    response = client.post(
        INTENTS,
        headers={**GO, "Idempotency-Key": key},
        json=_intent(key, network=None, customer_phone="0700000000"),
    )

    assert response.status_code == 201, response.text
    assert logged[0]["flow"] == "payment_intent"
    assert logged[0]["fields"] == ["network", "customer_phone"]


def _payout(key: str, phone: str) -> dict:
    return {
        "business_reference": f"diddifood:order:{key}:restaurant-payout:v1",
        "beneficiary_reference": "restaurant:rest-7",
        "beneficiary_destination": {"type": "mobile_money", "phone": phone, "network": "orange"},
        "amount": 4_500,
        "currency": "XOF",
    }


def test_api_strict_refuses_payout_with_local_phone(strict, client):
    key = f"227-{uuid.uuid4()}"

    response = client.post(
        PAYOUTS, headers={**FOOD, "Idempotency-Key": key}, json=_payout(key, "0700000000")
    )

    assert response.status_code == 422, response.text
    body = response.json()["error"]
    assert body["code"] == "PHONE_INVALID_FORMAT"
    assert body["details"] == {"field": "beneficiary_destination.phone"}


def test_api_off_accepts_payout_with_local_phone_and_logs(client, logged):
    key = f"227-{uuid.uuid4()}"

    response = client.post(
        PAYOUTS, headers={**FOOD, "Idempotency-Key": key}, json=_payout(key, "0700000000")
    )

    assert response.status_code != 422 or response.json()["error"]["code"] != "PHONE_INVALID_FORMAT"
    assert logged[0]["flow"] == "payout"
    assert logged[0]["fields"] == ["beneficiary_destination.phone"]
