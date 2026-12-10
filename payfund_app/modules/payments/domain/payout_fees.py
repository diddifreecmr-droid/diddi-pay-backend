"""Payout fee rule (ticket 419).

DiddiPay owns the payout fee; modules never compute it. The fee is taken from the amount the
module asks for: the module pays `amount`, the beneficiary receives `amount - fee`.

fee = max(minimum, amount * rate_bps / 10 000), whole francs, .5 up (money rule, ticket 144).
A rule of 0 / 0 means no fee.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from payfund_app.shared_kernel.money_rounding import round_money

_BPS = Decimal(10_000)


@dataclass(frozen=True, slots=True)
class PayoutFeeRule:
    rate_bps: int = 0
    minimum: int = 0

    def __post_init__(self) -> None:
        if not 0 <= self.rate_bps <= 10_000:
            raise ValueError("rate_bps must be between 0 and 10000")
        if self.minimum < 0:
            raise ValueError("minimum must not be negative")

    def fee_for(self, amount: int) -> int:
        proportional = round_money(Decimal(amount) * Decimal(self.rate_bps) / _BPS)
        return max(self.minimum, proportional)


NO_FEE = PayoutFeeRule()


@dataclass(frozen=True, slots=True)
class PayoutFeeQuote:
    amount: int
    fee: int
    rule: PayoutFeeRule

    @property
    def net_amount(self) -> int:
        return self.amount - self.fee

    @property
    def covers_fee(self) -> bool:
        """The beneficiary must receive something: a payout the fee eats whole is refused."""
        return self.fee < self.amount


def quote_payout_fee(rule: PayoutFeeRule, amount: int) -> PayoutFeeQuote:
    return PayoutFeeQuote(amount=amount, fee=rule.fee_for(amount), rule=rule)
