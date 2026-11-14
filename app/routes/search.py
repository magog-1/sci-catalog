from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.user import UserRole
from app.routes.auth import client_ip
from app.services.search import (
    ReindexResult,
    SearchService,
    SearchServiceError,
    get_search_service,
)
from app.services.search.admin import reindex_with_audit
from app.ui import render_template

router = APIRouter(
    prefix="/admin/search",
    tags=["search"],
    dependencies=[Depends(require_roles(UserRole.ADMIN))],
)
SearchDep = Annotated[SearchService, Depends(get_search_service)]


def render_search_admin(
    request: Request,
    *,
    result: ReindexResult | None = None,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "admin/search.html",
        {
            "page_title": "Поисковый индекс",
            "result": result,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse)
def search_admin(request: Request, actor: CurrentUserDep) -> HTMLResponse:
    return render_search_admin(request)


@router.post(
    "/reindex",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def reindex(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: CurrentUserDep,
    confirm: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    if not confirm:
        return render_search_admin(
            request,
            error="Подтвердите запуск полной переиндексации.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        result = reindex_with_audit(
            session,
            search,
            actor=actor,
            ip_address=client_ip(request),
        )
    except SearchServiceError:
        return render_search_admin(
            request,
            error=(
                "Переиндексация не выполнена. Прежний поисковый alias сохранён; "
                "данные PostgreSQL не изменены."
            ),
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return render_search_admin(request, result=result)
