import enum
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.category import Category
from app.models.department import Department
from app.models.user import User


class ObjectType(str, enum.Enum):
    PREPRINT = "preprint"
    ARTICLE = "article"
    REPORT = "report"
    PRESENTATION = "presentation"
    DATASET = "dataset"
    OTHER = "other"


class SourceType(str, enum.Enum):
    UPLOAD = "upload"
    ARXIV = "arxiv"
    OPENALEX = "openalex"


class ObjectStatus(str, enum.Enum):
    ACTIVE = "active"
    ARCHIVED = "archived"
    DELETED = "deleted"


class DataObject(Base):
    __tablename__ = "data_objects"
    __table_args__ = (
        CheckConstraint("size_bytes >= 0", name="ck_data_objects_size_nonnegative"),
        CheckConstraint(
            "compressed_size_bytes IS NULL OR compressed_size_bytes >= 0",
            name="ck_data_objects_compressed_size_nonnegative",
        ),
        CheckConstraint(
            "version_number >= 1", name="ck_data_objects_version_positive"
        ),
        CheckConstraint(
            "derived_from_id IS NULL OR derived_from_id != id",
            name="ck_data_objects_not_derived_from_self",
        ),
        CheckConstraint(
            "status != 'active' OR "
            "(stored_path IS NOT NULL AND encryption_nonce IS NOT NULL "
            "AND original_filename IS NOT NULL AND mime_type IS NOT NULL "
            "AND size_bytes IS NOT NULL AND sha256 IS NOT NULL) OR "
            "(source_type != 'upload' AND external_id IS NOT NULL "
            "AND stored_path IS NULL AND encryption_nonce IS NULL)",
            name="ck_data_objects_active_has_file_or_external_id",
        ),
        Index(
            "uq_data_objects_current_version",
            "version_group_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
        Index(
            "uq_data_objects_external_source",
            "source_type",
            "external_id",
            unique=True,
            postgresql_where=text(
                "source_type != 'upload' AND external_id IS NOT NULL"
            ),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    title: Mapped[str] = mapped_column(String(500), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    object_type: Mapped[ObjectType] = mapped_column(
        Enum(
            ObjectType,
            name="object_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    department_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    category_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("categories.id", ondelete="RESTRICT"),
        nullable=False,
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    source_type: Mapped[SourceType] = mapped_column(
        Enum(
            SourceType,
            name="source_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        default=SourceType.UPLOAD,
        server_default=SourceType.UPLOAD.value,
    )
    external_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    doi: Mapped[str | None] = mapped_column(String(255), nullable=True)
    normalized_doi: Mapped[str | None] = mapped_column(
        String(255), nullable=True, index=True
    )
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    publication_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    language: Mapped[str | None] = mapped_column(String(20), nullable=True)
    authors: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    tags: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default="[]"
    )
    original_filename: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    stored_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(150), nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    compressed_size_bytes: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    source_metadata: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default="{}"
    )
    encryption_nonce: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    status: Mapped[ObjectStatus] = mapped_column(
        Enum(
            ObjectStatus,
            name="object_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        default=ObjectStatus.ACTIVE,
        server_default=ObjectStatus.ACTIVE.value,
        index=True,
    )
    version_group_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False, default=uuid.uuid4, index=True
    )
    version_number: Mapped[int] = mapped_column(nullable=False, default=1)
    is_current: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    derived_from_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="SET NULL"),
        nullable=True,
    )
    is_redundant: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    retention_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_access_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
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
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    department: Mapped[Department] = relationship()
    category: Mapped[Category] = relationship()
    owner: Mapped[User] = relationship()
