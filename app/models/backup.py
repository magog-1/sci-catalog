import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.models.user import User


class BackupType(str, enum.Enum):
    FULL = "full"
    INCREMENTAL = "incremental"


class BackupStatus(str, enum.Enum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    RESTORING = "restoring"
    RESTORED = "restored"


class Backup(Base):
    __tablename__ = "backups"
    __table_args__ = (
        CheckConstraint(
            "(backup_type = 'full' AND parent_id IS NULL) OR "
            "(backup_type = 'incremental' AND parent_id IS NOT NULL)",
            name="ck_backups_type_parent",
        ),
        CheckConstraint(
            "parent_id IS NULL OR parent_id != id", name="ck_backups_not_own_parent"
        ),
        CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0", name="ck_backups_size"
        ),
        CheckConstraint("format_version = 1", name="ck_backups_format_version"),
        CheckConstraint(
            "status NOT IN ('completed', 'restoring', 'restored') OR "
            "(archive_path IS NOT NULL AND size_bytes IS NOT NULL "
            "AND sha256 IS NOT NULL AND completed_at IS NOT NULL)",
            name="ck_backups_completed_components",
        ),
        Index(
            "uq_backups_single_active_operation",
            text("('active'::text)"),
            unique=True,
            postgresql_where=text("status IN ('in_progress', 'restoring')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    backup_type: Mapped[BackupType] = mapped_column(
        Enum(
            BackupType,
            name="backup_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backups.id", ondelete="RESTRICT"), nullable=True
    )
    status: Mapped[BackupStatus] = mapped_column(
        Enum(
            BackupStatus,
            name="backup_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
        default=BackupStatus.IN_PROGRESS,
        server_default=BackupStatus.IN_PROGRESS.value,
        index=True,
    )
    archive_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    format_version: Mapped[int] = mapped_column(
        nullable=False, default=1, server_default="1"
    )
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    restored_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    parent: Mapped["Backup | None"] = relationship(remote_side=[id])
    creator: Mapped[User] = relationship()
