"""Compatibility path (ticket 210). The logging setup lives in `shared_kernel.infra.logging`.
Remove after one release."""

from payfund_app.shared_kernel.infra.logging import (
    JsonFormatter,
    build_log_payload,
    configure_logging,
    emit,
    logger,
)

__all__ = ["JsonFormatter", "build_log_payload", "configure_logging", "emit", "logger"]
