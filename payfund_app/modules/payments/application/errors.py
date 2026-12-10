"""Application-level payment orchestration errors."""


class PaymentApplicationError(Exception):
    pass


class PaymentNotFound(PaymentApplicationError):
    pass


class PaymentVerificationFailed(PaymentApplicationError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class IdempotencyConflict(PaymentApplicationError):
    pass


class PaymentOperationConflict(PaymentApplicationError):
    pass


class PersistenceConflict(PaymentApplicationError):
    pass


class PayoutFeeChanged(PaymentApplicationError):
    """The fee the module showed (expected_fee) is not the fee DiddiPay would take now."""

    def __init__(self, *, expected_fee: int, fee: int) -> None:
        super().__init__(f"payout fee changed: expected {expected_fee}, now {fee}")
        self.expected_fee = expected_fee
        self.fee = fee


class PayoutAmountBelowFee(PaymentApplicationError):
    """The fee would take the whole amount: the beneficiary would receive nothing."""

    def __init__(self, *, amount: int, fee: int) -> None:
        super().__init__(f"payout amount {amount} does not cover the fee {fee}")
        self.amount = amount
        self.fee = fee


class ProcessorRequestRejected(PaymentApplicationError):
    pass


class ProcessorCallUncertain(PaymentApplicationError):
    def __init__(self, provider_reference: str, message: str) -> None:
        super().__init__(message)
        self.provider_reference = provider_reference


class ProcessorWebhookRejected(PaymentApplicationError):
    pass


class CallbackDeliveryFailed(PaymentApplicationError):
    """The receiving module did not durably accept an outbox event."""
