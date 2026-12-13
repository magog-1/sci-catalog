import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models.access_event import AccessEvent, AccessEventType
from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, ObjectType, SourceType
from app.models.department import Department
from app.models.lineage import LineageEventType
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.lineage import record_lineage_event
from app.services.storage import FileStorage

CATALOG_PAGE_SIZE = 20
DOI_PREFIX = re.compile(
    r"^(?:https?://(?:dx\.)?doi\.org/|doi\.org/|doi:\s*)", re.IGNORECASE
)


class CatalogServiceError(ValueError):
    status_code = 400

    def __init__(
        self, message: str, *, field_errors: dict[str, str] | None = None
    ) -> None:
        super().__init__(message)
        self.field_errors = field_errors or {}


class ObjectPermissionError(CatalogServiceError):
    status_code = 403


class ObjectStatusError(CatalogServiceError):
    status_code = 409


def normalize_doi(value: str) -> str | None:
    stripped = value.strip()
    if not stripped:
        return None
    return DOI_PREFIX.sub("", stripped).strip().lower() or None


def normalize_filename(filename: str) -> str:
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."} or any(ord(char) < 32 for char in name):
        raise CatalogServiceError(
            "Укажите корректное имя файла.",
            field_errors={"file": "Некорректное имя файла."},
        )
    if len(name) > 500:
        raise CatalogServiceError(
            "Имя файла слишком длинное.",
            field_errors={"file": "Имя файла не должно превышать 500 символов."},
        )
    return name


def parse_string_list(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"[,\n]", value) if item.strip()]


def normalize_string_list(value: str | list[str]) -> list[str]:
    if isinstance(value, str):
        return parse_string_list(value)
    return [item.strip() for item in value if item.strip()]


def optional_text(value: str) -> str | None:
    return value.strip() or None


def validate_metadata(
    session: Session,
    *,
    actor: User,
    title: str,
    description: str,
    object_type: str,
    department_id: str,
    category_id: str,
    owner_id: str,
    doi: str,
    source_url: str,
    publication_date: str,
    language: str,
    authors: str | list[str],
    tags: str | list[str],
    allow_inherited_owner: bool = False,
) -> dict[str, Any]:
    errors: dict[str, str] = {}
    normalized_title = title.strip()
    if not 1 <= len(normalized_title) <= 500:
        errors["title"] = "Название должно содержать от 1 до 500 символов."

    try:
        parsed_object_type = ObjectType(object_type)
    except ValueError:
        parsed_object_type = ObjectType.OTHER
        errors["object_type"] = "Выберите допустимый тип объекта."

    department = None
    try:
        parsed_department_id = uuid.UUID(department_id)
    except ValueError:
        errors["department_id"] = "Выберите существующий активный отдел."
    else:
        department = session.get(Department, parsed_department_id)
        if department is None or not department.is_active:
            errors["department_id"] = "Выбранный отдел недоступен."

    category = None
    try:
        parsed_category_id = uuid.UUID(category_id)
    except ValueError:
        errors["category_id"] = "Выберите существующую активную категорию."
    else:
        category = session.get(Category, parsed_category_id)
        if category is None or not category.is_active:
            errors["category_id"] = "Выбранная категория недоступна."

    owner = None
    if actor.role == UserRole.OWNER and not allow_inherited_owner:
        if owner_id and owner_id != str(actor.id):
            errors["owner_id"] = "Владельцем может быть назначен только вы."
        owner = actor
    else:
        try:
            parsed_owner_id = uuid.UUID(owner_id)
        except ValueError:
            errors["owner_id"] = "Выберите существующего активного владельца."
        else:
            owner = session.get(User, parsed_owner_id)
            if owner is None or not owner.is_active:
                errors["owner_id"] = "Выбранный владелец недоступен."

    parsed_publication_date = None
    if publication_date.strip():
        try:
            parsed_publication_date = date.fromisoformat(publication_date)
        except ValueError:
            errors["publication_date"] = "Укажите дату в формате ГГГГ-ММ-ДД."

    normalized_doi = normalize_doi(doi)
    if normalized_doi is not None and len(normalized_doi) > 255:
        errors["doi"] = "DOI не должен превышать 255 символов."
    normalized_language = optional_text(language)
    if normalized_language is not None and len(normalized_language) > 20:
        errors["language"] = "Язык не должен превышать 20 символов."

    if errors:
        raise CatalogServiceError(
            "Проверьте выделенные поля формы.", field_errors=errors
        )
    if department is None or category is None or owner is None:
        raise CatalogServiceError("Не удалось проверить принадлежность объекта.")

    return {
        "title": normalized_title,
        "description": optional_text(description),
        "object_type": parsed_object_type,
        "department_id": department.id,
        "category_id": category.id,
        "owner_id": owner.id,
        "doi": optional_text(doi),
        "normalized_doi": normalized_doi,
        "source_url": optional_text(source_url),
        "publication_date": parsed_publication_date,
        "language": normalized_language,
        "authors": normalize_string_list(authors),
        "tags": normalize_string_list(tags),
    }


