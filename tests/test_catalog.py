import hashlib
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.access_event import AccessEvent, AccessEventType
from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.services.catalog import change_object_status
from app.services.metrics import create_metric_snapshots
from app.services.storage import FileStorage
from tests.helpers import (
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)


def object_form(
    owner: User,
    references: dict[str, str],
    *,
    title: str = "Новый научный объект",
) -> dict[str, str]:
    return {
        "title": title,
        "description": "Описание",
        "object_type": "report",
        **references,
        "owner_id": str(owner.id),
        "doi": "https://doi.org/10.1000/Test",
        "source_url": "https://example.org/source",
        "publication_date": "2025-01-15",
        "language": "ru",
        "authors": "Иванов И. И., Петрова А. С.",
        "tags": "наука, тест",
    }


def create_object_response(
    client: TestClient,
    factory: sessionmaker[Session],
    owner: User,
    *,
    title: str = "Новый научный объект",
    content: bytes = b"Scientific test content",
    filename: str = "report.txt",
    csrf_token: str | None = None,
    submission_token: str | None = None,
):
    if csrf_token is None or submission_token is None:
        csrf_token = get_csrf_token(client, "/objects/new")
        response = client.get("/objects/new")
        match = re.search(r'name="submission_token" value="([^"]+)"', response.text)
        assert match is not None
        submission_token = match.group(1)
    data = {
        **object_form(owner, catalog_references(factory), title=title),
        "csrf_token": csrf_token,
        "submission_token": submission_token,
    }
    return client.post(
        "/objects/new",
        data=data,
        files={"file": (filename, content, "text/plain")},
        follow_redirects=False,
    )


@pytest.mark.parametrize(
    ("username", "role"),
    [
        ("owner", UserRole.OWNER),
        ("steward", UserRole.STEWARD),
        ("admin", UserRole.ADMIN),
    ],
)
def test_allowed_roles_create_encrypted_objects(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    username: str,
    role: UserRole,
) -> None:
    actor = create_user(session_factory, username=username, role=role)
    login(client, username)

    response = create_object_response(client, session_factory, actor)

    assert response.status_code == 303
    object_id = uuid.UUID(response.headers["location"].rsplit("/", 1)[-1])
    with session_factory() as session:
        data_object = session.get(DataObject, object_id)
        assert data_object is not None
        assert data_object.owner_id == actor.id
        assert data_object.version_number == 1
        assert data_object.is_current is True
        assert data_object.version_group_id is not None
        assert data_object.size_bytes == len(b"Scientific test content")
        assert (
            data_object.sha256 == hashlib.sha256(b"Scientific test content").hexdigest()
        )
        encrypted = (file_storage.root / data_object.stored_path).read_bytes()
        assert b"Scientific test content" not in encrypted
        assert (
            session.scalar(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "object.created",
                    AuditLog.entity_id == str(object_id),
                )
            )
            == 1
        )


