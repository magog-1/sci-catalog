import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.users import (
    UserServiceError,
    create_user,
    get_user,
    parse_user_role,
    reset_user_password,
    set_user_active,
    update_user,
)
from app.ui import render_template, set_flash

router = APIRouter(
    prefix="/admin/users",
    tags=["users"],
    dependencies=[Depends(require_roles(UserRole.ADMIN))],
)


def user_or_404(session: SessionDep, user_id: uuid.UUID) -> User:
    user = get_user(session, user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return user


@router.get("", response_class=HTMLResponse, response_model=None)
def users_list(request: Request, session: SessionDep) -> HTMLResponse:
    users = session.scalars(select(User).order_by(User.full_name, User.username)).all()
    return render_template(
        request,
        "users/list.html",
        {"page_title": "Пользователи", "users": users},
    )


@router.get("/new", response_class=HTMLResponse, response_model=None)
def new_user_page(request: Request) -> HTMLResponse:
    return render_template(
        request,
        "users/form.html",
        {"page_title": "Создание пользователя", "edited_user": None, "form": {}},
    )


@router.post(
    "/new",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def create_user_action(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    username: Annotated[str, Form()],
    full_name: Annotated[str, Form()],
    role: Annotated[str, Form()],
    password: Annotated[str, Form()],
) -> HTMLResponse | RedirectResponse:
    form = {"username": username, "full_name": full_name, "role": role}
    try:
        parsed_role = parse_user_role(role)
        user = create_user(
            session,
            username=username,
            full_name=full_name,
            password=password,
            role=parsed_role,
            actor_id=actor.id,
            ip_address=client_ip(request),
        )
        session.commit()
    except UserServiceError as exc:
        session.rollback()
        return render_template(
            request,
            "users/form.html",
            {
                "page_title": "Создание пользователя",
                "edited_user": None,
                "form": form,
                "error": str(exc),
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    set_flash(request, f"Пользователь {user.full_name} создан.")
    return RedirectResponse("/admin/users", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{user_id}/edit", response_class=HTMLResponse, response_model=None)
def edit_user_page(
    request: Request, session: SessionDep, user_id: uuid.UUID
) -> HTMLResponse:
    user = user_or_404(session, user_id)
    return render_template(
        request,
        "users/form.html",
        {
            "page_title": "Редактирование пользователя",
            "edited_user": user,
            "form": {},
        },
    )


@router.post(
    "/{user_id}/edit",
    response_class=HTMLResponse, response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def edit_user_action(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    user_id: uuid.UUID,
    full_name: Annotated[str, Form()],
    role: Annotated[str, Form()],
) -> HTMLResponse | RedirectResponse:
    user = user_or_404(session, user_id)
    form = {"full_name": full_name, "role": role}
    try:
        parsed_role = parse_user_role(role)
        update_user(
            session,
            user=user,
            full_name=full_name,
            role=parsed_role,
            actor_id=actor.id,
            ip_address=client_ip(request),
        )
        session.commit()
    except UserServiceError as exc:
        session.rollback()
        return render_template(
            request,
            "users/form.html",
            {
                "page_title": "Редактирование пользователя",
                "edited_user": user,
                "form": form,
                "error": str(exc),
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    set_flash(request, "Данные пользователя сохранены.")
    return RedirectResponse("/admin/users", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/{user_id}/status", response_model=None, dependencies=[Depends(csrf_protect)]
)
def change_user_status(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    user_id: uuid.UUID,
    is_active: Annotated[bool, Form()],
) -> HTMLResponse | RedirectResponse:
    user = user_or_404(session, user_id)
    try:
        set_user_active(
            session,
            user=user,
            is_active=is_active,
            actor_id=actor.id,
            ip_address=client_ip(request),
        )
        session.commit()
    except UserServiceError as exc:
        session.rollback()
        set_flash(request, str(exc), category="error")
        return RedirectResponse(
            f"/admin/users/{user_id}/edit", status_code=status.HTTP_303_SEE_OTHER
        )
    set_flash(
        request,
        "Пользователь активирован." if is_active else "Пользователь деактивирован.",
    )
    return RedirectResponse("/admin/users", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/{user_id}/password", response_class=HTMLResponse, response_model=None)
def reset_password_page(
    request: Request, session: SessionDep, user_id: uuid.UUID
) -> HTMLResponse:
    return render_template(
        request,
        "users/reset_password.html",
        {"page_title": "Сброс пароля", "edited_user": user_or_404(session, user_id)},
    )


@router.post(
    "/{user_id}/password",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def reset_password_action(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    user_id: uuid.UUID,
    password: Annotated[str, Form()],
    password_confirmation: Annotated[str, Form()],
) -> HTMLResponse | RedirectResponse:
    user = user_or_404(session, user_id)
    try:
        reset_user_password(
            session,
            user=user,
            password=password,
            password_confirmation=password_confirmation,
            actor_id=actor.id,
            ip_address=client_ip(request),
        )
        session.commit()
    except UserServiceError as exc:
        session.rollback()
        return render_template(
            request,
            "users/reset_password.html",
            {"page_title": "Сброс пароля", "edited_user": user, "error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    set_flash(request, "Пароль пользователя изменён.")
    return RedirectResponse("/admin/users", status_code=status.HTTP_303_SEE_OTHER)
