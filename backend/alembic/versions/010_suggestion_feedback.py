"""Per-field record of what the user did with a suggestion.

Revision ID: 010
Revises: 009
Create Date: 2026-12-27
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "010"
down_revision = "009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "suggestion_feedback",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("suggestion_id", sa.String(36), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=False),
        sa.Column("field", sa.String(30), nullable=False),
        sa.Column("outcome", sa.String(10), nullable=False),
        sa.Column("suggested", sa.JSON(), nullable=True),
        sa.Column("applied", sa.JSON(), nullable=True),
        sa.Column("changed", sa.Boolean(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_suggestion_feedback_suggestion_id", "suggestion_feedback", ["suggestion_id"]
    )
    op.create_index("ix_suggestion_feedback_document_id", "suggestion_feedback", ["document_id"])


def downgrade() -> None:
    op.drop_table("suggestion_feedback")
