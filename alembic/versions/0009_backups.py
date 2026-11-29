"""Add backup registry and single active operation constraint.

Revision ID: 0009
Revises: 0008
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

backup_type = sa.Enum("full", "incremental", name="backup_type")
backup_status = sa.Enum(
    "in_progress", "completed", "failed", "restoring", "restored", name="backup_status"
)


def upgrade() -> None:
    op.create_table(
        "backups",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("backup_type", backup_type, nullable=False),
        sa.Column(
            "parent_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("backups.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("status", backup_status, nullable=False, server_default="in_progress"),
        sa.Column("archive_path", sa.Text(), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=True),
        sa.Column("format_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "(backup_type = 'full' AND parent_id IS NULL) OR "
            "(backup_type = 'incremental' AND parent_id IS NOT NULL)",
            name="ck_backups_type_parent",
        ),
        sa.CheckConstraint(
            "parent_id IS NULL OR parent_id != id", name="ck_backups_not_own_parent"
        ),
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0", name="ck_backups_size"
        ),
        sa.CheckConstraint("format_version = 1", name="ck_backups_format_version"),
        sa.CheckConstraint(
            "status NOT IN ('completed', 'restoring', 'restored') OR "
            "(archive_path IS NOT NULL AND size_bytes IS NOT NULL "
            "AND sha256 IS NOT NULL AND completed_at IS NOT NULL)",
            name="ck_backups_completed_components",
        ),
    )
    op.create_index(
        "ix_backups_created_at", "backups", ["created_at"], unique=False
    )
    op.create_index("ix_backups_status", "backups", ["status"], unique=False)
    op.create_index(
        "uq_backups_single_active_operation",
        "backups",
        [sa.text("('active'::text)")],
        unique=True,
        postgresql_where=sa.text("status IN ('in_progress', 'restoring')"),
    )


def downgrade() -> None:
    op.drop_index("uq_backups_single_active_operation", table_name="backups")
    op.drop_index("ix_backups_status", table_name="backups")
    op.drop_index("ix_backups_created_at", table_name="backups")
    op.drop_table("backups")
    backup_status.drop(op.get_bind(), checkfirst=True)
    backup_type.drop(op.get_bind(), checkfirst=True)
