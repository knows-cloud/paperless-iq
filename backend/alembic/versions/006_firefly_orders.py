"""Firefly III module — shop profiles, uploads and order items.

Revision ID: 006
Revises: 005
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "006"
down_revision = "005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "firefly_shop_profiles",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(100), nullable=False, unique=True),
        sa.Column("shop", sa.String(30), nullable=False, server_default="amazon"),
        sa.Column("parser", sa.String(40), nullable=False, server_default="azad_items_csv"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "firefly_uploads",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("profile_id", sa.Integer(), sa.ForeignKey("firefly_shop_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False, server_default=""),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("rows_parsed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_new", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("items_duplicate", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("rows_skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("date_from", sa.Date(), nullable=True),
        sa.Column("date_to", sa.Date(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(150), nullable=False, server_default=""),
        sa.UniqueConstraint("profile_id", "sha256", name="uq_firefly_upload_sha"),
    )
    op.create_index("ix_firefly_uploads_profile_id", "firefly_uploads", ["profile_id"])
    op.create_table(
        "firefly_order_items",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("profile_id", sa.Integer(), sa.ForeignKey("firefly_shop_profiles.id", ondelete="CASCADE"), nullable=False),
        sa.Column("upload_id", sa.Integer(), sa.ForeignKey("firefly_uploads.id", ondelete="CASCADE"), nullable=False),
        sa.Column("order_id", sa.String(40), nullable=False),
        sa.Column("order_date", sa.Date(), nullable=False),
        sa.Column("item_key", sa.String(64), nullable=False),
        sa.Column("asin", sa.String(20), nullable=False, server_default=""),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("shop_category", sa.Text(), nullable=False, server_default=""),
        sa.Column("quantity", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("unit_price", sa.String(20), nullable=False),
        sa.UniqueConstraint("profile_id", "order_id", "item_key", name="uq_firefly_order_item"),
    )
    for col in ("profile_id", "upload_id", "order_id", "order_date"):
        op.create_index(f"ix_firefly_order_items_{col}", "firefly_order_items", [col])


def downgrade() -> None:
    op.drop_table("firefly_order_items")
    op.drop_table("firefly_uploads")
    op.drop_table("firefly_shop_profiles")
