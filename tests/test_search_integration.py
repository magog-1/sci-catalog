import os
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.elasticsearch_client import get_elasticsearch
from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, ObjectType, SourceType
from app.models.department import Department
from app.models.user import User, UserRole
from app.services.catalog import get_object
from app.services.retention import RetentionArchiveRunner
from app.services.search import (
    SearchParams,
    SearchService,
    get_search_service,
    parse_search_params,
    sync_objects_after_commit,
)
from app.services.search import service as search_service_module
from app.services.storage import FileStorage
from scripts.seed_catalog import seed_catalog
from tests.helpers import (
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.import_doubles import FakeExternalClient, arxiv_entry, arxiv_feed
from tests.test_catalog import create_object_response, object_form

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("ELASTICSEARCH_INTEGRATION_TESTS") != "1",
        reason="Требуется подготовленный Elasticsearch",
    ),
]


@pytest.fixture
def search_backend(
    client: TestClient,
    application: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
):
    alias = f"test_data_objects_{uuid.uuid4().hex}"
    monkeypatch.setattr(search_service_module, "INDEX_ALIAS", alias)
    monkeypatch.setattr(search_service_module, "INITIAL_INDEX", f"{alias}_v1")
    service = SearchService(get_elasticsearch())
    application.dependency_overrides[get_search_service] = lambda: service
    yield service
    if not service.client.indices.exists_alias(name=alias):
        return
    indices = service.client.indices.get_alias(name=alias)
    for index_name in indices:
        service.client.indices.delete(index=index_name)


def make_object(
    session: Session,
    owner: User,
    *,
    title: str,
    external_id: str,
    authors: list[str] | None = None,
    doi: str = "",
    source_type: SourceType = SourceType.ARXIV,
    object_type: ObjectType = ObjectType.PREPRINT,
    status: ObjectStatus = ObjectStatus.ACTIVE,
    publication_date: date = date(2024, 1, 15),
    created_at: datetime = datetime(2024, 1, 1, tzinfo=UTC),
    updated_at: datetime = datetime(2024, 1, 2, tzinfo=UTC),
    last_access_at: datetime | None = None,
    retention_until: date | None = None,
    is_current: bool = True,
    size_bytes: int = 100,
    department_id: uuid.UUID | None = None,
    category_id: uuid.UUID | None = None,
) -> DataObject:
    seed_catalog(session)
    department = session.scalars(select(Department).order_by(Department.name)).first()
    category = session.scalars(select(Category).order_by(Category.name)).first()
    assert department is not None and category is not None
    data_object = DataObject(
        id=uuid.uuid4(),
        title=title,
        description="Описание научной работы",
        authors=authors or ["Иванов И. И."],
        tags=["наука", "данные"],
        doi=doi or None,
        normalized_doi=(doi.removeprefix("https://doi.org/").lower() if doi else None),
        external_id=external_id,
        source_type=source_type,
        source_url=f"https://arxiv.org/abs/{external_id}",
        object_type=object_type,
        department_id=department_id or department.id,
        category_id=category_id or category.id,
        owner_id=owner.id,
        status=status,
        publication_date=publication_date,
        created_at=created_at,
        updated_at=updated_at,
        last_access_at=last_access_at,
        retention_until=retention_until,
        version_group_id=uuid.uuid4(),
        version_number=1,
        is_current=is_current,
        size_bytes=size_bytes,
        source_metadata={"arxiv_id": external_id.split("v")[0]},
    )
    session.add(data_object)
    session.commit()
    return get_object(session, data_object.id)


def find(
    service: SearchService,
    session: Session,
    now: datetime | None = None,
    **values: Any,
) -> list[DataObject]:
    params = parse_search_params(
        {key: str(value) for key, value in values.items() if value is not None}
    )
    return service.search(session, params, now=now).objects


