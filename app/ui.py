from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.models.user import UserRole
from app.security import get_csrf_token

ROLE_LABELS = {
    UserRole.OWNER: "Владелец",
    UserRole.STEWARD: "Куратор",
    UserRole.ADMIN: "Администратор",
    UserRole.AUDITOR: "Аудитор",
}

ACTION_LABELS = {
    "auth.login_succeeded": "Успешный вход",
    "auth.login_failed": "Неуспешный вход",
    "auth.logout": "Выход",
    "user.created": "Создание пользователя",
    "user.updated": "Изменение пользователя",
    "user.activated": "Активация пользователя",
    "user.deactivated": "Деактивация пользователя",
    "user.password_reset": "Сброс пароля",
}

templates = Jinja2Templates(
    directory=Path(__file__).resolve().parent / "templates"
)
templates.env.globals["role_labels"] = ROLE_LABELS
templates.env.globals["action_labels"] = ACTION_LABELS
templates.env.filters["datetime"] = lambda value: (
    value.strftime("%d.%m.%Y %H:%M UTC") if isinstance(value, datetime) else "—"
)


def set_flash(request: Request, message: str, category: str = "success") -> None:
    messages = request.session.get("flash_messages", [])
    request.session["flash_messages"] = [
        *messages,
        {"message": message, "category": category},
    ]


def render_template(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    values = dict(context or {})
    values.update(
        {
            "current_user": getattr(request.state, "current_user", None),
            "csrf_token": get_csrf_token(request),
            "flash_messages": request.session.pop("flash_messages", []),
        }
    )
    return templates.TemplateResponse(
        request=request,
        name=name,
        context=values,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )
