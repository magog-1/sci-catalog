"""Add manually reviewed duplicate candidate links.

Revision ID: 0006
Revises: 0005
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

duplicate_match_type = sa.Enum(
    "sha256", "doi", "fuzzy_title", name="duplicate_match_type"
)
duplicate_status = sa.Enum(
    "detected", "confirmed", "rejected", name="duplicate_status"
)


def upgrade() -> None:
    op.create_table(
        "duplicate_links",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "candidate_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("match_type", duplicate_match_type, nullable=False),
        sa.Column("score", sa.Numeric(5, 4), nullable=False),
        sa.Column(
            "status", duplicate_status, nullable=False, server_default="detected"
        ),
        sa.Column(
            "golden_record_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "reviewed_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "object_id < candidate_id", name="ck_duplicate_links_canonical_pair"
        ),
        sa.CheckConstraint(
            "object_id != candidate_id", name="ck_duplicate_links_no_self_match"
        ),
        sa.CheckConstraint(
            "score >= 0 AND score <= 1", name="ck_duplicate_links_score_range"
        ),
        sa.CheckConstraint(
            "golden_record_id IS NULL OR golden_record_id = object_id "
            "OR golden_record_id = candidate_id",
            name="ck_duplicate_links_golden_in_pair",
        ),
        sa.CheckConstraint(
            "(status = 'detected' AND golden_record_id IS NULL "
            "AND reviewed_by IS NULL AND reviewed_at IS NULL) OR "
            "(status = 'confirmed' AND golden_record_id IS NOT NULL "
            "AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR "
            "(status = 'rejected' AND golden_record_id IS NULL "
            "AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_duplicate_links_review_state",
        ),
        sa.UniqueConstraint(
            "object_id",
            "candidate_id",
            "match_type",
            name="uq_duplicate_links_pair_match_type",
        ),
    )
    op.create_index("ix_duplicate_links_object_id", "duplicate_links", ["object_id"])
    op.create_index(
        "ix_duplicate_links_candidate_id", "duplicate_links", ["candidate_id"]
    )
    op.create_index("ix_duplicate_links_status", "duplicate_links", ["status"])
    op.create_index(
        "ix_duplicate_links_match_type", "duplicate_links", ["match_type"]
    )
    op.create_index("ix_duplicate_links_created_at", "duplicate_links", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_duplicate_links_created_at", table_name="duplicate_links")
    op.drop_index("ix_duplicate_links_match_type", table_name="duplicate_links")
    op.drop_index("ix_duplicate_links_status", table_name="duplicate_links")
    op.drop_index("ix_duplicate_links_candidate_id", table_name="duplicate_links")
    op.drop_index("ix_duplicate_links_object_id", table_name="duplicate_links")
    op.drop_table("duplicate_links")
    duplicate_status.drop(op.get_bind(), checkfirst=True)
    duplicate_match_type.drop(op.get_bind(), checkfirst=True)
