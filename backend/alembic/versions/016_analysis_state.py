"""Analysis outcome per tracked document (D-74).

Rows from before get an outcome, so the upgrade does not analyze the inbox again:
``done`` if an analysis is known, otherwise ``seen``.

Revision ID: 016
Revises: 015
Create Date: 2027-01-01
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("document_tracking", sa.Column("analysis_status", sa.String(16), nullable=True))
    op.add_column(
        "document_tracking",
        sa.Column("analysis_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "document_tracking",
        sa.Column("next_analysis_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "document_tracking", sa.Column("last_analysis_error", sa.String(300), nullable=True)
    )
    op.execute(
        """
        UPDATE document_tracking SET analysis_status = CASE
            WHEN last_analyzed_at IS NOT NULL OR EXISTS (
                SELECT 1 FROM suggestions s
                WHERE s.document_id = document_tracking.document_id
                  AND s.analysis_mode <> 'grooming'
            ) THEN 'done'
            ELSE 'seen'
        END
        """
    )


def downgrade() -> None:
    op.drop_column("document_tracking", "last_analysis_error")
    op.drop_column("document_tracking", "next_analysis_at")
    op.drop_column("document_tracking", "analysis_attempts")
    op.drop_column("document_tracking", "analysis_status")
