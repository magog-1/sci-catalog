import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.data_object import DataObject


class QualityRuleType(str, enum.Enum):
    REQUIRED_METADATA = "required_metadata"
    PUBLICATION_DATE = "publication_date"
    SIZE_BYTES = "size_bytes"
    SHA256 = "sha256"
    DOI_CONFLICT = "doi_conflict"


class QualityResultStatus(str, enum.Enum):
    PASS = "pass"
    FAIL = "fail"


class QualityRule(Base):
    __tablename__ = "quality_rules"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    code: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    rule_type: Mapped[QualityRuleType] = mapped_column(
        Enum(
            QualityRuleType,
            name="quality_rule_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    config: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class QualityResult(Base):
    __tablename__ = "quality_results"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    rule_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("quality_rules.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    status: Mapped[QualityResultStatus] = mapped_column(
        Enum(
            QualityResultStatus,
            name="quality_result_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    details: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    data_object: Mapped[DataObject] = relationship()
    rule: Mapped[QualityRule] = relationship()
