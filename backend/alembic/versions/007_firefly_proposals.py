"""Firefly III module — split proposals and category rules.

Revision ID: 007
Revises: 006
Create Date: 2026-11-25
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "007"
down_revision = "006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firefly_proposals",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tx_group_id", sa.Integer(), nullable=False, unique=True),
        sa.Column("journal_id", sa.Integer(), nullable=False),
        sa.Column("tx_type", sa.String(20), nullable=False),
        sa.Column("tx_date", sa.Date(), nullable=False),
        sa.Column("amount", sa.String(20), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False, server_default=""),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("counterparty", sa.String(255), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("confidence", sa.String(10), nullable=False, server_default="low"),
        sa.Column("reasons", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("order_ids", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("splits_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("original_json", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    for col in ("status", "confidence", "tx_date"):
        op.create_index(f"ix_firefly_proposals_{col}", "firefly_proposals", [col])
    op.create_table(
        "firefly_category_rules",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("pattern", sa.Text(), nullable=False),
        sa.Column("firefly_category", sa.String(255), nullable=False),
        sa.Column("tags", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("source", sa.String(20), nullable=False, server_default="manual"),
        sa.Column("hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("kind", "pattern", name="uq_firefly_category_rule"),
    )


def downgrade() -> None:
    op.drop_table("firefly_category_rules")
    op.drop_table("firefly_proposals")
