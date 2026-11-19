import math
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect
from app.routes.auth import client_ip
from app.routes.objects import object_or_404, set_catalog_sync_flash
from app.services.catalog import CatalogServiceError
from app.services.lifecycle import lifecycle_page, update_retention
from app.services.search import (
    SearchService,
    get_search_service,
    sync_objects_after_commit,
)
from app.ui import render_template

router = APIRouter(tags=["lifecycle"])
SearchDep = Annotated[SearchService, Depends(get_search_service)]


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
        "Срок хранения обновлён. Автоматические действия не выполняются.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )
