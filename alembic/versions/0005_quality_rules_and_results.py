"""Add binary data quality rules and result history.

Revision ID: 0005
Revises: 0004
"""
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

quality_rule_type = sa.Enum(
    "required_metadata",
    "publication_date",
    "size_bytes",
    "sha256",
    "doi_conflict",
    name="quality_rule_type",
)
quality_result_status = sa.Enum("pass", "fail", name="quality_result_status")

RULES = (
    (
        "10000000-0000-0000-0000-000000000001",
        "required_metadata",
        "Обязательные метаданные",
        "Проверяет название, тип, владельца, отдел, категорию и источник.",
    ),
    (
        "10000000-0000-0000-0000-000000000002",
        "publication_date_not_future",
        "Дата публикации",
        "Проверяет, что дата публикации не находится в будущем.",
    ),
    (
        "10000000-0000-0000-0000-000000000003",
        "size_bytes_positive",
        "Размер в метаданных",
        "Проверяет, что размер объекта больше нуля.",
    ),
    (
        "10000000-0000-0000-0000-000000000004",
        "sha256_present",
        "SHA-256 в метаданных",
        "Проверяет наличие строки из 64 шестнадцатеричных символов.",
    ),
    (
        "10000000-0000-0000-0000-000000000005",
        "doi_no_conflict",
        "Конфликт DOI",
        "Проверяет DOI на конфликт с другим независимым объектом.",
    ),
)


def upgrade() -> None:
    op.create_table(
        "quality_rules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("code", sa.String(length=80), nullable=False, unique=True),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("rule_type", quality_rule_type, nullable=False),
        sa.Column(
            "config",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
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
    )
    op.create_table(
        "quality_results",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "object_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("data_objects.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "rule_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("quality_rules.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("status", quality_result_status, nullable=False),
        sa.Column("details", sa.Text(), nullable=True),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_quality_results_object_id", "quality_results", ["object_id"])
    op.create_index("ix_quality_results_rule_id", "quality_results", ["rule_id"])
    op.create_index("ix_quality_results_checked_at", "quality_results", ["checked_at"])

    rules_table = sa.table(
        "quality_rules",
        sa.column("id", postgresql.UUID(as_uuid=True)),
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        sa.column("description", sa.Text),
        sa.column("rule_type", quality_rule_type),
    )
    op.execute(
        postgresql.insert(rules_table)
        .values(
            [
                {
                    "id": rule_id,
                    "code": code,
                    "name": name,
                    "description": description,
                    "rule_type": {
                        "required_metadata": "required_metadata",
                        "publication_date_not_future": "publication_date",
                        "size_bytes_positive": "size_bytes",
                        "sha256_present": "sha256",
                        "doi_no_conflict": "doi_conflict",
                    }[code],
                }
                for rule_id, code, name, description in RULES
            ]
        )
        .on_conflict_do_nothing(index_elements=["code"])
    )


def downgrade() -> None:
    op.drop_index("ix_quality_results_checked_at", table_name="quality_results")
    op.drop_index("ix_quality_results_rule_id", table_name="quality_results")
    op.drop_index("ix_quality_results_object_id", table_name="quality_results")
    op.drop_table("quality_results")
    op.drop_table("quality_rules")
    quality_result_status.drop(op.get_bind(), checkfirst=True)
    quality_rule_type.drop(op.get_bind(), checkfirst=True)
