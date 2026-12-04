import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import UserRole
from tests.helpers import create_user, login


@pytest.mark.parametrize(
    "role",
    [UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN, UserRole.AUDITOR],
)
def test_data_dictionary_is_read_only_for_authenticated_roles(
    client: TestClient,
    session_factory: sessionmaker[Session],
    role: UserRole,
) -> None:
    create_user(session_factory, username=role.value, role=role)
    login(client, role.value)

    response = client.get("/data-dictionary")

    assert response.status_code == 200
    assert "Справочник пользователя" in response.text
    assert "Тёмный объект" in response.text
    assert "Golden record" in response.text
    assert "физическое уничтожение" in response.text
    assert 'action="/data-dictionary"' not in response.text
    assert client.post("/data-dictionary").status_code == 405


def test_data_dictionary_requires_authentication(client: TestClient) -> None:
    response = client.get("/data-dictionary", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
