from __future__ import annotations

import base64
import hashlib
import json
import time
import uuid

import httpx
import pytest

from payfund_app.modules.payments.application.errors import (
    ProcessorCallUncertain,
    ProcessorRequestRejected,
    ProcessorWebhookRejected,
)
from payfund_app.modules.payments.application.ports import (
    InitializePaymentRequest,
    PayoutRequest,
    RefundRequest,
)
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    NextActionType,
    PayoutStatus,
    RefundStatus,
)
from payfund_app.modules.payments.infra.pawapay_processor import PawapayPaymentProcessor


def processor(handler):
    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://api.pawapay.test"
    )
    return PawapayPaymentProcessor(
        api_token="sandbox-token-not-real",
        base_url="https://api.pawapay.test",
        client=client,
    )


def request(**overrides):
    values = {
        "payment_intent_id": uuid.uuid4(),
        "attempt_id": uuid.uuid4(),
        "business_reference": "ride:42",
        "money": Money(5_000),
        "idempotency_key": "ride-42",
        "channel": "mobile_money",
        "network": "mtn",
        "customer_phone": "+2250503456789",
        "callback_url": "https://go.diddifree.com/payments/return",
        "metadata": {"ride_id": "42"},
    }
    values.update(overrides)
    return InitializePaymentRequest(**values)


def test_missing_token_raises():
    with pytest.raises(ValueError, match="PAWAPAY_API_TOKEN"):
        PawapayPaymentProcessor(api_token="")


def test_unsupported_network_is_rejected_before_any_http_call():
    def unreached(request):
        raise AssertionError("must not call pawapay for an unsupported network")

    with pytest.raises(ProcessorRequestRejected, match="wave"):
        processor(unreached).initialize_payment(request(network="wave"))


def test_missing_phone_opens_the_page_for_the_default_country():
    # Ticket 108: without customer_phone the customer types the number on PawaPay's page.
    sent = {}

    def handler(http_request):
        sent["body"] = json.loads(http_request.content)
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?x"})

    result = processor(handler).initialize_payment(request(customer_phone=None))

    assert result.status == AttemptStatus.REQUIRES_ACTION
    assert sent["body"]["country"] == "CIV"
    assert "phoneNumber" not in sent["body"]


def test_missing_phone_uses_configured_country():
    sent = {}

    def handler(http_request):
        sent["body"] = json.loads(http_request.content)
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?x"})

    client = httpx.Client(
        transport=httpx.MockTransport(handler), base_url="https://api.pawapay.test"
    )
    adapter = PawapayPaymentProcessor(
        api_token="sandbox-token-not-real",
        base_url="https://api.pawapay.test",
        client=client,
        default_country="sen",
    )

    adapter.initialize_payment(request(customer_phone=None))

    assert sent["body"]["country"] == "SEN"


def test_missing_phone_still_refuses_an_unsupported_network():
    def unreached(request):
        raise AssertionError("must not call pawapay for an unsupported network")

    with pytest.raises(ProcessorRequestRejected, match="wave"):
        processor(unreached).initialize_payment(request(customer_phone=None, network="wave"))


def test_invalid_default_country_is_refused_at_startup():
    with pytest.raises(ValueError, match="PAWAPAY_DEFAULT_COUNTRY"):
        PawapayPaymentProcessor(api_token="t", default_country="CI")


def test_phone_is_still_sent_prefilled_when_present():
    sent = {}

    def handler(http_request):
        sent["body"] = json.loads(http_request.content)
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?x"})

    processor(handler).initialize_payment(request())

    assert sent["body"]["phoneNumber"] == "2250503456789"
    assert sent["body"]["country"] == "CIV"


def test_unrecognised_dial_code_is_rejected():
    def unreached(request):
        raise AssertionError("must not call pawapay for an unrecognised dial code")

    with pytest.raises(ProcessorRequestRejected, match="dial code"):
        processor(unreached).initialize_payment(request(customer_phone="+15550001234"))


def test_inactive_operator_combo_is_rejected():
    def unreached(request):
        raise AssertionError("must not call pawapay for an inactive operator")

    # orange_money + Benin is individually known but not an active combo (see
    # _SUPPORTED_OPERATORS / GET /v2/active-conf).
    with pytest.raises(ProcessorRequestRejected, match="ORANGE_BEN"):
        processor(unreached).initialize_payment(
            request(network="orange", customer_phone="+2290100000000")
        )


