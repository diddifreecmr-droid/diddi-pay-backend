"""PawaPay provider callbacks: signature check, public keys and callback parsing.

Split out of pawapay_processor.py (ticket 209): PawapayPaymentProcessor inherits these methods,
so every public name is unchanged. Callbacks are signed with RFC 9421 (ecdsa-p256-sha256).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from payfund_app.modules.payments.application.errors import ProcessorWebhookRejected
from payfund_app.modules.payments.application.ports import (
    PayoutProviderEvent,
    ProviderEvent,
    RefundProviderEvent,
)
from payfund_app.modules.payments.domain import AttemptStatus, PayoutStatus, RefundStatus


class PawapayCallbacks:
    """Callback half of the PawaPay adapter. Needs, from the adapter: callback_url,
    _callback_signature_required, _public_keys_url, _public_key_cache, _public_key_lock,
    _public_keys_fetched_at, _client, _failure_reason, _parse_amount,
    _normalize_payout_status."""

    def parse_deposit_webhook(
        self,
        raw_body: bytes,
        headers,
        *,
        callback_url: str | None = None,
    ) -> ProviderEvent:
        """Validate and normalize the official PawaPay deposit callback payload."""
        self._verify_callback_signature(
            raw_body,
            headers,
            callback_url=callback_url or self.callback_url,
        )
        body = self._parse_callback_body(raw_body, operation="deposit")
        deposit_id = str(body.get("depositId") or "")
        if not deposit_id or len(deposit_id) > 160:
            raise ProcessorWebhookRejected("pawapay callback depositId is missing or invalid")

        provider_status = str(body.get("status") or "").upper()
        status = self._normalize_deposit_callback_status(provider_status)
        amount_key = "depositedAmount" if status == AttemptStatus.SUCCEEDED else "requestedAmount"
        amount_value = body.get(amount_key)
        if amount_value is None:
            amount_value = body.get("amount")
        try:
            amount = self._parse_amount(amount_value)
        except (TypeError, ValueError) as exc:
            raise ProcessorWebhookRejected("pawapay callback deposit amount is invalid") from exc
        if amount is None or amount <= 0:
            raise ProcessorWebhookRejected("pawapay callback deposit amount is required")

        currency = str(body.get("currency") or "").upper()
        if not currency:
            raise ProcessorWebhookRejected("pawapay callback deposit currency is required")

        failure_code, failure_message = (
            self._failure_reason(body) if status == AttemptStatus.FAILED else (None, None)
        )
        sanitized_payload = {
            key: body[key]
            for key in (
                "depositId",
                "status",
                "requestedAmount",
                "depositedAmount",
                "currency",
                "country",
                "correspondent",
                "created",
                "providerTransactionId",
            )
            if key in body
        }
        if failure_code or failure_message:
            sanitized_payload["failureReason"] = {
                "failureCode": failure_code,
                "failureMessage": failure_message,
            }
        return ProviderEvent(
            event_key=f"deposit:{deposit_id}:{provider_status.lower()}",
            event_type=f"deposit.{provider_status.lower()}",
            provider_reference=deposit_id,
            status=status,
            amount=amount,
            currency=currency,
            sanitized_payload=sanitized_payload,
            failure_code=failure_code,
            failure_message=failure_message,
        )

    def parse_refund_webhook(
        self,
        raw_body: bytes,
        headers,
        *,
        callback_url: str | None = None,
    ) -> RefundProviderEvent:
        """Validate and normalize the official PawaPay refund callback payload."""
        self._verify_callback_signature(
            raw_body,
            headers,
            callback_url=callback_url or self.callback_url,
        )
        body = self._parse_callback_body(raw_body, operation="refund")
        refund_id = str(body.get("refundId") or "")
        if not refund_id or len(refund_id) > 160:
            raise ProcessorWebhookRejected("pawapay callback refundId is missing or invalid")

        provider_status = str(body.get("status") or "").upper()
        status = self._normalize_refund_callback_status(provider_status)
        try:
            amount = self._parse_amount(body.get("amount"))
        except (TypeError, ValueError) as exc:
            raise ProcessorWebhookRejected("pawapay callback refund amount is invalid") from exc
        if amount is None or amount <= 0:
            raise ProcessorWebhookRejected("pawapay callback refund amount is required")
        currency = str(body.get("currency") or "").upper()
        if not currency:
            raise ProcessorWebhookRejected("pawapay callback refund currency is required")

        failure_code, failure_message = (
            self._failure_reason(body) if status == RefundStatus.FAILED else (None, None)
        )
        sanitized_payload = {
            key: body[key]
            for key in (
                "refundId",
                "status",
                "amount",
                "currency",
                "country",
                "created",
                "providerTransactionId",
            )
            if key in body
        }
        if failure_code or failure_message:
            sanitized_payload["failureReason"] = {
                "failureCode": failure_code,
                "failureMessage": failure_message,
            }
        return RefundProviderEvent(
            event_key=f"refund:{refund_id}:{provider_status.lower()}",
            event_type=f"refund.{provider_status.lower()}",
            provider_reference=refund_id,
            status=status,
            provider_status=provider_status.lower(),
            amount=amount,
            currency=currency,
            failure_code=failure_code,
            failure_message=failure_message,
            sanitized_payload=sanitized_payload,
        )

    def parse_payout_webhook(
        self,
        raw_body: bytes,
        headers,
        *,
        callback_url: str | None = None,
    ) -> PayoutProviderEvent:
        """Validate and normalize the official PawaPay payout callback payload."""
        self._verify_callback_signature(
            raw_body,
            headers,
            callback_url=callback_url or self.callback_url,
        )
        try:
            body = httpx.Response(200, content=raw_body).json()
        except ValueError as exc:
            raise ProcessorWebhookRejected("pawapay callback body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise ProcessorWebhookRejected("pawapay callback body must be an object")

        payout_id = str(body.get("payoutId") or "")
        if not payout_id or len(payout_id) > 160:
            raise ProcessorWebhookRejected("pawapay callback payoutId is missing or invalid")
        provider_status = str(body.get("status") or "").upper()
        status_map = {
            "COMPLETED": PayoutStatus.SUCCEEDED,
            "FAILED": PayoutStatus.FAILED,
            "PROCESSING": PayoutStatus.PROCESSING,
            "ENQUEUED": PayoutStatus.PROCESSING,
            "ACCEPTED": PayoutStatus.PROCESSING,
        }
        status = status_map.get(provider_status)
        if status is None:
            raise ProcessorWebhookRejected(
                f"pawapay callback status is unsupported: {provider_status!r}"
            )
        try:
            amount = self._parse_amount(body.get("amount"))
        except (TypeError, ValueError) as exc:
            raise ProcessorWebhookRejected("pawapay callback amount is invalid") from exc
        if amount is None or amount <= 0:
            raise ProcessorWebhookRejected("pawapay callback amount is required")
        currency = str(body.get("currency") or "").upper()
        if not currency:
            raise ProcessorWebhookRejected("pawapay callback currency is required")

        failure_code, failure_message = (
            self._failure_reason(body) if status == PayoutStatus.FAILED else (None, None)
        )
        sanitized_payload = {
            key: body[key]
            for key in (
                "payoutId",
                "status",
                "amount",
                "currency",
                "country",
                "created",
                "providerTransactionId",
            )
            if key in body
        }
        if failure_code or failure_message:
            sanitized_payload["failureReason"] = {
                "failureCode": failure_code,
                "failureMessage": failure_message,
            }
        return PayoutProviderEvent(
            event_key=f"payout:{payout_id}:{provider_status.lower()}",
            event_type=f"payout.{provider_status.lower()}",
            provider_reference=payout_id,
            status=status,
            provider_status=provider_status.lower(),
            amount=amount,
            currency=currency,
            failure_code=failure_code,
            failure_message=failure_message,
            sanitized_payload=sanitized_payload,
        )

    def parse_webhook(self, raw_body: bytes, headers):
        return self.parse_deposit_webhook(raw_body, headers, callback_url=self.callback_url)

    def _verify_callback_signature(
        self,
        raw_body: bytes,
        headers,
        *,
        callback_url: str | None,
    ) -> None:
        """RFC 9421 signature of a PawaPay callback (ecdsa-p256-sha256, label sig-pp)."""
        normalized = {str(key).lower(): str(value) for key, value in headers.items()}
        signature_input = normalized.get("signature-input")
        signature = normalized.get("signature")
        digest = normalized.get("content-digest")
        if not any((signature_input, signature, digest)):
            if self._callback_signature_required:
                raise ProcessorWebhookRejected("pawapay callback signature headers are required")
            return
        if not callback_url or not signature_input or not signature or not digest:
            raise ProcessorWebhookRejected("pawapay callback signature headers are incomplete")

        _check_content_digest(raw_body, digest)
        callback_parts = urlsplit(callback_url)
        label, signature_params, components, key_id = _parse_signature_input(
            signature_input, callback_parts
        )
        signature_bytes = _signature_value(signature, label)
        signature_base = _signature_base(components, signature_params, callback_parts, normalized)
        _verify_ecdsa(self._get_callback_public_key(key_id), signature_bytes, signature_base)

    def _get_callback_public_key(self, key_id: str):
        now = time.time()
        with self._public_key_lock:
            cached = self._public_key_cache.get(key_id)
            if cached and cached[1] > now:
                return cached[0]
            if now - self._public_keys_fetched_at < 300 and not cached:
                raise ProcessorWebhookRejected("pawapay callback public key is unavailable")
            try:
                response = self._fetch_callback_public_keys()
                if response.status_code >= 400:
                    raise ProcessorWebhookRejected(
                        "pawapay callback public keys could not be loaded"
                    )
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise ProcessorWebhookRejected(
                    "pawapay callback public keys could not be loaded"
                ) from exc
            self._public_keys_fetched_at = now
            keys = body.get("keys", []) if isinstance(body, dict) else body
            if not isinstance(keys, list):
                raise ProcessorWebhookRejected("pawapay callback public key response is invalid")
            try:
                from cryptography.hazmat.primitives.serialization import (
                    load_pem_public_key,
                )

                for item in keys:
                    if not isinstance(item, dict) or not item.get("id") or not item.get("key"):
                        continue
                    self._public_key_cache[str(item["id"])] = (
                        load_pem_public_key(str(item["key"]).encode("ascii")),
                        now + 86400,
                    )
            except (ImportError, ValueError, TypeError) as exc:
                raise ProcessorWebhookRejected(
                    "pawapay callback public key response is invalid"
                ) from exc
            cached = self._public_key_cache.get(key_id)
            if cached is None:
                raise ProcessorWebhookRejected("pawapay callback keyid is unknown")
            return cached[0]

    def _fetch_callback_public_keys(self) -> httpx.Response:
        if self._client is not None:
            return self._client.get(self._public_keys_url, headers={})
        with httpx.Client(timeout=10.0) as client:
            return client.get(self._public_keys_url)

    @staticmethod
    def _parse_callback_body(raw_body: bytes, *, operation: str) -> dict[str, Any]:
        try:
            body = httpx.Response(200, content=raw_body).json()
        except ValueError as exc:
            raise ProcessorWebhookRejected(
                f"pawapay {operation} callback body is not valid JSON"
            ) from exc
        if not isinstance(body, dict):
            raise ProcessorWebhookRejected(f"pawapay {operation} callback body must be an object")
        return body

    @staticmethod
    def _normalize_deposit_callback_status(status: str) -> AttemptStatus:
        if status == "COMPLETED":
            return AttemptStatus.SUCCEEDED
        if status in {"FAILED", "REJECTED"}:
            return AttemptStatus.FAILED
        if status in {"ACCEPTED", "SUBMITTED", "PENDING", "PROCESSING", "ENQUEUED"}:
            return AttemptStatus.PROCESSING
        raise ProcessorWebhookRejected(
            f"pawapay deposit callback status is unsupported: {status!r}"
        )

    @staticmethod
    def _normalize_refund_callback_status(status: str) -> RefundStatus:
        if status == "COMPLETED":
            return RefundStatus.SUCCEEDED
        if status in {"FAILED", "REJECTED"}:
            return RefundStatus.FAILED
        if status in {"ACCEPTED", "SUBMITTED", "PENDING", "PROCESSING", "ENQUEUED"}:
            return RefundStatus.PROCESSING
        raise ProcessorWebhookRejected(f"pawapay refund callback status is unsupported: {status!r}")


def _check_content_digest(raw_body: bytes, digest: str) -> None:
    digest_match = re.fullmatch(r"sha-(256|512)=:([^:]+):", digest)
    if digest_match is None:
        raise ProcessorWebhookRejected("pawapay callback content digest is invalid")
    digest_algorithm, received_digest = digest_match.groups()
    hasher = hashlib.sha256 if digest_algorithm == "256" else hashlib.sha512
    expected_digest = base64.b64encode(hasher(raw_body).digest()).decode("ascii")
    if not hmac.compare_digest(received_digest, expected_digest):
        raise ProcessorWebhookRejected("pawapay callback content digest is invalid")


def _parse_signature_input(signature_input: str, callback_parts) -> tuple[str, str, list[str], str]:
    """Returns (label, signature params, covered components, key id)."""
    input_match = re.fullmatch(
        r"(?P<label>[A-Za-z0-9_-]+)=(?P<params>\([^)]*\)(?:;[^,]+)?)",
        signature_input,
    )
    if input_match is None:
        raise ProcessorWebhookRejected("pawapay callback signature-input is invalid")
    label = input_match.group("label")
    signature_params = input_match.group("params")
    if label != "sig-pp":
        raise ProcessorWebhookRejected("pawapay callback signature label is invalid")
    components = re.findall(r'"([^"]+)"', signature_params.split(";", 1)[0])
    required = {"@method", "@authority", "@path", "content-digest"}
    if callback_parts.query:
        required.add("@query")
    if not required.issubset(components):
        raise ProcessorWebhookRejected("pawapay callback signature coverage is incomplete")
    algorithm_match = re.search(r';alg="([^"]+)"', signature_params)
    if algorithm_match is None or algorithm_match.group(1) != "ecdsa-p256-sha256":
        raise ProcessorWebhookRejected("pawapay callback signature algorithm is invalid")
    expires_match = re.search(r";expires=(\d+)", signature_params)
    if expires_match is None or time.time() >= int(expires_match.group(1)):
        raise ProcessorWebhookRejected("pawapay callback signature has expired")
    key_id_match = re.search(r';keyid="([^"]+)"', signature_params)
    if key_id_match is None:
        raise ProcessorWebhookRejected("pawapay callback signature keyid is missing")
    return label, signature_params, components, key_id_match.group(1)


def _signature_value(signature: str, label: str) -> bytes:
    signature_match = re.search(rf"(?:^|,)\s*{re.escape(label)}=:([^:]+):", signature)
    if signature_match is None:
        raise ProcessorWebhookRejected("pawapay callback signature value is missing")
    try:
        return base64.b64decode(signature_match.group(1), validate=True)
    except (ValueError, base64.binascii.Error) as exc:
        raise ProcessorWebhookRejected("pawapay callback signature value is invalid") from exc


def _signature_base(components, signature_params: str, url, header_values: dict[str, str]) -> str:
    lines: list[str] = []
    for component in components:
        if component == "@method":
            value = "POST"
        elif component == "@authority":
            value = url.netloc
        elif component == "@path":
            value = url.path or "/"
        elif component == "@query":
            value = f"?{url.query}" if url.query else "?"
        else:
            value = header_values.get(component.lower())
            if value is None:
                raise ProcessorWebhookRejected(
                    f"pawapay callback signed component is missing: {component}"
                )
        lines.append(f'"{component}": {value}')
    lines.append(f'"@signature-params": {signature_params}')
    return "\n".join(lines)


def _verify_ecdsa(public_key, signature_bytes: bytes, signature_base: str) -> None:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec

        public_key.verify(
            signature_bytes,
            signature_base.encode("utf-8"),
            ec.ECDSA(hashes.SHA256()),
        )
    except ImportError as exc:
        raise ProcessorWebhookRejected(
            "cryptography is required to verify pawapay callbacks"
        ) from exc
    except InvalidSignature as exc:
        raise ProcessorWebhookRejected("pawapay callback signature is invalid") from exc
