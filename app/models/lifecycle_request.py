import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.data_object import DataObject
from app.models.user import User


class LifecycleRequestType(str, enum.Enum):
    ARCHIVE = "archive"
    DELETE = "delete"


class LifecycleRequestStatus(str, enum.Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class LifecycleRequest(Base):
    __tablename__ = "lifecycle_requests"
    __table_args__ = (
        CheckConstraint(
            "length(btrim(reason)) BETWEEN 1 AND 2000",
            name="ck_lifecycle_requests_reason_length",
        ),
        CheckConstraint(
            "review_comment IS NULL OR length(review_comment) <= 2000",
            name="ck_lifecycle_requests_review_comment_length",
        ),
        CheckConstraint(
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
        Index(
            "uq_lifecycle_requests_pending_object",
            "object_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    object_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    requested_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    request_type: Mapped[LifecycleRequestType] = mapped_column(
        Enum(
            LifecycleRequestType,
            name="lifecycle_request_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[LifecycleRequestStatus] = mapped_column(
        Enum(
            LifecycleRequestStatus,
            name="lifecycle_request_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        default=LifecycleRequestStatus.PENDING,
        server_default=LifecycleRequestStatus.PENDING.value,
        index=True,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    review_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    data_object: Mapped[DataObject] = relationship()
    requester: Mapped[User] = relationship(foreign_keys=[requested_by])
    reviewer: Mapped[User | None] = relationship(foreign_keys=[reviewed_by])
