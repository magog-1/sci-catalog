import math
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.dependencies import SessionDep, require_roles
from app.models.user import User, UserRole
from app.services.audit import AUDIT_PAGE_SIZE, list_audit_actions, list_audit_entries
from app.ui import render_template

router = APIRouter(
    prefix="/admin/audit",
    tags=["audit"],
    dependencies=[Depends(require_roles(UserRole.ADMIN, UserRole.AUDITOR))],
)


def parse_filter_date(value: str, *, end_of_period: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Некорректная дата в фильтре.",
        ) from exc
    result = datetime.combine(parsed, time.min, tzinfo=UTC)
    return result + timedelta(days=1) if end_of_period else result


@router.get("", response_class=HTMLResponse)
def audit_list(
    request: Request,
    session: SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    user_id: str = "",
    action: str = "",
    date_from: str = "",
    date_to: str = "",
) -> HTMLResponse:
    parsed_user_id = None
    if user_id:
        try:
            parsed_user_id = uuid.UUID(user_id)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Некорректный пользователь в фильтре.",
            ) from exc
    entries, total = list_audit_entries(
        session,
        page=page,
        user_id=parsed_user_id,
        action=action or None,
        date_from=parse_filter_date(date_from),
        date_to=parse_filter_date(date_to, end_of_period=True),
    )
    users = session.scalars(select(User).order_by(User.full_name)).all()
    return render_template(
        request,
        "audit/list.html",
        {
            "page_title": "Аудит",
            "entries": entries,
            "users": users,
            "actions": list_audit_actions(session),
            "filters": {
                "user_id": user_id,
                "action": action,
                "date_from": date_from,
                "date_to": date_to,
            },
            "page": page,
            "total": total,
            "total_pages": max(1, math.ceil(total / AUDIT_PAGE_SIZE)),
        },
    )
