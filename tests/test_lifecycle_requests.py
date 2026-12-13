from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from alembic.config import Config
from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus
from app.models.lifecycle_request import (
    LifecycleRequest,
    LifecycleRequestStatus,
    LifecycleRequestType,
)
from app.models.user import User, UserRole
from app.services.catalog import (
    CatalogServiceError,
    ObjectPermissionError,
    ObjectStatusError,
)
from app.services.lifecycle_requests import (
    cancel_lifecycle_request,
    create_lifecycle_request,
    review_lifecycle_request,
)
from app.services.storage import FileStorage
from tests.helpers import create_catalog_object, create_user

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def create_request(
    factory: sessionmaker[Session],
    data_object: DataObject,
    owner: User,
    request_type: LifecycleRequestType = LifecycleRequestType.ARCHIVE,
    reason: str = "Обоснование запроса",
) -> LifecycleRequest:
    with factory() as session:
        with session.begin():
            return create_lifecycle_request(
                session,
                data_object=session.get(DataObject, data_object.id),
                actor=session.get(User, owner.id),
                request_type=request_type.value,
                reason=reason,
                ip_address="127.0.0.1",
            )


def test_owner_creates_archive_and_delete_requests_without_changing_objects(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    archive_object = create_catalog_object(
        session_factory, file_storage, owner, title="В архив"
    )
    delete_object = create_catalog_object(
        session_factory, file_storage, owner, title="На удаление"
    )

    archive_request = create_request(
        session_factory, archive_object, owner, LifecycleRequestType.ARCHIVE
    )
    delete_request = create_request(
        session_factory, delete_object, owner, LifecycleRequestType.DELETE
    )

    assert archive_request.status == LifecycleRequestStatus.PENDING
    assert delete_request.status == LifecycleRequestStatus.PENDING
    with session_factory() as session:
        assert session.get(DataObject, archive_object.id).status == ObjectStatus.ACTIVE
        assert session.get(DataObject, delete_object.id).status == ObjectStatus.ACTIVE
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "lifecycle_request.created"
            )
        ) == 2
        with pytest.raises(ObjectStatusError):
            create_lifecycle_request(
                session,
                data_object=session.get(DataObject, archive_object.id),
                actor=session.get(User, owner.id),
                request_type="delete",
                reason="Второй pending",
                ip_address=None,
            )
        session.rollback()
        for invalid_reason in ("", " ", "x" * 2001):
            with pytest.raises(CatalogServiceError):
                create_lifecycle_request(
                    session,
                    data_object=session.get(DataObject, archive_object.id),
                    actor=session.get(User, owner.id),
                    request_type="archive",
                    reason=invalid_reason,
                    ip_address=None,
                )
            session.rollback()


def test_only_owner_creates_request_and_only_for_own_active_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    users = [
        create_user(session_factory, username=role.value, role=role)
        for role in (UserRole.STEWARD, UserRole.ADMIN, UserRole.AUDITOR)
    ]
    own = create_catalog_object(session_factory, file_storage, owner)
    foreign = create_catalog_object(session_factory, file_storage, other)

    with session_factory() as session:
        with pytest.raises(ObjectPermissionError):
            create_lifecycle_request(
                session,
                data_object=session.get(DataObject, foreign.id),
                actor=session.get(User, owner.id),
                request_type="archive",
                reason="Чужой объект",
                ip_address=None,
            )
        session.rollback()
        for actor in users:
            with pytest.raises(ObjectPermissionError):
                create_lifecycle_request(
                    session,
                    data_object=session.get(DataObject, own.id),
                    actor=session.get(User, actor.id),
                    request_type="archive",
                    reason="Не owner",
                    ip_address=None,
                )
            session.rollback()
        assert session.scalar(select(func.count(LifecycleRequest.id))) == 0


def test_owner_cancels_only_own_pending_request(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = create_request(session_factory, data_object, owner)

    with session_factory() as session:
        with pytest.raises(ObjectPermissionError):
            cancel_lifecycle_request(
                session,
                lifecycle_request=session.get(LifecycleRequest, lifecycle_request.id),
                actor=session.get(User, other.id),
                ip_address=None,
            )
        session.rollback()
        with session.begin():
            cancel_lifecycle_request(
                session,
                lifecycle_request=session.get(LifecycleRequest, lifecycle_request.id),
                actor=session.get(User, owner.id),
                ip_address=None,
            )
        stored = session.get(LifecycleRequest, lifecycle_request.id)
        assert stored.status == LifecycleRequestStatus.CANCELLED
        with pytest.raises(ObjectStatusError):
            cancel_lifecycle_request(
                session,
                lifecycle_request=stored,
                actor=session.get(User, owner.id),
                ip_address=None,
            )


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_reviewer_approves_archive_with_existing_file_preserving_operation(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    reviewer = create_user(session_factory, username=role.value, role=role)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = create_request(session_factory, data_object, owner)
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce

    with session_factory() as session:
        result = review_lifecycle_request(
            session,
            file_storage,
            request_id=lifecycle_request.id,
            actor=session.get(User, reviewer.id),
            decision="approve",
            review_comment="Согласовано",
            ip_address="127.0.0.1",
        )
        stored_request = session.get(LifecycleRequest, lifecycle_request.id)
        stored_object = session.get(DataObject, data_object.id)
        assert result.status == LifecycleRequestStatus.APPROVED
        assert stored_request.status == LifecycleRequestStatus.APPROVED
        assert stored_request.reviewed_by == reviewer.id
        assert stored_request.reviewed_at is not None
        assert stored_request.review_comment == "Согласовано"
        assert stored_object.status == ObjectStatus.ARCHIVED
        assert stored_object.stored_path == original_path
        assert stored_object.encryption_nonce == original_nonce
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.action == "lifecycle_request.approved",
                AuditLog.entity_id == str(lifecycle_request.id),
            )
        ) is not None
        with pytest.raises(ObjectStatusError):
            review_lifecycle_request(
                session,
                file_storage,
                request_id=lifecycle_request.id,
                actor=session.get(User, reviewer.id),
                decision="approve",
                ip_address=None,
            )
    assert file_storage.load(original_path, original_nonce) == (
        b"Scientific test content"
    )


