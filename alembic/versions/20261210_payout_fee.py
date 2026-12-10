"""store DiddiPay's payout fee (ticket 419)"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "20261210_payout_fee"
down_revision: str | None = "20261128_refund_recover_from_payee"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing payouts were made with no fee: 0, so the beneficiary got the full amount.
    op.add_column(
        "payouts",
        sa.Column("fee", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        schema="payments",
    )
    op.create_check_constraint(
        "ck_payout_fee_range", "payouts", "fee >= 0 AND fee < amount", schema="payments"
    )


def downgrade() -> None:
    op.drop_constraint("ck_payout_fee_range", "payouts", type_="check", schema="payments")
    op.drop_column("payouts", "fee", schema="payments")