def test_missing_callback_url_is_rejected_before_any_http_call():
    def unreached(request):
        raise AssertionError("must not call pawapay without a returnUrl")

    with pytest.raises(ProcessorRequestRejected, match="callback_url"):
        processor(unreached).initialize_payment(request(callback_url=None))


def test_initialize_accepted_maps_to_requires_action_redirect():
    """Ships via PawaPay's Payment Page, not the direct push API -- returns a real URL so
    every consuming app's existing Paystack-style REDIRECT handling just works."""
    captured = {}

    def handler(http_request):
        captured["body"] = json.loads(http_request.content)
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?token=abc"})

    attempt_id = uuid.uuid4()
    result = processor(handler).initialize_payment(request(attempt_id=attempt_id))

    assert captured["body"]["returnUrl"] == "https://go.diddifree.com/payments/return"
    assert captured["body"]["phoneNumber"] == "2250503456789"
    assert captured["body"]["country"] == "CIV"
    assert captured["body"]["amountDetails"] == {"amount": "5000", "currency": "XOF"}
    assert captured["body"]["depositId"] == str(attempt_id)
    assert result.status == AttemptStatus.REQUIRES_ACTION
    assert result.provider_reference == str(attempt_id)
    assert result.next_action.type == NextActionType.REDIRECT
    assert result.next_action.url == "https://paywith.pawapay.io/v2?token=abc"


def test_initialize_is_idempotent_on_retry_same_attempt_id():
    """Unlike the wallet's fresh-uuid4-per-call, depositId is derived from attempt_id so a
    retried HTTP call resubmits the same session instead of minting a new one."""
    seen_deposit_ids = set()

    def handler(http_request):
        seen_deposit_ids.add(json.loads(http_request.content)["depositId"])
        return httpx.Response(200, json={"redirectUrl": "https://paywith.pawapay.io/v2?x"})

    attempt_id = uuid.uuid4()
    req = request(attempt_id=attempt_id)
    processor(handler).initialize_payment(req)
    processor(handler).initialize_payment(req)

    assert seen_deposit_ids == {str(attempt_id)}


def test_initialize_missing_redirect_url_maps_to_failed():
    def handler(http_request):
        return httpx.Response(200, json={"message": "something went wrong"})

    result = processor(handler).initialize_payment(request())

    assert result.status == AttemptStatus.FAILED
    assert result.failure_code == "PAWAPAY_PAYMENT_PAGE_REJECTED"


def test_initialize_transport_error_raises_processor_call_uncertain():
    def handler(http_request):
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(ProcessorCallUncertain):
        processor(handler).initialize_payment(request())


def test_verify_payment_completed():
    def handler(http_request):
        return httpx.Response(
            200,
            json={
                "status": "FOUND",
                "data": {
                    "depositId": "dep-1",
                    "status": "COMPLETED",
                    "amount": "5000.00",
                    "currency": "XOF",
                },
            },
        )

    result = processor(handler).verify_payment("dep-1")

    assert result.status == AttemptStatus.SUCCEEDED
    assert result.amount == 5_000
    assert result.currency == "XOF"


def test_verify_payment_still_processing():
    def handler(http_request):
        return httpx.Response(
            200,
            json={"status": "FOUND", "data": {"depositId": "dep-2", "status": "SUBMITTED"}},
        )

    result = processor(handler).verify_payment("dep-2")

    assert result.status == AttemptStatus.PROCESSING


def test_verify_payment_failed_captures_failure_reason():
    """Regression: an asynchronously-discovered failure (found via polling, not the
    immediate REJECTED response) must still carry the real failureReason, not just a
    generic UNKNOWN/PAWAPAY_VERIFICATION_FAILED -- verified against the real sandbox
    shape for a RECIPIENT_NOT_FOUND payout, same failureReason shape applies here."""

    def handler(http_request):
        return httpx.Response(
            200,
            json={
                "status": "FOUND",
                "data": {
                    "depositId": "dep-3",
                    "status": "FAILED",
                    "failureReason": {
                        "failureCode": "RECIPIENT_NOT_FOUND",
                        "failureMessage": "The recipient does not have an account.",
                    },
                },
            },
        )

    result = processor(handler).verify_payment("dep-3")

    assert result.status == AttemptStatus.FAILED
    assert result.failure_code == "RECIPIENT_NOT_FOUND"
    assert result.failure_message == "The recipient does not have an account."


