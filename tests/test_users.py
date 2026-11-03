import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.user import User, UserRole
from tests.helpers import (
    TEST_NEW_PASSWORD,
    TEST_PASSWORD,
    create_user,
    get_csrf_token,
    login,
)


def admin_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> User:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")
    return admin


def user_form(csrf_token: str, username: str = "new-user") -> dict[str, str]:
    return {
        "username": username,
        "full_name": "Новый пользователь",
        "role": "owner",
        "password": TEST_PASSWORD,
        "csrf_token": csrf_token,
    }


def test_admin_creates_user_with_bcrypt_hash_and_audit(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin_session(client, session_factory)
    csrf_token = get_csrf_token(client, "/admin/users/new")

    response = client.post(
        "/admin/users/new", data=user_form(csrf_token), follow_redirects=False
    )

    assert response.status_code == 303
    with session_factory() as session:
        user = session.scalar(select(User).where(User.username == "new-user"))
        assert user is not None
        assert user.password_hash.startswith(("$2a$", "$2b$"))
        assert TEST_PASSWORD not in user.password_hash
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "user.created", AuditLog.entity_id == str(user.id)
            )
        )
        assert audit is not None
        assert TEST_PASSWORD not in json.dumps(audit.details)


def test_duplicate_username_is_rejected(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin_session(client, session_factory)
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    csrf_token = get_csrf_token(client, "/admin/users/new")

    response = client.post(
        "/admin/users/new", data=user_form(csrf_token, username="owner")
    )

    assert response.status_code == 400
    assert "уже существует" in response.text
    with session_factory() as session:
        count = session.scalar(
            select(func.count(User.id)).where(User.username == "owner")
        )
        assert count == 1


@pytest.mark.parametrize("csrf_value", [None, "incorrect-token"])
def test_post_without_valid_csrf_does_not_change_data(
    client: TestClient,
    session_factory: sessionmaker[Session],
    csrf_value: str | None,
) -> None:
    admin_session(client, session_factory)
    data = user_form(csrf_value or "")
    if csrf_value is None:
        data.pop("csrf_token")

    response = client.post("/admin/users/new", data=data)

    assert response.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(User).where(User.username == "new-user")) is None


def test_login_post_requires_csrf(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    client.get("/login")

    response = client.post(
        "/login", data={"username": "owner", "password": TEST_PASSWORD}
    )

    assert response.status_code == 403
    assert client.get("/", follow_redirects=False).status_code == 303


def test_admin_updates_resets_and_deactivates_user(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin_session(client, session_factory)
    user = create_user(session_factory, username="owner", role=UserRole.OWNER)

    csrf_token = get_csrf_token(client, f"/admin/users/{user.id}/edit")
    response = client.post(
        f"/admin/users/{user.id}/edit",
        data={
            "full_name": "Обновлённый владелец",
            "role": "steward",
            "csrf_token": csrf_token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    csrf_token = get_csrf_token(client, f"/admin/users/{user.id}/password")
    response = client.post(
        f"/admin/users/{user.id}/password",
        data={
            "password": TEST_NEW_PASSWORD,
            "password_confirmation": TEST_NEW_PASSWORD,
            "csrf_token": csrf_token,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    csrf_token = get_csrf_token(client, f"/admin/users/{user.id}/edit")
    response = client.post(
        f"/admin/users/{user.id}/status",
        data={"is_active": "false", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303

    with session_factory() as session:
        stored_user = session.get(User, user.id)
        assert stored_user.full_name == "Обновлённый владелец"
        assert stored_user.role == UserRole.STEWARD
        assert not stored_user.is_active
        assert stored_user.password_hash.startswith(("$2a$", "$2b$"))
        actions = set(
            session.scalars(
                select(AuditLog.action).where(AuditLog.entity_id == str(user.id))
            )
        )
        assert {"user.updated", "user.password_reset", "user.deactivated"} <= actions
        details = [
            json.dumps(entry.details)
            for entry in session.scalars(select(AuditLog)).all()
        ]
        assert all(TEST_PASSWORD not in item for item in details)
        assert all(TEST_NEW_PASSWORD not in item for item in details)
        assert all("password_hash" not in item for item in details)


def test_last_admin_cannot_be_deactivated(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin = admin_session(client, session_factory)
    csrf_token = get_csrf_token(client, f"/admin/users/{admin.id}/edit")

    response = client.post(
        f"/admin/users/{admin.id}/status",
        data={"is_active": "false", "csrf_token": csrf_token},
    )

    assert response.status_code == 200
    assert "последнего активного администратора" in response.text
    with session_factory() as session:
        assert session.get(User, admin.id).is_active


def test_last_admin_cannot_lose_admin_role(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin = admin_session(client, session_factory)
    csrf_token = get_csrf_token(client, f"/admin/users/{admin.id}/edit")

    response = client.post(
        f"/admin/users/{admin.id}/edit",
        data={"full_name": admin.full_name, "role": "owner", "csrf_token": csrf_token},
    )

    assert response.status_code == 400
    assert "последнего активного администратора" in response.text
    with session_factory() as session:
        assert session.get(User, admin.id).role == UserRole.ADMIN


def test_password_reset_requires_confirmation(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin_session(client, session_factory)
    user = create_user(session_factory, username="owner", role=UserRole.OWNER)
    csrf_token = get_csrf_token(client, f"/admin/users/{user.id}/password")

    response = client.post(
        f"/admin/users/{user.id}/password",
        data={
            "password": TEST_NEW_PASSWORD,
            "password_confirmation": TEST_PASSWORD,
            "csrf_token": csrf_token,
        },
    )

    assert response.status_code == 400
    assert "не совпадают" in response.text
