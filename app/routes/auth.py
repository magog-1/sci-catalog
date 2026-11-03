from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import CurrentUserDep, OptionalUserDep, SessionDep, csrf_protect
from app.security import get_csrf_token
from app.services.audit import record_audit
from app.services.auth import authenticate
from app.ui import render_template

router = APIRouter(tags=["auth"])


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client is not None else None


@router.get("/login", response_class=HTMLResponse, response_model=None)
def login_page(
    request: Request, user: OptionalUserDep
) -> HTMLResponse | RedirectResponse:
    if user is not None:
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    return render_template(request, "login.html", {"page_title": "Вход"})


@router.post(
    "/login",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def login(
    request: Request,
    session: SessionDep,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> HTMLResponse | RedirectResponse:
    user = authenticate(
        session,
        username=username,
        password=password,
        ip_address=client_ip(request),
    )
    session.commit()
    if user is None:
        return render_template(
            request,
            "login.html",
            {
                "page_title": "Вход",
                "username": username,
                "error": "Неверное имя пользователя или пароль",
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    request.session.clear()
    request.session["user_id"] = str(user.id)
    get_csrf_token(request)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/logout", dependencies=[Depends(csrf_protect)])
def logout(
    request: Request, session: SessionDep, user: CurrentUserDep
) -> RedirectResponse:
    record_audit(
        session,
        user_id=user.id,
        action="auth.logout",
        entity_type="user",
        entity_id=str(user.id),
        ip_address=client_ip(request),
    )
    session.commit()
    request.session.clear()
    return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