def test_verify_payment_not_found_is_still_pending_not_a_failure():
    """Verified live: with the Payment Page flow, the deposit genuinely does not exist in
    PawaPay's system until the customer opens and acts on the page -- NOT_FOUND here is the
    normal pre-completion state, not a verification failure."""

    def handler(http_request):
        return httpx.Response(200, json={"status": "NOT_FOUND"})

    result = processor(handler).verify_payment("dep-missing")

    assert result.status == AttemptStatus.PROCESSING
    assert result.failure_code is None


def test_verify_payment_http_error_is_a_real_failure():
    def handler(http_request):
        return httpx.Response(500, json={})

    result = processor(handler).verify_payment("dep-1")

    assert result.status == AttemptStatus.UNKNOWN
    assert result.failure_code == "PAWAPAY_VERIFICATION_FAILED"


def test_parse_webhook_rejects_invalid_deposit_payload():
    with pytest.raises(ProcessorWebhookRejected, match="depositId"):
        processor(lambda r: httpx.Response(200)).parse_webhook(b"{}", {})


def test_parse_deposit_webhook_normalizes_official_callback_without_pii():
    deposit_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "depositId": deposit_id,
            "status": "COMPLETED",
            "requestedAmount": "5000",
            "depositedAmount": "5000",
            "currency": "XOF",
            "country": "CIV",
            "payer": {"address": {"value": "225000000000"}},
        }
    ).encode()

    event = processor(lambda r: httpx.Response(200)).parse_deposit_webhook(body, {})

    assert event.event_key == f"deposit:{deposit_id}:completed"
    assert event.status == AttemptStatus.SUCCEEDED
    assert event.amount == 5_000
    assert event.currency == "XOF"
    assert "payer" not in event.sanitized_payload
    assert "225000000000" not in json.dumps(event.sanitized_payload)


def test_parse_refund_webhook_normalizes_official_callback():
    refund_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "refundId": refund_id,
            "status": "COMPLETED",
            "amount": "5000",
            "currency": "XOF",
            "country": "CIV",
        }
    ).encode()

    event = processor(lambda r: httpx.Response(200)).parse_refund_webhook(body, {})

    assert event.event_key == f"refund:{refund_id}:completed"
    assert event.status == RefundStatus.SUCCEEDED
    assert event.amount == 5_000
    assert event.currency == "XOF"


def test_parse_payout_webhook_normalizes_official_callback_without_pii():
    payout_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "payoutId": payout_id,
            "status": "COMPLETED",
            "amount": "5000",
            "currency": "XOF",
            "country": "CIV",
            "recipient": {"accountDetails": {"phoneNumber": "225000000000"}},
            "providerTransactionId": "provider-tx-1",
        }
    ).encode()

    event = processor(lambda r: httpx.Response(200)).parse_payout_webhook(body, {})

    assert event.event_key == f"payout:{payout_id}:completed"
    assert event.status == PayoutStatus.SUCCEEDED
    assert event.amount == 5_000
    assert event.currency == "XOF"
    assert "recipient" not in event.sanitized_payload
    assert "225000000000" not in json.dumps(event.sanitized_payload)


def test_parse_payout_webhook_rejects_unknown_status():
    body = json.dumps(
        {
            "payoutId": str(uuid.uuid4()),
            "status": "UNKNOWN",
            "amount": "5000",
            "currency": "XOF",
        }
    ).encode()

    with pytest.raises(ProcessorWebhookRejected, match="unsupported"):
        processor(lambda r: httpx.Response(200)).parse_payout_webhook(body, {})


