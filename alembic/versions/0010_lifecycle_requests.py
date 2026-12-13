"""Add owner lifecycle requests.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

lifecycle_request_type = sa.Enum("archive", "delete", name="lifecycle_request_type")
lifecycle_request_status = sa.Enum(
    "pending", "approved", "rejected", "cancelled", name="lifecycle_request_status"
)


def upgrade() -> None:
    op.create_table(
        "lifecycle_requests",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "requested_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("request_type", lifecycle_request_type, nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "status", lifecycle_request_status, nullable=False, server_default="pending"
        ),
        sa.Column(
            "reviewed_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("review_comment", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(btrim(reason)) BETWEEN 1 AND 2000",
            name="ck_lifecycle_requests_reason_length",
        ),
        sa.CheckConstraint(
            "review_comment IS NULL OR length(review_comment) <= 2000",
            name="ck_lifecycle_requests_review_comment_length",
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND reviewed_by IS NULL "
            "AND review_comment IS NULL AND reviewed_at IS NULL) OR "
            "(status = 'approved' AND reviewed_by IS NOT NULL "
            "AND reviewed_at IS NOT NULL) OR "
            "(status = 'rejected' AND reviewed_by IS NOT NULL "
            "AND reviewed_at IS NOT NULL AND review_comment IS NOT NULL "
            "AND length(btrim(review_comment)) > 0) OR "
            "(status = 'cancelled' AND reviewed_by IS NULL "
            "AND review_comment IS NULL AND reviewed_at IS NULL)",
            name="ck_lifecycle_requests_review_state",
        ),
    )
    op.create_index(
        "ix_lifecycle_requests_object_id", "lifecycle_requests", ["object_id"]
    )
    op.create_index(
        "ix_lifecycle_requests_requested_by", "lifecycle_requests", ["requested_by"]
    )
    op.create_index("ix_lifecycle_requests_status", "lifecycle_requests", ["status"])
    op.create_index(
        "ix_lifecycle_requests_created_at", "lifecycle_requests", ["created_at"]
    )
    op.create_index(
        "uq_lifecycle_requests_pending_object",
        "lifecycle_requests",
        ["object_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("uq_lifecycle_requests_pending_object", table_name="lifecycle_requests")
    op.drop_index("ix_lifecycle_requests_created_at", table_name="lifecycle_requests")
    op.drop_index("ix_lifecycle_requests_status", table_name="lifecycle_requests")
    op.drop_index("ix_lifecycle_requests_requested_by", table_name="lifecycle_requests")
    op.drop_index("ix_lifecycle_requests_object_id", table_name="lifecycle_requests")
    op.drop_table("lifecycle_requests")
    lifecycle_request_status.drop(op.get_bind(), checkfirst=True)
    lifecycle_request_type.drop(op.get_bind(), checkfirst=True)
