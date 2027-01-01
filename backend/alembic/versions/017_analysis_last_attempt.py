"""Time of the last automated or retried analysis attempt (D-74).

Rows from before keep NULL: no column recorded it.

Revision ID: 017
Revises: 016
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "document_tracking",
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("document_tracking", "last_attempt_at")
