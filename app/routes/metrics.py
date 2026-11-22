import uuid
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.department import Department
from app.models.metric import MetricScopeType
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.metric_settings import SETTING_DEFINITIONS
from app.services.metrics import (
    MetricServiceError,
    create_metric_snapshots,
    get_latest_snapshot,
    list_metric_snapshots,
)
from app.ui import render_template, set_flash

router = APIRouter(prefix="/metrics", tags=["metrics"])
SnapshotUserDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]


def resolve_scope(
    session: SessionDep, scope_type: str, scope_id: uuid.UUID | None
) -> tuple[MetricScopeType, uuid.UUID | None, Department | None]:
    try:
        parsed_scope = MetricScopeType(scope_type)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Неизвестная область расчёта.",
        ) from exc
    if parsed_scope == MetricScopeType.SYSTEM:
        if scope_id is not None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
        return parsed_scope, None, None
    if scope_id is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    department = session.get(Department, scope_id)
    if department is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return parsed_scope, scope_id, department


@router.get("", response_class=HTMLResponse)
def metrics_page(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    scope_type: str = "system",
    scope_id: uuid.UUID | None = None,
) -> HTMLResponse:
    parsed_scope, parsed_scope_id, department = resolve_scope(
        session, scope_type, scope_id
    )
    snapshot = get_latest_snapshot(session, parsed_scope, parsed_scope_id)
    history = list_metric_snapshots(
        session, scope_type=parsed_scope, scope_id=parsed_scope_id
    )
    departments = list(
        session.scalars(
            select(Department).order_by(Department.name, Department.id)
        ).all()
    )
    return render_template(
        request,
        "metrics/list.html",
        {
            "page_title": "Метрики",
            "snapshot": snapshot,
            "history": history,
            "departments": departments,
            "selected_scope_type": parsed_scope,
            "selected_scope_id": parsed_scope_id,
            "selected_department": department,
            "definitions": SETTING_DEFINITIONS,
        },
    )


@router.post(
    "/snapshots",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def calculate_snapshots(
    request: Request,
    session: SessionDep,
    actor: SnapshotUserDep,
    scope_type: Annotated[str, Form()] = "system",
    scope_id: Annotated[str, Form()] = "",
    return_to: Annotated[str, Form()] = "",
) -> RedirectResponse:
    if return_to not in {"", "/", "/metrics"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    try:
        parsed_scope_id = uuid.UUID(scope_id) if scope_id else None
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST) from exc
    parsed_scope, parsed_scope_id, _ = resolve_scope(
        session, scope_type, parsed_scope_id
    )
    try:
        snapshots = create_metric_snapshots(
            session, actor=actor, ip_address=client_ip(request)
        )
        session.commit()
    except MetricServiceError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    set_flash(
        request,
        f"Создано снимков: {len(snapshots)}. Прежние снимки сохранены без изменений.",
    )
    query = ""
    if parsed_scope == MetricScopeType.DEPARTMENT:
        return_to = "/metrics"
        query = "?" + urlencode(
            {"scope_type": parsed_scope.value, "scope_id": str(parsed_scope_id)}
        )
    destination = return_to or "/metrics"
    return RedirectResponse(
        f"{destination}{query}", status_code=status.HTTP_303_SEE_OTHER
    )
