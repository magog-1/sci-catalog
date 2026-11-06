"""Add catalog objects and access events.

Revision ID: 0003
Revises: 0002
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

object_type = sa.Enum(
    "preprint",
    "article",
    "report",
    "presentation",
    "dataset",
    "other",
    name="object_type",
)
source_type = sa.Enum("upload", "arxiv", "openalex", name="source_type")
object_status = sa.Enum("active", "archived", "deleted", name="object_status")
access_event_type = sa.Enum("view", "download", name="access_event_type")


def upgrade() -> None:
    op.create_table(
        "departments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=150), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "is_active", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_table(
        "categories",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(length=150), nullable=False, unique=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("half_life_years", sa.Numeric(8, 3), nullable=False),
        sa.Column("retention_days", sa.Integer(), nullable=True),
        sa.Column(
            "is_active", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "half_life_years > 0", name="ck_categories_half_life_positive"
        ),
        sa.CheckConstraint(
            "retention_days IS NULL OR retention_days > 0",
            name="ck_categories_retention_positive",
        ),
    )
    op.create_table(
        "data_objects",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("object_type", object_type, nullable=False),
        sa.Column(
            "department_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("departments.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "category_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("categories.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "owner_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "source_type",
            source_type,
            nullable=False,
            server_default="upload",
        ),
        sa.Column("external_id", sa.String(length=255), nullable=True),
        sa.Column("doi", sa.String(length=255), nullable=True),
        sa.Column("normalized_doi", sa.String(length=255), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("publication_date", sa.Date(), nullable=True),
        sa.Column("language", sa.String(length=20), nullable=True),
        sa.Column(
            "authors",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "tags",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("original_filename", sa.String(length=500), nullable=False),
        sa.Column("stored_path", sa.Text(), nullable=True),
        sa.Column("mime_type", sa.String(length=150), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("compressed_size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("encryption_nonce", sa.LargeBinary(), nullable=True),
        sa.Column(
            "status", object_status, nullable=False, server_default="active"
        ),
        sa.Column("version_group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column(
            "is_current", sa.Boolean(), nullable=False, server_default=sa.true()
        ),
        sa.Column(
            "derived_from_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "is_redundant", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column("retention_until", sa.Date(), nullable=True),
        sa.Column("last_access_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("size_bytes >= 0", name="ck_data_objects_size_nonnegative"),
        sa.CheckConstraint(
            "compressed_size_bytes IS NULL OR compressed_size_bytes >= 0",
            name="ck_data_objects_compressed_size_nonnegative",
        ),
        sa.CheckConstraint(
            "version_number >= 1", name="ck_data_objects_version_positive"
        ),
        sa.CheckConstraint(
            "derived_from_id IS NULL OR derived_from_id != id",
            name="ck_data_objects_not_derived_from_self",
        ),
        sa.CheckConstraint(
            "status != 'active' OR (stored_path IS NOT NULL "
            "AND encryption_nonce IS NOT NULL)",
            name="ck_data_objects_active_has_encrypted_file",
        ),
    )
    op.create_index("ix_data_objects_normalized_doi", "data_objects", ["normalized_doi"])
    op.create_index("ix_data_objects_sha256", "data_objects", ["sha256"])
    op.create_index("ix_data_objects_status", "data_objects", ["status"])
    op.create_index("ix_data_objects_version_group_id", "data_objects", ["version_group_id"])
    op.create_index(
        "uq_data_objects_current_version",
        "data_objects",
        ["version_group_id"],
        unique=True,
        postgresql_where=sa.text("is_current"),
    )
    op.create_index(
        "uq_data_objects_external_source",
        "data_objects",
        ["source_type", "external_id"],
        unique=True,
        postgresql_where=sa.text(
            "source_type != 'upload' AND external_id IS NOT NULL"
        ),
    )
    op.create_table(
        "access_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("event_type", access_event_type, nullable=False),
        sa.Column("ip_address", sa.String(length=64), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_access_events_object_id", "access_events", ["object_id"])
    op.create_index("ix_access_events_created_at", "access_events", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_access_events_created_at", table_name="access_events")
    op.drop_index("ix_access_events_object_id", table_name="access_events")
    op.drop_table("access_events")
    op.drop_index("uq_data_objects_external_source", table_name="data_objects")
    op.drop_index("uq_data_objects_current_version", table_name="data_objects")
    op.drop_index("ix_data_objects_version_group_id", table_name="data_objects")
    op.drop_index("ix_data_objects_status", table_name="data_objects")
    op.drop_index("ix_data_objects_sha256", table_name="data_objects")
    op.drop_index("ix_data_objects_normalized_doi", table_name="data_objects")
    op.drop_table("data_objects")
    op.drop_table("categories")
    op.drop_table("departments")
    access_event_type.drop(op.get_bind(), checkfirst=True)
    object_status.drop(op.get_bind(), checkfirst=True)
    source_type.drop(op.get_bind(), checkfirst=True)
    object_type.drop(op.get_bind(), checkfirst=True)
