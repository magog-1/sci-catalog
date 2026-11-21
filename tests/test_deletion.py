import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.access_event import AccessEvent, AccessEventType
from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus
from app.models.duplicate import DuplicateLink, DuplicateStatus
from app.models.lineage import LineageEvent, LineageEventType
from app.models.quality import QualityResult
from app.models.user import User, UserRole
from app.services.catalog import record_access
from app.services.deletion import delete_object
from app.services.duplicates import review_duplicate, scan_object_duplicates
from app.services.lineage import record_lineage_event
from app.services.quality import run_object_quality_checks
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.test_lineage import upload_version


def delete_response(
    client: TestClient,
    data_object: DataObject,
    *,
    confirmation_title: str | None = None,
):
    path = f"/objects/{data_object.id}/delete"
    return client.post(
        path,
        data={
            "confirmation_title": (
                data_object.title if confirmation_title is None else confirmation_title
            ),
            "csrf_token": get_csrf_token(client, "/account"),
        },
        follow_redirects=False,
    )


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_confirmed_deletion_keeps_tombstone_and_history(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    actor = create_user(session_factory, username=role.value, role=role)
    data_object = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Удаляемый объект",
        content=b"Sensitive scientific content",
    )
    duplicate = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Сохраняемый дубликат",
        content=b"Sensitive scientific content",
    )
    original_path = data_object.stored_path
    original_filename = data_object.original_filename
    original_sha256 = data_object.sha256
    assert original_path is not None
    with session_factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            actor_in_db = session.get(User, actor.id)
            record_access(
                session,
                data_object=stored,
                user=owner,
                event_type=AccessEventType.DOWNLOAD,
                ip_address="127.0.0.1",
            )
            run_object_quality_checks(
                session,
                data_object=stored,
                actor=owner,
                ip_address="127.0.0.1",
            )
            links = scan_object_duplicates(
                session,
                data_object=stored,
                actor=owner,
                ip_address="127.0.0.1",
            )
            assert links
            review_duplicate(
                session,
                link=links[0],
                actor=actor_in_db,
                decision=DuplicateStatus.CONFIRMED,
                golden_record_id=data_object.id,
                ip_address="127.0.0.1",
            )
            record_lineage_event(
                session,
                event_type=LineageEventType.IMPORTED,
                target_object_id=data_object.id,
                actor=owner,
                description="Историческое событие для проверки tombstone.",
            )

    login(client, role.value)
    response = delete_response(client, data_object)

    assert response.status_code == 303
    assert response.headers["location"] == "/lifecycle?tab=deleted"
    assert not (file_storage.root / original_path).exists()
    quarantine = file_storage.root / "quarantine"
    assert not quarantine.exists() or not list(quarantine.glob("*.bin"))
    assert search_service.deleted_ids == [data_object.id]
    with session_factory() as session:
        stored = session.get(DataObject, data_object.id)
        assert stored.status == ObjectStatus.DELETED
        assert stored.deleted_at is not None
        assert stored.stored_path is None
        assert stored.encryption_nonce is None
        assert stored.title == "Удаляемый объект"
        assert stored.original_filename == original_filename
        assert stored.sha256 == original_sha256
        assert session.scalar(
            select(func.count(AccessEvent.id)).where(
                AccessEvent.object_id == data_object.id
            )
        ) == 1
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == data_object.id
            )
        ) == 5
        confirmed_links = list(
            session.scalars(
                select(DuplicateLink).where(
                    DuplicateLink.golden_record_id == data_object.id,
                    DuplicateLink.status == DuplicateStatus.CONFIRMED,
                )
            ).all()
        )
        assert confirmed_links
        assert {
            confirmed_links[0].object_id,
            confirmed_links[0].candidate_id,
        } == {data_object.id, duplicate.id}
        assert session.scalar(
            select(func.count(LineageEvent.id)).where(
                LineageEvent.target_object_id == data_object.id
            )
        ) == 1
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.deleted",
                AuditLog.entity_id == str(data_object.id),
            )
        )
        assert audit is not None
        assert audit.details["had_file"] is True
        assert "Sensitive scientific content" not in str(audit.details)

    tombstone = client.get(f"/objects/{data_object.id}")
    assert tombstone.status_code == 200
    assert "Удаляемый объект" in tombstone.text
    assert "Файл удалён из управляемого хранилища приложения" in tombstone.text
    assert "Обязательные метаданные" in tombstone.text
    assert "Историческое событие для проверки tombstone" in tombstone.text
    for action in ("download", "edit", "delete", "archive", "restore", "retention"):
        assert f"/objects/{data_object.id}/{action}" not in tombstone.text
    assert "Повторить проверку" not in tombstone.text
    assert client.get(f"/objects/{data_object.id}/download").status_code == 404
    assert client.get(f"/objects/{data_object.id}/edit").status_code == 404
    assert "Удаляемый объект" in client.get("/lifecycle?tab=deleted").text
    assert "Удаляемый объект" not in client.get("/objects").text
    assert "Удаляемый объект" not in client.get("/objects?object_status=all").text
    with session_factory() as session:
        assert session.scalar(
            select(func.count(AccessEvent.id)).where(
                AccessEvent.object_id == data_object.id
            )
        ) == 1


