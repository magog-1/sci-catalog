from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.user import User
from app.security import hash_password, verify_password
from app.services.audit import record_audit

DUMMY_PASSWORD_HASH = hash_password("not-a-user-password")


def authenticate(
    session: Session,
    *,
    username: str,
    password: str,
    ip_address: str | None,
) -> User | None:
    normalized_username = username.strip()
    user = session.scalar(select(User).where(User.username == normalized_username))
    password_hash = user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    password_is_valid = verify_password(password, password_hash)

    if user is None or not user.is_active or not password_is_valid:
        record_audit(
            session,
            user_id=user.id if user is not None else None,
            action="auth.login_failed",
            entity_type="user",
            entity_id=str(user.id) if user is not None else None,
            details={"username": normalized_username[:80]},
            ip_address=ip_address,
        )
        return None

    user.last_login_at = datetime.now(UTC)
    record_audit(
        session,
        user_id=user.id,
        action="auth.login_succeeded",
        entity_type="user",
        entity_id=str(user.id),
        ip_address=ip_address,
    )
    session.flush()
    return user