def test_parse_payout_webhook_verifies_signed_callback(monkeypatch):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    payout_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "payoutId": payout_id,
            "status": "COMPLETED",
            "amount": "5000",
            "currency": "XOF",
        },
        separators=(",", ":"),
    ).encode()
    callback_url = "https://pay-api-staging.diddifree.com/payfund/v1/webhooks/pawapay/payouts"
    content_digest = "sha-512=:" + base64.b64encode(hashlib.sha512(body).digest()).decode() + ":"
    signature_date = str(int(time.time()))
    signature_params = (
        '("@method" "@authority" "@path" "signature-date" "content-digest" "content-type")'
        f';alg="ecdsa-p256-sha256";created={signature_date};expires={int(time.time()) + 300};keyid="key-1"'
    )
    signature_base = "\n".join(
        [
            '"@method": POST',
            '"@authority": pay-api-staging.diddifree.com',
            '"@path": /payfund/v1/webhooks/pawapay/payouts',
            f'"signature-date": {signature_date}',
            f'"content-digest": {content_digest}',
            '"content-type": application/json',
            f'"@signature-params": {signature_params}',
        ]
    ).encode()
    private_key = ec.generate_private_key(ec.SECP256R1())
    signature = private_key.sign(signature_base, ec.ECDSA(hashes.SHA256()))
    public_key = (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    signed_processor = PawapayPaymentProcessor(
        api_token="sandbox-token-not-real",
        base_url="https://api.pawapay.test",
        callback_url=callback_url,
        callback_signature_required=True,
    )
    monkeypatch.setattr(
        signed_processor,
        "_fetch_callback_public_keys",
        lambda: httpx.Response(200, json=[{"id": "key-1", "key": public_key}]),
    )
    headers = {
        "Content-Type": "application/json",
        "Content-Digest": content_digest,
        "Signature-Date": signature_date,
        "Signature-Input": f"sig-pp={signature_params}",
        "Signature": "sig-pp=:" + base64.b64encode(signature).decode() + ":",
    }

    event = signed_processor.parse_payout_webhook(body, headers)

    assert event.status == PayoutStatus.SUCCEEDED


def test_parse_payout_webhook_accepts_sha256_signed_callback(monkeypatch):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    payout_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "payoutId": payout_id,
            "status": "COMPLETED",
            "amount": "5000",
            "currency": "XOF",
        },
        separators=(",", ":"),
    ).encode()
    callback_url = "https://pay-api-staging.diddifree.com/payfund/v1/webhooks/pawapay/payouts"
    content_digest = "sha-256=:" + base64.b64encode(hashlib.sha256(body).digest()).decode() + ":"
    signature_date = str(int(time.time()))
    signature_params = (
        '("@method" "@authority" "@path" "signature-date" "content-digest" "content-type")'
        f';alg="ecdsa-p256-sha256";created={signature_date};expires={int(time.time()) + 300};keyid="key-1"'
    )
    signature_base = "\n".join(
        [
            '"@method": POST',
            '"@authority": pay-api-staging.diddifree.com',
            '"@path": /payfund/v1/webhooks/pawapay/payouts',
            f'"signature-date": {signature_date}',
            f'"content-digest": {content_digest}',
            '"content-type": application/json',
            f'"@signature-params": {signature_params}',
        ]
    ).encode()
    private_key = ec.generate_private_key(ec.SECP256R1())
    signature = private_key.sign(signature_base, ec.ECDSA(hashes.SHA256()))
    public_key = (
        private_key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    signed_processor = PawapayPaymentProcessor(
        api_token="sandbox-token-not-real",
        base_url="https://api.pawapay.test",
        callback_url=callback_url,
        callback_signature_required=True,
    )
    monkeypatch.setattr(
        signed_processor,
        "_fetch_callback_public_keys",
        lambda: httpx.Response(200, json=[{"id": "key-1", "key": public_key}]),
    )
    headers = {
        "Content-Type": "application/json",
        "Content-Digest": content_digest,
        "Signature-Date": signature_date,
        "Signature-Input": f"sig-pp={signature_params}",
        "Signature": "sig-pp=:" + base64.b64encode(signature).decode() + ":",
    }

    event = signed_processor.parse_payout_webhook(body, headers)

    assert event.status == PayoutStatus.SUCCEEDED


def test_signed_callback_preserves_trailing_slash_in_callback_url():
    processor_with_slash = PawapayPaymentProcessor(
        api_token="sandbox-token-not-real",
        callback_url="https://example.com/webhook/",
    )

    assert processor_with_slash.callback_url == "https://example.com/webhook/"


def refund_request(**overrides):
    values = {
        "refund_id": uuid.uuid4(),
        "provider_reference": "dep-1",
        "money": Money(1_000),
    }
    values.update(overrides)
    return RefundRequest(**values)


def test_refund_payment_accepted_maps_to_processing():
    captured = {}

    def handler(http_request):
        captured["url"] = str(http_request.url)
        captured["body"] = json.loads(http_request.content)
        return httpx.Response(
            200, json={"refundId": captured["body"]["refundId"], "status": "ACCEPTED"}
        )

    refund_id = uuid.uuid4()
    result = processor(handler).refund_payment(
        refund_request(refund_id=refund_id, provider_reference="dep-42")
    )

    assert captured["url"].endswith("/v2/refunds")
    assert captured["body"]["depositId"] == "dep-42"
    assert captured["body"]["amount"] == "1000"
    assert captured["body"]["currency"] == "XOF"
    assert result.status == RefundStatus.PROCESSING
    assert result.provider_reference == str(refund_id)


def test_refund_payment_rejected_maps_to_failed():
    def handler(http_request):
        return httpx.Response(
            200,
            json={
                "refundId": json.loads(http_request.content)["refundId"],
                "status": "REJECTED",
                "failureReason": {
                    "failureCode": "REFUND_AMOUNT_TOO_HIGH",
                    "failureMessage": "Refund amount exceeds deposit amount.",
                },
            },
        )

    result = processor(handler).refund_payment(refund_request())

    assert result.status == RefundStatus.FAILED
    assert result.failure_code == "PAWAPAY_REFUND_REJECTED"


def test_refund_payment_transport_error_raises_processor_call_uncertain():
    def handler(http_request):
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(ProcessorCallUncertain):
        processor(handler).refund_payment(refund_request())


def payout_request(**overrides):
    values = {
        "payout_id": uuid.uuid4(),
        "business_reference": "diddifood:order:1:restaurant-payout:v1",
        "beneficiary_reference": "restaurant:rest-7",
        "money": Money(5_000),
        "idempotency_key": "payout-1",
        "destination": {"type": "mobile_money", "phone": "+2250503456789", "network": "mtn"},
    }
    values.update(overrides)
    return PayoutRequest(**values)


def test_create_payout_accepted_maps_to_processing():
    captured = {}

    def handler(http_request):
        captured["url"] = str(http_request.url)
        captured["body"] = json.loads(http_request.content)
        return httpx.Response(
            200, json={"payoutId": captured["body"]["payoutId"], "status": "ACCEPTED"}
        )

    payout_id = uuid.uuid4()
    result = processor(handler).create_payout(payout_request(payout_id=payout_id))

    assert captured["url"].endswith("/v2/payouts")
    assert captured["body"]["recipient"]["accountDetails"]["provider"] == "MTN_MOMO_CIV"
    assert captured["body"]["recipient"]["accountDetails"]["phoneNumber"] == "2250503456789"
    assert captured["body"]["amount"] == "5000"
    assert captured["body"]["payoutId"] == str(payout_id)
    assert result.status == PayoutStatus.PROCESSING
    assert result.provider_reference == str(payout_id)


def test_create_payout_rejects_non_mobile_money_destination():
    def unreached(request):
        raise AssertionError("must not call pawapay for an unsupported destination type")

    with pytest.raises(ProcessorRequestRejected, match="mobile_money"):
        processor(unreached).create_payout(
            payout_request(destination={"type": "bank_transfer", "account_number": "123"})
        )


def test_create_payout_rejects_missing_phone():
    def unreached(request):
        raise AssertionError("must not call pawapay without a phone number")

    with pytest.raises(ProcessorRequestRejected, match="phone"):
        processor(unreached).create_payout(
            payout_request(destination={"type": "mobile_money", "network": "mtn"})
        )


def test_create_payout_rejected_maps_to_failed():
    def handler(http_request):
        return httpx.Response(
            200,
            json={
                "payoutId": json.loads(http_request.content)["payoutId"],
                "status": "REJECTED",
                "failureReason": {
                    "failureCode": "AMOUNT_OUT_OF_BOUNDS",
                    "failureMessage": "Amount out of bounds",
                },
            },
        )

    result = processor(handler).create_payout(payout_request())

    assert result.status == PayoutStatus.FAILED
    assert result.failure_code == "PAWAPAY_PAYOUT_REJECTED"


def test_create_payout_transport_error_raises_processor_call_uncertain():
    def handler(http_request):
        raise httpx.ConnectTimeout("timed out")

    with pytest.raises(ProcessorCallUncertain):
        processor(handler).create_payout(payout_request())


def test_verify_payout_completed():
    def handler(http_request):
        return httpx.Response(
            200,
            json={"status": "FOUND", "data": {"payoutId": "pay-1", "status": "COMPLETED"}},
        )

    result = processor(handler).verify_payout("pay-1")

    assert result.status == PayoutStatus.SUCCEEDED


def test_verify_payout_failed_captures_failure_reason():
    """Regression, verified against a real sandbox call (RECIPIENT_NOT_FOUND payout):
    verify_payout must surface the real failureReason, not just a generic failure."""

    def handler(http_request):
        return httpx.Response(
            200,
            json={
                "status": "FOUND",
                "data": {
                    "payoutId": "pay-2",
                    "status": "FAILED",
                    "failureReason": {
                        "failureCode": "RECIPIENT_NOT_FOUND",
                        "failureMessage": (
                            "The recipient does not have an account with "
                            "'MTN_MOMO_CIV' or it is not active."
                        ),
                    },
                },
            },
        )

    result = processor(handler).verify_payout("pay-2")

    assert result.status == PayoutStatus.FAILED
    assert result.failure_code == "RECIPIENT_NOT_FOUND"
    assert "does not have an account" in result.failure_message


def test_verify_payout_not_found():
    def handler(http_request):
        return httpx.Response(200, json={"status": "NOT_FOUND"})

    result = processor(handler).verify_payout("pay-missing")

    assert result.status == PayoutStatus.PROCESSING
    assert result.failure_code == "PAWAPAY_VERIFICATION_FAILED"


# -- verify_refund (ticket 023: finish refunds whose callback was lost) ---------------


def _refund_lookup(body, status_code=200):
    def handler(http_request):
        assert http_request.method == "GET"
        assert http_request.url.path == "/v2/refunds/77a83e4a-7856-40fb-a286-c5a50635f612"
        return httpx.Response(status_code, json=body)

    return processor(handler).verify_refund("77a83e4a-7856-40fb-a286-c5a50635f612")


def test_verify_refund_completed_is_succeeded_with_amount():
    result = _refund_lookup(
        {
            "status": "FOUND",
            "data": {
                "refundId": "77a83e4a-7856-40fb-a286-c5a50635f612",
                "status": "COMPLETED",
                "amount": "400.00",
                "currency": "XOF",
            },
        }
    )

    assert result.status == RefundStatus.SUCCEEDED
    assert result.amount == 400
    assert result.currency == "XOF"
    assert result.provider_status == "completed"


def test_verify_refund_failed_carries_the_reason():
    result = _refund_lookup(
        {
            "status": "FOUND",
            "data": {
                "status": "FAILED",
                "amount": "400",
                "currency": "XOF",
                "failureReason": {
                    "failureCode": "RECIPIENT_NOT_FOUND",
                    "failureMessage": "no wallet",
                },
            },
        }
    )

    assert result.status == RefundStatus.FAILED
    assert result.failure_code == "RECIPIENT_NOT_FOUND"


@pytest.mark.parametrize(
    "provider_status", ["ACCEPTED", "ENQUEUED", "PROCESSING", "IN_RECONCILIATION", "NEW_WORD"]
)
def test_verify_refund_unfinished_keeps_waiting(provider_status):
    result = _refund_lookup({"status": "FOUND", "data": {"status": provider_status}})

    assert result.status == RefundStatus.PROCESSING


def test_verify_refund_not_found_or_error_keeps_waiting():
    assert _refund_lookup({"status": "NOT_FOUND"}).status == RefundStatus.PROCESSING
    assert _refund_lookup({"status": "REJECTED"}, status_code=500).provider_status == "http_500"


def test_verify_refund_network_error_is_uncertain():
    def handler(http_request):
        raise httpx.ConnectError("down")

    with pytest.raises(ProcessorCallUncertain):
        processor(handler).verify_refund("77a83e4a-7856-40fb-a286-c5a50635f612")