def test_http_create_is_searchable_after_refresh(
    client: TestClient,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = create_object_response(
        client, session_factory, owner, title="Новый поисковый объект"
    )

    assert response.status_code == 303
    with session_factory() as session:
        assert find(search_backend, session, q="поисковый")


def test_http_edit_updates_document(
    client: TestClient,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        data_object = make_object(
            session, owner, title="Старое имя", external_id="2401.1v1"
        )
        search_backend.index_object(data_object)
    login(client, "owner")
    form = object_form(owner, catalog_references(session_factory), title="Новое имя")

    response = client.post(
        f"/objects/{data_object.id}/edit",
        data={**form, "csrf_token": get_csrf_token(client, "/objects")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with session_factory() as session:
        assert [item.id for item in find(search_backend, session, q="Новое")] == [
            data_object.id
        ]
        assert not find(search_backend, session, q="Старое")


def test_archive_changes_indexed_status(
    client: TestClient,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    with session_factory() as session:
        data_object = make_object(session, admin, title="Архив", external_id="2401.2v1")
        search_backend.index_object(data_object)
    login(client, "admin")

    response = client.post(
        f"/objects/{data_object.id}/archive",
        data={"csrf_token": get_csrf_token(client, "/objects")},
        follow_redirects=False,
    )

    assert response.status_code == 303
    with session_factory() as session:
        assert not find(search_backend, session, q="Архив")
        assert find(
            search_backend, session, q="Архив", object_status="archived"
        )


def test_real_retention_archive_updates_postgres_file_and_elasticsearch(
    client: TestClient,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Реальное retention-архивирование",
        content=b"retention integration content",
    )
    with session_factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            stored.retention_until = date(2025, 1, 1)
        search_backend.index_object(session.get(DataObject, data_object.id))
        assert find(search_backend, session, q="retention-архивирование")

    result = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_backend
    ).run(now=datetime(2025, 1, 2, tzinfo=UTC))

    assert result.archived_count == 1
    assert result.errors == ()
    assert file_storage.load(
        data_object.stored_path, data_object.encryption_nonce
    ) == b"retention integration content"
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ARCHIVED
        assert not find(search_backend, session, q="retention-архивирование")
        assert find(
            search_backend,
            session,
            q="retention-архивирование",
            object_status="archived",
        )


def test_imported_batch_is_bulk_indexed(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    external = FakeExternalClient()
    external.text_responses["https://export.arxiv.org/api/query"] = arxiv_feed(
        arxiv_entry("2401.00001v1", title="Первая импортированная"),
        arxiv_entry("2401.00002v1", title="Вторая импортированная"),
    )
    from app.services.imports.arxiv_service import run_arxiv_import

    with session_factory() as session:
        job = run_arxiv_import(
            session,
            file_storage,
            external,
            search_backend,
            actor=owner,
            query="2401.00001v1",
            limit=2,
        )
        assert job.success_count == 2
        assert find(search_backend, session, q="импортированная")
        assert find(search_backend, session, q="2401.00002v1")


def test_search_by_title_author_doi_and_arxiv_id(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        data_object = make_object(
            session,
            owner,
            title="Квантовый каталог",
            external_id="1706.03762v7",
            authors=["Петрова Анна"],
            doi="https://doi.org/10.1000/Search",
        )
        search_backend.index_object(data_object)
        for query in ("Квантовый", "Петрова", "10.1000/search", "1706.03762v7"):
            assert [item.id for item in find(search_backend, session, q=query)] == [
                data_object.id
            ]


def test_each_filter_and_combination(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    with session_factory() as session:
        expected = make_object(
            session,
            owner,
            title="Подходит",
            external_id="2401.3v1",
            publication_date=date(2024, 5, 1),
        )
        departments = list(
            session.scalars(select(Department).order_by(Department.name))
        )
        categories = list(
            session.scalars(select(Category).order_by(Category.name))
        )
        other_object = make_object(
            session,
            other,
            title="Не подходит",
            external_id="2401.4v1",
            source_type=SourceType.OPENALEX,
            object_type=ObjectType.ARTICLE,
            status=ObjectStatus.ARCHIVED,
            publication_date=date(2023, 5, 1),
            is_current=False,
            department_id=departments[1].id,
            category_id=categories[1].id,
        )
        search_backend.index_objects([expected, other_object])
        department_id = str(expected.department_id)
        category_id = str(expected.category_id)
        checks = (
            {"department_id": department_id},
            {"category_id": category_id},
            {"object_type": "preprint"},
            {"owner_id": str(owner.id)},
            {"source_type": "arxiv"},
            {"object_status": "active"},
            {"publication_year": 2024},
            {"is_current": "true"},
        )
        for filters in checks:
            assert [item.id for item in find(search_backend, session, **filters)] == [
                expected.id
            ]
        combined = find(
            search_backend,
            session,
            q="Подходит",
            department_id=department_id,
            category_id=category_id,
            object_type="preprint",
            owner_id=str(owner.id),
            source_type="arxiv",
            publication_year=2024,
            is_current="true",
        )
        assert [item.id for item in combined] == [expected.id]


def test_sorting_pagination_and_aggregations(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        objects = [
            make_object(
                session,
                owner,
                title=title,
                external_id=f"2401.{index}v1",
                size_bytes=size,
                publication_date=date(2020 + index, 1, 1),
                updated_at=datetime(2024, 1, index + 1, tzinfo=UTC),
            )
            for index, (title, size) in enumerate(
                (("Альфа", 300), ("Бета", 100), ("Гамма", 200)), start=1
            )
        ]
        search_backend.index_objects(objects)
        by_title = find(search_backend, session, sort="title", direction="asc")
        assert [item.title for item in by_title] == ["Альфа", "Бета", "Гамма"]
        by_size = find(search_backend, session, sort="size_bytes", direction="desc")
        assert [item.size_bytes for item in by_size] == [300, 200, 100]
        first = search_backend.search(
            session, SearchParams(sort="title", direction="asc", page_size=2)
        )
        second = search_backend.search(
            session,
            SearchParams(sort="title", direction="asc", page=2, page_size=2),
        )
        assert first.total == 3
        assert [item.title for item in first.objects] == ["Альфа", "Бета"]
        assert [item.title for item in second.objects] == ["Гамма"]
        assert first.aggregations["object_types"] == [
            {"key": "preprint", "count": 3}
        ]
        assert first.aggregations["sources"] == [{"key": "arxiv", "count": 3}]
        assert sum(
            bucket["count"] for bucket in first.aggregations["publication_years"]
        ) == 3


def test_dark_and_retention_filters_use_query_dates(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    now = datetime(2025, 7, 15, tzinfo=UTC)
    with session_factory() as session:
        dark = make_object(
            session,
            owner,
            title="Тёмный",
            external_id="2401.10v1",
            created_at=now - timedelta(days=181),
            retention_until=date(2025, 7, 14),
        )
        recent = make_object(
            session,
            owner,
            title="Недавний",
            external_id="2401.11v1",
            created_at=now - timedelta(days=300),
            last_access_at=now - timedelta(days=2),
            retention_until=date(2025, 7, 16),
        )
        search_backend.index_objects([dark, recent])
        dark_objects = find(search_backend, session, now=now, dark="true")
        assert [item.id for item in dark_objects] == [dark.id]
        expired_objects = find(
            search_backend, session, now=now, retention="expired"
        )
        assert [item.id for item in expired_objects] == [dark.id]


def test_reindex_restores_document_and_repeat_has_no_duplicates(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        data_object = make_object(
            session, owner, title="Восстановленный", external_id="2401.12v1"
        )
        search_backend.index_object(data_object)
        search_backend.delete_object(data_object)
        assert not find(search_backend, session, q="Восстановленный")

        first = search_backend.reindex_all(session)
        second = search_backend.reindex_all(session)

        assert first.object_count == second.object_count == 1
        result = search_backend.search(session, SearchParams(query="Восстановленный"))
        assert result.total == 1
        assert [item.id for item in result.objects] == [data_object.id]


def test_access_update_does_not_rebuild_index(
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        data_object = make_object(
            session, owner, title="Обращение", external_id="2401.13v1"
        )
        search_backend.index_object(data_object)
        alias = search_service_module.INDEX_ALIAS
        old_indices = set(search_backend.client.indices.get_alias(name=alias))
        accessed_at = datetime(2025, 7, 15, tzinfo=UTC)
        data_object.last_access_at = accessed_at
        session.commit()
        assert sync_objects_after_commit(session, search_backend, [data_object.id])
        document = search_backend.client.get(index=alias, id=str(data_object.id))
        assert document["_source"]["last_access_at"] is not None
        current_indices = set(search_backend.client.indices.get_alias(name=alias))
        assert current_indices == old_indices


def test_http_deletion_removes_document_and_reindex_excludes_tombstone(
    client: TestClient,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    with session_factory() as session:
        data_object = make_object(
            session,
            admin,
            title="Удаляемый поисковый объект",
            external_id="2401.14v1",
        )
        search_backend.index_object(data_object)
        assert find(search_backend, session, q="Удаляемый")
    login(client, "admin")

    response = client.post(
        f"/objects/{data_object.id}/delete",
        data={
            "confirmation_title": data_object.title,
            "csrf_token": get_csrf_token(client, "/account"),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    with session_factory() as session:
        assert not find(search_backend, session, q="Удаляемый")
        assert not find(
            search_backend, session, q="Удаляемый", object_status="all"
        )
        result = search_backend.reindex_all(session)
        assert result.object_count == 0
        assert not find(
            search_backend, session, q="Удаляемый", object_status="all"
        )


def test_real_incremental_restore_via_ui_rebuilds_search_and_files(
    client: TestClient,
    application: FastAPI,
    search_backend: SearchService,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    tmp_path: Path,
) -> None:
    from app.config import DatabaseSettings
    from app.models.backup import BackupType
    from app.services.backups import (
        BackupService,
        RestoreService,
        get_restore_service,
    )
    from app.services.backups.archive import snapshot_files
    from app.services.deletion import delete_object
    from tests.helpers import create_catalog_object
    from tests.test_restore import create_backup

    database = DatabaseSettings()
    backup_service = BackupService(
        backup_root=tmp_path.parent / f"{tmp_path.name}-restore-backups",
        storage_root=file_storage.root,
        database=database,
        pg_dump_timeout_seconds=30,
    )
    restore_service = RestoreService(
        backup_service=backup_service,
        file_storage=file_storage,
        search_service=search_backend,
        session_factory=session_factory,
        pg_restore_timeout_seconds=30,
    )
    application.dependency_overrides[get_restore_service] = lambda: restore_service
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    first = create_catalog_object(
        session_factory, file_storage, admin, title="State A", content=b"plain A"
    )
    create_backup(session_factory, backup_service, admin)
    with session_factory() as session:
        attached_first = session.get(DataObject, first.id)
        attached_first.title = "State B"
        session.commit()
    second = create_catalog_object(
        session_factory, file_storage, admin, title="Second object", content=b"plain B"
    )
    incremental = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    with session_factory() as session:
        attached_second = session.get(DataObject, second.id)
        attached_admin = session.get(User, admin.id)
        delete_object(
            session,
            file_storage,
            data_object=attached_second,
            actor=attached_admin,
            confirmation_title=attached_second.title,
            ip_address=None,
        )
    create_backup(session_factory, backup_service, admin, BackupType.INCREMENTAL)
    marker = create_catalog_object(
        session_factory, file_storage, admin, title="Post-target marker"
    )
    with session_factory() as session:
        search_backend.reindex_all(session)
        assert find(search_backend, session, q="Post-target marker")

    login(client, "admin")
    response = client.post(
        f"/admin/backups/{incremental.id}/restore",
        data={
            "confirmation": str(incremental.id),
            "csrf_token": get_csrf_token(
                client, f"/admin/backups/{incremental.id}/restore"
            ),
        },
    )

    assert response.status_code == 200
    assert "PostgreSQL" in response.text
    with session_factory() as session:
        assert session.get(DataObject, marker.id) is None
        assert session.get(DataObject, first.id).title == "State B"
        assert session.get(DataObject, second.id).status == ObjectStatus.ACTIVE
        assert not find(search_backend, session, q="Post-target marker")
        assert [item.id for item in find(search_backend, session, q="State B")] == [
            first.id
        ]
        second_results = find(search_backend, session, q="Second object")
        assert [item.id for item in second_results] == [second.id]
        search_backend.verify_index_matches_database(session)
    assert len(snapshot_files(file_storage.root)) == 2
    assert not (file_storage.root / marker.stored_path).exists()

    login(client, "admin")
    first_download = client.get(f"/objects/{first.id}/download")
    second_download = client.get(f"/objects/{second.id}/download")
    assert first_download.status_code == 200
    assert first_download.content == b"plain A"
    assert second_download.status_code == 200
    assert second_download.content == b"plain B"
