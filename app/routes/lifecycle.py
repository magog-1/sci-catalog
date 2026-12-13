import math
import secrets
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.routes.objects import object_or_404, set_catalog_sync_flash
from app.services.catalog import CatalogServiceError
from app.services.lifecycle import lifecycle_page, update_retention
from app.services.lifecycle_requests import list_lifecycle_requests
from app.services.retention import RetentionArchiveRunner, get_retention_runner
from app.services.search import (
    SearchService,
    get_search_service,
    sync_objects_after_commit,
)
from app.ui import render_template, set_flash

router = APIRouter(tags=["lifecycle"])
SearchDep = Annotated[SearchService, Depends(get_search_service)]
AdminUserDep = Annotated[User, Depends(require_roles(UserRole.ADMIN))]
RetentionRunnerDep = Annotated[
    RetentionArchiveRunner, Depends(get_retention_runner)
]


@router.get("/lifecycle", response_class=HTMLResponse)
def lifecycle(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    tab: str = "dark",
    page: int = 1,
) -> HTMLResponse:
    try:
        result = lifecycle_page(session, tab=tab, page=page)
    except CatalogServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return render_template(
        request,
        "lifecycle/list.html",
        {
            "page_title": "Жизненный цикл",
            "result": result,
            "selected_tab": tab,
            "total_pages": max(1, math.ceil(result.total / result.page_size)),
            "lifecycle_requests": list_lifecycle_requests(session, actor=user),
            "retention_submission_token": (
                secrets.token_urlsafe(24) if user.role == UserRole.ADMIN else ""
            ),
        },
    )


@router.post(
    "/objects/{object_id}/retention",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def change_retention(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: CurrentUserDep,
    object_id: uuid.UUID,
    retention_until: Annotated[str, Form()] = "",
) -> RedirectResponse:
    data_object = object_or_404(session, object_id)
    try:
        update_retention(
            session,
            data_object=data_object,
            actor=actor,
            retention_until=retention_until,
            ip_address=client_ip(request),
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    set_catalog_sync_flash(
        request,
        "Срок хранения обновлён. По истечении срока объект будет архивирован "
                "автоматически; автоматическое удаление не выполняется.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/lifecycle/retention/apply",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def apply_retention_rules(
    request: Request,
    runner: RetentionRunnerDep,
    actor: AdminUserDep,
    submission_token: Annotated[str, Form()] = "",
) -> RedirectResponse:
    completed = request.session.get("completed_retention_submissions", [])
    if not submission_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Повторите отправку формы применения retention.",
        )
    if submission_token in completed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Эта форма применения retention уже была отправлена.",
        )
    result = runner.run(actor=actor, ip_address=client_ip(request))
    request.session["completed_retention_submissions"] = [
        *completed[-19:],
        submission_token,
    ]
    message = (
        f"Проход retention завершён: кандидатов {result.candidate_count}, "
        f"архивировано {result.archived_count}, ошибок {len(result.errors)}."
    )
    if result.skipped_reason:
        message = f"{message} {result.skipped_reason}"
    if result.errors:
        message = f"{message} Подробности доступны в аудите."
    set_flash(
        request,
        message,
        category="error" if result.errors or result.skipped_reason else "success",
    )
    return RedirectResponse(
        "/lifecycle?tab=expired", status_code=status.HTTP_303_SEE_OTHER
    )
