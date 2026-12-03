"""Paystack adapter for provider-neutral PaymentIntent collections."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any

import httpx

from payfund_app.core.observability.business_metrics import observe_provider_call
from payfund_app.modules.payments.application.errors import (
    ProcessorCallUncertain,
    ProcessorRequestRejected,
    ProcessorWebhookRejected,
)
from payfund_app.shared_kernel.money_rounding import round_money_from_subunits
from payfund_app.modules.payments.application.ports import (
    InitializePaymentRequest,
    PaymentDirection,
    ProcessorCapabilities,
    ProviderEvent,
    ProviderResult,
    RefundRequest,
    RefundResult,
    WebhookKind,
)
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    NextAction,
    NextActionType,
    RefundStatus,
)


class PaystackPaymentProcessor:
    _XOF_SUBUNIT_FACTOR = 100

    name = "paystack"
    capabilities = ProcessorCapabilities(
        currencies=frozenset({"XOF"}),
        # REFUND: refund_payment calls POST /refund (it always did; the flag was missing).
        directions=frozenset({PaymentDirection.COLLECTION, PaymentDirection.REFUND}),
        channels=frozenset({"mobile_money", "card"}),
        # Hosted checkout lets the payer choose the available Mobile Money network.
        networks=frozenset(),
        # charge.* events only. Paystack refund.* events are not consumed yet (ticket 023).
        webhooks=frozenset({WebhookKind.PAYMENT}),
        # GET /refund/{id} (numeric id returned by POST /refund, stored as provider_reference).
        refund_verification=True,
    )

    def __init__(
        self,
        *,
        secret_key: str,
        base_url: str = "https://api.paystack.co",
        client: httpx.Client | None = None,
        webhook_secret: str | None = None,
    ) -> None:
        if not secret_key:
            raise ValueError("PAYSTACK_SECRET_KEY is required in paystack processor mode")
        self._secret_key = secret_key
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._webhook_secret = webhook_secret or secret_key

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._secret_key}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        operation = (
            "initialize"
            if path == "/transaction/initialize"
            else "verify"
            if path.startswith("/transaction/verify/")
            else "refund"
            if path == "/refund" or path.startswith("/refund/")
            else "unknown"
        )
        started_at = time.perf_counter()
        try:
            if self._client is not None:
                response = self._client.request(method, path, headers=self._headers, **kwargs)
            else:
                with httpx.Client(base_url=self._base_url, timeout=15.0) as client:
                    response = client.request(method, path, headers=self._headers, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError):
            observe_provider_call(
                provider=self.name,
                operation=operation,
                outcome="transport_error",
                duration_seconds=time.perf_counter() - started_at,
            )
            raise
        observe_provider_call(
            provider=self.name,
            operation=operation,
            outcome="http_error" if response.status_code >= 400 else "returned",
            duration_seconds=time.perf_counter() - started_at,
        )
        return response

    def initialize_payment(self, request: InitializePaymentRequest) -> ProviderResult:
        if not request.customer_email:
            raise ProcessorRequestRejected("customer_email is required by Paystack checkout")

        reference = f"dpi_{request.attempt_id.hex}"
        metadata: dict[str, Any] = {
            "payment_intent_id": str(request.payment_intent_id),
            "payment_attempt_id": str(request.attempt_id),
            "business_reference": request.business_reference,
            "requested_network": request.network,
            **dict(request.metadata),
        }
        payload: dict[str, Any] = {
            "email": request.customer_email,
            "amount": self._to_paystack_amount(request.money.amount, request.money.currency),
            "currency": request.money.currency,
            "reference": reference,
            "metadata": metadata,
        }
        if request.callback_url:
            payload["callback_url"] = request.callback_url
        if request.channel:
            payload["channels"] = [request.channel]

        try:
            response = self._request("POST", "/transaction/initialize", json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProcessorCallUncertain(
                reference, "Paystack initialization outcome is unknown"
            ) from exc

        body = self._json(response)
        if response.status_code >= 400 or not body.get("status"):
            return ProviderResult(
                provider_reference=reference,
                status=AttemptStatus.FAILED,
                provider_status=f"http_{response.status_code}",
                failure_code="PAYSTACK_INITIALIZATION_FAILED",
                failure_message=str(body.get("message") or "Paystack rejected the payment")[:255],
            )
        data = body.get("data") or {}
        provider_reference = str(data.get("reference") or reference)
        authorization_url = data.get("authorization_url")
        if not authorization_url:
            return ProviderResult(
                provider_reference=provider_reference,
                status=AttemptStatus.UNKNOWN,
                provider_status="invalid_response",
                failure_code="PAYSTACK_RESPONSE_INVALID",
                failure_message="Paystack did not return an authorization URL",
            )
        return ProviderResult(
            provider_reference=provider_reference,
            status=AttemptStatus.REQUIRES_ACTION,
            provider_status="initialized",
            next_action=NextAction(NextActionType.REDIRECT, url=str(authorization_url)),
        )

    def verify_payment(self, provider_reference: str) -> ProviderResult:
        try:
            response = self._request("GET", f"/transaction/verify/{provider_reference}")
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProcessorCallUncertain(
                provider_reference, "Paystack verification is unavailable"
            ) from exc
        body = self._json(response)
        if response.status_code >= 400 or not body.get("status"):
            return ProviderResult(
                provider_reference=provider_reference,
                status=AttemptStatus.UNKNOWN,
                provider_status=f"http_{response.status_code}",
                failure_code="PAYSTACK_VERIFICATION_FAILED",
                failure_message=str(body.get("message") or "Paystack verification failed")[:255],
            )
        data = body.get("data") or {}
        provider_status = str(data.get("status") or "unknown").lower()
        status = self._normalize_status(provider_status)
        try:
            amount = self._from_paystack_amount(data.get("amount"), data.get("currency"))
        except ValueError as exc:
            return ProviderResult(
                provider_reference=str(data.get("reference") or provider_reference),
                status=AttemptStatus.UNKNOWN,
                provider_status="invalid_response",
                failure_code="PAYSTACK_RESPONSE_INVALID",
                failure_message=str(exc),
            )
        return ProviderResult(
            provider_reference=str(data.get("reference") or provider_reference),
            status=status,
            provider_status=provider_status,
            amount=amount,
            currency=str(data["currency"]).upper() if data.get("currency") else None,
            fee=self._from_paystack_fee(data.get("fees"), data.get("currency")),
        )

    def parse_webhook(self, raw_body: bytes, headers: Mapping[str, str]) -> ProviderEvent:
        signature = next(
            (value for key, value in headers.items() if key.lower() == "x-paystack-signature"),
            "",
        )
        expected = hmac.new(
            self._webhook_secret.encode("utf-8"), raw_body, hashlib.sha512
        ).hexdigest()
        if not signature or not hmac.compare_digest(signature, expected):
            raise ProcessorWebhookRejected("invalid Paystack webhook signature")
        try:
            payload = json.loads(raw_body)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProcessorWebhookRejected("invalid Paystack webhook JSON") from exc
        if not isinstance(payload, dict):
            raise ProcessorWebhookRejected("invalid Paystack webhook payload")

        event_type = str(payload.get("event") or "unknown")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        reference = str(data.get("reference")) if data.get("reference") else None
        provider_status = str(data.get("status") or "").lower()
        status = (
            AttemptStatus.SUCCEEDED
            if event_type == "charge.success"
            else self._normalize_status(provider_status)
            if provider_status
            else None
        )
        event_key = ":".join(
            [event_type, reference or "no-reference", provider_status or "no-status"]
        )
        sanitized = {
            "event": event_type,
            "reference": reference,
            "status": provider_status or None,
            "amount": data.get("amount"),
            "currency": data.get("currency"),
            "fees": data.get("fees"),
            "channel": data.get("channel"),
            "paid_at": data.get("paid_at"),
            "gateway_response": data.get("gateway_response"),
        }
        try:
            amount = self._from_paystack_amount(data.get("amount"), data.get("currency"))
        except ValueError as exc:
            raise ProcessorWebhookRejected(str(exc)) from exc
        return ProviderEvent(
            event_key=event_key,
            event_type=event_type,
            provider_reference=reference,
            status=status,
            amount=amount,
            currency=str(data["currency"]).upper() if data.get("currency") else None,
            fee=self._from_paystack_fee(data.get("fees"), data.get("currency")),
            sanitized_payload=sanitized,
        )

    def refund_payment(self, request: RefundRequest) -> RefundResult:
        payload = {
            "transaction": request.provider_reference,
            "amount": self._to_paystack_amount(request.money.amount, request.money.currency),
            "currency": request.money.currency,
            "merchant_note": f"DiddiPay refund {request.refund_id}",
        }
        if request.reason:
            payload["customer_note"] = request.reason
        try:
            response = self._request("POST", "/refund", json=payload)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProcessorCallUncertain(
                str(request.refund_id), "Paystack refund outcome is unknown"
            ) from exc
        body = self._json(response)
        if response.status_code >= 400 or not body.get("status"):
            return RefundResult(
                provider_reference=None,
                status=RefundStatus.FAILED,
                provider_status=f"http_{response.status_code}",
                failure_code="PAYSTACK_REFUND_FAILED",
                failure_message=str(body.get("message") or "Paystack rejected the refund")[:255],
            )
        data = body.get("data") or {}
        provider_status = str(data.get("status") or "processing").lower()
        return RefundResult(
            provider_reference=str(data.get("id")) if data.get("id") is not None else None,
            status=self._refund_status(provider_status),
            provider_status=provider_status,
        )

    @staticmethod
    def _refund_status(provider_status: str) -> RefundStatus:
        # Paystack's spec documents `status` as a free string. Only clear final words are
        # final; anything else (pending, processing, needs-attention, ...) keeps waiting.
        if provider_status in {"processed", "success", "succeeded"}:
            return RefundStatus.SUCCEEDED
        if provider_status in {"failed", "cancelled"}:
            return RefundStatus.FAILED
        return RefundStatus.PROCESSING

    def verify_refund(self, provider_reference: str) -> RefundResult:
        """Read a refund back: GET /refund/{id} (ticket 023)."""
        try:
            response = self._request("GET", f"/refund/{provider_reference}")
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProcessorCallUncertain(
                provider_reference, "Paystack refund status is unavailable"
            ) from exc
        body = self._json(response)
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        if response.status_code >= 400 or not body.get("status") or not data:
            # A failed lookup is not a failed refund: keep it pending and retry later.
            return RefundResult(
                provider_reference=provider_reference,
                status=RefundStatus.PROCESSING,
                provider_status=f"http_{response.status_code}",
            )
        provider_status = str(data.get("status") or "processing").lower()
        currency = str(data["currency"]).upper() if data.get("currency") else None
        try:
            amount = self._from_paystack_amount(data.get("amount"), data.get("currency"))
        except ValueError:
            amount = None
        return RefundResult(
            provider_reference=provider_reference,
            status=self._refund_status(provider_status),
            provider_status=provider_status,
            amount=amount,
            currency=currency,
        )

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            value = response.json()
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}

    @classmethod
    def _to_paystack_amount(cls, amount: int, currency: str) -> int:
        # Paystack requires XOF amounts multiplied by 100 despite XOF having no subunit.
        return amount * cls._XOF_SUBUNIT_FACTOR if currency.upper() == "XOF" else amount

    @classmethod
    def _from_paystack_amount(cls, value: Any, currency: Any) -> int | None:
        if value is None:
            return None
        amount = int(value)
        if str(currency or "").upper() != "XOF":
            return amount
        # Ticket 144: whole francs, nearest, .5 up; the caller still checks the result
        # against the expected amount, so a real mismatch is not hidden.
        return round_money_from_subunits(amount, cls._XOF_SUBUNIT_FACTOR)

    @classmethod
    def _from_paystack_fee(cls, value: Any, currency: Any) -> int | None:
        if value is None:
            return None
        fee = int(value)
        if str(currency or "").upper() != "XOF":
            return fee
        # Ticket 144: one money rule everywhere, nearest franc, .5 up (was: always up).
        return round_money_from_subunits(fee, cls._XOF_SUBUNIT_FACTOR)

    @staticmethod
    def _normalize_status(status: str) -> AttemptStatus:
        if status == "success":
            return AttemptStatus.SUCCEEDED
        # Ticket 022: "abandoned" means the page is not completed YET (it may still be paid),
        # not a failure. Reconciliation gives up after the page life (PAYMENT_PAGE_LIFETIME).
        if status == "abandoned":
            return AttemptStatus.REQUIRES_ACTION
        if status in {"failed", "reversed"}:
            return AttemptStatus.FAILED
        if status in {"pending", "ongoing", "processing", "queued"}:
            return AttemptStatus.PROCESSING
        return AttemptStatus.UNKNOWN
