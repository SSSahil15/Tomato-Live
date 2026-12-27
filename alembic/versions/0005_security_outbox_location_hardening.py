"""Add idempotency fingerprint, batch route stops, location version, and outbox_events.

Revision ID: 0005_security_outbox_hardening
Revises: 0004_order_simulation_run_id
Create Date: 2026-12-27 18:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0005_security_outbox_hardening"
down_revision: Union[str, None] = "0004_order_simulation_run_id"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("riders", sa.Column("last_location_version", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("orders", sa.Column("idempotency_fingerprint", sa.String(length=64), nullable=True))
    op.add_column("orders", sa.Column("batch_route_stops", sa.JSON(), nullable=True))
    op.add_column("dispatch_offers", sa.Column("batch_route_stops", sa.JSON(), nullable=True))

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("target_kind", sa.String(length=16), nullable=False),
        sa.Column("target_name", sa.String(length=255), nullable=False),
        sa.Column("order_id", sa.String(length=36), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("locked_by", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("target_kind IN ('stream', 'pubsub')", name="ck_outbox_events_target_kind"),
        sa.CheckConstraint("status IN ('PENDING', 'PROCESSING', 'PUBLISHED', 'FAILED')", name="ck_outbox_events_status"),
    )
    op.create_index("ix_outbox_events_event_type", "outbox_events", ["event_type"])
    op.create_index("ix_outbox_events_order_id", "outbox_events", ["order_id"])
    op.create_index("ix_outbox_events_status", "outbox_events", ["status"])
    op.create_index("ix_outbox_events_next_retry_at", "outbox_events", ["next_retry_at"])
    op.create_index("ix_outbox_events_created_at", "outbox_events", ["created_at"])


def downgrade() -> None:
    op.drop_table("outbox_events")
    op.drop_column("dispatch_offers", "batch_route_stops")
    op.drop_column("orders", "batch_route_stops")
    op.drop_column("orders", "idempotency_fingerprint")
    op.drop_column("riders", "last_location_version")
