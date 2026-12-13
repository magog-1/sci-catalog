import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.models.data_object import DataObject, ObjectStatus
from app.models.lifecycle_request import (
    LifecycleRequest,
    LifecycleRequestStatus,
    LifecycleRequestType,
)
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.catalog import (
    CatalogServiceError,
    ObjectPermissionError,
    ObjectStatusError,
    change_object_status,
)
from app.services.deletion import delete_object
from app.services.storage import FileStorage, FileStorageError

LIFECYCLE_REQUEST_TEXT_MAX_LENGTH = 2000


@dataclass(frozen=True)
class LifecycleRequestReviewResult:
    request_id: uuid.UUID
    object_id: uuid.UUID
    request_type: LifecycleRequestType
    status: LifecycleRequestStatus


def get_lifecycle_request(
    session: Session, request_id: uuid.UUID
) -> LifecycleRequest | None:
    return session.scalar(
        select(LifecycleRequest)
        .options(
            joinedload(LifecycleRequest.data_object).joinedload(DataObject.owner),
            joinedload(LifecycleRequest.requester),
            joinedload(LifecycleRequest.reviewer),
        )
        .where(LifecycleRequest.id == request_id)
    )


def get_pending_request_for_object(
    session: Session, object_id: uuid.UUID
) -> LifecycleRequest | None:
    return session.scalar(
        select(LifecycleRequest).where(
            LifecycleRequest.object_id == object_id,
            LifecycleRequest.status == LifecycleRequestStatus.PENDING,
        )
    )


def list_lifecycle_requests(
    session: Session, *, actor: User
) -> list[LifecycleRequest]:
    if actor.role == UserRole.AUDITOR:
        return []
    filters = []
    order_by = LifecycleRequest.created_at.desc()
    if actor.role == UserRole.OWNER:
        filters.append(LifecycleRequest.requested_by == actor.id)
    else:
        filters.append(LifecycleRequest.status == LifecycleRequestStatus.PENDING)
        order_by = LifecycleRequest.created_at.asc()
    return list(
        session.scalars(
            select(LifecycleRequest)
            .options(
                joinedload(LifecycleRequest.data_object),
                joinedload(LifecycleRequest.requester),
                joinedload(LifecycleRequest.reviewer),
            )
            .where(*filters)
            .order_by(order_by, LifecycleRequest.id)
            .limit(100)
        ).all()
    )


def validate_lifecycle_request_creation(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    request_type: str,
) -> LifecycleRequestType:
    if actor.role != UserRole.OWNER:
        raise ObjectPermissionError("Запрос жизненного цикла создаёт только owner.")
    if data_object.owner_id != actor.id:
        raise ObjectPermissionError(
            "Owner может создать запрос только для собственного объекта."
        )
    if data_object.status != ObjectStatus.ACTIVE:
        raise ObjectStatusError("Запрос можно создать только для активного объекта.")
    try:
        parsed_type = LifecycleRequestType(request_type)
    except ValueError as exc:
        raise CatalogServiceError("Выберите допустимый тип запроса.") from exc
    if get_pending_request_for_object(session, data_object.id) is not None:
        raise ObjectStatusError("Для этого объекта уже есть запрос на рассмотрении.")
    return parsed_type


def create_lifecycle_request(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    request_type: str,
    reason: str,
    ip_address: str | None,
) -> LifecycleRequest:
    parsed_type = validate_lifecycle_request_creation(
        session,
        data_object=data_object,
        actor=actor,
        request_type=request_type,
    )
    normalized_reason = reason.strip()
    if not 1 <= len(normalized_reason) <= LIFECYCLE_REQUEST_TEXT_MAX_LENGTH:
        raise CatalogServiceError(
            "Обоснование обязательно и не должно превышать 2000 символов."
        )
    lifecycle_request = LifecycleRequest(
        object_id=data_object.id,
        requested_by=actor.id,
        request_type=parsed_type,
        reason=normalized_reason,
    )
    session.add(lifecycle_request)
    session.flush()
    record_audit(
        session,
        user_id=actor.id,
        action="lifecycle_request.created",
        entity_type="lifecycle_request",
        entity_id=str(lifecycle_request.id),
        details={
            "object_id": str(data_object.id),
            "request_type": parsed_type.value,
        },
        ip_address=ip_address,
    )
    return lifecycle_request


def cancel_lifecycle_request(
    session: Session,
    *,
    lifecycle_request: LifecycleRequest,
    actor: User,
    ip_address: str | None,
) -> None:
    if actor.role != UserRole.OWNER or lifecycle_request.requested_by != actor.id:
        raise ObjectPermissionError("Owner может отменить только собственный запрос.")
    if lifecycle_request.status != LifecycleRequestStatus.PENDING:
        raise ObjectStatusError("Завершённый запрос нельзя отменить повторно.")
    lifecycle_request.status = LifecycleRequestStatus.CANCELLED
    record_audit(
        session,
        user_id=actor.id,
        action="lifecycle_request.cancelled",
        entity_type="lifecycle_request",
        entity_id=str(lifecycle_request.id),
        details={
            "object_id": str(lifecycle_request.object_id),
            "request_type": lifecycle_request.request_type.value,
        },
        ip_address=ip_address,
    )