def test_reject_requires_comment_preserves_object_and_is_final(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = create_request(session_factory, data_object, owner)

    with session_factory() as session:
        with pytest.raises(CatalogServiceError):
            review_lifecycle_request(
                session,
                file_storage,
                request_id=lifecycle_request.id,
                actor=session.get(User, steward.id),
                decision="reject",
                review_comment=" ",
                ip_address=None,
            )
        session.rollback()
        review_lifecycle_request(
            session,
            file_storage,
            request_id=lifecycle_request.id,
            actor=session.get(User, steward.id),
            decision="reject",
            review_comment="Данные ещё нужны",
            ip_address=None,
        )
        stored_request = session.get(LifecycleRequest, lifecycle_request.id)
        assert stored_request.status == LifecycleRequestStatus.REJECTED
        assert stored_request.review_comment == "Данные ещё нужны"
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
        for decision in ("approve", "reject"):
            with pytest.raises(ObjectStatusError):
                review_lifecycle_request(
                    session,
                    file_storage,
                    request_id=lifecycle_request.id,
                    actor=session.get(User, steward.id),
                    decision=decision,
                    review_comment="Повтор",
                    confirmation_title=data_object.title,
                    ip_address=None,
                )
            session.rollback()


def test_delete_request_requires_exact_title_and_preserves_existing_guards(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    source = create_catalog_object(
        session_factory, file_storage, owner, title="Точное название"
    )
    derivative = create_catalog_object(
        session_factory, file_storage, owner, title="Производный"
    )
    with session_factory() as session:
        with session.begin():
            session.get(DataObject, derivative.id).derived_from_id = source.id
    lifecycle_request = create_request(
        session_factory, source, owner, LifecycleRequestType.DELETE
    )

    with session_factory() as session:
        with pytest.raises(ObjectStatusError, match="активными производными"):
            review_lifecycle_request(
                session,
                file_storage,
                request_id=lifecycle_request.id,
                actor=session.get(User, steward.id),
                decision="approve",
                confirmation_title=source.title,
                ip_address=None,
            )
        session.rollback()
        with session.begin():
            session.get(DataObject, derivative.id).status = ObjectStatus.ARCHIVED
        with pytest.raises(CatalogServiceError, match="не совпадает точно"):
            review_lifecycle_request(
                session,
                file_storage,
                request_id=lifecycle_request.id,
                actor=session.get(User, steward.id),
                decision="approve",
                confirmation_title=f"{source.title} ",
                ip_address=None,
            )
        session.rollback()
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.PENDING
        )
        assert (
            file_storage.load(source.stored_path, source.encryption_nonce)
            is not None
        )

        review_lifecycle_request(
            session,
            file_storage,
            request_id=lifecycle_request.id,
            actor=session.get(User, steward.id),
            decision="approve",
            confirmation_title=source.title,
            ip_address=None,
        )
        stored_request = session.get(LifecycleRequest, lifecycle_request.id)
        stored_object = session.get(DataObject, source.id)
        assert stored_request.status == LifecycleRequestStatus.APPROVED
        assert stored_object.status == ObjectStatus.DELETED
        assert stored_object.stored_path is None
        assert stored_object.encryption_nonce is None
    assert not (file_storage.root / source.stored_path).exists()


def test_delete_review_database_error_keeps_pending_and_restores_file(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, content=b"restore request file"
    )
    lifecycle_request = create_request(
        session_factory, data_object, owner, LifecycleRequestType.DELETE
    )
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce

    def fail_commit(_: Session) -> None:
        raise RuntimeError("simulated review database failure")

    monkeypatch.setattr(Session, "commit", fail_commit)
    with session_factory() as session:
        with pytest.raises(RuntimeError, match="simulated review database failure"):
            review_lifecycle_request(
                session,
                file_storage,
                request_id=lifecycle_request.id,
                actor=session.get(User, steward.id),
                decision="approve",
                confirmation_title=data_object.title,
                ip_address=None,
            )
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.PENDING
        )
        stored_object = session.get(DataObject, data_object.id)
        assert stored_object.status == ObjectStatus.ACTIVE
        assert stored_object.stored_path == original_path
        assert stored_object.encryption_nonce == original_nonce
    assert file_storage.load(original_path, original_nonce) == b"restore request file"


def test_lifecycle_request_migration_downgrade_and_upgrade(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    try:
        command.downgrade(alembic_config, "0009")
        with session_factory() as session:
            assert not inspect(session.bind).has_table("lifecycle_requests")
        command.upgrade(alembic_config, "head")
        with session_factory() as session:
            inspector = inspect(session.bind)
            assert inspector.has_table("lifecycle_requests")
            indexes = {
                index["name"]: index
                for index in inspector.get_indexes("lifecycle_requests")
            }
            assert indexes["uq_lifecycle_requests_pending_object"]["unique"]
    finally:
        command.upgrade(alembic_config, "head")
