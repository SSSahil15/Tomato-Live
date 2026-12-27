"""Add persistent dispatch retry backoff columns to orders.

Revision ID: 0002_dispatch_retry_backoff
Revises: 0001_initial_schema
Create Date: 2026-12-27 16:50:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0002_dispatch_retry_backoff"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "orders",
        sa.Column("dispatch_retry_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "orders",
        sa.Column("next_dispatch_retry_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_orders_next_dispatch_retry_at", "orders", ["next_dispatch_retry_at"])


def downgrade() -> None:
    op.drop_index("ix_orders_next_dispatch_retry_at", table_name="orders")
    op.drop_column("orders", "next_dispatch_retry_at")
    op.drop_column("orders", "dispatch_retry_count")