def test_auditor_cannot_create_object(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    auditor = create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")

    assert client.get("/objects/new").status_code == 403
    response = client.post(
        "/objects/new",
        data={
            **object_form(auditor, catalog_references(session_factory)),
            "csrf_token": get_csrf_token(client, "/account"),
            "submission_token": "test-submission",
        },
        files={"file": ("test.txt", b"content", "text/plain")},
    )

    assert response.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0


def test_owner_edits_only_own_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    own = create_catalog_object(
        session_factory, file_storage, owner, title="Свой объект"
    )
    foreign = create_catalog_object(
        session_factory, file_storage, other, title="Чужой объект"
    )
    login(client, "owner")

    forbidden = client.get(f"/objects/{foreign.id}/edit")
    form = object_form(owner, catalog_references(session_factory), title="Изменено")
    allowed = client.post(
        f"/objects/{own.id}/edit",
        data={**form, "csrf_token": get_csrf_token(client, f"/objects/{own.id}/edit")},
        follow_redirects=False,
    )

    assert forbidden.status_code == 403
    assert allowed.status_code == 303
    with session_factory() as session:
        assert session.get(DataObject, own.id).title == "Изменено"


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_steward_and_admin_edit_any_object_and_change_owner(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    new_owner = create_user(session_factory, username="new-owner", role=UserRole.OWNER)
    create_user(session_factory, username="actor", role=role)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "actor")

    form = object_form(
        new_owner, catalog_references(session_factory), title="Новое имя"
    )
    response = client.post(
        f"/objects/{data_object.id}/edit",
        data={
            **form,
            "csrf_token": get_csrf_token(client, f"/objects/{data_object.id}/edit"),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    with session_factory() as session:
        updated = session.get(DataObject, data_object.id)
        assert updated.owner_id == new_owner.id
        assert updated.title == "Новое имя"
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.updated",
                AuditLog.entity_id == str(data_object.id),
            )
        )
        assert audit is not None
        assert "owner_id" in audit.details["changed_fields"]


def test_owner_cannot_assign_another_owner(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")

    form = object_form(other, catalog_references(session_factory))
    response = client.post(
        f"/objects/{data_object.id}/edit",
        data={
            **form,
            "csrf_token": get_csrf_token(client, f"/objects/{data_object.id}/edit"),
        },
    )

    assert response.status_code == 400
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).owner_id == owner.id


def test_view_and_download_restore_content_and_record_access(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, content=b"Original bytes\n"
    )
    login(client, "auditor")

    view = client.get(f"/objects/{data_object.id}")
    download = client.get(f"/objects/{data_object.id}/download")

    assert view.status_code == 200
    assert download.status_code == 200
    assert download.content == b"Original bytes\n"
    assert download.headers["content-disposition"].startswith("attachment;")
    with session_factory() as session:
        events = session.scalars(
            select(AccessEvent).where(AccessEvent.object_id == data_object.id)
        ).all()
        assert {event.event_type for event in events} == {
            AccessEventType.VIEW,
            AccessEventType.DOWNLOAD,
        }
        assert session.get(DataObject, data_object.id).last_access_at is not None


def test_sensitive_storage_values_are_not_rendered_or_audited(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")

    response = client.get(f"/objects/{data_object.id}")

    assert data_object.stored_path not in response.text
    assert data_object.encryption_nonce.hex() not in response.text
    assert "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=" not in response.text
    with session_factory() as session:
        entries = session.scalars(select(AuditLog)).all()
        serialized = str([entry.details for entry in entries])
        assert data_object.stored_path not in serialized
        assert data_object.encryption_nonce.hex() not in serialized


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_archive_and_restore_keep_file(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="actor", role=role)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    path = file_storage.root / data_object.stored_path
    login(client, "actor")

    archive = client.post(
        f"/objects/{data_object.id}/archive",
        data={"csrf_token": get_csrf_token(client, f"/objects/{data_object.id}")},
        follow_redirects=False,
    )
    assert archive.status_code == 303
    assert path.exists()
    assert client.get("/objects?object_status=archived").status_code == 200
    restore = client.post(
        f"/objects/{data_object.id}/restore",
        data={"csrf_token": get_csrf_token(client, f"/objects/{data_object.id}")},
        follow_redirects=False,
    )

    assert restore.status_code == 303
    assert path.exists()
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
        actions = session.scalars(
            select(AuditLog.action).where(AuditLog.entity_id == str(data_object.id))
        ).all()
        assert "object.archived" in actions
        assert "object.restored" in actions


def test_owner_cannot_archive_through_direct_url(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")

    response = client.post(
        f"/objects/{data_object.id}/archive",
        data={"csrf_token": get_csrf_token(client, f"/objects/{data_object.id}")},
    )

    assert response.status_code == 403
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE


def test_html_in_title_is_escaped(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_catalog_object(
        session_factory, file_storage, owner, title="<script>alert('x')</script>"
    )
    login(client, "owner")

    response = client.get("/objects")

    assert "<script>alert('x')</script>" not in response.text
    assert "&lt;script&gt;" in response.text


def test_pagination_and_status_filter(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    for index in range(21):
        create_catalog_object(
            session_factory, file_storage, owner, title=f"Объект {index:02d}"
        )
    archived = create_catalog_object(
        session_factory, file_storage, owner, title="Архивный объект"
    )
    with session_factory() as session:
        with session.begin():
            change_object_status(
                session,
                data_object=session.get(DataObject, archived.id),
                actor=steward,
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
    login(client, "owner")

    first = client.get("/objects?page=1")
    second = client.get("/objects?page=2")
    archive = client.get("/objects?object_status=archived")

    assert "Страница 1 из 2" in first.text
    assert "Страница 2 из 2" in second.text
    assert "Архивный объект" not in first.text
    assert "Архивный объект" in archive.text
    assert "Найдено: 1" in archive.text


def test_overview_uses_saved_snapshot_values(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    active = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Активный для обзора",
        content=b"12345",
    )
    archived = create_catalog_object(
        session_factory, file_storage, owner, title="Архивный для обзора"
    )
    with session_factory() as session:
        with session.begin():
            change_object_status(
                session,
                data_object=session.get(DataObject, archived.id),
                actor=steward,
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
        with session.begin():
            create_metric_snapshots(session, actor=session.get(User, steward.id))
    login(client, "owner")

    response = client.get("/")

    assert response.status_code == 200
    assert "Активные объекты" in response.text
    assert "Архивные данные" in response.text
    assert "5 Б" in response.text
    assert active.title not in response.text
    assert archived.title not in response.text
    assert "Токсичность T" in response.text
