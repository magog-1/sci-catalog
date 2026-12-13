import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.exc import IntegrityError

from app.dependencies import SessionDep, csrf_protect, require_roles
from app.models.data_object import DataObject
from app.models.lifecycle_request import LifecycleRequest, LifecycleRequestType
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.routes.objects import object_or_404, set_catalog_sync_flash
from app.services.catalog import CatalogServiceError
from app.services.lifecycle_requests import (
    LifecycleRequestReviewResult,
    cancel_lifecycle_request,
    create_lifecycle_request,
    get_lifecycle_request,
    review_lifecycle_request,
    validate_lifecycle_request_creation,
)
from app.services.search import (
    SearchService,
    get_search_service,
    sync_deletion_after_commit,
    sync_objects_after_commit,
)
from app.services.storage import FileStorage, FileStorageError, get_file_storage
from app.ui import render_template, set_flash

router = APIRouter(tags=["lifecycle-requests"])
OwnerUserDep = Annotated[User, Depends(require_roles(UserRole.OWNER))]
ReviewUserDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]
StorageDep = Annotated[FileStorage, Depends(get_file_storage)]
SearchDep = Annotated[SearchService, Depends(get_search_service)]


def request_or_404(session: SessionDep, request_id: uuid.UUID) -> LifecycleRequest:
    lifecycle_request = get_lifecycle_request(session, request_id)
    if lifecycle_request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return lifecycle_request


