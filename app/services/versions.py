import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.lineage import LineageEventType
from app.models.user import User
from app.services.audit import record_audit
from app.services.catalog import (
    CatalogServiceError,
    ObjectStatusError,
    create_object,
    ensure_can_edit,
)
from app.services.lineage import record_lineage_event
from app.services.storage import FileStorage


def metadata_from_object(data_object: DataObject) -> dict[str, str | list[str]]:
    return {
        "title": data_object.title,
        "description": data_object.description or "",
        "object_type": data_object.object_type.value,
        "department_id": str(data_object.department_id),
        "category_id": str(data_object.category_id),
        "owner_id": str(data_object.owner_id),
        "doi": data_object.doi or "",
        "source_url": data_object.source_url or "",
        "publication_date": (
            data_object.publication_date.isoformat()
            if data_object.publication_date
            else ""
        ),
        "language": data_object.language or "",
        "authors": data_object.authors,
        "tags": data_object.tags,
    }


def create_new_version(
    session: Session,
    storage: FileStorage,
    *,
    data_object: DataObject,
    actor: User,
    content: bytes | None,
    filename: str,
    description: str,
    ip_address: str | None,
) -> DataObject:
    ensure_can_edit(actor, data_object)
    if data_object.status != ObjectStatus.ACTIVE:
        raise ObjectStatusError(
            "Новую версию можно создать только для активного объекта."
        )
    if content is None:
        raise CatalogServiceError("Выберите файл новой версии.")
    siblings = list(
        session.scalars(
            select(DataObject)
            .where(DataObject.version_group_id == data_object.version_group_id)
            .with_for_update()
        ).all()
    )
    next_version = max(item.version_number for item in siblings) + 1
    for sibling in siblings:
        if sibling.is_current:
            sibling.is_current = False
    session.flush()

    metadata = metadata_from_object(data_object)
    metadata["description"] = description
    stored_path = None
    try:
        new_version = create_object(
            session,
            storage,
            actor=actor,
            content=content,
            filename=filename,
            ip_address=ip_address,
            source_type=SourceType.UPLOAD,
            source_metadata=data_object.source_metadata,
            version_group_id=data_object.version_group_id,
            version_number=next_version,
            is_current=True,
            allow_inherited_owner=True,
            **metadata,
        )
        stored_path = new_version.stored_path
        new_version.retention_until = data_object.retention_until
        record_lineage_event(
            session,
            event_type=LineageEventType.VERSIONED,
            source_object_id=data_object.id,
            target_object_id=new_version.id,
            actor=actor,
            description=(
                f"Создана ручная версия v{next_version} на основе "
                f"v{data_object.version_number}."
            ),
        )
        record_audit(
            session,
            user_id=actor.id,
            action="object.version_created",
            entity_type="data_object",
            entity_id=str(new_version.id),
            details={
                "source_object_id": str(data_object.id),
                "version_group_id": str(data_object.version_group_id),
                "version_number": next_version,
            },
            ip_address=ip_address,
        )
        session.flush()
        return new_version
    except Exception:
        if stored_path is not None:
            storage.delete(stored_path)
        raise


def ensure_no_derivation_cycle(
    session: Session, *, source_object_id: uuid.UUID, target_object_id: uuid.UUID
) -> None:
    current_id: uuid.UUID | None = source_object_id
    visited: set[uuid.UUID] = set()
    while current_id is not None:
        if current_id == target_object_id:
            raise CatalogServiceError("Производная связь не может образовывать цикл.")
        if current_id in visited:
            raise CatalogServiceError(
                "В существующих производных связях обнаружен цикл."
            )
        visited.add(current_id)
        current_id = session.scalar(
            select(DataObject.derived_from_id).where(DataObject.id == current_id)
        )


def create_derived_object(
    session: Session,
    storage: FileStorage,
    *,
    source_object: DataObject,
    actor: User,
    content: bytes | None,
    filename: str,
    ip_address: str | None,
    **metadata_fields: str,
) -> DataObject:
    ensure_can_edit(actor, source_object)
    if source_object.status == ObjectStatus.DELETED:
        raise ObjectStatusError("Удалённый объект нельзя использовать как источник.")
    if content is None:
        raise CatalogServiceError("Выберите файл производного объекта.")
    new_object_id = uuid.uuid4()
    ensure_no_derivation_cycle(
        session, source_object_id=source_object.id, target_object_id=new_object_id
    )
    stored_path = None
    try:
        derived = create_object(
            session,
            storage,
            actor=actor,
            content=content,
            filename=filename,
            ip_address=ip_address,
            object_id=new_object_id,
            source_type=SourceType.UPLOAD,
            derived_from_id=source_object.id,
            allow_inherited_owner=True,
            **metadata_fields,
        )
        stored_path = derived.stored_path
        record_lineage_event(
            session,
            event_type=LineageEventType.DERIVED,
            source_object_id=source_object.id,
            target_object_id=derived.id,
            actor=actor,
            description=(
                "Создан производный объект из загруженного пользователем файла."
            ),
        )
        record_audit(
            session,
            user_id=actor.id,
            action="object.derived_created",
            entity_type="data_object",
            entity_id=str(derived.id),
            details={"source_object_id": str(source_object.id)},
            ip_address=ip_address,
        )
        session.flush()
        return derived
    except Exception:
        if stored_path is not None:
            storage.delete(stored_path)
        raise
