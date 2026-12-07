"""Firefly III module — user_permissions.can_firefly.

Per-user permission for the optional Firefly III page (D-28). Only effective
while ``firefly_enabled`` is set (gated in ``require_perm`` like can_groom).

Revision ID: 005
Revises: 004
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "005"
down_revision = "004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user_permissions",
        sa.Column("can_firefly", sa.Boolean(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    with op.batch_alter_table("user_permissions") as batch:
        batch.drop_column("can_firefly")
