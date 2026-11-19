import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.data_object import DataObject
from app.models.quality import QualityResultStatus
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.catalog import get_object
from app.services.quality import (
    QualityCheckError,
    quality_summary,
    run_object_quality_checks,
    run_quality_batch,
)
from app.ui import render_template, set_flash

router = APIRouter(prefix="/quality", tags=["quality"])
BatchUserDep = Annotated[
    User, Depends(require_roles(UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN))
]


@router.get("", response_class=HTMLResponse)
def quality_page(
    request: Request, session: SessionDep, user: CurrentUserDep
) -> HTMLResponse:
    return render_template(
        request,
        "quality/list.html",
        {
            "page_title": "Качество данных",
            "summary": quality_summary(session),
        },
    )


@router.post(
    "/run",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def run_quality_batch_action(
    request: Request, session: SessionDep, actor: BatchUserDep
) -> RedirectResponse:
    try:
        result = run_quality_batch(
            session, actor=actor, ip_address=client_ip(request)
        )
    except QualityCheckError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    if result.failed:
        set_flash(
            request,
            f"Проверено объектов: {result.checked}. "
            f"Не удалось проверить: {result.failed}.",
            category="error",
        )
    else:
        set_flash(request, f"Проверено объектов: {result.checked}.")
    return RedirectResponse("/quality", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/objects/{object_id}/check",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def check_object_quality_action(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    object_id: uuid.UUID,
) -> RedirectResponse:
    data_object = quality_object_or_404(session, object_id)
    try:
        results = run_object_quality_checks(
            session,
            data_object=data_object,
            actor=actor,
            ip_address=client_ip(request),
        )
        session.commit()
    except QualityCheckError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    failed = sum(result.status == QualityResultStatus.FAIL for result in results)
    set_flash(
        request,
        f"Проверка завершена: {len(results) - failed} пройдено, {failed} с ошибками.",
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


def quality_object_or_404(session: Session, object_id: uuid.UUID) -> DataObject:
    data_object = get_object(session, object_id)
    if data_object is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return data_object
