from collections.abc import Iterator

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database import get_db
from app.elasticsearch_client import get_elasticsearch


class AvailableSession:
    def execute(self, statement: object) -> None:
        return None

    def scalar(self, statement: object) -> None:
        return None


class UnavailableSession:
    def execute(self, statement: object) -> None:
        raise ConnectionError("internal database detail")


class FakeElasticsearch:
    def __init__(self, is_available: bool) -> None:
        self.is_available = is_available

    def ping(self) -> bool:
        return self.is_available


def test_liveness(client: TestClient) -> None:
    response = client.get("/health/live")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readiness_when_both_dependencies_are_available(
    application: FastAPI, client: TestClient
) -> None:
    def override_db() -> Iterator[AvailableSession]:
        yield AvailableSession()

    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_elasticsearch] = lambda: FakeElasticsearch(
        True
    )

    response = client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"postgresql": "ok", "elasticsearch": "ok"},
    }


@pytest.mark.parametrize(
    ("postgresql_available", "elasticsearch_available"),
    [(False, True), (True, False)],
)
def test_readiness_when_a_dependency_is_unavailable(
    application: FastAPI,
    client: TestClient,
    postgresql_available: bool,
    elasticsearch_available: bool,
) -> None:
    def override_db() -> Iterator[AvailableSession | UnavailableSession]:
        session_class = AvailableSession if postgresql_available else UnavailableSession
        yield session_class()

    application.dependency_overrides[get_db] = override_db
    application.dependency_overrides[get_elasticsearch] = lambda: FakeElasticsearch(
        elasticsearch_available
    )

    response = client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {
            "postgresql": "ok" if postgresql_available else "unavailable",
            "elasticsearch": "ok" if elasticsearch_available else "unavailable",
        },
    }
    assert "internal database detail" not in response.text
