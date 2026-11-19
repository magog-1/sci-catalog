from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.catalog import CatalogServiceError, ObjectPermissionError

DARK_DAYS = 180
LIFECYCLE_PAGE_SIZE = 25
LIFECYCLE_TABS = {"dark", "expired", "archived", "deleted"}


@dataclass(frozen=True)
class LifecyclePage:
    objects: list[DataObject]
    total: int
    counts: dict[str, int]
    page: int
    page_size: int


def reference_access_at(data_object: DataObject) -> datetime:
    return data_object.last_access_at or data_object.created_at


def is_dark_object(data_object: DataObject, *, now: datetime) -> bool:
    if data_object.status != ObjectStatus.ACTIVE:
        return False
    return reference_access_at(data_object) < now.astimezone(UTC) - timedelta(
        days=DARK_DAYS
    )


def lifecycle_filters(tab: str, *, now: datetime) -> list[Any]:
    if tab == "dark":
        reference = func.coalesce(DataObject.last_access_at, DataObject.created_at)
        return [
            DataObject.status == ObjectStatus.ACTIVE,
            reference < now.astimezone(UTC) - timedelta(days=DARK_DAYS),
        ]
    if tab == "expired":
        return [
            DataObject.status == ObjectStatus.ACTIVE,
            DataObject.retention_until < now.astimezone(UTC).date(),
        ]
    if tab == "archived":
        return [DataObject.status == ObjectStatus.ARCHIVED]
    if tab == "deleted":
        return [DataObject.status == ObjectStatus.DELETED]
    raise CatalogServiceError("Неизвестная вкладка жизненного цикла.")


def lifecycle_page(
    session: Session, *, tab: str, page: int, now: datetime | None = None
) -> LifecyclePage:
    if page < 1:
        raise CatalogServiceError("Номер страницы должен быть положительным.")
    evaluation_time = now or datetime.now(UTC)
    filters = lifecycle_filters(tab, now=evaluation_time)
    total = session.scalar(select(func.count(DataObject.id)).where(*filters)) or 0
    order_by: dict[str, Any] = {
        "dark": func.coalesce(
            DataObject.last_access_at, DataObject.created_at
        ).asc(),
        "expired": DataObject.retention_until.asc(),
        "archived": DataObject.archived_at.desc(),
        "deleted": DataObject.deleted_at.desc(),
    }
    objects = list(
        session.scalars(
            select(DataObject)
            .options(
                joinedload(DataObject.department),
                joinedload(DataObject.category),
                joinedload(DataObject.owner),
            )
            .where(*filters)
            .order_by(order_by[tab], DataObject.id)
            .offset((page - 1) * LIFECYCLE_PAGE_SIZE)
            .limit(LIFECYCLE_PAGE_SIZE)
        ).all()
    )
    counts = {
        name: session.scalar(
            select(func.count(DataObject.id)).where(
                *lifecycle_filters(name, now=evaluation_time)
            )
        )
        or 0
        for name in LIFECYCLE_TABS
    }
    return LifecyclePage(objects, total, counts, page, LIFECYCLE_PAGE_SIZE)


def can_change_retention(actor: User, data_object: DataObject) -> bool:
    if data_object.status == ObjectStatus.DELETED:
        return False
    return actor.role in {UserRole.STEWARD, UserRole.ADMIN} or (
        actor.role == UserRole.OWNER and data_object.owner_id == actor.id
    )


def update_retention(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    retention_until: str,
    ip_address: str | None,
) -> None:
    if not can_change_retention(actor, data_object):
        raise ObjectPermissionError(
            "У вас недостаточно прав для изменения срока хранения этого объекта."
        )
    normalized = retention_until.strip()
    try:
        new_value = date.fromisoformat(normalized) if normalized else None
    except ValueError as exc:
        raise CatalogServiceError(
            "Укажите срок хранения в формате ГГГГ-ММ-ДД."
        ) from exc
    old_value = data_object.retention_until
    if old_value == new_value:
        return
    data_object.retention_until = new_value
    record_audit(
        session,
        user_id=actor.id,
        action="object.retention_updated",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={
            "old_retention_until": old_value.isoformat() if old_value else None,
            "new_retention_until": new_value.isoformat() if new_value else None,
        },
        ip_address=ip_address,
    )
