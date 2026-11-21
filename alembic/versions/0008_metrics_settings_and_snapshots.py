"""Add metric settings and immutable snapshot storage.

Revision ID: 0008
Revises: 0007
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

metric_scope_type = sa.Enum("system", "department", name="metric_scope_type")

DEFAULT_SETTINGS = (
    ("storage_limit_gb", 5),
    ("dark_days", 180),
    ("fuzzy_title_threshold", 0.90),
    ("half_life.preprint", 5),
    ("half_life.article", 5),
    ("half_life.report", 2),
    ("half_life.presentation", 1),
    ("half_life.dataset", 3),
    ("half_life.other", 3),
    ("device_cost_rub", 6000),
    ("device_usable_capacity_tb", 1),
    ("device_lifetime_years", 5),
    ("device_average_power_w", 8),
    ("pue", 1.54),
    ("days_per_month", 30),
)


def upgrade() -> None:
    op.create_table(
        "system_settings",
        sa.Column("key", sa.String(length=100), primary_key=True),
        sa.Column("value", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "metric_snapshots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("scope_type", metric_scope_type, nullable=False),
        sa.Column("scope_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("period_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("period_end", sa.DateTime(timezone=True), nullable=False),
        sa.Column("calculated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("metrics", postgresql.JSONB(), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint(
            "(scope_type = 'system' AND scope_id IS NULL) OR "
            "(scope_type = 'department' AND scope_id IS NOT NULL)",
            name="ck_metric_snapshots_scope",
        ),
    )
    op.create_index(
        "ix_metric_snapshots_scope_calculated",
        "metric_snapshots",
        ["scope_type", "scope_id", "calculated_at"],
    )

    settings_table = sa.table(
        "system_settings",
        sa.column("key", sa.String),
        sa.column("value", postgresql.JSONB),
    )
    op.execute(
        postgresql.insert(settings_table)
        .values([{"key": key, "value": value} for key, value in DEFAULT_SETTINGS])
        .on_conflict_do_nothing(index_elements=["key"])
    )


def downgrade() -> None:
    op.drop_index("ix_metric_snapshots_scope_calculated", table_name="metric_snapshots")
    op.drop_table("metric_snapshots")
    op.drop_table("system_settings")
    metric_scope_type.drop(op.get_bind(), checkfirst=True)