def create_object(
    session: Session,
    storage: FileStorage,
    *,
    actor: User,
    content: bytes | None,
    filename: str | None,
    ip_address: str | None,
    object_id: uuid.UUID | None = None,
    source_type: SourceType = SourceType.UPLOAD,
    external_id: str | None = None,
    source_metadata: dict[str, Any] | None = None,
    version_group_id: uuid.UUID | None = None,
    version_number: int = 1,
    is_current: bool = True,
    derived_from_id: uuid.UUID | None = None,
    allow_inherited_owner: bool = False,
    **metadata_fields: Any,
) -> DataObject:
    if actor.role not in {UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN}:
        raise ObjectPermissionError("У вас недостаточно прав для создания объекта.")
    if content is None and source_type == SourceType.UPLOAD:
        raise CatalogServiceError("Для ручного создания объекта требуется файл.")
    normalized_external_id = external_id.strip() if external_id else None
    if content is None and not normalized_external_id:
        raise CatalogServiceError(
            "Для импортированного объекта без файла требуется внешний идентификатор."
        )
    if normalized_external_id is not None and len(normalized_external_id) > 255:
        raise CatalogServiceError("Внешний идентификатор слишком длинный.")
    if version_number < 1:
        raise CatalogServiceError("Номер версии должен быть положительным.")
    metadata = validate_metadata(
        session,
        actor=actor,
        allow_inherited_owner=allow_inherited_owner,
        **metadata_fields,
    )
    stored_file = None
    original_filename = None
    if content is not None:
        original_filename = normalize_filename(filename or "")
        stored_file = storage.save(content)
    data_object = DataObject(
        id=object_id or uuid.uuid4(),
        **metadata,
        source_type=source_type,
        external_id=normalized_external_id,
        source_metadata=source_metadata or {},
        original_filename=original_filename,
        stored_path=stored_file.path if stored_file else None,
        mime_type=stored_file.mime_type if stored_file else None,
        size_bytes=stored_file.size_bytes if stored_file else None,
        compressed_size_bytes=(
            stored_file.compressed_size_bytes if stored_file else None
        ),
        sha256=stored_file.sha256 if stored_file else None,
        encryption_nonce=stored_file.nonce if stored_file else None,
        status=ObjectStatus.ACTIVE,
        version_group_id=version_group_id or uuid.uuid4(),
        version_number=version_number,
        is_current=is_current,
        derived_from_id=derived_from_id,
    )
    category = session.get(Category, data_object.category_id)
    if category is not None and category.retention_days is not None:
        data_object.retention_until = date.today() + timedelta(
            days=category.retention_days
        )
    session.add(data_object)
    try:
        session.flush()
    except Exception:
        if stored_file is not None:
            storage.delete(stored_file.path)
        raise
    record_audit(
        session,
        user_id=actor.id,
        action="object.created",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={
            "title": data_object.title,
            "object_type": data_object.object_type.value,
            "source_type": data_object.source_type.value,
            "external_id": data_object.external_id,
            "owner_id": str(data_object.owner_id),
            "size_bytes": data_object.size_bytes,
            "sha256": data_object.sha256,
        },
        ip_address=ip_address,
    )
    if source_type != SourceType.UPLOAD:
        record_lineage_event(
            session,
            event_type=LineageEventType.IMPORTED,
            target_object_id=data_object.id,
            actor=actor,
            description=f"Объект импортирован из источника {source_type.value}.",
        )
    return data_object


def get_object(
    session: Session, object_id: uuid.UUID, *, include_deleted: bool = False
) -> DataObject | None:
    statement = (
        select(DataObject)
        .options(
            joinedload(DataObject.department),
            joinedload(DataObject.category),
            joinedload(DataObject.owner),
        )
        .where(DataObject.id == object_id)
    )
    if not include_deleted:
        statement = statement.where(DataObject.status != ObjectStatus.DELETED)
    return session.scalar(statement)


def list_object_versions(
    session: Session, data_object: DataObject
) -> list[DataObject]:
    return list(
        session.scalars(
            select(DataObject)
            .where(
                DataObject.version_group_id == data_object.version_group_id,
            )
            .order_by(DataObject.version_number, DataObject.id)
        ).all()
    )


def can_create_objects(user: User) -> bool:
    return user.role in {UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN}


def can_edit_object(user: User, data_object: DataObject) -> bool:
    return user.role in {UserRole.STEWARD, UserRole.ADMIN} or (
        user.role == UserRole.OWNER and data_object.owner_id == user.id
    )


def can_change_object_status(user: User) -> bool:
    return user.role in {UserRole.STEWARD, UserRole.ADMIN}


def ensure_can_edit(actor: User, data_object: DataObject) -> None:
    if not can_edit_object(actor, data_object):
        raise ObjectPermissionError(
            "У вас недостаточно прав для редактирования этого объекта."
        )


def audit_value(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, ObjectType):
        return value.value
    return value


