import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject
from app.models.lineage import LineageEvent, LineageEventType
from app.models.user import UserRole
from app.services.catalog import CatalogServiceError
from app.services.storage import FileStorage
from app.services.versions import ensure_no_derivation_cycle
from tests.helpers import (
    FakeSearchService,
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.test_catalog import object_form


def upload_version(
    client: TestClient,
    object_id: uuid.UUID,
    *,
    content: bytes,
    description: str = "Новое описание",
):
    path = f"/objects/{object_id}/versions/new"
    return client.post(
        path,
        data={"description": description, "csrf_token": get_csrf_token(client, path)},
        files={"file": ("version.txt", content, "text/plain")},
        follow_redirects=False,
    )


def test_manual_versions_keep_files_and_advance_numbers(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    original = create_catalog_object(
        session_factory, file_storage, owner, content=b"version one"
    )
    original_path = original.stored_path
    login(client, "owner")

    second_response = upload_version(client, original.id, content=b"version two")
    third_response = upload_version(client, original.id, content=b"version three")

    assert second_response.status_code == 303
    assert third_response.status_code == 303
    second_id = uuid.UUID(second_response.headers["location"].rsplit("/", 1)[-1])
    third_id = uuid.UUID(third_response.headers["location"].rsplit("/", 1)[-1])
    with session_factory() as session:
        versions = list(
            session.scalars(
                select(DataObject)
                .where(DataObject.version_group_id == original.version_group_id)
                .order_by(DataObject.version_number)
            ).all()
        )
        assert [item.version_number for item in versions] == [1, 2, 3]
        assert [item.is_current for item in versions] == [False, False, True]
        assert versions[0].stored_path == original_path
        assert len({item.stored_path for item in versions}) == 3
        assert versions[1].description == "Новое описание"
        assert versions[1].title == original.title
        events = session.scalars(
            select(LineageEvent).where(
                LineageEvent.event_type == LineageEventType.VERSIONED
            )
        ).all()
        assert len(events) == 2
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.version_created"
            )
        ) == 2
    assert (file_storage.root / original_path).exists()
    assert set(search_service.indexed_ids[-3:]) == {
        original.id,
        second_id,
        third_id,
    }
    assert client.get(f"/objects/{original.id}/download").content == b"version one"
    assert client.get(f"/objects/{second_id}/download").content == b"version two"
    assert client.get(f"/objects/{third_id}/download").content == b"version three"


def test_version_permissions_csrf_and_archived_state(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    foreign = create_catalog_object(session_factory, file_storage, other)
    own = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")

    foreign_get = client.get(f"/objects/{foreign.id}/versions/new")
    foreign_post = client.post(
        f"/objects/{foreign.id}/versions/new",
        data={
            "description": "",
            "csrf_token": get_csrf_token(client, f"/objects/{own.id}/versions/new"),
        },
        files={"file": ("v2.txt", b"foreign", "text/plain")},
    )
    without_csrf = client.post(
        f"/objects/{own.id}/versions/new",
        data={"description": ""},
        files={"file": ("v2.txt", b"without csrf", "text/plain")},
    )

    assert foreign_get.status_code == 403
    assert foreign_post.status_code == 403
    assert without_csrf.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 2
    client.cookies.clear()
    login(client, "auditor")
    assert client.get(f"/objects/{own.id}/versions/new").status_code == 403
    assert client.get(f"/objects/{own.id}/derive").status_code == 403


def test_derived_object_has_own_version_group_and_lineage(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    source = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")
    path = f"/objects/{source.id}/derive"
    form = object_form(
        owner,
        catalog_references(session_factory),
        title="Производный набор",
    )

    response = client.post(
        path,
        data={**form, "csrf_token": get_csrf_token(client, path)},
        files={"file": ("derived.txt", b"derived content", "text/plain")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    derived_id = uuid.UUID(response.headers["location"].rsplit("/", 1)[-1])
    with session_factory() as session:
        derived = session.get(DataObject, derived_id)
        assert derived.derived_from_id == source.id
        assert derived.version_group_id != source.version_group_id
        assert derived.version_number == 1
        assert derived.is_current is True
        assert derived.is_redundant is False
        event = session.scalar(
            select(LineageEvent).where(
                LineageEvent.target_object_id == derived_id,
                LineageEvent.event_type == LineageEventType.DERIVED,
            )
        )
        assert event is not None
        assert event.source_object_id == source.id
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.derived_created",
                AuditLog.entity_id == str(derived_id),
            )
        ) is not None
    source_page = client.get(f"/objects/{source.id}")
    derived_page = client.get(f"/objects/{derived_id}")
    assert "Производный набор" in source_page.text
    assert source.title in derived_page.text
    assert "Создан производный объект" in derived_page.text


def test_derivation_cycle_is_rejected(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = create_catalog_object(session_factory, file_storage, owner, title="Первый")
    second = create_catalog_object(session_factory, file_storage, owner, title="Второй")
    with session_factory() as session:
        second_in_db = session.get(DataObject, second.id)
        second_in_db.derived_from_id = first.id
        session.flush()
        with pytest.raises(CatalogServiceError, match="цикл"):
            ensure_no_derivation_cycle(
                session, source_object_id=second.id, target_object_id=first.id
            )
