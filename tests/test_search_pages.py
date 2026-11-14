import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject
from app.models.import_job import ImportJobStatus
from app.models.user import UserRole
from app.services.search import ReindexResult, SearchServiceError
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.import_doubles import FakeExternalClient, arxiv_entry, arxiv_feed
from tests.test_catalog import create_object_response


class FailingIndexService(FakeSearchService):
    def index_object(self, *args: object, **kwargs: object) -> None:
        raise SearchServiceError("Тестовый сбой индексации")

    def index_objects(self, *args: object, **kwargs: object) -> int:
        raise SearchServiceError("Тестовый сбой массовой индексации")


def test_auditor_can_search_but_cannot_reindex(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")

    assert client.get("/objects?q=наука").status_code == 200
    assert client.get("/admin/search").status_code == 403
    response = client.post(
        "/admin/search/reindex",
        data={"confirm": "true", "csrf_token": get_csrf_token(client, "/account")},
    )
    assert response.status_code == 403


def test_reindex_requires_csrf_confirmation_and_records_audit(
    client: TestClient,
    session_factory: sessionmaker[Session],
    search_service: FakeSearchService,
    monkeypatch,
) -> None:
    create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")
    monkeypatch.setattr(
        search_service,
        "reindex_all",
        lambda session: ReindexResult(2, 0.125, "data_objects_v1_test"),
    )

    without_csrf = client.post("/admin/search/reindex", data={"confirm": "true"})
    csrf_token = get_csrf_token(client, "/admin/search")
    without_confirmation = client.post(
        "/admin/search/reindex", data={"csrf_token": csrf_token}
    )
    completed = client.post(
        "/admin/search/reindex",
        data={"csrf_token": csrf_token, "confirm": "true"},
    )

    assert without_csrf.status_code == 403
    assert without_confirmation.status_code == 400
    assert completed.status_code == 200
    assert "Проиндексировано объектов" in completed.text
    assert "2" in completed.text
    with session_factory() as session:
        actions = session.scalars(
            select(AuditLog.action).where(AuditLog.entity_type == "search_index")
        ).all()
        assert actions == ["search.reindex_started", "search.reindex_finished"]


def test_failed_reindex_preserves_service_error_and_audit(
    client: TestClient,
    session_factory: sessionmaker[Session],
    search_service: FakeSearchService,
    monkeypatch,
) -> None:
    create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")

    def fail_reindex(session: Session) -> None:
        raise SearchServiceError("Тестовый сбой")

    monkeypatch.setattr(search_service, "reindex_all", fail_reindex)
    response = client.post(
        "/admin/search/reindex",
        data={
            "csrf_token": get_csrf_token(client, "/admin/search"),
            "confirm": "true",
        },
    )

    assert response.status_code == 503
    assert "Прежний поисковый alias сохранён" in response.text
    with session_factory() as session:
        result = session.scalar(
            select(AuditLog).where(AuditLog.action == "search.reindex_finished")
        )
        assert result.details["status"] == "failed"


def test_unavailable_search_and_invalid_parameters_have_controlled_ui(
    client: TestClient,
    session_factory: sessionmaker[Session],
    search_service: FakeSearchService,
    monkeypatch,
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    invalid = client.get("/objects?page=101")
    monkeypatch.setattr(
        search_service,
        "search",
        lambda *args, **kwargs: (_ for _ in ()).throw(SearchServiceError()),
    )
    unavailable = client.get("/objects")

    assert invalid.status_code == 400
    assert unavailable.status_code == 503
    assert "Поиск временно недоступен" in unavailable.text
    assert "Traceback" not in unavailable.text


def test_search_query_and_results_escape_html(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_catalog_object(
        session_factory, file_storage, owner, title="<script>alert('title')</script>"
    )
    login(client, "owner")

    response = client.get("/objects", params={"q": "<script>alert('query')</script>"})

    assert response.status_code == 200
    assert "<script>alert('title')</script>" not in response.text
    assert "<script>alert('query')</script>" not in response.text
    assert "&lt;script&gt;" in response.text


def test_index_failure_does_not_rollback_postgresql_or_file(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    monkeypatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    def fail_index(*args: object, **kwargs: object) -> None:
        raise SearchServiceError("Тестовый сбой")

    monkeypatch.setattr(search_service, "index_object", fail_index)
    response = create_object_response(client, session_factory, owner)

    assert response.status_code == 303
    object_id = uuid.UUID(response.headers["location"].rsplit("/", 1)[-1])
    with session_factory() as session:
        data_object = session.get(DataObject, object_id)
        assert data_object is not None
        assert (file_storage.root / data_object.stored_path).exists()


def test_bulk_index_failure_is_visible_without_losing_import(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    from app.services.imports.arxiv_service import run_arxiv_import

    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    external = FakeExternalClient()
    external.text_responses["https://export.arxiv.org/api/query"] = arxiv_feed(
        arxiv_entry("2401.00001v1")
    )

    with session_factory() as session:
        job = run_arxiv_import(
            session,
            file_storage,
            external,
            FailingIndexService(),
            actor=owner,
            query="2401.00001v1",
            limit=1,
        )
        assert job.status == ImportJobStatus.COMPLETED_WITH_ERRORS
        assert job.error_details[-1]["record"] == "search"
        assert session.scalar(select(func.count(DataObject.id))) == 1
