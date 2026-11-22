import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.data_object import ObjectStatus
from app.models.department import Department
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.routes.objects import object_or_404, set_catalog_sync_flash
from app.services.catalog import CatalogServiceError, change_object_status
from app.services.recommendations import (
    RECOMMENDATION_TYPE_LABELS,
    Recommendation,
    RecommendationType,
    build_recommendations,
    filter_recommendations,
    find_archive_recommendation,
)
from app.services.search import (
    SearchService,
    get_search_service,
    sync_objects_after_commit,
)
from app.ui import render_template

router = APIRouter(prefix="/recommendations", tags=["recommendations"])
ArchiveUserDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]
SearchDep = Annotated[SearchService, Depends(get_search_service)]


def parse_recommendation_type(value: str) -> RecommendationType:
    try:
        return RecommendationType(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Неизвестный тип рекомендации.",
        ) from exc


def require_archive_recommendation(
    session: Session, *, object_id: uuid.UUID, kind_value: str
) -> Recommendation:
    data_object = object_or_404(session, object_id)
    if data_object.status != ObjectStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Объект уже не является активным.",
        )
    kind = parse_recommendation_type(kind_value)
    recommendation = find_archive_recommendation(
        build_recommendations(session), object_id=object_id, kind=kind
    )
    if recommendation is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Рекомендация больше не соответствует состоянию объекта.",
        )
    return recommendation


@router.get("", response_class=HTMLResponse)
def recommendations_page(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    recommendation_type: str = "",
    department_id: uuid.UUID | None = None,
) -> HTMLResponse:
    selected_type = (
        parse_recommendation_type(recommendation_type) if recommendation_type else None
    )
    departments = list(
        session.scalars(select(Department).order_by(Department.name, Department.id))
    )
    if department_id is not None and not any(
        item.id == department_id for item in departments
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    recommendations = filter_recommendations(
        build_recommendations(session),
        kind=selected_type,
        department_id=department_id,
    )
    return render_template(
        request,
        "recommendations/list.html",
        {
            "page_title": "Рекомендации",
            "recommendations": [
                item for item in recommendations if item.delta_toxicity is not None
            ],
            "decision_recommendations": [
                item for item in recommendations if item.delta_toxicity is None
            ],
            "departments": departments,
            "selected_type": selected_type,
            "selected_department_id": department_id,
            "type_labels": RECOMMENDATION_TYPE_LABELS,
        },
    )


@router.get("/{object_id}/archive", response_class=HTMLResponse)
def confirm_archive_recommendation(
    request: Request,
    session: SessionDep,
    actor: ArchiveUserDep,
    object_id: uuid.UUID,
    kind: str,
) -> HTMLResponse:
    recommendation = require_archive_recommendation(
        session, object_id=object_id, kind_value=kind
    )
    return render_template(
        request,
        "recommendations/confirm_archive.html",
        {
            "page_title": "Подтверждение рекомендации",
            "recommendation": recommendation,
            "type_labels": RECOMMENDATION_TYPE_LABELS,
        },
    )


@router.post(
    "/{object_id}/archive",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def apply_archive_recommendation(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: ArchiveUserDep,
    object_id: uuid.UUID,
    kind: Annotated[str, Form()],
) -> RedirectResponse:
    recommendation = require_archive_recommendation(
        session, object_id=object_id, kind_value=kind
    )
    data_object = object_or_404(session, object_id)
    try:
        change_object_status(
            session,
            data_object=data_object,
            actor=actor,
            new_status=ObjectStatus.ARCHIVED,
            ip_address=client_ip(request),
            recommendation_type=recommendation.kind.value,
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    set_catalog_sync_flash(
        request,
        "Объект архивирован по рекомендации. "
        "Создайте новый снимок для обновления метрик.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse("/recommendations", status_code=status.HTTP_303_SEE_OTHER)
