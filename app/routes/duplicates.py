import math
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.duplicate import DuplicateMatchType, DuplicateStatus
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.duplicates import (
    DUPLICATE_PAGE_SIZE,
    DuplicateServiceError,
    get_duplicate_link,
    list_duplicate_links,
    review_duplicate,
    run_duplicate_scan,
)
from app.ui import render_template, set_flash

router = APIRouter(prefix="/duplicates", tags=["duplicates"])
ReviewerDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]

MATCH_TYPE_LABELS = {
    DuplicateMatchType.SHA256: "SHA-256",
    DuplicateMatchType.DOI: "DOI",
    DuplicateMatchType.FUZZY_TITLE: "Похожее название",
}
STATUS_LABELS = {
    DuplicateStatus.DETECTED: "Ожидает решения",
    DuplicateStatus.CONFIRMED: "Подтверждён",
    DuplicateStatus.REJECTED: "Отклонён",
}


@router.get("", response_class=HTMLResponse)
def duplicates_page(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    page: Annotated[int, Query(ge=1)] = 1,
    status_filter: str = "detected",
    match_type: str = "",
) -> HTMLResponse:
    try:
        selected_status = DuplicateStatus(status_filter)
        selected_match_type = DuplicateMatchType(match_type) if match_type else None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Некорректный фильтр дубликатов.",
        ) from exc
    links, total = list_duplicate_links(
        session,
        status=selected_status,
        match_type=selected_match_type,
        page=page,
    )
    return render_template(
        request,
        "duplicates/list.html",
        {
            "page_title": "Дубликаты",
            "links": links,
            "total": total,
            "page": page,
            "total_pages": max(1, math.ceil(total / DUPLICATE_PAGE_SIZE)),
            "selected_status": selected_status,
            "selected_match_type": selected_match_type,
            "match_type_labels": MATCH_TYPE_LABELS,
            "status_labels": STATUS_LABELS,
        },
    )


@router.post(
    "/scan",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def scan_duplicates_action(
    request: Request, session: SessionDep, actor: ReviewerDep
) -> RedirectResponse:
    result = run_duplicate_scan(
        session, actor=actor, ip_address=client_ip(request)
    )
    message = (
        f"Сканирование завершено: {result.scanned} объектов, "
        f"совпадений по типам: {result.candidates}."
    )
    if result.failed:
        message += f" Не удалось проверить: {result.failed}."
    set_flash(
        request,
        message,
        category="error" if result.failed else "success",
    )
    return RedirectResponse("/duplicates", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/{link_id}/decision",
    dependencies=[Depends(csrf_protect)],
    response_model=None,
)
def review_duplicate_action(
    request: Request,
    session: SessionDep,
    actor: ReviewerDep,
    link_id: uuid.UUID,
    decision: Annotated[str, Form()],
    golden_record_id: Annotated[str, Form()] = "",
) -> RedirectResponse:
    link = get_duplicate_link(session, link_id)
    if link is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    try:
        parsed_decision = DuplicateStatus(decision)
        parsed_golden_id = uuid.UUID(golden_record_id) if golden_record_id else None
    except ValueError:
        set_flash(request, "Некорректное решение.", category="error")
        return RedirectResponse("/duplicates", status_code=status.HTTP_303_SEE_OTHER)
    try:
        review_duplicate(
            session,
            link=link,
            actor=actor,
            decision=parsed_decision,
            golden_record_id=parsed_golden_id,
            ip_address=client_ip(request),
        )
        session.commit()
    except DuplicateServiceError as exc:
        session.rollback()
        if exc.status_code != 400:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        set_flash(request, str(exc), category="error")
        return RedirectResponse("/duplicates", status_code=status.HTTP_303_SEE_OTHER)
    set_flash(request, "Решение по паре сохранено. Оба объекта остались в каталоге.")
    return RedirectResponse("/duplicates", status_code=status.HTTP_303_SEE_OTHER)
