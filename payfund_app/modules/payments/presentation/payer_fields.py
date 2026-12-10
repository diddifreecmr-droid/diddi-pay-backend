"""Payer field rules for mobile money (ticket 227, PM decision 2026-12-02).

The caller always names the operator (``network``), DiddiPay never guesses it, and
phones are E.164. Behind ``PAYMENT_STRICT_PAYER_FIELDS``: off, a request that breaks
a rule is still accepted and logged (``payment.payer_fields_missing``, without the
phone value) so we can see which module still has to follow; on, it gets a 422.
"""

from __future__ import annotations

import re

from payfund_app.core.config import get_settings
from payfund_app.core.errors import UnprocessableEntity
from payfund_app.shared_kernel.infra.logging import emit

E164_PHONE = re.compile(r"^\+[1-9]\d{7,14}$")

NETWORK_REQUIRED = "NETWORK_REQUIRED"
PHONE_INVALID_FORMAT = "PHONE_INVALID_FORMAT"

_MESSAGES = {
    NETWORK_REQUIRED: "Le reseau mobile money (network) est obligatoire pour channel=mobile_money.",
    PHONE_INVALID_FORMAT: "Le numero de telephone doit etre au format E.164, par exemple +2250700000000.",
}


def _problems(
    *, channel: str | None, network: str | None, phone: str | None
) -> list[tuple[str, str]]:
    problems: list[tuple[str, str]] = []
    if channel == "mobile_money" and not network:
        problems.append((NETWORK_REQUIRED, "network"))
    if phone is not None and not E164_PHONE.fullmatch(phone):
        problems.append((PHONE_INVALID_FORMAT, "phone"))
    return problems


def enforce_payer_fields(
    *,
    flow: str,
    client_id: str,
    business_reference: str,
    channel: str | None,
    network: str | None,
    phone: str | None,
    phone_field: str,
) -> None:
    """Raise 422 (strict) or log a warning (default) when a payer rule is broken."""
    problems = _problems(channel=channel, network=network, phone=phone)
    if not problems:
        return
    strict = get_settings().payment_strict_payer_fields
    fields = [phone_field if field == "phone" else field for _, field in problems]
    emit(
        "warning",
        "payment.payer_fields_missing",
        flow=flow,
        client_id=client_id,
        business_reference=business_reference,
        fields=fields,
        codes=[code for code, _ in problems],
        strict=strict,
    )
    if strict:
        code, field = problems[0]
        raise UnprocessableEntity(
            _MESSAGES[code],
            code=code,
            details={"field": phone_field if field == "phone" else field},
        )
