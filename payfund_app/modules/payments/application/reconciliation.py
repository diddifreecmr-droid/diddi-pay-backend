"""Provider verification fallback for payment attempts missing a final webhook."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from payfund_app.modules.payments.application.errors import (
    ProcessorCallUncertain,
    ProcessorRequestRejected,
)
from payfund_app.modules.payments.application.ports import PAGE_NOT_YET_COMPLETED
from payfund_app.modules.payments.application.processor_router import (
    ProcessorRoutingError,
)
from payfund_app.modules.payments.application.success import (
    record_payment_outcome,
    record_payment_success,
)
from payfund_app.modules.payments.application.webhooks import PaymentWebhookUseCases
from payfund_app.modules.payments.domain import AttemptStatus, PaymentIntentStatus


# Tickets 226 / 022: how long after creation a cancelled or failed payment is still re-checked
# with the provider (longer than any provider payment page lives: Paystack about 30 min).
CLOSED_RECHECK_WINDOW = timedelta(hours=2)
# Ticket 022: a payment whose customer still has not acted after this is given up as failed
# (reason "expired"). Longer than the Paystack page life, so a paid page is never cut short.
PAYMENT_PAGE_LIFETIME = timedelta(minutes=60)
PAYMENT_PAGE_EXPIRED = "PAYMENT_PAGE_EXPIRED"
# Ticket 656 (human decision 2026-12-17): payments are instant. A payment is checked with its
# provider only inside this window after creation; then it fails for good and support handles it.
VERIFICATION_WINDOW = timedelta(hours=2)
# (attempt younger than, check at most every): every minute for the first 5 minutes, then spaced.
VERIFICATION_SCHEDULE = (
    (timedelta(minutes=5), timedelta(minutes=1)),
    (timedelta(minutes=30), timedelta(minutes=10)),
)
VERIFICATION_LATE_GAP = timedelta(minutes=30)
PAYMENT_VERIFICATION_TIMEOUT = "PAYMENT_VERIFICATION_TIMEOUT"
_WAITING = {AttemptStatus.REQUIRES_ACTION, AttemptStatus.PROCESSING, AttemptStatus.UNKNOWN}


@dataclass(frozen=True, slots=True)
class ReconciliationSummary:
    scanned: int
    succeeded: int
    failed: int
    pending: int
    mismatched: int
    # Ticket 656: attempts given up after VERIFICATION_WINDOW, for the support signal.
    timed_out: tuple[str, ...] = ()


class PaymentReconciliationUseCases:
    def __init__(
        self, intents, attempts, events, processors, uow, outbox=None, accounting=None
    ) -> None:
        self.intents = intents
        self.attempts = attempts
        self.events = events
        self.processors = processors
        self.uow = uow
        self.outbox = outbox
        self.accounting = accounting

    def run(
        self, *, minimum_age_seconds: int | None = None, limit: int = 100
    ) -> ReconciliationSummary:
        """Check waiting attempts with their provider.

        Default (ticket 656): VERIFICATION_SCHEDULE by attempt age, and an attempt still waiting
        after VERIFICATION_WINDOW fails without a provider call. `minimum_age_seconds` replaces
        the schedule with one fixed gap (tests, manual runs).
        """
        now = datetime.now(UTC)
        if minimum_age_seconds is None:
            candidates = self.attempts.pending_for_reconciliation(
                older_than=now - VERIFICATION_LATE_GAP,
                limit=limit,
                closed_created_after=now - CLOSED_RECHECK_WINDOW,
                checked_before_by_age=[
                    (now - younger_than, now - gap) for younger_than, gap in VERIFICATION_SCHEDULE
                ],
                window_start=now - VERIFICATION_WINDOW,
            )
        else:
            candidates = self.attempts.pending_for_reconciliation(
                older_than=now - timedelta(seconds=minimum_age_seconds),
                limit=limit,
                closed_created_after=now - CLOSED_RECHECK_WINDOW,
            )
        succeeded = failed = pending = mismatched = 0
        timed_out: list[str] = []
        for attempt in candidates:
            if attempt.status in _WAITING and attempt.created_at <= now - VERIFICATION_WINDOW:
                # Ticket 656: no final answer inside the window. Fail for good, no provider call.
                if self._give_up(attempt, now):
                    timed_out.append(str(attempt.id))
                    failed += 1
                continue
            try:
                processor = self.processors.get(attempt.processor)
            except ProcessorRoutingError as exc:
                self._log(
                    attempt,
                    "failed",
                    {"reason": str(exc), "outcome": "processor_unavailable"},
                )
                self._checked(attempt, now)
                pending += 1
                self.uow.commit()
                continue
            try:
                result = processor.verify_payment(attempt.provider_reference)
            except ProcessorCallUncertain as exc:
                self._log(attempt, "failed", {"reason": str(exc), "outcome": "unknown"})
                self._checked(attempt, now)
                pending += 1
                self.uow.commit()
                continue
            except ProcessorRequestRejected as exc:
                # Ticket 615: the provider refused the call (for example bad credentials). Keep
                # the attempt as it is, check it again after minimum_age, and go on with the
                # others: one refused provider must not stop every payment, payout and event.
                self._log(attempt, "failed", {"reason": str(exc), "outcome": "provider_rejected"})
                self._checked(attempt, now)
                pending += 1
                self.uow.commit()
                continue
            intent = self.intents.get(attempt.payment_intent_id, for_update=True)
            if intent is None:
                self._log(attempt, "failed", {"reason": "intent_missing"})
                failed += 1
                self.uow.commit()
                continue
            if result.status == AttemptStatus.SUCCEEDED and (
                result.provider_reference != attempt.provider_reference
                or result.amount != attempt.money.amount
                or result.currency != attempt.money.currency
            ):
                self._log(attempt, "failed", {"reason": "amount_or_currency_mismatch"})
                self._checked(attempt, now)
                mismatched += 1
                self.uow.commit()
                continue
            if (
                attempt.status in {AttemptStatus.CANCELLED, AttemptStatus.FAILED}
                and result.status != AttemptStatus.SUCCEEDED
            ):
                # Tickets 226 / 022: still unpaid after cancel or failure. Check again after
                # minimum_age, not every cycle; no inbox row for a non-event.
                self._checked(attempt, now)
                pending += 1
                self.uow.commit()
                continue
            status = result.status
            page_never_completed = status == AttemptStatus.REQUIRES_ACTION or (
                # Ticket 606: the provider still does not know the payment (PawaPay page never
                # paid). Without this the payment stays "processing" forever.
                status == AttemptStatus.PROCESSING
                and result.provider_status == PAGE_NOT_YET_COMPLETED
            )
            if page_never_completed and attempt.created_at <= now - PAYMENT_PAGE_LIFETIME:
                # Ticket 022: the customer never completed the page; give up now.
                status = AttemptStatus.FAILED
                attempt.failure_code = PAYMENT_PAGE_EXPIRED
                attempt.failure_message = "the customer did not complete the payment page in time"
            updater = PaymentWebhookUseCases(self.intents, self.attempts, self.events, self.uow)
            was_succeeded = intent.status == PaymentIntentStatus.SUCCEEDED
            previous_status = intent.status
            updater._apply_status(intent, attempt, status)
            attempt.provider_status = result.provider_status
            # Ticket 656: this check counts, so the schedule spaces the next one.
            attempt.updated_at = now
            self.attempts.save(attempt)
            self.intents.save(intent)
            if result.status == AttemptStatus.SUCCEEDED and not was_succeeded:
                record_payment_success(
                    intent,
                    attempt,
                    event_key=f"reconciliation:{attempt.id}",
                    outbox=self.outbox,
                    accounting=self.accounting,
                    fee=result.fee or 0,
                )
            record_payment_outcome(
                intent,
                attempt,
                previous_status=previous_status,
                event_key=f"reconciliation:{attempt.id}",
                outbox=self.outbox,
            )
            self._log(
                attempt,
                "processed",
                {"provider_status": result.provider_status, "outcome": str(status)},
            )
            if status == AttemptStatus.SUCCEEDED:
                succeeded += 1
            elif status == AttemptStatus.FAILED:
                failed += 1
            else:
                pending += 1
            self.uow.commit()
        return ReconciliationSummary(
            len(candidates), succeeded, failed, pending, mismatched, tuple(timed_out)
        )

    def _checked(self, attempt, now: datetime) -> None:
        """Record that the attempt was just checked: the schedule spaces the next check."""
        attempt.updated_at = now
        self.attempts.save(attempt)

    def _give_up(self, attempt, now: datetime) -> bool:
        intent = self.intents.get(attempt.payment_intent_id, for_update=True)
        if intent is None:
            self._log(attempt, "failed", {"reason": "intent_missing"})
            self._checked(attempt, now)
            self.uow.commit()
            return False
        attempt.failure_code = PAYMENT_VERIFICATION_TIMEOUT
        attempt.failure_message = "no final answer from the provider within 2 hours"
        previous_status = intent.status
        updater = PaymentWebhookUseCases(self.intents, self.attempts, self.events, self.uow)
        updater._apply_status(intent, attempt, AttemptStatus.FAILED)
        attempt.updated_at = now
        self.attempts.save(attempt)
        self.intents.save(intent)
        record_payment_outcome(
            intent,
            attempt,
            previous_status=previous_status,
            event_key=f"reconciliation:{attempt.id}",
            outbox=self.outbox,
        )
        self._log(
            attempt,
            "processed",
            {"provider_status": attempt.provider_status, "outcome": "verification_timeout"},
        )
        self.uow.commit()
        return True

    def _log(self, attempt, status: str, payload: dict) -> None:
        encoded = json.dumps(payload, sort_keys=True).encode()
        row = self.events.add(
            processor=attempt.processor,
            event_key=f"reconciliation:{attempt.id}:{datetime.now(UTC).isoformat()}",
            event_type="reconciliation.verify",
            payload_hash=hashlib.sha256(encoded).hexdigest(),
            payload=payload,
        )
        self.events.mark(
            row,
            status=status,
            payment_attempt_id=attempt.id,
            error_message=payload.get("reason"),
        )