def test_deletion_requires_exact_title_without_trimming(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, title="Точное Название"
    )
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce
    login(client, "steward")

    for wrong_title in ("Точное Название ", "точное название", "Другое название"):
        response = delete_response(
            client, data_object, confirmation_title=wrong_title
        )
        assert response.status_code == 400
        assert "не совпадает точно" in response.text

    with session_factory() as session:
        stored = session.get(DataObject, data_object.id)
        assert stored.status == ObjectStatus.ACTIVE
        assert stored.stored_path == original_path
        assert stored.encryption_nonce == original_nonce
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.deleted"
            )
        ) == 0
    assert file_storage.load(
        original_path, original_nonce
    ) == b"Scientific test content"


def test_deletion_enables_csrf_and_server_side_rbac(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "owner")
    assert delete_response(client, data_object).status_code == 403
    client.cookies.clear()
    login(client, "auditor")
    assert client.get(f"/objects/{data_object.id}/delete").status_code == 403
    assert delete_response(client, data_object).status_code == 403
    client.cookies.clear()
    login(client, "steward")
    without_csrf = client.post(
        f"/objects/{data_object.id}/delete",
        data={"confirmation_title": data_object.title},
    )
    assert without_csrf.status_code == 403
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
    assert file_storage.load(
        data_object.stored_path, data_object.encryption_nonce
    ) == b"Scientific test content"


def test_repeat_deletion_is_rejected_without_second_audit(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    login(client, "steward")
    assert delete_response(client, data_object).status_code == 303

    repeated = delete_response(client, data_object)

    assert repeated.status_code == 409
    assert "уже удалён" in repeated.text
    with session_factory() as session:
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.deleted",
                AuditLog.entity_id == str(data_object.id),
            )
        ) == 1


def test_current_version_is_protected_but_old_version_can_be_deleted(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    original = create_catalog_object(
        session_factory, file_storage, owner, content=b"old version"
    )
    second_path = None
    login(client, "owner")
    created = upload_version(client, original.id, content=b"current version")
    second_id = uuid.UUID(created.headers["location"].rsplit("/", 1)[-1])
    client.cookies.clear()
    login(client, "steward")
    with session_factory() as session:
        second = session.get(DataObject, second_id)
        second_path = second.stored_path
        current_response = delete_response(client, second)

    assert current_response.status_code == 409
    assert "текущую версию" in current_response.text
    assert (file_storage.root / second_path).exists()
    assert delete_response(client, original).status_code == 303
    assert not (file_storage.root / original.stored_path).exists()
    assert (file_storage.root / second_path).exists()
    with session_factory() as session:
        assert session.get(DataObject, original.id).status == ObjectStatus.DELETED
        assert session.get(DataObject, second_id).status == ObjectStatus.ACTIVE
    current_page = client.get(f"/objects/{second_id}")
    assert f"/objects/{original.id}" in current_page.text
    assert "Удалён" in current_page.text


def test_source_with_active_derivative_cannot_be_deleted(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    source = create_catalog_object(
        session_factory, file_storage, owner, title="Источник"
    )
    derivative = create_catalog_object(
        session_factory, file_storage, owner, title="Производный"
    )
    with session_factory() as session:
        with session.begin():
            session.get(DataObject, derivative.id).derived_from_id = source.id
    login(client, "steward")

    response = delete_response(client, source)

    assert response.status_code == 409
    assert "активными производными" in response.text
    assert file_storage.load(source.stored_path, source.encryption_nonce) is not None
    with session_factory() as session:
        assert session.get(DataObject, source.id).status == ObjectStatus.ACTIVE


def test_database_error_restores_quarantined_file_and_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, content=b"restore after database error"
    )
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce

    def fail_commit(_: Session) -> None:
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(Session, "commit", fail_commit)
    with session_factory() as session:
        with pytest.raises(RuntimeError, match="simulated database failure"):
            delete_object(
                session,
                file_storage,
                data_object=session.get(DataObject, data_object.id),
                actor=session.get(User, admin.id),
                confirmation_title=data_object.title,
                ip_address="127.0.0.1",
            )
        restored = session.get(DataObject, data_object.id)
        assert restored.status == ObjectStatus.ACTIVE
        assert restored.deleted_at is None
        assert restored.stored_path == original_path
        assert restored.encryption_nonce == original_nonce
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.deleted"
            )
        ) == 0

    assert Path(file_storage.root / original_path).is_file()
    assert file_storage.load(original_path, original_nonce) == (
        b"restore after database error"
    )
    quarantine = file_storage.root / "quarantine"
    assert not list(quarantine.glob("*.bin")) if quarantine.exists() else True


def test_confirmation_title_is_html_escaped(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title='<script>alert("xss")</script>',
    )
    login(client, "steward")

    response = client.get(f"/objects/{data_object.id}/delete")

    assert response.status_code == 200
    assert '<script>alert("xss")</script>' not in response.text
    assert "&lt;script&gt;alert" in response.text
