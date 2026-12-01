"""add kyc_update enum value and account KYC fields

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-01 14:50:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE request_type ADD VALUE IF NOT EXISTS 'kyc_update'")

    op.add_column("bank_accounts", sa.Column("id_expiry_date", sa.String(length=32), nullable=True))
    op.add_column("bank_accounts", sa.Column("job", sa.String(length=255), nullable=True))
    op.add_column("bank_accounts", sa.Column("marital_status", sa.String(length=100), nullable=True))
    op.add_column(
        "bank_accounts",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("bank_accounts", "updated_at")
    op.drop_column("bank_accounts", "marital_status")
    op.drop_column("bank_accounts", "job")
    op.drop_column("bank_accounts", "id_expiry_date")
