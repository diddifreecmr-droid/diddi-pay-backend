"""Provider-neutral PaymentIntent HTTP routes."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Header, Query

from payfund_app.modules.payments.domain.failure_reasons import failure_reason
from payfund_app.core.config import get_settings
from payfund_app.core.errors import Conflict, Forbidden, NotFound, UnprocessableEntity
from payfund_app.core.observability.business_metrics import (
    observe_payment_intent_created,
)
from payfund_app.modules.payments.application.accounting import PaymentAccountingService
from payfund_app.modules.payments.application.errors import (
    IdempotencyConflict,
    PaymentNotFound,
    PaymentOperationConflict,
    PaymentVerificationFailed,
)
from payfund_app.modules.payments.application.processor_router import (
    ProcessorRegistry,
    ProcessorRoutingError,
)
from payfund_app.modules.payments.application.refunds import (
    CreateRefundCommand,
    RefundUseCases,
)
from payfund_app.modules.payments.application.use_cases import (
    CreatePaymentIntentCommand,
    PaymentUseCases,
    PaymentView,
)
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    RefundRepository,
)
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork
from payfund_app.modules.payments.presentation.checkout_return import (
    resolve_checkout_return_url,
)
from payfund_app.modules.payments.presentation.deps import (
    PaymentIntentReaderDep,
    PaymentIntentVerifierDep,
    PaymentIntentWriterDep,
    PaymentRefunderDep,
    ProcessorRegistryDep,
    SessionDep,
)
from payfund_app.modules.payments.presentation.payer_fields import enforce_payer_fields
from payfund_app.modules.payments.presentation.idempotency import (
    require_idempotency_key,
)
from payfund_app.modules.payments.presentation.schemas import (
    CreatePaymentIntentRequest,
    CreateRefundRequest,
    NextActionResponse,
    PaymentAttemptResponse,
    PaymentFinancialSummaryResponse,
    PaymentIntentListResponse,
    PaymentIntentResponse,
    RefundResponse,
    VerifyPaymentIntentRequest,
    VerifyPaymentIntentResponse,
)
from payfund_app.shared_kernel.infra.logging import emit

router = APIRouter(prefix="/payment-intents", tags=["payments"])


def _use_cases(session, processors) -> PaymentUseCases:
    return PaymentUseCases(
        PaymentIntentRepository(session),
        PaymentAttemptRepository(session),
        processors,
        SqlAlchemyUnitOfWork(session),
        default_processor=get_settings().payment_processor_mode,
        outbox=PaymentOutboxRepository(session),
    )


def _response(view: PaymentView) -> PaymentIntentResponse:
    intent = view.intent
    attempts = []
    for attempt in view.attempts:
        action = attempt.next_action
        attempts.append(
            PaymentAttemptResponse(
                id=attempt.id,
                processor=attempt.processor,
                status=str(attempt.status),
                channel=attempt.channel,
                network=attempt.network,
                provider_status=attempt.provider_status,
                next_action=NextActionResponse(
                    type=str(action.type),
                    url=action.url,
                    instructions=action.instructions,
                    expires_at=action.expires_at,
                )
                if action
                else None,
                failure_code=attempt.failure_code,
                failure_message=attempt.failure_message,
                failure_reason=failure_reason(
                    attempt.status, attempt.failure_code, attempt.provider_status
                ),
                created_at=attempt.created_at,
                updated_at=attempt.updated_at,
            )
        )
    latest_attempt = view.attempts[-1] if view.attempts else None
    return PaymentIntentResponse(
        id=intent.id,
        client_id=intent.client_id,
        processor=latest_attempt.processor if latest_attempt else None,
        business_reference=intent.business_reference,
        amount=intent.money.amount,
        currency=intent.money.currency,
        status=str(intent.status),
        provider_status=latest_attempt.provider_status if latest_attempt else None,
        failure_code=latest_attempt.failure_code if latest_attempt else None,
        failure_message=latest_attempt.failure_message if latest_attempt else None,
        failure_reason=failure_reason(
            intent.status,
            latest_attempt.failure_code if latest_attempt else None,
            latest_attempt.provider_status if latest_attempt else None,
        ),
        payer_user_id=intent.payer_user_id,
        payee_user_id=intent.payee_user_id,
        description=intent.description,
        metadata=intent.metadata,
        refunded_amount=intent.refunded_amount,
        next_action=attempts[-1].next_action if attempts else None,
        attempts=attempts,
        created_at=intent.created_at,
        updated_at=intent.updated_at,
    )


def _translate_error(exc: Exception) -> None:
    if isinstance(exc, PaymentNotFound):
        raise NotFound("PaymentIntent introuvable.", code="PAYMENT_INTENT_NOT_FOUND") from exc
    if isinstance(exc, IdempotencyConflict):
        raise Conflict(
            "Cette cle d'idempotence a deja ete utilisee avec une autre requete.",
            code="IDEMPOTENCY_CONFLICT",
        ) from exc
    if isinstance(exc, PaymentOperationConflict):
        raise Conflict(str(exc), code="PAYMENT_OPERATION_CONFLICT") from exc
    if isinstance(exc, PaymentVerificationFailed):
        raise Conflict(
            "PaymentIntent non verifie.",
            code="PAYMENT_INTENT_NOT_VERIFIED",
            details={"reason": exc.reason},
        ) from exc
    if isinstance(exc, ProcessorRoutingError):
        raise UnprocessableEntity(str(exc), code="PAYMENT_METHOD_UNAVAILABLE") from exc
    raise exc


@router.post("", response_model=PaymentIntentResponse, status_code=201)
def create_payment_intent(
    payload: CreatePaymentIntentRequest,
    client: PaymentIntentWriterDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PaymentIntentResponse:
    idempotency_key = require_idempotency_key(idempotency_key)
    enforce_payer_fields(
        flow="payment_intent",
        client_id=client.client_id,
        business_reference=payload.business_reference,
        channel=payload.channel,
        network=payload.network,
        phone=payload.customer_phone,
        phone_field="customer_phone",
    )
    try:
        command_data = payload.model_dump(
            exclude={"return_target", "return_context", "callback_url"}
        )
        callback_url = resolve_checkout_return_url(
            settings=get_settings(),
            client_id=client.client_id,
            return_target=payload.return_target,
            legacy_callback_url=payload.callback_url,
            return_context=payload.return_context,
        )
        view = _use_cases(session, processors).create(
            CreatePaymentIntentCommand(
                client_id=client.client_id,
                idempotency_key=idempotency_key,
                callback_url=callback_url,
                **command_data,
            )
        )
    except Exception as exc:
        _translate_error(exc)
        raise
    resolved_attempt = view.attempts[-1] if view.attempts else None
    emit(
        "info",
        "payment.intent.resolved",
        payment_intent_id=str(view.intent.id),
        client_id=client.client_id,
        business_reference=view.intent.business_reference,
        amount=view.intent.money.amount,
        currency=view.intent.money.currency,
        status=str(view.intent.status),
        processor=resolved_attempt.processor if resolved_attempt else None,
        provider_status=resolved_attempt.provider_status if resolved_attempt else None,
        failure_code=resolved_attempt.failure_code if resolved_attempt else None,
        failure_message=resolved_attempt.failure_message if resolved_attempt else None,
    )
    if view.created:
        attempt = resolved_attempt
        assert attempt is not None
        observe_payment_intent_created(
            processor=attempt.processor,
            status=str(view.intent.status),
            currency=view.intent.money.currency,
        )
    return _response(view)


@router.get("/{intent_id}", response_model=PaymentIntentResponse)
def get_payment_intent(
    intent_id: uuid.UUID,
    client: PaymentIntentReaderDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
) -> PaymentIntentResponse:
    try:
        return _response(_use_cases(session, processors).get(client.client_id, intent_id))
    except Exception as exc:
        _translate_error(exc)
        raise


@router.post(
    "/{intent_id}/verify",
    response_model=VerifyPaymentIntentResponse,
    response_model_exclude_none=True,
    summary="Verify a PaymentIntent owned by an allowed module",
    responses={
        401: {"description": "UNAUTHENTICATED: token S2S absent ou invalide."},
        403: {
            "description": (
                "SERVICE_CLIENT_FORBIDDEN, SERVICE_SCOPE_REQUIRED ou "
                "PAYMENT_INTENT_VERIFY_NOT_CONFIGURED."
            )
        },
        404: {"description": ("PAYMENT_INTENT_NOT_FOUND: intent inconnu ou owner non autorise.")},
        409: {
            "description": (
                "PAYMENT_INTENT_NOT_VERIFIED: statut, couverture, devise ou "
                "business_reference incompatible. Details.reason vaut "
                "status_not_succeeded, currency_mismatch, amount_mismatch, "
                "payment_amount_insufficient ou business_reference_mismatch."
            )
        },
    },
)
def verify_payment_intent(
    intent_id: uuid.UUID,
    payload: VerifyPaymentIntentRequest,
    client: PaymentIntentVerifierDep,
    session: SessionDep,
) -> VerifyPaymentIntentResponse:
    settings = get_settings()
    allowed_owners = settings.payment_intent_verify_owner_set(client.client_id)
    if not allowed_owners:
        raise Forbidden(
            "La verification inter-service n'est pas configuree pour ce client.",
            code="PAYMENT_INTENT_VERIFY_NOT_CONFIGURED",
        )
    try:
        # Verification is read-only and must remain available even when no PSP
        # adapter is configured in the DiddiPay process.
        use_cases = _use_cases(session, ProcessorRegistry())
        if payload.verification_mode == "exact":
            assert payload.amount is not None
            view = use_cases.verify(
                intent_id,
                allowed_owner_client_ids=allowed_owners,
                expected_amount=payload.amount,
                expected_currency=payload.currency,
                expected_business_reference=payload.business_reference,
            )
        else:
            assert payload.required_amount is not None
            view = use_cases.verify_coverage(
                intent_id,
                allowed_owner_client_ids=allowed_owners,
                required_amount=payload.required_amount,
                expected_currency=payload.currency,
                expected_business_reference=payload.business_reference,
            )
    except Exception as exc:
        _translate_error(exc)
        raise
    emit(
        "info",
        "payment.intent.verified",
        payment_intent_id=str(intent_id),
        verifier_client_id=client.client_id,
        owner_client_id=view.intent.client_id,
        amount=view.intent.money.amount,
        verification_mode=payload.verification_mode,
        required_amount=payload.required_amount,
        currency=view.intent.money.currency,
        business_reference=view.intent.business_reference,
    )
    return VerifyPaymentIntentResponse(
        payment_intent_id=view.intent.id,
        owner_client_id=view.intent.client_id,
        business_reference=view.intent.business_reference,
        verification_mode=payload.verification_mode,
        amount=(view.intent.money.amount if payload.verification_mode == "exact" else None),
        payment_amount=(
            view.intent.money.amount if payload.verification_mode == "coverage" else None
        ),
        required_amount=(
            payload.required_amount if payload.verification_mode == "coverage" else None
        ),
        currency=view.intent.money.currency,
        status="succeeded",
    )


@router.get("", response_model=PaymentIntentListResponse)
def list_payment_intents(
    client: PaymentIntentReaderDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
    limit: int = Query(default=50, ge=1, le=100),
) -> PaymentIntentListResponse:
    views = _use_cases(session, processors).list(client.client_id, limit=limit)
    return PaymentIntentListResponse(data=[_response(view) for view in views])


@router.post("/{intent_id}/cancel", response_model=PaymentIntentResponse)
def cancel_payment_intent(
    intent_id: uuid.UUID,
    client: PaymentIntentWriterDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
) -> PaymentIntentResponse:
    try:
        return _response(_use_cases(session, processors).cancel(client.client_id, intent_id))
    except Exception as exc:
        _translate_error(exc)
        raise


@router.post("/{intent_id}/refunds", response_model=RefundResponse, status_code=201)
def create_refund(
    intent_id: uuid.UUID,
    payload: CreateRefundRequest,
    client: PaymentRefunderDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> RefundResponse:
    idempotency_key = require_idempotency_key(idempotency_key)
    try:
        refund = RefundUseCases(
            PaymentIntentRepository(session),
            PaymentAttemptRepository(session),
            RefundRepository(session),
            processors,
            SqlAlchemyUnitOfWork(session),
            PaymentAccountingService(FinancialLedgerRepository(session)),
            PaymentOutboxRepository(session),
        ).create(
            CreateRefundCommand(
                client_id=client.client_id,
                payment_intent_id=intent_id,
                amount=payload.amount,
                reason=payload.reason,
                idempotency_key=idempotency_key,
                recover_from_payee=payload.recover_from_payee,
            )
        )
    except Exception as exc:
        _translate_error(exc)
        raise
    response = RefundResponse(
        id=refund.id,
        payment_intent_id=refund.payment_intent_id,
        amount=refund.money.amount if hasattr(refund, "money") else refund.amount,
        currency=refund.money.currency if hasattr(refund, "money") else refund.currency,
        status=str(refund.status),
        provider_status=refund.provider_status,
        recover_from_payee=bool(getattr(refund, "recover_from_payee", False)),
        created_at=refund.created_at,
        updated_at=refund.updated_at,
    )
    emit(
        "info",
        "payment.refund.created",
        refund_id=str(refund.id),
        payment_intent_id=str(refund.payment_intent_id),
        client_id=client.client_id,
        amount=response.amount,
        currency=response.currency,
        status=response.status,
    )
    return response


@router.get(
    "/{intent_id}/financial-summary",
    response_model=PaymentFinancialSummaryResponse,
)
def get_financial_summary(
    intent_id: uuid.UUID,
    client: PaymentIntentReaderDep,
    session: SessionDep,
    processors: ProcessorRegistryDep,
) -> PaymentFinancialSummaryResponse:
    try:
        view = _use_cases(session, processors).get(client.client_id, intent_id)
    except Exception as exc:
        _translate_error(exc)
        raise
    totals = FinancialLedgerRepository(session).summary(intent_id)
    return PaymentFinancialSummaryResponse(
        payment_intent_id=intent_id,
        currency=view.intent.money.currency,
        **totals,
    )