def review_lifecycle_request(
    session: Session,
    storage: FileStorage,
    *,
    request_id: uuid.UUID,
    actor: User,
    decision: str,
    review_comment: str = "",
    confirmation_title: str = "",
    ip_address: str | None,
) -> LifecycleRequestReviewResult:
    if actor.role not in {UserRole.STEWARD, UserRole.ADMIN}:
        raise ObjectPermissionError(
            "Рассматривать запросы могут только steward и admin."
        )
    lifecycle_request = session.scalar(
        select(LifecycleRequest)
        .where(LifecycleRequest.id == request_id)
        .with_for_update()
    )
    if lifecycle_request is None:
        raise ObjectStatusError("Запрос жизненного цикла не найден.")
    if lifecycle_request.status != LifecycleRequestStatus.PENDING:
        raise ObjectStatusError("Запрос уже рассмотрен или отменён.")
    if decision not in {"approve", "reject"}:
        raise CatalogServiceError("Выберите допустимое решение по запросу.")
    normalized_comment = review_comment.strip()
    if len(normalized_comment) > LIFECYCLE_REQUEST_TEXT_MAX_LENGTH:
        raise CatalogServiceError("Комментарий не должен превышать 2000 символов.")
    if decision == "reject" and not normalized_comment:
        raise CatalogServiceError("При отклонении запроса комментарий обязателен.")

    if decision == "reject":
        lifecycle_request.status = LifecycleRequestStatus.REJECTED
        lifecycle_request.reviewed_by = actor.id
        lifecycle_request.reviewed_at = datetime.now(UTC)
        lifecycle_request.review_comment = normalized_comment
        record_audit(
            session,
            user_id=actor.id,
            action="lifecycle_request.rejected",
            entity_type="lifecycle_request",
            entity_id=str(lifecycle_request.id),
            details={
                "object_id": str(lifecycle_request.object_id),
                "request_type": lifecycle_request.request_type.value,
            },
            ip_address=ip_address,
        )
        session.commit()
        return _review_result(lifecycle_request)

    data_object = lifecycle_request.data_object
    requester = lifecycle_request.requester
    if (
        data_object.status != ObjectStatus.ACTIVE
        or data_object.owner_id != requester.id
        or requester.role != UserRole.OWNER
        or not requester.is_active
    ):
        raise ObjectStatusError(
            "Объект или владелец изменились. Отклоните запрос и создайте новый."
        )

    if lifecycle_request.request_type == LifecycleRequestType.ARCHIVE:
        try:
            change_object_status(
                session,
                data_object=data_object,
                actor=actor,
                new_status=ObjectStatus.ARCHIVED,
                ip_address=ip_address,
            )
            _approve_request(
                session,
                lifecycle_request=lifecycle_request,
                actor=actor,
                review_comment=normalized_comment or None,
                ip_address=ip_address,
            )
            session.commit()
        except Exception:
            session.rollback()
            raise
        return _review_result(lifecycle_request)

    quarantined_file = None
    try:
        quarantined_file = delete_object(
            session,
            storage,
            data_object=data_object,
            actor=actor,
            confirmation_title=confirmation_title,
            ip_address=ip_address,
            commit=False,
        )
        _approve_request(
            session,
            lifecycle_request=lifecycle_request,
            actor=actor,
            review_comment=normalized_comment or None,
            ip_address=ip_address,
        )
        session.commit()
    except (CatalogServiceError, FileStorageError):
        session.rollback()
        raise
    except Exception:
        session.rollback()
        if quarantined_file is not None:
            storage.restore(quarantined_file)
        raise
    if quarantined_file is not None:
        storage.delete(quarantined_file.quarantine_path)
    return _review_result(lifecycle_request)


def _approve_request(
    session: Session,
    *,
    lifecycle_request: LifecycleRequest,
    actor: User,
    review_comment: str | None,
    ip_address: str | None,
) -> None:
    lifecycle_request.status = LifecycleRequestStatus.APPROVED
    lifecycle_request.reviewed_by = actor.id
    lifecycle_request.reviewed_at = datetime.now(UTC)
    lifecycle_request.review_comment = review_comment
    record_audit(
        session,
        user_id=actor.id,
        action="lifecycle_request.approved",
        entity_type="lifecycle_request",
        entity_id=str(lifecycle_request.id),
        details={
            "object_id": str(lifecycle_request.object_id),
            "request_type": lifecycle_request.request_type.value,
        },
        ip_address=ip_address,
    )


def _review_result(
    lifecycle_request: LifecycleRequest,
) -> LifecycleRequestReviewResult:
    return LifecycleRequestReviewResult(
        request_id=lifecycle_request.id,
        object_id=lifecycle_request.object_id,
        request_type=lifecycle_request.request_type,
        status=lifecycle_request.status,
    )
