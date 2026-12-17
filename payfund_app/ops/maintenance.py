"""Internal maintenance helpers for wallet provisioning and Paystack reconciliation."""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from payfund_app.core.config import get_settings
from payfund_app.core.observability.business_metrics import (
    observe_delivery_summary,
    observe_reconciliation_summary,
    set_outbox_status_counts,
)
from payfund_app.core.security import CurrentUser
from payfund_app.modules.payments.application.accounting import (
    PaymentAccountingService,
    PayoutAccountingService,
)
from payfund_app.modules.payments.application.deliveries import (
    DeliverySummary,
    PaymentEventDeliveryUseCases,
)
from payfund_app.modules.payments.application.integrity import (
    PaymentIntegrityReport,
    PaymentIntegrityUseCases,
)
from payfund_app.modules.payments.application.payouts import (
    PayoutReconciliationSummary,
    PayoutUseCases,
)
from payfund_app.modules.payments.application.ports import (
    CallbackTarget,
    PaymentEventSenderPort,
)
from payfund_app.modules.payments.application.reconciliation import (
    PaymentReconciliationUseCases,
    ReconciliationSummary,
)
from payfund_app.modules.payments.application.refund_reconciliation import (
    RefundReconciliationSummary,
    RefundReconciliationUseCases,
)
from payfund_app.modules.payments.application.refund_webhooks import RefundWebhookUseCases
from payfund_app.modules.payments.infra.callback_delivery import (
    HttpSignedCallbackSender,
    RedisStreamEventSender,
)
from payfund_app.modules.payments.infra.integrity import SqlPaymentIntegrityRepository
from payfund_app.modules.payments.infra.repositories import (
    FinancialLedgerRepository,
    PaymentAttemptRepository,
    PaymentIntentRepository,
    PaymentOutboxRepository,
    PayoutRepository,
    ProviderEventRepository,
    RefundRepository,
)
from payfund_app.modules.payments.infra.unit_of_work import SqlAlchemyUnitOfWork
from payfund_app.modules.payments.infra.processor_plugins import get_processor_registry
from payfund_app.modules.wallet.application.use_cases import WalletUseCases
from payfund_app.modules.wallet.domain.entities import (
    TransactionStatus,
    TransactionType,
)
from payfund_app.modules.wallet.infra.models import Transaction
from payfund_app.modules.wallet.infra.repositories import (
    OutboxRepository,
    UserPhoneRepository,
)
from payfund_app.shared_kernel.events.types import Event
from payfund_app.shared_kernel.infra.logging import emit


@dataclass(frozen=True)
class BackfillResult:
    user_id: uuid.UUID
    account_id: uuid.UUID
    phone: str | None
    account_type: str


@dataclass(frozen=True)
class ReconcileResult:
    transaction_id: uuid.UUID
    status: str


def backfill_wallet(
    session: Session,
    *,
    user_id: uuid.UUID,
    phone: str | None = None,
    account_type: str = "user",
) -> BackfillResult:
    emit(
        "info",
        "ops.backfill.start",
        user_id=str(user_id),
        account_type=account_type,
        phone=phone,
    )
    use_cases = WalletUseCases(session)
    if account_type == "merchant":
        account = use_cases.provisionner_compte_marchand(user_id)
    else:
        account = use_cases.provisionner_compte(user_id)
    if phone:
        UserPhoneRepository(session).upsert(user_id, phone)
    session.commit()
    emit(
        "info",
        "ops.backfill.done",
        user_id=str(user_id),
        account_id=str(account.id),
        account_type=account_type,
        phone=phone,
    )
    return BackfillResult(
        user_id=user_id,
        account_id=account.id,
        phone=phone,
        account_type=account_type,
    )


_EMIT_LEVEL_BY_STATUS = {
    "failed": "warning",
    "amount_or_currency_mismatch": "warning",
}


