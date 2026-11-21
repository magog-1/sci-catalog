import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.data_object import DataObject
from app.models.user import User


class LineageEventType(str, enum.Enum):
    IMPORTED = "imported"
    VERSIONED = "versioned"
    DERIVED = "derived"
    TRANSFORMED = "transformed"


class LineageEvent(Base):
    __tablename__ = "lineage_events"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    source_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    target_object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("data_objects.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    event_type: Mapped[LineageEventType] = mapped_column(
        Enum(
            LineageEventType,
            name="lineage_event_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )

    source_object: Mapped[DataObject | None] = relationship(
        foreign_keys=[source_object_id]
    )
    target_object: Mapped[DataObject | None] = relationship(
        foreign_keys=[target_object_id]
    )
    actor: Mapped[User | None] = relationship()
