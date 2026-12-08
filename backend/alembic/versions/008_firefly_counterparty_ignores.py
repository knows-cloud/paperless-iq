"""Firefly III module — counterparties deliberately left without a category rule.

Revision ID: 008
Revises: 007
Create Date: 2026-12-07
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "008"
down_revision = "007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firefly_counterparty_ignores",
        sa.Column("account_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("account_name", sa.String(255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("firefly_counterparty_ignores")