def reconcile_paystack_deposit(session: Session, *, transaction_id: uuid.UUID) -> ReconcileResult:
    """Réconcilie une transaction wallet, quel que soit son processeur.

    Nom conservé pour compatibilité (c'était historiquement Paystack-only) ; délègue entièrement
    à `WalletUseCases.reconcile_transaction`, le même cœur qu'utilise la route HTTP
    `/ops/wallet/reconcile/{id}`. Le garde-fou montant/devise qui manquait ici avant (la version
    HTTP l'avait, celle-ci non) vient donc de facto avec cette unification.
    """
    emit("info", "ops.reconcile.start", transaction_id=str(transaction_id))
    use_cases = WalletUseCases(session)
    outcome = use_cases.reconcile_transaction(transaction_id)
    if outcome.transaction is None:
        raise ValueError(f"Transaction introuvable: {transaction_id}")
    if outcome.status == "missing_provider_reference":
        raise ValueError("Transaction sans provider_reference.")

    session.commit()
    emit(
        _EMIT_LEVEL_BY_STATUS.get(outcome.status, "info"),
        "ops.reconcile.done",
        transaction_id=str(outcome.transaction.id),
        status=outcome.status,
    )
    return ReconcileResult(transaction_id=outcome.transaction.id, status=outcome.status)


@dataclass(frozen=True)
class BulkReconcileResult:
    scanned: int
    completed: int
    failed: int
    pending: int
    mismatched: int = 0


@dataclass(frozen=True)
class RelayResult:
    scanned: int
    published: int


@dataclass(frozen=True)
class HousekeepingResult:
    reconciliation: BulkReconcileResult
    outbox: RelayResult


def reconcile_pending_paystack_deposits(session: Session) -> BulkReconcileResult:
    """Sweep toutes les transactions wallet en attente d'un verdict processeur final.

    Nom conservé pour compatibilité (c'était historiquement Paystack + dépôts uniquement) ; balaie
    désormais dépôts *et* retraits, pour n'importe quel processeur — `reconcile_paystack_deposit`
    résout l'adaptateur transaction par transaction via `Transaction.gateway_mode`.
    """
    emit("info", "ops.reconcile.sweep.start")
    pending_transactions = list(
        session.scalars(
            select(Transaction).where(
                Transaction.type.in_(
                    [str(TransactionType.DEPOSIT), str(TransactionType.WITHDRAWAL)]
                ),
                Transaction.status == str(TransactionStatus.PENDING),
                Transaction.provider_reference.is_not(None),
                Transaction.origin_module == "wallet",
            )
        )
    )
    completed = failed = pending = mismatched = 0
    # Métriques par processeur réel plutôt qu'un "paystack" figé : NULL (lignes historiques)
    # compte comme "paystack", même repli que reconcile_transaction.
    per_mode: dict[str, dict[str, int]] = {}
    for transaction in pending_transactions:
        result = reconcile_paystack_deposit(session, transaction_id=transaction.id)
        mode = transaction.gateway_mode or "paystack"
        tally = per_mode.setdefault(
            mode, {"succeeded": 0, "failed": 0, "pending": 0, "mismatched": 0}
        )
        if result.status == "completed":
            completed += 1
            tally["succeeded"] += 1
        elif result.status == "failed":
            failed += 1
            tally["failed"] += 1
        elif result.status == "amount_or_currency_mismatch":
            mismatched += 1
            tally["mismatched"] += 1
        else:
            pending += 1
            tally["pending"] += 1
    summary = BulkReconcileResult(
        scanned=len(pending_transactions),
        completed=completed,
        failed=failed,
        pending=pending,
        mismatched=mismatched,
    )
    for mode, tally in per_mode.items():
        observe_reconciliation_summary(provider=mode, **tally)
    return summary


