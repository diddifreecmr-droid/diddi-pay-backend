"""Command-line entrypoint for internal Payfund ops tasks."""

from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import uuid

from payfund_app.core.config import get_settings
from payfund_app.core.database import SessionLocal
from payfund_app.core.security import CurrentUser
from payfund_app.ops.maintenance import (
    audit_payment_integrity,
    backfill_wallet,
    deliver_payment_events,
    payment_event_delivery_status,
    reconcile_paystack_deposit,
    reconcile_pending_payment_intents,
    reconcile_pending_payouts,
    reconcile_pending_paystack_deposits,
    reconcile_pending_refunds,
    record_payment_settlement,
    relay_outbox_events,
    require_admin,
    run_housekeeping,
)
from payfund_app.ops.worker_health import record_worker_heartbeat
from payfund_app.shared_kernel.infra.events.bus import get_bus
from payfund_app.shared_kernel.infra.logging import configure_logging, emit


def _parse_uuid(value: str) -> uuid.UUID:
    return uuid.UUID(value)


def _emit_worker_cycle(
    reconciliation, payout_reconciliation, delivery, queue: dict[str, int]
) -> None:
    emit(
        "warning" if queue["dead_letter"] else "info",
        "ops.payment_worker.cycle",
        reconciled=reconciliation.scanned,
        payouts_reconciled=payout_reconciliation.scanned,
        delivered_this_cycle=delivery.delivered,
        **queue,
    )


def _out(line: str) -> None:
    """CLI result line on stdout (operators and the tests read it)."""
    sys.stdout.write(line + "\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m payfund_app.ops")
    sub = parser.add_subparsers(dest="command", required=True)

    backfill = sub.add_parser("backfill-wallet", help="Create a missing wallet")
    backfill.add_argument("user_id", type=_parse_uuid)
    backfill.add_argument("--phone", default=None)
    backfill.add_argument("--account-type", choices=("user", "merchant"), default="user")
    backfill.add_argument("--admin-role", default="admin")

    reconcile = sub.add_parser("reconcile-paystack", help="Reconcile a pending Paystack deposit")
    reconcile.add_argument("transaction_id", type=_parse_uuid)
    reconcile.add_argument("--admin-role", default="admin")

    sweep = sub.add_parser(
        "reconcile-paystack-pending",
        help="Sweep all pending Paystack deposits and reconcile them",
    )
    sweep.add_argument("--admin-role", default="admin")

    relay = sub.add_parser("relay-outbox", help="Publish durable outbox events to the runtime bus")
    relay.add_argument("--admin-role", default="admin")

    payment_relay = sub.add_parser(
        "relay-payment-events",
        help="Deliver signed PaymentIntent events to module callbacks",
    )
    payment_relay.add_argument("--limit", type=int, choices=range(1, 501), default=100)
    payment_relay.add_argument("--admin-role", default="admin")

    payment_worker = sub.add_parser(
        "payment-worker",
        help="Continuously reconcile PaymentIntents and relay module callbacks",
    )
    payment_worker.add_argument("--interval", type=int, default=30)
    payment_worker.add_argument("--admin-role", default="admin")

    payment_once = sub.add_parser(
        "maintain-payment-intents",
        help="Run one PaymentIntent reconciliation and callback cycle",
    )
    payment_once.add_argument("--admin-role", default="admin")

    audit = sub.add_parser(
        "audit-payment-integrity",
        help="Read-only check for missing captures or module events",
    )
    audit.add_argument("--limit", type=int, choices=range(1, 501), default=100)
    audit.add_argument("--admin-role", default="admin")

    settlement = sub.add_parser(
        "record-payment-settlement",
        help="Record a provider settlement against a PaymentIntent receivable",
    )
    settlement.add_argument("payment_intent_id", type=_parse_uuid)
    settlement.add_argument("amount", type=int)
    settlement.add_argument("settlement_reference")
    settlement.add_argument("--admin-role", default="admin")

    event_status = sub.add_parser(
        "payment-events-status",
        help="Show payment callback outbox counts, including dead letters",
    )
    event_status.add_argument("--admin-role", default="admin")

    housekeeping = sub.add_parser(
        "housekeeping",
        help="Run the standard maintenance cycle: Paystack reconciliation then outbox relay",
    )
    housekeeping.add_argument("--admin-role", default="admin")
    return parser


