"""PostgreSQL repositories for the payment domain."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from payfund_app.modules.payments.application.errors import PersistenceConflict
from payfund_app.modules.payments.domain import (
    AttemptStatus,
    Money,
    NextAction,
    NextActionType,
    PaymentAttempt,
    PaymentIntent,
    PaymentIntentStatus,
    Payout,
    PayoutStatus,
    Refund,
)
from payfund_app.modules.payments.infra.models import (
    FinancialEntryRecord,
    FinancialJournalRecord,
    PaymentAttemptRecord,
    PaymentIntentRecord,
    PaymentOutboxRecord,
    PayoutRecord,
    ProviderEventRecord,
    RefundRecord,
)


def _action_to_json(action: NextAction | None) -> dict | None:
    if action is None:
        return None
    return {
        "type": str(action.type),
        "url": action.url,
        "instructions": action.instructions,
        "expires_at": action.expires_at.isoformat() if action.expires_at else None,
    }


def _action_from_json(value: dict | None) -> NextAction | None:
    if value is None:
        return None
    return NextAction(
        type=NextActionType(value["type"]),
        url=value.get("url"),
        instructions=value.get("instructions"),
        expires_at=datetime.fromisoformat(value["expires_at"]) if value.get("expires_at") else None,
    )


class PaymentIntentRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, intent: PaymentIntent) -> PaymentIntent:
        self.session.add(
            PaymentIntentRecord(
                id=intent.id,
                client_id=intent.client_id,
                business_reference=intent.business_reference,
                payer_user_id=intent.payer_user_id,
                payee_user_id=intent.payee_user_id,
                amount=intent.money.amount,
                currency=intent.money.currency,
                status=str(intent.status),
                idempotency_key=intent.idempotency_key,
                request_fingerprint=intent.request_fingerprint,
                description=intent.description,
                metadata_json=intent.metadata,
                refunded_amount=intent.refunded_amount,
                created_at=intent.created_at,
                updated_at=intent.updated_at,
            )
        )
        self.session.flush()
        return intent

    def get(self, intent_id: uuid.UUID, *, for_update: bool = False) -> PaymentIntent | None:
        query = select(PaymentIntentRecord).where(PaymentIntentRecord.id == intent_id)
        if for_update:
            query = query.with_for_update()
        row = self.session.scalar(query)
        return self._to_domain(row) if row else None

    def get_by_idempotency(self, client_id: str, key: str) -> PaymentIntent | None:
        row = self.session.scalar(
            select(PaymentIntentRecord).where(
                PaymentIntentRecord.client_id == client_id,
                PaymentIntentRecord.idempotency_key == key,
            )
        )
        return self._to_domain(row) if row else None

    def list_for_client(self, client_id: str, *, limit: int = 50) -> list[PaymentIntent]:
        rows = self.session.scalars(
            select(PaymentIntentRecord)
            .where(PaymentIntentRecord.client_id == client_id)
            .order_by(PaymentIntentRecord.created_at.desc())
            .limit(limit)
        )
        return [self._to_domain(row) for row in rows]

    def save(self, intent: PaymentIntent) -> PaymentIntent:
        row = self.session.get(PaymentIntentRecord, intent.id)
        if row is None:
            raise LookupError(f"payment intent {intent.id} does not exist")
        row.status = str(intent.status)
        row.refunded_amount = intent.refunded_amount
        row.updated_at = intent.updated_at
        self.session.flush()
        return intent

    @staticmethod
    def _to_domain(row: PaymentIntentRecord) -> PaymentIntent:
        return PaymentIntent(
            id=row.id,
            client_id=row.client_id,
            business_reference=row.business_reference,
            payer_user_id=row.payer_user_id,
            payee_user_id=row.payee_user_id,
            money=Money(row.amount, row.currency),
            status=PaymentIntentStatus(row.status),
            idempotency_key=row.idempotency_key,
            request_fingerprint=row.request_fingerprint,
            description=row.description,
            metadata=row.metadata_json,
            refunded_amount=row.refunded_amount,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class PaymentAttemptRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, attempt: PaymentAttempt) -> PaymentAttempt:
        self.session.add(
            PaymentAttemptRecord(
                id=attempt.id,
                payment_intent_id=attempt.payment_intent_id,
                attempt_number=attempt.attempt_number,
                processor=attempt.processor,
                channel=attempt.channel,
                network=attempt.network,
                amount=attempt.money.amount,
                currency=attempt.money.currency,
                status=str(attempt.status),
                provider_reference=attempt.provider_reference,
                provider_status=attempt.provider_status,
                next_action=_action_to_json(attempt.next_action),
                failure_code=attempt.failure_code,
                failure_message=attempt.failure_message,
                provider_metadata=attempt.provider_metadata,
                created_at=attempt.created_at,
                updated_at=attempt.updated_at,
            )
        )
        self.session.flush()
        return attempt

    def get(self, attempt_id: uuid.UUID, *, for_update: bool = False) -> PaymentAttempt | None:
        query = select(PaymentAttemptRecord).where(PaymentAttemptRecord.id == attempt_id)
        if for_update:
            query = query.with_for_update()
        row = self.session.scalar(query)
        return self._to_domain(row) if row else None

    def get_by_provider_reference(
        self, processor: str, provider_reference: str, *, for_update: bool = False
    ) -> PaymentAttempt | None:
        query = select(PaymentAttemptRecord).where(
            PaymentAttemptRecord.processor == processor,
            PaymentAttemptRecord.provider_reference == provider_reference,
        )
        if for_update:
            query = query.with_for_update()
        row = self.session.scalar(query)
        return self._to_domain(row) if row else None

    def list_for_intent(self, intent_id: uuid.UUID) -> list[PaymentAttempt]:
        rows = self.session.scalars(
            select(PaymentAttemptRecord)
            .where(PaymentAttemptRecord.payment_intent_id == intent_id)
            .order_by(PaymentAttemptRecord.attempt_number)
        )
        return [self._to_domain(row) for row in rows]

    def next_attempt_number(self, intent_id: uuid.UUID) -> int:
        attempts = self.list_for_intent(intent_id)
        return attempts[-1].attempt_number + 1 if attempts else 1

    def pending_for_reconciliation(
        self,
        *,
        older_than: datetime,
        limit: int = 100,
        closed_created_after: datetime | None = None,
        checked_before_by_age: Sequence[tuple[datetime, datetime]] = (),
        window_start: datetime | None = None,
    ) -> list[PaymentAttempt]:
        """Attempts to check with their provider now.

        `older_than`: last check (updated_at) at or before this. Ticket 656: with
        `checked_before_by_age` [(created_after, checked_before), ...] a young attempt is checked
        more often: the first pair whose created_after < created_at gives the limit, else
        `older_than`. With `window_start`, a waiting attempt created at or before it is always
        returned, so the caller can close it without calling the provider.
        """
        waiting_statuses = ["requires_action", "processing", "unknown"]
        waiting = PaymentAttemptRecord.status.in_(waiting_statuses)
        if closed_created_after is not None:
            # Tickets 226 / 022: a cancelled or failed payment whose page may still be paid is
            # re-checked too, for a limited time.
            waiting = or_(
                waiting,
                PaymentAttemptRecord.status.in_(["cancelled", "failed"])
                & (PaymentAttemptRecord.created_at >= closed_created_after),
            )
        checked_before = (
            case(
                *[
                    (PaymentAttemptRecord.created_at > created_after, limit_at)
                    for created_after, limit_at in checked_before_by_age
                ],
                else_=older_than,
            )
            if checked_before_by_age
            else older_than
        )
        due = PaymentAttemptRecord.updated_at <= checked_before
        if window_start is not None:
            due = or_(
                due,
                PaymentAttemptRecord.status.in_(waiting_statuses)
                & (PaymentAttemptRecord.created_at <= window_start),
            )
        rows = self.session.scalars(
            select(PaymentAttemptRecord)
            .where(
                waiting,
                PaymentAttemptRecord.provider_reference.is_not(None),
                due,
            )
            .order_by(PaymentAttemptRecord.updated_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [self._to_domain(row) for row in rows]

    def save(self, attempt: PaymentAttempt) -> PaymentAttempt:
        row = self.session.get(PaymentAttemptRecord, attempt.id)
        if row is None:
            raise LookupError(f"payment attempt {attempt.id} does not exist")
        row.status = str(attempt.status)
        row.provider_reference = attempt.provider_reference
        row.provider_status = attempt.provider_status
        row.next_action = _action_to_json(attempt.next_action)
        row.failure_code = attempt.failure_code
        row.failure_message = attempt.failure_message
        row.provider_metadata = attempt.provider_metadata
        row.updated_at = attempt.updated_at
        self.session.flush()
        return attempt

    @staticmethod
    def _to_domain(row: PaymentAttemptRecord) -> PaymentAttempt:
        return PaymentAttempt(
            id=row.id,
            payment_intent_id=row.payment_intent_id,
            processor=row.processor,
            channel=row.channel,
            network=row.network,
            money=Money(row.amount, row.currency),
            attempt_number=row.attempt_number,
            status=AttemptStatus(row.status),
            provider_reference=row.provider_reference,
            provider_status=row.provider_status,
            next_action=_action_from_json(row.next_action),
            failure_code=row.failure_code,
            failure_message=row.failure_message,
            provider_metadata=row.provider_metadata or {},
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class ProviderEventRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def get(self, processor: str, event_key: str) -> ProviderEventRecord | None:
        return self.session.scalar(
            select(ProviderEventRecord).where(
                ProviderEventRecord.processor == processor,
                ProviderEventRecord.event_key == event_key,
            )
        )

    def add(
        self,
        *,
        processor: str,
        event_key: str,
        event_type: str,
        payload_hash: str,
        payload: dict,
    ) -> ProviderEventRecord:
        row = ProviderEventRecord(
            processor=processor,
            event_key=event_key,
            event_type=event_type,
            payload_hash=payload_hash,
            payload=payload,
            status="received",
        )
        self.session.add(row)
        try:
            self.session.flush()
        except IntegrityError as exc:
            # A concurrent callback already stored this (processor, event_key). Application
            # code sees PersistenceConflict, never the database driver's error (ticket 209).
            self.session.rollback()
            raise PersistenceConflict() from exc
        return row

    def mark(
        self,
        row: ProviderEventRecord,
        *,
        status: str,
        payment_attempt_id: uuid.UUID | None = None,
        payout_id: uuid.UUID | None = None,
        refund_id: uuid.UUID | None = None,
        error_message: str | None = None,
    ) -> ProviderEventRecord:
        row.status = status
        row.payment_attempt_id = payment_attempt_id
        row.payout_id = payout_id
        row.refund_id = refund_id
        row.error_message = error_message
        if status in {"processed", "ignored", "failed"}:
            row.processed_at = datetime.now().astimezone()
        self.session.flush()
        return row


class RefundRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, refund: Refund, *, client_id: str, processor: str) -> Refund:
        self.session.add(
            RefundRecord(
                id=refund.id,
                payment_intent_id=refund.payment_intent_id,
                payment_attempt_id=refund.payment_attempt_id,
                client_id=client_id,
                processor=processor,
                amount=refund.money.amount,
                currency=refund.money.currency,
                status=str(refund.status),
                idempotency_key=refund.idempotency_key,
                request_fingerprint=refund.request_fingerprint,
                reason=refund.reason,
                provider_reference=refund.provider_reference,
                provider_status=refund.provider_status,
                recover_from_payee=refund.recover_from_payee,
                created_at=refund.created_at,
                updated_at=refund.updated_at,
            )
        )
        self.session.flush()
        return refund

    def get_by_idempotency(self, client_id: str, key: str) -> RefundRecord | None:
        return self.session.scalar(
            select(RefundRecord).where(
                RefundRecord.client_id == client_id,
                RefundRecord.idempotency_key == key,
            )
        )

    def total_active_for_intent(self, payment_intent_id: uuid.UUID) -> int:
        value = self.session.scalar(
            select(func.coalesce(func.sum(RefundRecord.amount), 0)).where(
                RefundRecord.payment_intent_id == payment_intent_id,
                RefundRecord.status.in_(("pending", "processing", "succeeded")),
            )
        )
        return int(value or 0)

    def get_by_provider_reference(
        self, processor: str, provider_reference: str, *, for_update: bool = False
    ) -> RefundRecord | None:
        query = select(RefundRecord).where(
            RefundRecord.processor == processor,
            RefundRecord.provider_reference == provider_reference,
        )
        if for_update:
            query = query.with_for_update()
        return self.session.scalar(query)

    def save(self, refund: Refund) -> Refund:
        row = self.session.get(RefundRecord, refund.id)
        if row is None:
            raise LookupError(f"refund not found: {refund.id}")
        row.status = str(refund.status)
        row.provider_reference = refund.provider_reference
        row.provider_status = refund.provider_status
        row.updated_at = refund.updated_at
        self.session.flush()
        return refund

    def pending_for_reconciliation(
        self, *, older_than: datetime, processors: list[str], limit: int = 100
    ) -> list[RefundRecord]:
        """Refunds the provider accepted but never finished (ticket 023)."""
        if not processors:
            return []
        return list(
            self.session.scalars(
                select(RefundRecord)
                .where(
                    RefundRecord.processor.in_(processors),
                    RefundRecord.status.in_(["pending", "processing"]),
                    RefundRecord.provider_reference.is_not(None),
                    RefundRecord.updated_at <= older_than,
                )
                .order_by(RefundRecord.updated_at)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )


class PaymentOutboxRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue(self, *, client_id: str, event_type: str, aggregate_id: uuid.UUID, payload: dict):
        from opentelemetry import trace

        from payfund_app.core.observability.async_context import capture_context

        with trace.get_tracer("diddipay.outbox").start_as_current_span(
            "outbox.enqueue", kind=trace.SpanKind.PRODUCER, record_exception=False
        ):
            row = PaymentOutboxRecord(
                telemetry_context=capture_context(),
                client_id=client_id,
                event_type=event_type,
                aggregate_id=aggregate_id,
                payload=payload,
                status="pending",
            )
            self.session.add(row)
            self.session.flush()
            return row

    def claim(self, limit: int = 100, *, lease_seconds: int = 300) -> list[PaymentOutboxRecord]:
        now = datetime.now().astimezone()
        stale_before = now - timedelta(seconds=lease_seconds)
        statement = (
            select(PaymentOutboxRecord)
            .where(
                or_(
                    (
                        (PaymentOutboxRecord.status == "pending")
                        & (PaymentOutboxRecord.next_attempt_at <= now)
                    ),
                    (
                        (PaymentOutboxRecord.status == "delivering")
                        & (PaymentOutboxRecord.locked_at <= stale_before)
                    ),
                )
            )
            .order_by(PaymentOutboxRecord.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = list(self.session.scalars(statement))
        for row in rows:
            row.status = "delivering"
            row.locked_at = now
        self.session.flush()
        return rows

    def delivered(self, row: PaymentOutboxRecord) -> None:
        row.status = "delivered"
        row.delivered_at = datetime.now().astimezone()
        row.locked_at = None
        row.last_error = None
        self.session.flush()

    def failed(self, row: PaymentOutboxRecord, error: str, *, max_attempts: int = 10) -> None:
        row.attempts += 1
        row.last_error = error[:255]
        if row.attempts >= max_attempts:
            row.status = "dead_letter"
        else:
            row.status = "pending"
            delay = min(3600, 2 ** min(row.attempts, 10))
            row.next_attempt_at = datetime.now().astimezone() + timedelta(seconds=delay)
        row.locked_at = None
        self.session.flush()

    def status_counts(self) -> dict[str, int]:
        rows = self.session.execute(
            select(PaymentOutboxRecord.status, func.count()).group_by(PaymentOutboxRecord.status)
        )
        return {status: int(count) for status, count in rows}


class PayoutRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, payout: Payout) -> Payout:
        self.session.add(
            PayoutRecord(
                id=payout.id,
                client_id=payout.client_id,
                business_reference=payout.business_reference,
                beneficiary_reference=payout.beneficiary_reference,
                amount=payout.money.amount,
                fee=payout.fee,
                currency=payout.money.currency,
                status=str(payout.status),
                idempotency_key=payout.idempotency_key,
                request_fingerprint=payout.request_fingerprint,
                processor=payout.processor,
                provider_reference=payout.provider_reference,
                provider_status=payout.provider_status,
                failure_code=payout.failure_code,
                failure_message=payout.failure_message,
                metadata_json=payout.metadata,
                destination=payout.destination,
                created_at=payout.created_at,
                updated_at=payout.updated_at,
            )
        )
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise PersistenceConflict() from exc
        return payout

    def get(self, payout_id: uuid.UUID) -> Payout | None:
        row = self.session.get(PayoutRecord, payout_id)
        return self._to_domain(row) if row else None

    def get_by_idempotency(self, client_id: str, key: str) -> Payout | None:
        row = self.session.scalar(
            select(PayoutRecord).where(
                PayoutRecord.client_id == client_id,
                PayoutRecord.idempotency_key == key,
            )
        )
        return self._to_domain(row) if row else None

    def get_by_business_reference(self, client_id: str, reference: str) -> Payout | None:
        row = self.session.scalar(
            select(PayoutRecord)
            .where(
                PayoutRecord.client_id == client_id,
                PayoutRecord.business_reference == reference,
            )
            .order_by(PayoutRecord.created_at.desc())
        )
        return self._to_domain(row) if row else None

    def get_by_provider_reference(
        self, processor: str, provider_reference: str, *, for_update: bool = False
    ) -> Payout | None:
        query = select(PayoutRecord).where(
            PayoutRecord.processor == processor,
            PayoutRecord.provider_reference == provider_reference,
        )
        if for_update:
            query = query.with_for_update()
        row = self.session.scalar(query)
        return self._to_domain(row) if row else None

    def save(self, payout: Payout) -> Payout:
        row = self.session.get(PayoutRecord, payout.id)
        if row is None:
            raise LookupError(f"payout not found: {payout.id}")
        row.status = str(payout.status)
        row.provider_reference = payout.provider_reference
        row.provider_status = payout.provider_status
        row.failure_code = payout.failure_code
        row.failure_message = payout.failure_message
        row.updated_at = payout.updated_at
        self.session.flush()
        return payout

    def pending_for_reconciliation(self, *, older_than: datetime, limit: int = 100) -> list[Payout]:
        rows = self.session.scalars(
            select(PayoutRecord)
            .where(
                PayoutRecord.status.in_(["pending", "processing"]),
                PayoutRecord.provider_reference.is_not(None),
                PayoutRecord.updated_at <= older_than,
            )
            .order_by(PayoutRecord.updated_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return [self._to_domain(row) for row in rows]

    @staticmethod
    def _to_domain(row: PayoutRecord) -> Payout:
        return Payout(
            id=row.id,
            client_id=row.client_id,
            business_reference=row.business_reference,
            beneficiary_reference=row.beneficiary_reference,
            money=Money(row.amount, row.currency),
            fee=row.fee,
            status=PayoutStatus(row.status),
            idempotency_key=row.idempotency_key,
            request_fingerprint=row.request_fingerprint,
            processor=row.processor,
            provider_reference=row.provider_reference,
            provider_status=row.provider_status,
            failure_code=row.failure_code,
            failure_message=row.failure_message,
            metadata=row.metadata_json,
            destination=row.destination,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


class FinancialLedgerRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def post(
        self,
        *,
        payment_intent_id: uuid.UUID,
        event_type: str,
        event_reference: str,
        amount: int,
        currency: str,
        debit_account: str,
        credit_account: str,
    ) -> FinancialJournalRecord:
        existing = self.session.scalar(
            select(FinancialJournalRecord).where(
                FinancialJournalRecord.event_type == event_type,
                FinancialJournalRecord.event_reference == event_reference,
            )
        )
        if existing is not None:
            return existing
        journal = FinancialJournalRecord(
            payment_intent_id=payment_intent_id,
            event_type=event_type,
            event_reference=event_reference,
            amount=amount,
            currency=currency,
        )
        self.session.add(journal)
        self.session.flush()
        self.session.add_all(
            [
                FinancialEntryRecord(
                    journal_id=journal.id,
                    account=debit_account,
                    direction="debit",
                    amount=amount,
                    currency=currency,
                ),
                FinancialEntryRecord(
                    journal_id=journal.id,
                    account=credit_account,
                    direction="credit",
                    amount=amount,
                    currency=currency,
                ),
            ]
        )
        self.session.flush()
        return journal

    def post_payout(
        self,
        *,
        payout_id: uuid.UUID,
        event_type: str,
        event_reference: str,
        amount: int,
        currency: str,
        debit_account: str,
        credit_account: str,
    ) -> FinancialJournalRecord:
        existing = self.session.scalar(
            select(FinancialJournalRecord).where(
                FinancialJournalRecord.event_type == event_type,
                FinancialJournalRecord.event_reference == event_reference,
            )
        )
        if existing is not None:
            return existing
        journal = FinancialJournalRecord(
            payout_id=payout_id,
            event_type=event_type,
            event_reference=event_reference,
            amount=amount,
            currency=currency,
        )
        self.session.add(journal)
        self.session.flush()
        self.session.add_all(
            [
                FinancialEntryRecord(
                    journal_id=journal.id,
                    account=debit_account,
                    direction="debit",
                    amount=amount,
                    currency=currency,
                ),
                FinancialEntryRecord(
                    journal_id=journal.id,
                    account=credit_account,
                    direction="credit",
                    amount=amount,
                    currency=currency,
                ),
            ]
        )
        self.session.flush()
        return journal

    def payout_summary(self, payout_id: uuid.UUID) -> dict[str, int]:
        rows = self.session.execute(
            select(
                FinancialJournalRecord.event_type,
                func.coalesce(func.sum(FinancialJournalRecord.amount), 0),
            )
            .where(FinancialJournalRecord.payout_id == payout_id)
            .group_by(FinancialJournalRecord.event_type)
        )
        return {event_type: int(amount) for event_type, amount in rows}

    def summary(self, payment_intent_id: uuid.UUID) -> dict[str, int]:
        rows = self.session.execute(
            select(
                FinancialJournalRecord.event_type,
                func.coalesce(func.sum(FinancialJournalRecord.amount), 0),
            )
            .where(FinancialJournalRecord.payment_intent_id == payment_intent_id)
            .group_by(FinancialJournalRecord.event_type)
        )
        totals = {event_type: int(amount) for event_type, amount in rows}
        gross = totals.get("capture", 0)
        refunds = totals.get("refund", 0)
        fees = totals.get("processor_fee", 0)
        settlements = totals.get("settlement", 0)
        return {
            "gross_captured": gross,
            "refunded": refunds,
            "processor_fees": fees,
            "net_expected": gross - refunds - fees,
            "settled": settlements,
            "outstanding": gross - refunds - fees - settlements,
        }
