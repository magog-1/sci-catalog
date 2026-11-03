import re

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import User, UserRole
from app.security import hash_password

TEST_PASSWORD = "integration-test-password"
TEST_NEW_PASSWORD = "integration-test-new-password"


def create_user(
    factory: sessionmaker[Session],
    *,
    username: str,
    role: UserRole,
    is_active: bool = True,
    password: str = TEST_PASSWORD,
) -> User:
    with factory() as session:
        with session.begin():
            user = User(
                username=username,
                full_name=f"Тестовый пользователь {username}",
                password_hash=hash_password(password),
                role=role,
                is_active=is_active,
            )
            session.add(user)
            session.flush()
        return user


def get_csrf_token(client: TestClient, path: str = "/login") -> str:
    response = client.get(path)
    assert response.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None
    return match.group(1)


def login(
    client: TestClient,
    username: str,
    password: str = TEST_PASSWORD,
):
    csrf_token = get_csrf_token(client)
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf_token},
        follow_redirects=False,
    )
