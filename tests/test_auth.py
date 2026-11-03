import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.user import User, UserRole
from tests.helpers import TEST_PASSWORD, create_user, get_csrf_token, login


def test_correct_password_creates_authenticated_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)

    response = login(client, "owner")

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "secure" not in cookie
    assert client.get("/").status_code == 200


def test_wrong_password_does_not_create_authenticated_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)

    response = login(client, "owner", "wrong-password")

    assert response.status_code == 400
    assert "Неверное имя пользователя или пароль" in response.text
    assert client.get("/", follow_redirects=False).status_code == 303


def test_inactive_user_cannot_login(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(
        session_factory, username="owner", role=UserRole.OWNER, is_active=False
    )

    response = login(client, "owner")

    assert response.status_code == 400
    assert "Неверное имя пользователя или пароль" in response.text
    assert client.get("/", follow_redirects=False).status_code == 303


def test_deactivation_invalidates_existing_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    user = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")
    assert client.get("/account").status_code == 200

    with session_factory() as session:
        stored_user = session.get(User, user.id)
        stored_user.is_active = False
        session.commit()

    response = client.get("/account", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_role_change_applies_to_existing_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    user = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")
    assert client.get("/admin/users").status_code == 200

    with session_factory() as session:
        stored_user = session.get(User, user.id)
        stored_user.role = UserRole.AUDITOR
        session.commit()

    assert client.get("/admin/users").status_code == 403
    assert client.get("/admin/audit").status_code == 200


def test_logout_ends_session(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")
    csrf_token = get_csrf_token(client, "/")

    response = client.post(
        "/logout", data={"csrf_token": csrf_token}, follow_redirects=False
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303
    with session_factory() as session:
        assert session.scalar(select(AuditLog).where(AuditLog.action == "auth.logout"))


@pytest.mark.parametrize(
    ("role", "users_status", "audit_status"),
    [
        (UserRole.OWNER, 403, 403),
        (UserRole.STEWARD, 403, 403),
        (UserRole.ADMIN, 200, 200),
        (UserRole.AUDITOR, 403, 200),
    ],
)
def test_role_page_permissions(
    client: TestClient,
    session_factory: sessionmaker[Session],
    role: UserRole,
    users_status: int,
    audit_status: int,
) -> None:
    create_user(session_factory, username="user", role=role)
    login(client, "user")

    assert client.get("/").status_code == 200
    assert client.get("/account").status_code == 200
    assert client.get("/about").status_code == 200
    assert client.get("/admin/users").status_code == users_status
    assert client.get("/admin/audit").status_code == audit_status


def test_auditor_cannot_create_user(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")
    csrf_token = get_csrf_token(client, "/admin/audit")

    response = client.post(
        "/admin/users/new",
        data={
            "username": "forbidden",
            "full_name": "Запрещённый пользователь",
            "role": "owner",
            "password": TEST_PASSWORD,
            "csrf_token": csrf_token,
        },
    )

    assert response.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(User).where(User.username == "forbidden")) is None