def relay_outbox_events(session: Session, bus) -> RelayResult:
    """Publie les événements durables non encore relayés vers le bus temps réel."""
    emit("info", "ops.outbox.relay.start")
    repo = OutboxRepository(session)
    try:
        pending_events = repo.pending()
    except ProgrammingError:
        session.rollback()
        return RelayResult(scanned=0, published=0)
    published = 0
    for row in pending_events:
        bus.publish(
            Event(
                row.event_name,
                row.payload,
                telemetry_context=getattr(row, "telemetry_context", None),
            )
        )
        repo.mark_published(row)
        published += 1
    session.commit()
    emit(
        "info",
        "ops.outbox.relay.done",
        scanned=len(pending_events),
        published=published,
    )
    return RelayResult(scanned=len(pending_events), published=published)


def deliver_payment_events(
    session: Session,
    *,
    limit: int = 100,
    sender: PaymentEventSenderPort | None = None,
    targets: dict[str, CallbackTarget] | None = None,
) -> DeliverySummary:
    """Deliver provider-neutral payment events to their owning modules."""
    if targets is None:
        settings = get_settings()
        if settings.payment_event_transport == "redis_stream":
            targets = {"*": CallbackTarget(settings.payment_redis_stream, "")}
            sender = sender or RedisStreamEventSender(settings.redis_url)
        else:
            targets = {
                client_id: CallbackTarget(str(config.url), config.secret)
                for client_id, config in settings.payment_callback_targets.items()
            }
    if sender is None:
        sender = HttpSignedCallbackSender()
    emit(
        "info",
        "ops.payment_events.delivery.start",
        limit=limit,
        configured_clients=sorted(targets),
    )
    result = PaymentEventDeliveryUseCases(
        PaymentOutboxRepository(session),
        SqlAlchemyUnitOfWork(session),
        sender,
        targets,
    ).run(limit=limit)
    emit(
        "info",
        "ops.payment_events.delivery.done",
        scanned=result.scanned,
        delivered=result.delivered,
        retried=result.retried,
        unavailable=result.unavailable,
    )
    observe_delivery_summary(
        delivered=result.delivered,
        retried=result.retried,
        unavailable=result.unavailable,
    )
    return result


def reconcile_pending_payment_intents(
    session: Session, *, minimum_age_seconds: int | None = None, limit: int = 100
) -> ReconciliationSummary:
    """Verify pending processor attempts and persist all success side effects."""
    result = PaymentReconciliationUseCases(
        PaymentIntentRepository(session),
        PaymentAttemptRepository(session),
        ProviderEventRepository(session),
        get_processor_registry(),
        SqlAlchemyUnitOfWork(session),
        PaymentOutboxRepository(session),
        PaymentAccountingService(FinancialLedgerRepository(session)),
    ).run(minimum_age_seconds=minimum_age_seconds, limit=limit)
    observe_reconciliation_summary(
        provider=get_settings().payment_processor_mode,
        succeeded=result.succeeded,
        failed=result.failed,
        pending=result.pending,
        mismatched=result.mismatched,
        timed_out=len(result.timed_out),
    )
    emit("info", "ops.payment_intents.reconciled", **asdict(result))
    if result.timed_out:
        # Ticket 656: one clear signal per given-up payment, for support / admin. No user data.
        emit(
            "error",
            "payment.verification.timed_out",
            attempt_ids=list(result.timed_out),
            failure_code="PAYMENT_VERIFICATION_TIMEOUT",
            action="support: check the payment with the provider, then settle it by hand",
        )
    return result


def reconcile_pending_payouts(
    session: Session, *, minimum_age_seconds: int = 300, limit: int = 100
) -> PayoutReconciliationSummary:
    result = PayoutUseCases(
        PayoutRepository(session),
        PaymentOutboxRepository(session),
        get_processor_registry(),
        SqlAlchemyUnitOfWork(session),
        PayoutAccountingService(FinancialLedgerRepository(session)),
    ).reconcile(minimum_age_seconds=minimum_age_seconds, limit=limit)
    emit("info", "ops.payouts.reconciled", **asdict(result))
    return result