def _worker_step(session, name: str, step, errors: list[str]):
    """Run one worker step; on error roll back, record it and return an empty summary."""
    try:
        return step(session)
    except Exception as exc:  # noqa: BLE001 - one failing step must not stop the others
        session.rollback()
        emit(
            "error",
            "ops.payment_worker.step_failed",
            step=name,
            error=str(exc),
            exception_type=type(exc).__name__,
        )
        errors.append(f"{name}: {type(exc).__name__}")
        return _EmptySummary()


class _EmptySummary:
    """Stands in for a step summary when the step failed: every counter reads 0."""

    def __getattr__(self, _name: str) -> int:
        return 0


def _run_payment_worker(args) -> int:
    import atexit

    from payfund_app.core.observability.tracing import (
        configure_tracing,
        shutdown_tracing,
    )
    from payfund_app.core.observability.worker import (
        observe_queues,
        start_metrics_server,
        worker_cycle,
    )

    provider = configure_tracing()
    if provider:
        atexit.register(shutdown_tracing, provider)
    if get_settings().metrics_enabled:
        start_metrics_server()
    emit("info", "worker.started")
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    while not stopping.is_set():
        try:
            with worker_cycle(), SessionLocal() as session:
                # Ticket 615: each step runs even if an earlier one fails, so events already
                # decided still reach the modules. The cycle is still reported unhealthy.
                step_errors: list[str] = []
                reconciliation = _worker_step(
                    session, "payments", reconcile_pending_payment_intents, step_errors
                )
                payout_reconciliation = _worker_step(
                    session, "payouts", reconcile_pending_payouts, step_errors
                )
                _worker_step(session, "refunds", reconcile_pending_refunds, step_errors)
                delivery = deliver_payment_events(session)
                queue = payment_event_delivery_status(session)
                try:
                    observe_queues(session)
                except Exception:  # noqa: BLE001 - telemetry failure must not stop business
                    session.rollback()
                    emit("error", "telemetry.queue.failed")
                _emit_worker_cycle(reconciliation, payout_reconciliation, delivery, queue)
            record_worker_heartbeat(
                get_settings().payment_worker_heartbeat_path,
                healthy=not step_errors,
                error="; ".join(step_errors) or None,
            )
        except Exception as exc:  # noqa: BLE001 - worker must retry after transient failures
            emit(
                "error",
                "ops.payment_worker.failed",
                error=str(exc),
                exception_type=type(exc).__name__,
            )
            record_worker_heartbeat(
                get_settings().payment_worker_heartbeat_path,
                healthy=False,
                error=str(exc),
            )
        stopping.wait(args.interval)
    if provider:
        shutdown_tracing(provider)
        atexit.unregister(shutdown_tracing)
    return 0


def _audit_payment_integrity(session, args) -> int:
    report = audit_payment_integrity(session, limit=args.limit)
    for gap in report.gaps:
        _out(
            f"payment_intent_id={gap.payment_intent_id} "
            f"missing_capture={gap.missing_capture} "
            f"missing_callback={gap.missing_callback}"
        )
    _out(f"gaps_returned={len(report.gaps)} has_more={report.has_more}")
    return 2 if report.has_gaps else 0


def _maintain_payment_intents(session, args) -> int:
    reconciliation = reconcile_pending_payment_intents(session)
    payout_reconciliation = reconcile_pending_payouts(session)
    reconcile_pending_refunds(session)
    delivery = deliver_payment_events(session)
    queue = payment_event_delivery_status(session)
    _out(
        f"scanned={reconciliation.scanned} succeeded={reconciliation.succeeded} "
        f"mismatched={reconciliation.mismatched} "
        f"payouts_scanned={payout_reconciliation.scanned} delivered={delivery.delivered} "
        f"retried={delivery.retried} pending={queue['pending']} "
        f"dead_letter={queue['dead_letter']}"
    )
    return 2 if queue["dead_letter"] else 0


def _backfill_wallet(session, args) -> int:
    result = backfill_wallet(
        session,
        user_id=args.user_id,
        phone=args.phone,
        account_type=args.account_type,
    )
    _out(
        f"wallet provisioned user_id={result.user_id} account_id={result.account_id} "
        f"account_type={result.account_type} phone={result.phone}"
    )
    emit(
        "info",
        "ops.cli.backfill.done",
        user_id=str(result.user_id),
        account_id=str(result.account_id),
        account_type=result.account_type,
        phone=result.phone,
    )
    return 0


