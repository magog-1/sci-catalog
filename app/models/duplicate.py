import enum
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Numeric,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.data_object import DataObject
from app.models.user import User


class DuplicateMatchType(str, enum.Enum):
    SHA256 = "sha256"
    DOI = "doi"
    FUZZY_TITLE = "fuzzy_title"


class DuplicateStatus(str, enum.Enum):
    DETECTED = "detected"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"


class DuplicateLink(Base):
    __tablename__ = "duplicate_links"
    __table_args__ = (
        CheckConstraint(
            "object_id < candidate_id", name="ck_duplicate_links_canonical_pair"
        ),
        CheckConstraint(
            "object_id != candidate_id", name="ck_duplicate_links_no_self_match"
        ),
        CheckConstraint(
            "score >= 0 AND score <= 1", name="ck_duplicate_links_score_range"
        ),
        CheckConstraint(
            "golden_record_id IS NULL OR golden_record_id = object_id "
            "OR golden_record_id = candidate_id",
            name="ck_duplicate_links_golden_in_pair",
        ),
        CheckConstraint(
            "(status = 'detected' AND golden_record_id IS NULL "
            "AND reviewed_by IS NULL AND reviewed_at IS NULL) OR "
            "(status = 'confirmed' AND golden_record_id IS NOT NULL "
            "AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL) OR "
            "(status = 'rejected' AND golden_record_id IS NULL "
            "AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)",
            name="ck_duplicate_links_review_state",
        ),
        UniqueConstraint(
            "object_id",
            "candidate_id",
            "match_type",
            name="uq_duplicate_links_pair_match_type",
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
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    match_type: Mapped[DuplicateMatchType] = mapped_column(
        Enum(
            DuplicateMatchType,
            name="duplicate_match_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        index=True,
    )
    score: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)
    status: Mapped[DuplicateStatus] = mapped_column(
        Enum(
            DuplicateStatus,
            name="duplicate_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        default=DuplicateStatus.DETECTED,
        server_default=DuplicateStatus.DETECTED.value,
        index=True,
    )
    golden_record_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    data_object: Mapped[DataObject] = relationship(foreign_keys=[object_id])
    candidate: Mapped[DataObject] = relationship(foreign_keys=[candidate_id])
    golden_record: Mapped[DataObject | None] = relationship(
        foreign_keys=[golden_record_id]
    )
    reviewer: Mapped[User | None] = relationship(foreign_keys=[reviewed_by])
