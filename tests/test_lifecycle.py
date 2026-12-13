from datetime import UTC, date, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus
from app.models.user import UserRole
from app.services.catalog import change_object_status
from app.services.lifecycle import (
    DARK_DAYS,
    is_dark_object,
    lifecycle_page,
    update_retention,
)
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)

NOW = datetime(2026, 7, 15, 12, 0, tzinfo=UTC)


def set_object_dates(
    factory: sessionmaker[Session],
    object_id,
    *,
    created_at: datetime,
    last_access_at: datetime | None = None,
) -> None:
    with factory() as session:
        with session.begin():
            data_object = session.get(DataObject, object_id)
            data_object.created_at = created_at
            data_object.last_access_at = last_access_at


def test_dark_data_uses_access_fallback_and_strict_180_day_boundary(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    old = create_catalog_object(session_factory, file_storage, owner, title="Старый")
    boundary = create_catalog_object(
        session_factory, file_storage, owner, title="Граница"
    )
    accessed = create_catalog_object(
        session_factory, file_storage, owner, title="Обращение"
    )
    archived = create_catalog_object(
        session_factory, file_storage, owner, title="Архивный"
    )
    set_object_dates(
        session_factory, old.id, created_at=NOW - timedelta(days=DARK_DAYS + 1)
    )
    set_object_dates(
        session_factory, boundary.id, created_at=NOW - timedelta(days=DARK_DAYS)
    )
    set_object_dates(
        session_factory,
        accessed.id,
        created_at=NOW - timedelta(days=400),
        last_access_at=NOW - timedelta(days=DARK_DAYS),
    )
    set_object_dates(
        session_factory, archived.id, created_at=NOW - timedelta(days=400)
    )
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    with session_factory() as session:
        with session.begin():
            change_object_status(
                session,
                data_object=session.get(DataObject, archived.id),
                actor=steward,
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
        objects = {
            item.id: item
            for item in session.scalars(select(DataObject)).all()
        }
        assert is_dark_object(objects[old.id], now=NOW)
        assert not is_dark_object(objects[boundary.id], now=NOW)
        assert not is_dark_object(objects[accessed.id], now=NOW)
        assert not is_dark_object(objects[archived.id], now=NOW)
        result = lifecycle_page(session, tab="dark", page=1, now=NOW)
        assert [item.id for item in result.objects] == [old.id]

    login(client, "owner")
    response = client.get("/lifecycle?tab=dark")
    assert response.status_code == 200
    assert "Старый" in response.text
    assert "более 180 дней" in response.text


def test_expired_retention_is_listed_until_scheduler_archives_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, title="Истёкший срок"
    )
    path = file_storage.root / data_object.stored_path
    with session_factory() as session:
        with session.begin():
            update_retention(
                session,
                data_object=session.get(DataObject, data_object.id),
                actor=owner,
                retention_until="2025-01-01",
                ip_address=None,
            )
        result = lifecycle_page(session, tab="expired", page=1)
        stored = session.get(DataObject, data_object.id)
        assert [item.id for item in result.objects] == [data_object.id]
        assert stored.status == ObjectStatus.ACTIVE
        assert stored.archived_at is None
        assert stored.deleted_at is None
        assert path.exists()
    login(client, "owner")
    response = client.get("/lifecycle?tab=expired")
    assert response.status_code == 200
    assert "Истёкший срок" in response.text
    assert "Планировщик архивирует их автоматически" in response.text
    assert "Автоматическое удаление не выполняется" in response.text


def test_retention_permissions_csrf_audit_and_search_sync(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    own = create_catalog_object(session_factory, file_storage, owner)
    foreign = create_catalog_object(session_factory, file_storage, other)
    login(client, "owner")
    csrf_token = get_csrf_token(client, "/account")

    own_response = client.post(
        f"/objects/{own.id}/retention",
        data={"retention_until": "2030-01-02", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    foreign_response = client.post(
        f"/objects/{foreign.id}/retention",
        data={"retention_until": "2030-01-02", "csrf_token": csrf_token},
    )
    without_csrf = client.post(
        f"/objects/{own.id}/retention", data={"retention_until": "2031-01-01"}
    )

    assert own_response.status_code == 303
    assert foreign_response.status_code == 403
    assert without_csrf.status_code == 403
    assert search_service.indexed_ids[-1] == own.id
    with session_factory() as session:
        assert session.get(DataObject, own.id).retention_until == date(2030, 1, 2)
        assert session.get(DataObject, foreign.id).retention_until is None
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.retention_updated",
                AuditLog.entity_id == str(own.id),
            )
        ) is not None

    client.cookies.clear()
    login(client, "steward")
    steward_response = client.post(
        f"/objects/{foreign.id}/retention",
        data={
            "retention_until": "2031-02-03",
            "csrf_token": get_csrf_token(client, "/account"),
        },
        follow_redirects=False,
    )
    assert steward_response.status_code == 303
    client.cookies.clear()
    login(client, "auditor")
    auditor_response = client.post(
        f"/objects/{own.id}/retention",
        data={
            "retention_until": "2032-01-01",
            "csrf_token": get_csrf_token(client, "/account"),
        },
    )
    assert auditor_response.status_code == 403
    assert client.get("/lifecycle").status_code == 200


def test_category_retention_days_set_default_on_creation(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    references = catalog_references(session_factory)
    with session_factory() as session:
        with session.begin():
            category = session.get(Category, references["category_id"])
            category.retention_days = 30
    data_object = create_catalog_object(session_factory, file_storage, owner)
    assert data_object.retention_until == date.today() + timedelta(days=30)