def reconcile_pending_refunds(
    session: Session, *, minimum_age_seconds: int = 300, limit: int = 100
) -> RefundReconciliationSummary:
    """Read back refunds stuck in processing and finish them (ticket 023)."""
    uow = SqlAlchemyUnitOfWork(session)
    result = RefundReconciliationUseCases(
        RefundRepository(session),
        get_processor_registry(),
        RefundWebhookUseCases(
            RefundRepository(session),
            PaymentIntentRepository(session),
            PaymentAttemptRepository(session),
            ProviderEventRepository(session),
            uow,
            PaymentAccountingService(FinancialLedgerRepository(session)),
            PaymentOutboxRepository(session),
        ),
        uow,
    ).reconcile(minimum_age_seconds=minimum_age_seconds, limit=limit)
    emit("info", "ops.refunds.reconciled", **asdict(result))
    return result


def payment_event_delivery_status(session: Session) -> dict[str, int]:
    counts = PaymentOutboxRepository(session).status_counts()
    result = {
        "pending": counts.get("pending", 0),
        "delivering": counts.get("delivering", 0),
        "delivered": counts.get("delivered", 0),
        "dead_letter": counts.get("dead_letter", 0),
    }
    set_outbox_status_counts(result)
    emit("info", "ops.payment_events.status", **result)
    return result


def audit_payment_integrity(session: Session, *, limit: int = 100) -> PaymentIntegrityReport:
    report = PaymentIntegrityUseCases(SqlPaymentIntegrityRepository(session)).audit(limit=limit)
    emit(
        "warning" if report.has_gaps else "info",
        "ops.payment_intents.integrity_audit",
        gaps_returned=len(report.gaps),
        has_more=report.has_more,
    )
    return report


def record_payment_settlement(
    session: Session,
    *,
    payment_intent_id: uuid.UUID,
    amount: int,
    settlement_reference: str,
) -> dict[str, int]:
    intents = PaymentIntentRepository(session)
    intent = intents.get(payment_intent_id, for_update=True)
    if intent is None:
        raise ValueError("PAYMENT_INTENT_NOT_FOUND")
    attempts = PaymentAttemptRepository(session).list_for_intent(payment_intent_id)
    successful = next((row for row in reversed(attempts) if str(row.status) == "succeeded"), None)
    if successful is None:
        raise ValueError("SUCCESSFUL_PAYMENT_ATTEMPT_NOT_FOUND")
    ledger = FinancialLedgerRepository(session)
    PaymentAccountingService(ledger).record_settlement(
        intent,
        processor=successful.processor,
        amount=amount,
        settlement_reference=settlement_reference,
    )
    session.commit()
    summary = ledger.summary(payment_intent_id)
    emit(
        "info",
        "ops.payment_settlement.recorded",
        payment_intent_id=str(payment_intent_id),
        amount=amount,
        settlement_reference=settlement_reference,
        outstanding=summary["outstanding"],
    )
    return summary


def run_housekeeping(session: Session, bus) -> HousekeepingResult:
    """Exécute le cycle standard d'entretien: réconciliation Paystack puis relay outbox.

    Ce point d'entrée est pensé pour un cron interne, un job planifié ou un hook de maintenance.
    """
    emit("info", "ops.housekeeping.start")
    reconciliation = reconcile_pending_paystack_deposits(session)
    outbox = relay_outbox_events(session, bus)
    emit(
        "info",
        "ops.housekeeping.done",
        reconciliation_scanned=reconciliation.scanned,
        reconciliation_completed=reconciliation.completed,
        reconciliation_failed=reconciliation.failed,
        reconciliation_pending=reconciliation.pending,
        outbox_scanned=outbox.scanned,
        outbox_published=outbox.published,
    )
    return HousekeepingResult(reconciliation=reconciliation, outbox=outbox)


def require_admin(user: CurrentUser) -> None:
    if user.role != "admin":
        raise PermissionError("Admin role required.")
