"""Ports used by the DiddiFund use cases (ticket 211).

The use cases receive their repositories and a unit of work; they import no database code.
Rows returned by the repositories are typed loosely here: the application only reads their
fields, it never builds them itself.
"""

from __future__ import annotations

from typing import Any, Protocol

# Repository rows (campaign, investment, loan, installment, payment order).
CampaignRow = Any
InvestmentRow = Any
LoanRow = Any
InstallmentRow = Any


class FundUnitOfWorkPort(Protocol):
    """Transaction boundary. commit()/flush() raise FundPersistenceConflict on a
    uniqueness conflict (the transaction is rolled back first)."""

    def flush(self) -> None: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...
