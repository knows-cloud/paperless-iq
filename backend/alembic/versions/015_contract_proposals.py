"""One reviewable proposal per contract (D-70).

Revision ID: 015
Revises: 014
Create Date: 2026-12-31
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "contract_proposals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("contract_key", sa.String(280), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("proposed_json", sa.Text(), nullable=False),
        sa.Column("current_json", sa.Text(), nullable=False),
        sa.Column("flags_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_by", sa.String(150), nullable=True),
        sa.UniqueConstraint("contract_key"),
    )
    op.create_index("ix_contract_proposals_status", "contract_proposals", ["status"])


def downgrade() -> None:
    op.drop_table("contract_proposals")
