from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from app.dependencies import CurrentUserDep, SessionDep
from app.models.user import UserRole
from app.services.audit import list_recent_audit_entries
from app.services.catalog import overview
from app.ui import render_template

router = APIRouter(tags=["pages"])


@router.get("/", response_class=HTMLResponse)
def index(request: Request, session: SessionDep, user: CurrentUserDep) -> HTMLResponse:
    recent_entries = (
        list_recent_audit_entries(session)
        if user.role in {UserRole.ADMIN, UserRole.AUDITOR}
        else []
    )
    return render_template(
        request,
        "index.html",
        {
            "page_title": "Обзор",
            "recent_entries": recent_entries,
            **overview(session),
        },
    )


@router.get("/account", response_class=HTMLResponse)
def account(request: Request, user: CurrentUserDep) -> HTMLResponse:
    return render_template(request, "account.html", {"page_title": "Учётная запись"})


@router.get("/data-dictionary", response_class=HTMLResponse)
def data_dictionary(request: Request, user: CurrentUserDep) -> HTMLResponse:
    return render_template(
        request, "data_dictionary.html", {"page_title": "Словарь данных"}
    )


@router.get("/about", response_class=HTMLResponse)
def about(request: Request, user: CurrentUserDep) -> HTMLResponse:
    return render_template(request, "about.html", {"page_title": "Об авторе"})
