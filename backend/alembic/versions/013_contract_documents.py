"""What the contracts module read per document (D-68).

Revision ID: 013
Revises: 012
Create Date: 2026-12-30
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contract_documents",
        sa.Column("document_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("correspondent_id", sa.Integer(), nullable=True),
        sa.Column("contract_number", sa.String(255), nullable=True),
        sa.Column("document_date", sa.Date(), nullable=True),
        sa.Column("extraction_json", sa.Text(), nullable=False),
        sa.Column("cancellation", sa.Boolean(), nullable=False),
        sa.Column("text_hash", sa.String(64), nullable=False),
        sa.Column("extraction_version", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_contract_documents_contract_number", "contract_documents", ["contract_number"]
    )


def downgrade() -> None:
    op.drop_table("contract_documents")