def update_object(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    ip_address: str | None,
    **metadata_fields: str,
) -> None:
    ensure_can_edit(actor, data_object)
    metadata = validate_metadata(session, actor=actor, **metadata_fields)
    changes = {}
    for field, new_value in metadata.items():
        old_value = getattr(data_object, field)
        if old_value != new_value:
            changes[field] = {
                "old": audit_value(old_value),
                "new": audit_value(new_value),
            }
            setattr(data_object, field, new_value)
    if not changes:
        return
    record_audit(
        session,
        user_id=actor.id,
        action="object.updated",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={"changed_fields": changes},
        ip_address=ip_address,
    )


def change_object_status(
    session: Session,
    *,
    data_object: DataObject,
    actor: User | None,
    new_status: ObjectStatus,
    ip_address: str | None,
    recommendation_type: str | None = None,
    automatic_retention: bool = False,
) -> None:
    if actor is None:
        if not automatic_retention:
            raise ObjectPermissionError("У вас недостаточно прав для смены статуса.")
    elif actor.role not in {UserRole.STEWARD, UserRole.ADMIN}:
        raise ObjectPermissionError("У вас недостаточно прав для смены статуса.")
    expected_status = (
        ObjectStatus.ACTIVE
        if new_status == ObjectStatus.ARCHIVED
        else ObjectStatus.ARCHIVED
    )
    if new_status not in {ObjectStatus.ACTIVE, ObjectStatus.ARCHIVED}:
        raise ObjectStatusError("Недопустимый статус объекта.")
    if data_object.status != expected_status:
        raise ObjectStatusError("Статус объекта уже изменён. Обновите страницу.")
    old_status = data_object.status
    data_object.status = new_status
    data_object.archived_at = (
        datetime.now(UTC) if new_status == ObjectStatus.ARCHIVED else None
    )
    record_audit(
        session,
        user_id=actor.id if actor is not None else None,
        action=(
            "object.archived"
            if new_status == ObjectStatus.ARCHIVED
            else "object.restored"
        ),
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={
            "old_status": old_status.value,
            "new_status": new_status.value,
            **({"automatic_retention": True} if automatic_retention else {}),
            **(
                {"recommendation_type": recommendation_type}
                if recommendation_type is not None
                else {}
            ),
        },
        ip_address=ip_address,
    )


def record_access(
    session: Session,
    *,
    data_object: DataObject,
    user: User,
    event_type: AccessEventType,
    ip_address: str | None,
) -> None:
    accessed_at = datetime.now(UTC)
    data_object.last_access_at = accessed_at
    session.add(
        AccessEvent(
            object_id=data_object.id,
            user_id=user.id,
            event_type=event_type,
            ip_address=ip_address,
            created_at=accessed_at,
        )
    )


def list_objects(
    session: Session, *, status: ObjectStatus, page: int
) -> tuple[list[DataObject], int]:
    filters = [DataObject.status == status]
    total = session.scalar(select(func.count(DataObject.id)).where(*filters)) or 0
    objects = session.scalars(
        select(DataObject)
        .options(
            joinedload(DataObject.department),
            joinedload(DataObject.category),
            joinedload(DataObject.owner),
        )
        .where(*filters)
        .order_by(DataObject.updated_at.desc(), DataObject.id)
        .offset((page - 1) * CATALOG_PAGE_SIZE)
        .limit(CATALOG_PAGE_SIZE)
    ).all()
    return list(objects), total


def form_options(session: Session) -> dict[str, list[Any]]:
    return {
        "departments": list(
            session.scalars(
                select(Department)
                .where(Department.is_active.is_(True))
                .order_by(Department.name)
            ).all()
        ),
        "categories": list(
            session.scalars(
                select(Category)
                .where(Category.is_active.is_(True))
                .order_by(Category.name)
            ).all()
        ),
        "owners": list(
            session.scalars(
                select(User).where(User.is_active.is_(True)).order_by(User.full_name)
            ).all()
        ),
    }


def overview(session: Session) -> dict[str, Any]:
    active_count = session.scalar(
        select(func.count(DataObject.id)).where(
            DataObject.status == ObjectStatus.ACTIVE
        )
    ) or 0
    archived_count = session.scalar(
        select(func.count(DataObject.id)).where(
            DataObject.status == ObjectStatus.ARCHIVED
        )
    ) or 0
    total_size = session.scalar(
        select(func.coalesce(func.sum(DataObject.size_bytes), 0)).where(
            DataObject.status == ObjectStatus.ACTIVE
        )
    ) or 0
    recent_objects = list(
        session.scalars(
            select(DataObject)
            .options(joinedload(DataObject.owner))
            .where(DataObject.status != ObjectStatus.DELETED)
            .order_by(DataObject.updated_at.desc(), DataObject.id)
            .limit(5)
        ).all()
    )
    return {
        "active_count": active_count,
        "archived_count": archived_count,
        "total_size": total_size,
        "recent_objects": recent_objects,
    }
