"""SQLAlchemy records for provider-neutral payment orchestration."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CHAR,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from payfund_app.core.database import Base


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        PgUUID(as_uuid=True), primary_key=True, server_default=text("uuid_generate_v4()")
    )


class PaymentIntentRecord(Base):
    __tablename__ = "payment_intents"
    __table_args__ = (
        UniqueConstraint(
            "client_id", "idempotency_key", name="uq_payment_intents_client_idempotency"
        ),
        CheckConstraint("amount > 0", name="ck_payment_intents_amount_positive"),
        CheckConstraint(
            "refunded_amount >= 0 AND refunded_amount <= amount",
            name="ck_payment_intents_refunded_amount",
        ),
        CheckConstraint(
            "status IN ('requires_action','processing','succeeded','failed','cancelled',"
            "'partially_refunded','refunded')",
            name="ck_payment_intents_status",
        ),
        Index("idx_payment_intents_business", "client_id", "business_reference"),
        Index("idx_payment_intents_status_updated", "status", "updated_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    business_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    payer_user_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    payee_user_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    metadata_json: Mapped[dict] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    refunded_amount: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PaymentAttemptRecord(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint("payment_intent_id", "attempt_number", name="uq_payment_attempt_number"),
        CheckConstraint("amount > 0", name="ck_payment_attempts_amount_positive"),
        CheckConstraint("attempt_number > 0", name="ck_payment_attempt_number_positive"),
        CheckConstraint(
            "status IN ('pending','requires_action','processing','succeeded','failed',"
            "'cancelled','unknown')",
            name="ck_payment_attempts_status",
        ),
        Index("idx_payment_attempts_intent", "payment_intent_id", "attempt_number"),
        Index(
            "uq_payment_attempt_provider_reference",
            "processor",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
        ),
        Index(
            "uq_payment_attempt_success",
            "payment_intent_id",
            unique=True,
            postgresql_where=text("status = 'succeeded'"),
        ),
        Index("idx_payment_attempts_status_updated", "status", "updated_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    payment_intent_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("payments.payment_intents.id", ondelete="CASCADE"),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(nullable=False)
    processor: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[str | None] = mapped_column(String(40))
    network: Mapped[str | None] = mapped_column(String(40))
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(160))
    provider_status: Mapped[str | None] = mapped_column(String(80))
    next_action: Mapped[dict | None] = mapped_column(JSONB)
    failure_code: Mapped[str | None] = mapped_column(String(80))
    failure_message: Mapped[str | None] = mapped_column(String(255))
    provider_metadata: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ProviderEventRecord(Base):
    __tablename__ = "provider_events"
    __table_args__ = (
        UniqueConstraint("processor", "event_key", name="uq_provider_event_key"),
        CheckConstraint(
            "status IN ('received','processed','ignored','failed')",
            name="ck_provider_events_status",
        ),
        CheckConstraint(
            "num_nonnulls(payment_attempt_id, payout_id, refund_id) <= 1",
            name="ck_provider_events_single_owner",
        ),
        Index("idx_provider_events_status_created", "status", "created_at"),
        Index("idx_provider_events_payout", "payout_id", "created_at"),
        Index("idx_provider_events_refund", "refund_id", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    processor: Mapped[str] = mapped_column(String(64), nullable=False)
    event_key: Mapped[str] = mapped_column(String(180), nullable=False)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    payment_attempt_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payment_attempts.id")
    )
    payout_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payouts.id")
    )
    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.refunds.id")
    )
    error_message: Mapped[str | None] = mapped_column(String(255))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class RefundRecord(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        UniqueConstraint("client_id", "idempotency_key", name="uq_refunds_client_idempotency"),
        CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        CheckConstraint(
            "status IN ('pending','processing','succeeded','failed')",
            name="ck_refunds_status",
        ),
        Index(
            "uq_refund_provider_reference",
            "processor",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
        ),
        Index("idx_refunds_intent_created", "payment_intent_id", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    payment_intent_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payment_intents.id"), nullable=False
    )
    payment_attempt_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payment_attempts.id"), nullable=False
    )
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    processor: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255))
    provider_reference: Mapped[str | None] = mapped_column(String(160))
    provider_status: Mapped[str | None] = mapped_column(String(80))
    # Ticket 121: the owning module must also take the money back from the payee.
    recover_from_payee: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PaymentOutboxRecord(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','delivering','delivered','dead_letter')",
            name="ck_payment_outbox_status",
        ),
        Index(
            "idx_payment_outbox_pending",
            "status",
            "next_attempt_at",
            "locked_at",
            "created_at",
        ),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    telemetry_context: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    attempts: Mapped[int] = mapped_column(nullable=False, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(String(255))
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class BackofficeCommandRecord(Base):
    __tablename__ = "backoffice_commands"
    __table_args__ = (
        UniqueConstraint("client_id", "command_id", name="uq_backoffice_command_id"),
        UniqueConstraint("client_id", "idempotency_key", name="uq_backoffice_command_idempotency"),
        CheckConstraint(
            "status IN ('processing','completed','failed')",
            name="ck_backoffice_command_status",
        ),
        Index("idx_backoffice_command_target", "target_type", "target_id", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    command_id: Mapped[str] = mapped_column(String(128), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    target_type: Mapped[str] = mapped_column(String(40), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class SupportRefundActionRecord(Base):
    __tablename__ = "support_refund_actions"
    __table_args__ = (
        UniqueConstraint(
            "client_id", "idempotency_key", name="uq_support_refund_action_idempotency"
        ),
        UniqueConstraint("client_id", "command_id", name="uq_support_refund_action_command"),
        CheckConstraint(
            "status IN ('processing','succeeded','failed','unknown')",
            name="ck_support_refund_action_status",
        ),
        Index("idx_support_refund_action_case", "support_case_id", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    command_id: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    support_case_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    operator_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    delegation_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payment_intent_id: Mapped[uuid.UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    refund_id: Mapped[uuid.UUID | None] = mapped_column(PgUUID(as_uuid=True))
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(80), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class PayoutRecord(Base):
    __tablename__ = "payouts"
    __table_args__ = (
        UniqueConstraint("client_id", "idempotency_key", name="uq_payout_client_idempotency"),
        CheckConstraint("amount > 0", name="ck_payout_amount_positive"),
        CheckConstraint("fee >= 0 AND fee < amount", name="ck_payout_fee_range"),
        CheckConstraint(
            "status IN ('pending','processing','succeeded','failed','disputed')",
            name="ck_payout_status",
        ),
        Index("idx_payout_business", "client_id", "business_reference"),
        Index("idx_payout_status_updated", "status", "updated_at"),
        Index(
            "uq_payout_provider_reference",
            "processor",
            "provider_reference",
            unique=True,
            postgresql_where=text("provider_reference IS NOT NULL"),
        ),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    client_id: Mapped[str] = mapped_column(String(64), nullable=False)
    business_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    beneficiary_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Ticket 419: DiddiPay's fee taken from `amount`; the beneficiary gets amount - fee.
    fee: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(180), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    processor: Mapped[str] = mapped_column(String(64), nullable=False)
    provider_reference: Mapped[str | None] = mapped_column(String(160))
    provider_status: Mapped[str | None] = mapped_column(String(80))
    failure_code: Mapped[str | None] = mapped_column(String(80))
    failure_message: Mapped[str | None] = mapped_column(String(255))
    metadata_json: Mapped[dict] = mapped_column(
        "metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # {"type": "mobile_money", "phone": ..., "network": ...} -- NULL on payouts created
    # before this column existed (always simulated back then) and on any payout that never
    # reached a real destination-aware processor. Kept separate from beneficiary_reference
    # (the opaque business identity) so the two can evolve independently.
    destination: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FinancialJournalRecord(Base):
    __tablename__ = "financial_journals"
    __table_args__ = (
        UniqueConstraint("event_type", "event_reference", name="uq_financial_journal_event"),
        CheckConstraint("amount > 0", name="ck_financial_journal_amount"),
        CheckConstraint(
            "num_nonnulls(payment_intent_id, payout_id) = 1",
            name="ck_financial_journal_single_owner",
        ),
        Index("idx_financial_journal_intent", "payment_intent_id", "created_at"),
        Index("idx_financial_journal_payout", "payout_id", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    payment_intent_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payment_intents.id")
    )
    payout_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("payments.payouts.id")
    )
    event_type: Mapped[str] = mapped_column(String(40), nullable=False)
    event_reference: Mapped[str] = mapped_column(String(180), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FinancialEntryRecord(Base):
    __tablename__ = "financial_entries"
    __table_args__ = (
        CheckConstraint("direction IN ('debit','credit')", name="ck_financial_entry_direction"),
        CheckConstraint("amount > 0", name="ck_financial_entry_amount"),
        Index("idx_financial_entry_journal", "journal_id"),
        Index("idx_financial_entry_account", "account", "created_at"),
        {"schema": "payments"},
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    journal_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("payments.financial_journals.id", ondelete="RESTRICT"),
        nullable=False,
    )
    account: Mapped[str] = mapped_column(String(128), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(CHAR(3), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
