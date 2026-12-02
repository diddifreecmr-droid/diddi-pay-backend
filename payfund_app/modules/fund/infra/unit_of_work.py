"""SQLAlchemy transaction boundary for the DiddiFund use cases (ticket 211)."""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from payfund_app.modules.fund.application.errors import FundPersistenceConflict


class SqlAlchemyFundUnitOfWork:
    def __init__(self, session: Session) -> None:
        self.session = session

    def flush(self) -> None:
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise FundPersistenceConflict() from exc

    def commit(self) -> None:
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise FundPersistenceConflict() from exc

    def rollback(self) -> None:
        self.session.rollback()
