"""Ticket 228: stable failure_reason from processor-specific failure codes."""

from types import SimpleNamespace

import pytest

from payfund_app.modules.payments.application.payouts import PayoutUseCases
from payfund_app.modules.payments.domain.failure_reasons import FailureReason, failure_reason
from payfund_app.modules.payments.presentation import payout_router


@pytest.mark.parametrize(
    ("code", "provider_status", "expected"),
    [
        ("INSUFFICIENT_BALANCE", None, "insufficient_funds"),
        ("PAYMENT_NOT_APPROVED", None, "cancelled_by_user"),
        ("PAYER_NOT_FOUND", None, "invalid_phone"),
        ("RECIPIENT_NOT_FOUND", None, "invalid_phone"),
        ("WALLET_LIMIT_REACHED", None, "operator_refused"),
        ("PAYER_LIMIT_REACHED", None, "operator_refused"),
        ("PROVIDER_TEMPORARILY_UNAVAILABLE", None, "network_unavailable"),
        ("PAWAPAY_WALLET_OUT_OF_FUNDS", None, "processor_error"),
        ("PROCESSOR_UNCERTAIN", None, "processor_error"),
        ("PAWAPAY_PAYMENT_PAGE_REJECTED", None, "processor_error"),
        ("PAYSTACK_VERIFICATION_FAILED", None, "processor_error"),
        ("PAWAPAY_RESPONSE_INVALID", None, "processor_error"),
        (None, "abandoned", "expired"),
        ("UNSPECIFIED_FAILURE", None, "unknown"),
        ("UNKNOWN_ERROR", None, "unknown"),
        ("SOMETHING_NEW", None, "unknown"),
        (None, "failed", "unknown"),
        (None, None, "unknown"),
        ("insufficient_balance", None, "insufficient_funds"),
    ],
)
def test_failed_maps_to_a_stable_reason(code, provider_status, expected):
    assert failure_reason("failed", code, provider_status) == expected


@pytest.mark.parametrize("status", ["succeeded", "processing", "requires_action", "cancelled"])
def test_no_reason_unless_failed(status):
    assert failure_reason(status, "INSUFFICIENT_BALANCE", "abandoned") is None


def test_every_reason_is_in_the_documented_list():
    documented = {
        "insufficient_funds",
        "cancelled_by_user",
        "operator_refused",
        "expired",
        "invalid_phone",
        "network_unavailable",
        "processor_error",
        "unknown",
    }
    assert {reason.value for reason in FailureReason} == documented


def _payout(status):
    return SimpleNamespace(
        id="00000000-0000-0000-0000-000000000001",
        client_id="diddifood",
        business_reference="ref",
        beneficiary_reference="restaurant:1",
        destination=None,
        money=SimpleNamespace(amount=4500, currency="XOF"),
        fee=0,
        net_money=SimpleNamespace(amount=4500, currency="XOF"),
        status=status,
        processor="pawapay",
        provider_status="FAILED",
        failure_code="RECIPIENT_NOT_FOUND",
        metadata={},
        created_at="2026-12-02T00:00:00Z",
        updated_at="2026-12-02T00:00:00Z",
    )


def test_payout_event_and_response_carry_the_reason():
    captured = []
    use_cases = PayoutUseCases.__new__(PayoutUseCases)
    use_cases.outbox = SimpleNamespace(enqueue=lambda **values: captured.append(values))
    use_cases._enqueue_status(_payout("failed"))
    assert captured[0]["event_type"] == "payout.failed"
    assert captured[0]["payload"]["failure_reason"] == "invalid_phone"

    response = payout_router._response(SimpleNamespace(payout=_payout("failed")))
    assert response.failure_reason == "invalid_phone"
    assert (
        payout_router._response(SimpleNamespace(payout=_payout("succeeded"))).failure_reason is None
    )
