import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.user import User, UserRole
from app.security import validate_csrf_token

SessionDep = Annotated[Session, Depends(get_db)]


def get_optional_current_user(request: Request, session: SessionDep) -> User | None:
    user_id = request.session.get("user_id")
    if not isinstance(user_id, str):
        return None
    try:
        parsed_user_id = uuid.UUID(user_id)
    except ValueError:
        request.session.clear()
        return None

    user = session.get(User, parsed_user_id)
    if user is None or not user.is_active:
        request.session.clear()
        return None
    request.state.current_user = user
    return user


OptionalUserDep = Annotated[User | None, Depends(get_optional_current_user)]


def get_current_user(user: OptionalUserDep) -> User:
    if user is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    if not isinstance(user.role, UserRole):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return user


CurrentUserDep = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: UserRole) -> Callable[[CurrentUserDep], User]:
    def check_roles(user: CurrentUserDep) -> User:
        if user.role not in roles:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
        return user

    return check_roles


async def csrf_protect(request: Request) -> None:
    form = await request.form()
    if not validate_csrf_token(request, form.get("csrf_token")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Недействительный или отсутствующий CSRF-токен.",
        )
