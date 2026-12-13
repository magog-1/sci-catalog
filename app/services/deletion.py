from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.catalog import (
    CatalogServiceError,
    ObjectPermissionError,
    ObjectStatusError,
)
from app.services.storage import FileStorage, QuarantinedFile


def ensure_can_delete(actor: User) -> None:
    if actor.role not in {UserRole.STEWARD, UserRole.ADMIN}:
        raise ObjectPermissionError(
            "Подтверждать удаление могут только steward и admin."
        )


def validate_object_deletion(
    session: Session, *, data_object: DataObject, actor: User
) -> None:
    ensure_can_delete(actor)
    if data_object.status == ObjectStatus.DELETED:
        raise ObjectStatusError("Объект уже удалён. Повторное действие не выполняется.")
    if data_object.is_current:
        other_active_version = session.scalar(
            select(DataObject.id)
            .where(
                DataObject.version_group_id == data_object.version_group_id,
                DataObject.id != data_object.id,
                DataObject.status == ObjectStatus.ACTIVE,
            )
            .limit(1)
        )
        if other_active_version is not None:
            raise ObjectStatusError(
                "Нельзя удалить текущую версию, пока в группе есть другие активные "
                "версии. Архивируйте объект или сначала обработайте версии."
            )
    active_derivative = session.scalar(
        select(DataObject.id)
        .where(
            DataObject.derived_from_id == data_object.id,
            DataObject.status == ObjectStatus.ACTIVE,
        )
        .limit(1)
    )
    if active_derivative is not None:
        raise ObjectStatusError(
            "Нельзя удалить источник с активными производными объектами. "
            "Сначала обработайте производные объекты или архивируйте источник."
        )


def delete_object(
    session: Session,
    storage: FileStorage,
    *,
    data_object: DataObject,
    actor: User,
    confirmation_title: str,
    ip_address: str | None,
    commit: bool = True,
) -> QuarantinedFile | None:
    validate_object_deletion(session, data_object=data_object, actor=actor)
    if confirmation_title != data_object.title:
        raise CatalogServiceError(
            "Введённое название не совпадает точно с названием объекта."
        )
    quarantined_file = None
    if data_object.stored_path is not None:
        quarantined_file = storage.quarantine(data_object.stored_path)
    try:
        deleted_at = datetime.now(UTC)
        had_file = data_object.stored_path is not None
        data_object.status = ObjectStatus.DELETED
        data_object.deleted_at = deleted_at
        data_object.stored_path = None
        data_object.encryption_nonce = None
        record_audit(
            session,
            user_id=actor.id,
            action="object.deleted",
            entity_type="data_object",
            entity_id=str(data_object.id),
            details={
                "title": data_object.title,
                "had_file": had_file,
                "deleted_at": deleted_at.isoformat(),
                "storage_result": "removed_from_application_storage",
            },
            ip_address=ip_address,
        )
        if commit:
            session.commit()
    except Exception:
        session.rollback()
        if quarantined_file is not None:
            storage.restore(quarantined_file)
        raise
    if commit and quarantined_file is not None:
        storage.delete(quarantined_file.quarantine_path)
    return quarantined_file
