"""Add lineage event history.

Revision ID: 0007
Revises: 0006
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

lineage_event_type = sa.Enum(
    "imported", "versioned", "derived", "transformed", name="lineage_event_type"
)


def upgrade() -> None:
    op.create_table(
        "lineage_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "source_object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "target_object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("event_type", lineage_event_type, nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column(
            "actor_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_lineage_events_source_object_id", "lineage_events", ["source_object_id"]
    )
    op.create_index(
        "ix_lineage_events_target_object_id", "lineage_events", ["target_object_id"]
    )
    op.create_index("ix_lineage_events_created_at", "lineage_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_lineage_events_created_at", table_name="lineage_events")
    op.drop_index(
        "ix_lineage_events_target_object_id", table_name="lineage_events"
    )
    op.drop_index(
        "ix_lineage_events_source_object_id", table_name="lineage_events"
    )
    op.drop_table("lineage_events")
    lineage_event_type.drop(op.get_bind(), checkfirst=True)
