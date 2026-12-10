"""Ticket 404: return_context reaches the provider page as part of the return URL."""

import json
import uuid

import httpx
import pytest

from payfund_app.core.config import get_settings
from payfund_app.modules.payments.presentation import deps

BASE = "/payfund/v1/payment-intents"
HEADERS = {"X-Client-ID": "diddigo", "X-Service-Key": "test-service-key"}


@pytest.fixture(autouse=True)
def _pawapay_with_return_target(monkeypatch):
    monkeypatch.setenv("PAYMENT_PROCESSOR_MODE", "pawapay")
    monkeypatch.setenv("PAWAPAY_API_TOKEN", "sandbox-token-not-real")
    monkeypatch.setenv(
        "PAYMENT_CHECKOUT_RETURN_TARGETS",
        json.dumps({"diddigo:app": "https://go.diddifree.com/payments/return"}),
    )
    get_settings.cache_clear()
    deps.reset_processor_registry()
    yield
    deps.reset_processor_registry()
    get_settings.cache_clear()


def _payload(key: str, **extra) -> dict:
    return {
        "business_reference": f"ride:{key}",
        "amount": 1_000,
        "currency": "XOF",
        "channel": "mobile_money",
        "network": "orange",
        "customer_phone": "+2250103456789",
        "return_target": "app",
        **extra,
    }


def _capture_pawapay(monkeypatch) -> dict:
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent["body"] = json.loads(request.content)
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?x"})

    real_client = httpx.Client
    monkeypatch.setattr(
        "payfund_app.modules.payments.infra.pawapay_processor.httpx.Client",
        lambda base_url, timeout: real_client(
            transport=httpx.MockTransport(handler), base_url=base_url
        ),
    )
    return sent


def test_return_context_is_in_the_return_url_sent_to_the_provider(monkeypatch, client):
    sent = _capture_pawapay(monkeypatch)
    key = f"ctx-{uuid.uuid4()}"

    response = client.post(
        BASE,
        headers={**HEADERS, "Idempotency-Key": key},
        json=_payload(key, return_context="tok_AbC-123.x"),
    )

    assert response.status_code == 201, response.text
    assert sent["body"]["returnUrl"] == (
        "https://go.diddifree.com/payments/return?return_context=tok_AbC-123.x"
    )


def test_without_return_context_the_return_url_is_unchanged(monkeypatch, client):
    sent = _capture_pawapay(monkeypatch)
    key = f"ctx-{uuid.uuid4()}"

    response = client.post(BASE, headers={**HEADERS, "Idempotency-Key": key}, json=_payload(key))

    assert response.status_code == 201, response.text
    assert sent["body"]["returnUrl"] == "https://go.diddifree.com/payments/return"


@pytest.mark.parametrize("value", ["a b", "x&y=1", "https://evil.example", "é", "", "a" * 129])
def test_unsafe_return_context_is_a_validation_error(client, value):
    key = f"ctx-{uuid.uuid4()}"

    response = client.post(
        BASE, headers={**HEADERS, "Idempotency-Key": key}, json=_payload(key, return_context=value)
    )

    assert response.status_code == 422, response.text
