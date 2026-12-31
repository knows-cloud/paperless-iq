"""Which contract values PIQ wrote (D-69).

Revision ID: 014
Revises: 013
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contract_field_writes",
        sa.Column("document_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("field_name", sa.String(128), primary_key=True),
        sa.Column("value", sa.Text(), nullable=False),
        sa.Column("source", sa.String(200), nullable=False),
        sa.Column("written_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("contract_field_writes")
