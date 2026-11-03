from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import UserRole
from tests.helpers import create_user, login


def test_anonymous_user_is_redirected_to_login(client: TestClient) -> None:
    response = client.get("/", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_login_page(client: TestClient) -> None:
    response = client.get("/login")

    assert response.status_code == 200
    assert "Система каталогизации данных научной организации" in response.text
    assert 'name="csrf_token"' in response.text


def test_logged_in_user_is_redirected_from_login(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.get("/login", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"


def test_about_page(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.get("/about")

    assert response.status_code == 200
    assert "Маев Максим Алексеевич" in response.text
    assert "ИД23-2" in response.text
    assert "Контактные данные будут добавлены автором" in response.text


def test_not_found_page(client: TestClient) -> None:
    response = client.get("/missing", headers={"Accept": "text/html"})

    assert response.status_code == 404
    assert "Запрошенная страница не найдена." in response.text


def test_unexpected_error_does_not_expose_stack_trace(
    application: FastAPI, client: TestClient
) -> None:
    @application.get("/test-ordinary-error")
    def ordinary_error() -> None:
        raise RuntimeError("sensitive internal detail")

    response = client.get("/test-ordinary-error", headers={"Accept": "text/html"})

    assert response.status_code == 500
    assert "Произошла внутренняя ошибка" in response.text
    assert "sensitive internal detail" not in response.text
    assert "Traceback" not in response.text