def _reconcile_paystack(session, args) -> int:
    result = reconcile_paystack_deposit(session, transaction_id=args.transaction_id)
    _out(f"transaction_id={result.transaction_id} status={result.status}")
    emit(
        "info",
        "ops.cli.reconcile.done",
        transaction_id=str(result.transaction_id),
        status=result.status,
    )
    return 0


def _reconcile_paystack_pending(session, args) -> int:
    result = reconcile_pending_paystack_deposits(session)
    _out(
        f"scanned={result.scanned} completed={result.completed} "
        f"failed={result.failed} pending={result.pending}"
    )
    emit(
        "info",
        "ops.cli.reconcile_sweep.done",
        scanned=result.scanned,
        completed=result.completed,
        failed=result.failed,
        pending=result.pending,
    )
    return 0


def _relay_outbox(session, args) -> int:
    result = relay_outbox_events(session, get_bus())
    _out(f"scanned={result.scanned} published={result.published}")
    emit(
        "info",
        "ops.cli.relay.done",
        scanned=result.scanned,
        published=result.published,
    )
    return 0


def _relay_payment_events(session, args) -> int:
    result = deliver_payment_events(session, limit=args.limit)
    _out(
        f"scanned={result.scanned} delivered={result.delivered} "
        f"retried={result.retried} unavailable={result.unavailable}"
    )
    emit(
        "info",
        "ops.cli.payment_events.done",
        scanned=result.scanned,
        delivered=result.delivered,
        retried=result.retried,
        unavailable=result.unavailable,
    )
    return 0


def _record_payment_settlement(session, args) -> int:
    result = record_payment_settlement(
        session,
        payment_intent_id=args.payment_intent_id,
        amount=args.amount,
        settlement_reference=args.settlement_reference,
    )
    _out(
        f"net_expected={result['net_expected']} settled={result['settled']} "
        f"outstanding={result['outstanding']}"
    )
    return 0


def _payment_events_status(session, args) -> int:
    result = payment_event_delivery_status(session)
    _out(" ".join(f"{key}={value}" for key, value in result.items()))
    return 2 if result["dead_letter"] else 0


def _housekeeping(session, args) -> int:
    result = run_housekeeping(session, get_bus())
    _out(
        "reconciliation_scanned="
        f"{result.reconciliation.scanned} reconciliation_completed="
        f"{result.reconciliation.completed} reconciliation_failed="
        f"{result.reconciliation.failed} reconciliation_pending="
        f"{result.reconciliation.pending} outbox_scanned="
        f"{result.outbox.scanned} outbox_published={result.outbox.published}"
    )
    emit(
        "info",
        "ops.cli.housekeeping.done",
        reconciliation_scanned=result.reconciliation.scanned,
        reconciliation_completed=result.reconciliation.completed,
        reconciliation_failed=result.reconciliation.failed,
        reconciliation_pending=result.reconciliation.pending,
        outbox_scanned=result.outbox.scanned,
        outbox_published=result.outbox.published,
    )
    return 0


# One-shot commands: name -> handler(session, args) -> exit code.
_COMMANDS = {
    "audit-payment-integrity": _audit_payment_integrity,
    "maintain-payment-intents": _maintain_payment_intents,
    "backfill-wallet": _backfill_wallet,
    "reconcile-paystack": _reconcile_paystack,
    "reconcile-paystack-pending": _reconcile_paystack_pending,
    "relay-outbox": _relay_outbox,
    "relay-payment-events": _relay_payment_events,
    "record-payment-settlement": _record_payment_settlement,
    "payment-events-status": _payment_events_status,
    "housekeeping": _housekeeping,
}


def main(argv: list[str] | None = None) -> int:
    os.environ["OBSERVABILITY_COMPONENT"] = "worker"
    get_settings.cache_clear()
    configure_logging()
    # P4 (ticket 176): outgoing calls carry X-Request-ID in every command, tracing or not.
    from payfund_app.core.observability.tracing import install_request_id_propagation

    install_request_id_propagation()
    parser = _build_parser()
    args = parser.parse_args(argv)
    admin_user = CurrentUser(uuid.uuid4(), args.admin_role, "active")
    require_admin(admin_user)

    if args.command == "payment-worker":
        if args.interval < 1:
            parser.error("--interval must be positive")
        return _run_payment_worker(args)

    handler = _COMMANDS.get(args.command)
    if handler is None:
        return 1
    with SessionLocal() as session:
        return handler(session, args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
