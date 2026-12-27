"""Add nullable simulation_run_id column to orders for batch isolation.

Revision ID: 0004_order_simulation_run_id
Revises: 0003_dispatch_batches
Create Date: 2026-12-27 17:38:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0004_order_simulation_run_id"
down_revision: Union[str, None] = "0003_dispatch_batches"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("simulation_run_id", sa.String(length=64), nullable=True))
    op.create_index("ix_orders_simulation_run_id", "orders", ["simulation_run_id"])


def downgrade() -> None:
    op.drop_index("ix_orders_simulation_run_id", table_name="orders")
    op.drop_column("orders", "simulation_run_id")