def render_request_form(
    request: Request,
    data_object: DataObject,
    *,
    request_type: LifecycleRequestType,
    reason: str = "",
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "lifecycle/request_form.html",
        {
            "page_title": "Запрос владельца",
            "data_object": data_object,
            "request_type": request_type,
            "reason": reason,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/objects/{object_id}/lifecycle-request", response_class=HTMLResponse)
def new_lifecycle_request_page(
    request: Request,
    session: SessionDep,
    actor: OwnerUserDep,
    object_id: uuid.UUID,
    request_type: str = "archive",
) -> HTMLResponse:
    data_object = object_or_404(session, object_id)
    try:
        parsed_type = validate_lifecycle_request_creation(
            session,
            data_object=data_object,
            actor=actor,
            request_type=request_type,
        )
    except CatalogServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return render_request_form(request, data_object, request_type=parsed_type)


@router.post(
    "/objects/{object_id}/lifecycle-request",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def create_lifecycle_request_action(
    request: Request,
    session: SessionDep,
    actor: OwnerUserDep,
    object_id: uuid.UUID,
    request_type: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    data_object = object_or_404(session, object_id)
    try:
        parsed_type = LifecycleRequestType(request_type)
    except ValueError:
        parsed_type = LifecycleRequestType.ARCHIVE
    try:
        lifecycle_request = create_lifecycle_request(
            session,
            data_object=data_object,
            actor=actor,
            request_type=request_type,
            reason=reason,
            ip_address=client_ip(request),
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        if exc.status_code != status.HTTP_400_BAD_REQUEST:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return render_request_form(
            request,
            data_object,
            request_type=parsed_type,
            reason=reason,
            error=str(exc),
            status_code=exc.status_code,
        )
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Для этого объекта уже есть запрос на рассмотрении.",
        ) from exc
    set_flash(
        request,
        "Запрос отправлен на рассмотрение. Объект пока не изменён.",
    )
    return RedirectResponse(
        f"/lifecycle#request-{lifecycle_request.id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post(
    "/lifecycle/requests/{request_id}/cancel",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def cancel_lifecycle_request_action(
    request: Request,
    session: SessionDep,
    actor: OwnerUserDep,
    request_id: uuid.UUID,
) -> RedirectResponse:
    lifecycle_request = request_or_404(session, request_id)
    try:
        cancel_lifecycle_request(
            session,
            lifecycle_request=lifecycle_request,
            actor=actor,
            ip_address=client_ip(request),
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    set_flash(request, "Запрос отменён. Объект не изменён.")
    return RedirectResponse(
        "/lifecycle#requests", status_code=status.HTTP_303_SEE_OTHER
    )


def render_review_page(
    request: Request,
    lifecycle_request: LifecycleRequest,
    *,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
    confirmation_title: str = "",
    approve_comment: str = "",
    reject_comment: str = "",
) -> HTMLResponse:
    return render_template(
        request,
        "lifecycle/review.html",
        {
            "page_title": "Рассмотрение запроса",
            "lifecycle_request": lifecycle_request,
            "data_object": lifecycle_request.data_object,
            "error": error,
            "confirmation_title": confirmation_title,
            "approve_comment": approve_comment,
            "reject_comment": reject_comment,
        },
        status_code=status_code,
    )


@router.get("/lifecycle/requests/{request_id}", response_class=HTMLResponse)
def review_lifecycle_request_page(
    request: Request,
    session: SessionDep,
    actor: ReviewUserDep,
    request_id: uuid.UUID,
) -> HTMLResponse:
    lifecycle_request = request_or_404(session, request_id)
    if lifecycle_request.status.value != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Запрос уже рассмотрен или отменён.",
        )
    return render_review_page(request, lifecycle_request)


def perform_review(
    request: Request,
    session: SessionDep,
    storage: FileStorage,
    search: SearchService,
    actor: User,
    request_id: uuid.UUID,
    *,
    decision: str,
    review_comment: str,
    confirmation_title: str = "",
) -> HTMLResponse | RedirectResponse:
    request_or_404(session, request_id)
    try:
        result = review_lifecycle_request(
            session,
            storage,
            request_id=request_id,
            actor=actor,
            decision=decision,
            review_comment=review_comment,
            confirmation_title=confirmation_title,
            ip_address=client_ip(request),
        )
    except CatalogServiceError as exc:
        session.rollback()
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        lifecycle_request = get_lifecycle_request(session, request_id)
        if lifecycle_request is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND) from exc
        return render_review_page(
            request,
            lifecycle_request,
            error=str(exc),
            status_code=exc.status_code,
            confirmation_title=confirmation_title,
            approve_comment=review_comment if decision == "approve" else "",
            reject_comment=review_comment if decision == "reject" else "",
        )
    except FileStorageError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return review_success_response(request, session, search, result)


def review_success_response(
    request: Request,
    session: SessionDep,
    search: SearchService,
    result: LifecycleRequestReviewResult,
) -> RedirectResponse:
    if result.status.value == "rejected":
        set_flash(request, "Запрос отклонён. Объект не изменён.")
    elif result.request_type == LifecycleRequestType.ARCHIVE:
        set_catalog_sync_flash(
            request,
            "Запрос одобрен, объект архивирован. Файл сохранён.",
            sync_objects_after_commit(session, search, [result.object_id]),
        )
    else:
        set_catalog_sync_flash(
            request,
            "Запрос одобрен. Объект удалён из управляемого хранилища, "
            "tombstone и история сохранены.",
            sync_deletion_after_commit(search, result.object_id),
        )
    return RedirectResponse(
        "/lifecycle#requests", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/lifecycle/requests/{request_id}/approve",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def approve_lifecycle_request_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: ReviewUserDep,
    request_id: uuid.UUID,
    review_comment: Annotated[str, Form()] = "",
    confirmation_title: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    return perform_review(
        request,
        session,
        storage,
        search,
        actor,
        request_id,
        decision="approve",
        review_comment=review_comment,
        confirmation_title=confirmation_title,
    )


@router.post(
    "/lifecycle/requests/{request_id}/reject",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def reject_lifecycle_request_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: ReviewUserDep,
    request_id: uuid.UUID,
    review_comment: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    return perform_review(
        request,
        session,
        storage,
        search,
        actor,
        request_id,
        decision="reject",
        review_comment=review_comment,
    )
