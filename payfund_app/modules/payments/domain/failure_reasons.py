"""Stable failure reason shown to users (ticket 228, PM decision 2026-12-02 point 5).

`failure_code` stays processor-specific (for support); `failure_reason` is the small fixed list
an app can translate. Computed from what is already stored (failure_code, provider_status), so
no database change. The list may grow: consumers must treat an unknown value as `unknown`.

PawaPay codes: API v2 failure codes (docs.pawapay.io/v2/docs/failure_codes and the deposit,
payout and refund status schemas, read 2026-12-02).
"""

from __future__ import annotations

from enum import StrEnum


class FailureReason(StrEnum):
    INSUFFICIENT_FUNDS = "insufficient_funds"
    CANCELLED_BY_USER = "cancelled_by_user"
    OPERATOR_REFUSED = "operator_refused"
    EXPIRED = "expired"
    INVALID_PHONE = "invalid_phone"
    NETWORK_UNAVAILABLE = "network_unavailable"
    PROCESSOR_ERROR = "processor_error"
    UNKNOWN = "unknown"


_BY_CODE: dict[str, FailureReason] = {
    # Customer side (PawaPay v2)
    "INSUFFICIENT_BALANCE": FailureReason.INSUFFICIENT_FUNDS,
    "PAYMENT_NOT_APPROVED": FailureReason.CANCELLED_BY_USER,
    "PAYER_NOT_FOUND": FailureReason.INVALID_PHONE,
    "RECIPIENT_NOT_FOUND": FailureReason.INVALID_PHONE,
    "INVALID_PHONE_NUMBER": FailureReason.INVALID_PHONE,
    "PAYER_LIMIT_REACHED": FailureReason.OPERATOR_REFUSED,
    "WALLET_LIMIT_REACHED": FailureReason.OPERATOR_REFUSED,
    "PAYMENT_IN_PROGRESS": FailureReason.OPERATOR_REFUSED,
    "AMOUNT_OUT_OF_BOUNDS": FailureReason.OPERATOR_REFUSED,
    # DiddiPay gave up on a page the customer never completed (ticket 022)
    "PAYMENT_PAGE_EXPIRED": FailureReason.EXPIRED,
    # DiddiPay got no final answer from the provider within 2 hours (ticket 656)
    "PAYMENT_VERIFICATION_TIMEOUT": FailureReason.EXPIRED,
    # Operator / network side
    "PROVIDER_TEMPORARILY_UNAVAILABLE": FailureReason.NETWORK_UNAVAILABLE,
    "INVALID_PROVIDER": FailureReason.NETWORK_UNAVAILABLE,
    "DEPOSITS_NOT_ALLOWED": FailureReason.NETWORK_UNAVAILABLE,
    "PAYOUTS_NOT_ALLOWED": FailureReason.NETWORK_UNAVAILABLE,
    "REFUNDS_NOT_ALLOWED": FailureReason.NETWORK_UNAVAILABLE,
    # Our side or the processor's (not the user's fault)
    "PAWAPAY_WALLET_OUT_OF_FUNDS": FailureReason.PROCESSOR_ERROR,
    "MANUALLY_CANCELLED": FailureReason.PROCESSOR_ERROR,
    "PROCESSOR_UNCERTAIN": FailureReason.PROCESSOR_ERROR,
    "PROCESSOR_REQUEST_REJECTED": FailureReason.PROCESSOR_ERROR,
    # The provider gave no reason
    "UNSPECIFIED_FAILURE": FailureReason.UNKNOWN,
    "UNKNOWN_ERROR": FailureReason.UNKNOWN,
}

# DiddiPay's own adapter codes: <PROCESSOR>_<what>_REJECTED / _FAILED / _INVALID.
_PROCESSOR_ERROR_SUFFIXES = ("_REJECTED", "_FAILED", "_INVALID")

# Raw provider statuses that already say why (Paystack `abandoned` = page never completed).
_BY_PROVIDER_STATUS: dict[str, FailureReason] = {
    "abandoned": FailureReason.EXPIRED,
}


def failure_reason(
    status: object, failure_code: str | None, provider_status: str | None = None
) -> str | None:
    """`None` unless `status` is failed; otherwise one FailureReason value."""
    if str(status) != "failed":
        return None
    code = (failure_code or "").strip().upper()
    if code in _BY_CODE:
        return _BY_CODE[code].value
    by_status = _BY_PROVIDER_STATUS.get((provider_status or "").strip().lower())
    if by_status is not None:
        return by_status.value
    if code.endswith(_PROCESSOR_ERROR_SUFFIXES):
        return FailureReason.PROCESSOR_ERROR.value
    return FailureReason.UNKNOWN.value
