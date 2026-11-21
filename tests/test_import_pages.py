import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject
from app.models.import_job import ImportJob, ImportJobStatus
from app.models.user import UserRole
from app.services.imports.arxiv_service import ARXIV_API_URL
from app.services.imports.client import get_external_http_client
from tests.helpers import catalog_references, create_user, get_csrf_token, login
from tests.import_doubles import FakeExternalClient, arxiv_entry, arxiv_feed


def import_form(csrf_token: str = "") -> dict[str, str | int]:
    return {
        "csrf_token": csrf_token,
        "query": "2401.01234v1",
        "category": "",
        "limit": 1,
        "max_files": 1,
    }


def fake_arxiv(title: str = "Работа") -> FakeExternalClient:
    fake = FakeExternalClient()
    fake.text_responses[ARXIV_API_URL] = arxiv_feed(
        arxiv_entry("2401.01234v1", title=title)
    )
    return fake


@pytest.mark.parametrize(
    ("username", "role"),
    [
        ("owner", UserRole.OWNER),
        ("steward", UserRole.STEWARD),
        ("admin", UserRole.ADMIN),
    ],
)
def test_allowed_roles_start_import_and_view_real_job(
    application: FastAPI,
    client: TestClient,
    session_factory: sessionmaker[Session],
    username: str,
    role: UserRole,
) -> None:
    create_user(session_factory, username=username, role=role)
    catalog_references(session_factory)
    application.dependency_overrides[get_external_http_client] = fake_arxiv
    login(client, username)

    response = client.post(
        "/imports/arxiv",
        data=import_form(get_csrf_token(client, "/imports")),
        follow_redirects=False,
    )

    assert response.status_code == 303
    with session_factory() as session:
        job = session.scalar(select(ImportJob))
        assert job is not None
        assert job.status == ImportJobStatus.COMPLETED
        assert job.success_count == 1
        actions = session.scalars(select(AuditLog.action)).all()
        assert "import.started" in actions
        assert "import.completed" in actions
        assert "object.created" in actions
    details = client.get(response.headers["location"])
    assert details.status_code == 200
    assert "Завершено" in details.text
    assert "Работа" in client.get("/objects").text


def test_auditor_has_no_import_forms_and_cannot_start_job(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")

    page = client.get("/imports")
    response = client.post(
        "/imports/arxiv",
        data=import_form(get_csrf_token(client, "/imports")),
    )

    assert page.status_code == 200
    assert "Запустить импорт" not in page.text
    assert response.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(func.count(ImportJob.id))) == 0


def test_import_requires_csrf_and_download_confirmation(
    application: FastAPI,
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    application.dependency_overrides[get_external_http_client] = fake_arxiv
    login(client, "owner")

    without_csrf = client.post("/imports/arxiv", data=import_form())
    without_confirmation = client.post(
        "/imports/arxiv",
        data={
            **import_form(get_csrf_token(client, "/imports")),
            "download_pdf": "true",
        },
    )

    assert without_csrf.status_code == 403
    assert without_confirmation.status_code == 400
    assert "Подтвердите загрузку" in without_confirmation.text
    with session_factory() as session:
        assert session.scalar(select(func.count(ImportJob.id))) == 0


def test_imported_title_is_escaped_and_metadata_only_card_has_no_download(
    application: FastAPI,
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    application.dependency_overrides[get_external_http_client] = lambda: fake_arxiv(
        "&lt;script&gt;alert('x')&lt;/script&gt;"
    )
    login(client, "owner")
    response = client.post(
        "/imports/arxiv",
        data=import_form(get_csrf_token(client, "/imports")),
        follow_redirects=False,
    )
    assert response.status_code == 303

    with session_factory() as session:
        data_object = session.scalar(select(DataObject))
        assert data_object is not None
    card = client.get(f"/objects/{data_object.id}")

    assert "<script>alert('x')</script>" not in card.text
    assert "&lt;script&gt;" in card.text
    assert "Файл не загружался" in card.text
    assert f'href="/objects/{data_object.id}/download"' not in card.text
    assert client.get(f"/objects/{data_object.id}/download").status_code == 404
