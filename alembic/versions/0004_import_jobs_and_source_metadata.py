"""Add import jobs and external source metadata.

Revision ID: 0004
Revises: 0003
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

import_source_type = sa.Enum("arxiv", "openalex", name="import_source_type")
import_job_status = sa.Enum(
    "pending",
    "running",
    "completed",
    "completed_with_errors",
    "failed",
    name="import_job_status",
)


def upgrade() -> None:
    op.create_table(
        "import_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("source_type", import_source_type, nullable=False),
        sa.Column(
            "status",
            import_job_status,
            nullable=False,
            server_default="pending",
        ),
        sa.Column(
            "parameters",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("total_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("success_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("skipped_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("error_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column(
            "error_details",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_import_jobs_created_at", "import_jobs", ["created_at"])
    op.add_column(
        "data_objects",
        sa.Column(
            "source_metadata",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )
    op.alter_column("data_objects", "original_filename", nullable=True)
    op.alter_column("data_objects", "mime_type", nullable=True)
    op.alter_column("data_objects", "size_bytes", nullable=True)
    op.alter_column("data_objects", "sha256", nullable=True)
    op.drop_constraint(
        "ck_data_objects_active_has_encrypted_file", "data_objects", type_="check"
    )
    op.create_check_constraint(
        "ck_data_objects_active_has_file_or_external_id",
        "data_objects",
        "status != 'active' OR "
        "(stored_path IS NOT NULL AND encryption_nonce IS NOT NULL "
        "AND original_filename IS NOT NULL AND mime_type IS NOT NULL "
        "AND size_bytes IS NOT NULL AND sha256 IS NOT NULL) OR "
        "(source_type != 'upload' AND external_id IS NOT NULL "
        "AND stored_path IS NULL AND encryption_nonce IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_data_objects_active_has_file_or_external_id",
        "data_objects",
        type_="check",
    )
    op.create_check_constraint(
        "ck_data_objects_active_has_encrypted_file",
        "data_objects",
        "status != 'active' OR (stored_path IS NOT NULL "
        "AND encryption_nonce IS NOT NULL)",
    )
    op.alter_column("data_objects", "sha256", nullable=False)
    op.alter_column("data_objects", "size_bytes", nullable=False)
    op.alter_column("data_objects", "mime_type", nullable=False)
    op.alter_column("data_objects", "original_filename", nullable=False)
    op.drop_column("data_objects", "source_metadata")
    op.drop_index("ix_import_jobs_created_at", table_name="import_jobs")
    op.drop_table("import_jobs")
    import_job_status.drop(op.get_bind(), checkfirst=True)
    import_source_type.drop(op.get_bind(), checkfirst=True)
