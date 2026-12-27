"""Add optional route batching metadata columns to orders and dispatch_offers.

Revision ID: 0003_dispatch_batches
Revises: 0002_dispatch_retry_backoff
Create Date: 2026-12-27 17:30:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0003_dispatch_batches"
down_revision: Union[str, None] = "0002_dispatch_retry_backoff"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("batch_id", sa.String(length=36), nullable=True))
    op.add_column("orders", sa.Column("batch_sequence", sa.Integer(), nullable=True))
    op.create_index("ix_orders_batch_id", "orders", ["batch_id"])

    op.add_column("dispatch_offers", sa.Column("batch_id", sa.String(length=36), nullable=True))
    op.create_index("ix_dispatch_offers_batch_id", "dispatch_offers", ["batch_id"])


def downgrade() -> None:
    op.drop_index("ix_dispatch_offers_batch_id", table_name="dispatch_offers")
    op.drop_column("dispatch_offers", "batch_id")

    op.drop_index("ix_orders_batch_id", table_name="orders")
    op.drop_column("orders", "batch_sequence")
    op.drop_column("orders", "batch_id")
