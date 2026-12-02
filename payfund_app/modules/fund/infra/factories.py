"""Builds the DiddiFund use cases from a database session (ticket 211).

The composition happens here (infrastructure), so the application layer only sees ports.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from payfund_app.modules.fund.application.payment_use_cases import FundPaymentUseCases
from payfund_app.modules.fund.application.use_cases import FundUseCases, LoanUseCases
from payfund_app.modules.fund.infra.repositories import (
    CampaignRepository,
    FundPaymentEventInboxRepository,
    FundPaymentOrderRepository,
    InvestmentRepository,
    LoanRepository,
)
from payfund_app.modules.fund.infra.unit_of_work import SqlAlchemyFundUnitOfWork


def fund_use_cases(session: Session, *, wallet) -> FundUseCases:
    return FundUseCases(
        campaigns=CampaignRepository(session),
        investments=InvestmentRepository(session),
        uow=SqlAlchemyFundUnitOfWork(session),
        wallet=wallet,
    )


def loan_use_cases(session: Session, *, wallet, scoring) -> LoanUseCases:
    return LoanUseCases(
        campaigns=CampaignRepository(session),
        loans=LoanRepository(session),
        uow=SqlAlchemyFundUnitOfWork(session),
        wallet=wallet,
        scoring=scoring,
    )


def fund_payment_use_cases(session: Session, payments=None) -> FundPaymentUseCases:
    return FundPaymentUseCases(
        campaigns=CampaignRepository(session),
        investments=InvestmentRepository(session),
        orders=FundPaymentOrderRepository(session),
        inbox=FundPaymentEventInboxRepository(session),
        uow=SqlAlchemyFundUnitOfWork(session),
        payments=payments,
    )
