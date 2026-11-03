import uuid

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.user import User, UserRole
from app.security import hash_password, password_validation_error
from app.services.audit import record_audit


class UserServiceError(ValueError):
    pass


def parse_user_role(value: str) -> UserRole:
    try:
        return UserRole(value)
    except ValueError as exc:
        raise UserServiceError("Выберите допустимую роль.") from exc


def validate_user_fields(username: str, full_name: str) -> tuple[str, str]:
    normalized_username = username.strip()
    normalized_full_name = full_name.strip()
    if not 1 <= len(normalized_username) <= 80:
        raise UserServiceError("Имя пользователя должно содержать от 1 до 80 символов.")
    if not 1 <= len(normalized_full_name) <= 200:
        raise UserServiceError("ФИО должно содержать от 1 до 200 символов.")
    return normalized_username, normalized_full_name


def lock_users(session: Session) -> None:
    session.execute(select(User.id).with_for_update())


def create_user(
    session: Session,
    *,
    username: str,
    full_name: str,
    password: str,
    role: UserRole,
    actor_id: uuid.UUID | None,
    ip_address: str | None,
) -> User:
    normalized_username, normalized_full_name = validate_user_fields(
        username, full_name
    )
    password_error = password_validation_error(password)
    if password_error is not None:
        raise UserServiceError(password_error)

    lock_users(session)
    if session.scalar(select(User.id).where(User.username == normalized_username)):
        raise UserServiceError("Пользователь с таким именем уже существует.")

    user = User(
        username=normalized_username,
        full_name=normalized_full_name,
        password_hash=hash_password(password),
        role=role,
        is_active=True,
    )
    session.add(user)
    try:
        session.flush()
    except IntegrityError as exc:
        raise UserServiceError("Пользователь с таким именем уже существует.") from exc
    record_audit(
        session,
        user_id=actor_id,
        action="user.created",
        entity_type="user",
        entity_id=str(user.id),
        details={
            "username": user.username,
            "full_name": user.full_name,
            "role": user.role.value,
        },
        ip_address=ip_address,
    )
    return user


def get_user(session: Session, user_id: uuid.UUID) -> User | None:
    return session.get(User, user_id)


def ensure_admin_remains(
    session: Session,
    user: User,
    *,
    new_role: UserRole,
    new_is_active: bool,
) -> None:
    loses_active_admin = (
        user.is_active
        and user.role == UserRole.ADMIN
        and (new_role != UserRole.ADMIN or not new_is_active)
    )
    if not loses_active_admin:
        return
    other_active_admins = session.scalar(
        select(func.count(User.id)).where(
            User.id != user.id,
            User.role == UserRole.ADMIN,
            User.is_active.is_(True),
        )
    )
    if not other_active_admins:
        raise UserServiceError(
            "Нельзя деактивировать или понизить роль последнего активного "
            "администратора."
        )


def update_user(
    session: Session,
    *,
    user: User,
    full_name: str,
    role: UserRole,
    actor_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    _, normalized_full_name = validate_user_fields(user.username, full_name)
    lock_users(session)
    ensure_admin_remains(session, user, new_role=role, new_is_active=user.is_active)
    old_full_name = user.full_name
    old_role = user.role
    user.full_name = normalized_full_name
    user.role = role
    record_audit(
        session,
        user_id=actor_id,
        action="user.updated",
        entity_type="user",
        entity_id=str(user.id),
        details={
            "username": user.username,
            "old_full_name": old_full_name,
            "new_full_name": normalized_full_name,
            "old_role": old_role.value,
            "new_role": role.value,
        },
        ip_address=ip_address,
    )


def set_user_active(
    session: Session,
    *,
    user: User,
    is_active: bool,
    actor_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    lock_users(session)
    ensure_admin_remains(
        session,
        user,
        new_role=user.role,
        new_is_active=is_active,
    )
    user.is_active = is_active
    record_audit(
        session,
        user_id=actor_id,
        action="user.activated" if is_active else "user.deactivated",
        entity_type="user",
        entity_id=str(user.id),
        details={"username": user.username, "is_active": is_active},
        ip_address=ip_address,
    )


def reset_user_password(
    session: Session,
    *,
    user: User,
    password: str,
    password_confirmation: str,
    actor_id: uuid.UUID,
    ip_address: str | None,
) -> None:
    password_error = password_validation_error(password)
    if password_error is not None:
        raise UserServiceError(password_error)
    if password != password_confirmation:
        raise UserServiceError("Пароль и подтверждение не совпадают.")
    user.password_hash = hash_password(password)
    record_audit(
        session,
        user_id=actor_id,
        action="user.password_reset",
        entity_type="user",
        entity_id=str(user.id),
        details={"username": user.username},
        ip_address=ip_address,
    )
