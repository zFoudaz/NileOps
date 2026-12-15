"""add document_verifications table for AI verification results

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-15 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, None] = "c3d4e5f6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    json_type = postgresql.JSONB(astext_type=sa.Text()).with_variant(sa.JSON(), "sqlite")

    op.create_table(
        "document_verifications",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("document_id", sa.UUID(), nullable=False),
        sa.Column("request_id", sa.UUID(), nullable=False),
        sa.Column("status", sa.String(length=30), nullable=False),
        sa.Column("verdict", sa.String(length=20), nullable=True),
        sa.Column("detected_subtype", sa.String(length=80), nullable=True),
        sa.Column("summary_ar", sa.Text(), nullable=True),
        sa.Column("extracted_fields", json_type, nullable=True),
        sa.Column("checks", json_type, nullable=True),
        sa.Column("warnings", json_type, nullable=True),
        sa.Column("out_of_band_checklist", json_type, nullable=True),
        sa.Column("tools_used", json_type, nullable=True),
        sa.Column("model_name", sa.String(length=150), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("(CURRENT_TIMESTAMP)"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["request_id"], ["requests.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_document_verifications_document_id"),
        "document_verifications",
        ["document_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_document_verifications_request_id"),
        "document_verifications",
        ["request_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_document_verifications_request_id"), table_name="document_verifications")
    op.drop_index(op.f("ix_document_verifications_document_id"), table_name="document_verifications")
    op.drop_table("document_verifications")
