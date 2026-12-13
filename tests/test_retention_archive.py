import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject, ObjectStatus
from app.models.quality import QualityResult
from app.models.user import User, UserRole
from app.services.catalog import ObjectPermissionError, change_object_status
from app.services.deletion import delete_object
from app.services.quality import run_object_quality_checks
from app.services.retention import (
    RetentionArchiveRunner,
    RetentionScheduler,
    expired_retention_filters,
)
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    create_catalog_object,
    create_user,
)

NOW = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)


def set_retention(
    factory: sessionmaker[Session], object_id, retention_until
) -> None:
    with factory() as session:
        with session.begin():
            session.get(DataObject, object_id).retention_until = retention_until


def test_automatic_retention_archive_preserves_data_and_is_idempotent(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    expired = create_catalog_object(
        session_factory, file_storage, owner, title="Просроченный"
    )
    today = create_catalog_object(session_factory, file_storage, owner, title="Сегодня")
    future = create_catalog_object(
        session_factory, file_storage, owner, title="Будущий"
    )
    without_retention = create_catalog_object(
        session_factory, file_storage, owner, title="Без срока"
    )
    archived = create_catalog_object(
        session_factory, file_storage, owner, title="Уже архивный"
    )
    deleted = create_catalog_object(
        session_factory, file_storage, owner, title="Уже удалённый"
    )
    for data_object, retention in (
        (expired, NOW.date() - timedelta(days=1)),
        (today, NOW.date()),
        (future, NOW.date() + timedelta(days=1)),
        (archived, NOW.date() - timedelta(days=1)),
        (deleted, NOW.date() - timedelta(days=1)),
    ):
        set_retention(session_factory, data_object.id, retention)

    with session_factory() as session:
        with session.begin():
            change_object_status(
                session,
                data_object=session.get(DataObject, archived.id),
                actor=session.get(User, steward.id),
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
        delete_object(
            session,
            file_storage,
            data_object=session.get(DataObject, deleted.id),
            actor=session.get(User, steward.id),
            confirmation_title=deleted.title,
            ip_address=None,
        )
        with session.begin():
            stored_expired = session.get(DataObject, expired.id)
            run_object_quality_checks(
                session,
                data_object=stored_expired,
                actor=session.get(User, owner.id),
                ip_address=None,
            )
        original = session.get(DataObject, expired.id)
        original_path = original.stored_path
        original_nonce = original.encryption_nonce
        original_metadata = (
            original.title,
            original.description,
            original.sha256,
            original.size_bytes,
            original.retention_until,
        )

    runner = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    )
    result = runner.run(now=NOW)

    assert result.candidate_count == 1
    assert result.archived_count == 1
    assert result.errors == ()
    assert search_service.indexed_ids[-1] == expired.id
    assert file_storage.load(original_path, original_nonce) == (
        b"Scientific test content"
    )
    with session_factory() as session:
        objects = {
            item.id: item
            for item in session.scalars(select(DataObject)).all()
        }
        assert objects[expired.id].status == ObjectStatus.ARCHIVED
        assert objects[expired.id].archived_at is not None
        assert objects[expired.id].stored_path == original_path
        assert objects[expired.id].encryption_nonce == original_nonce
        assert (
            objects[expired.id].title,
            objects[expired.id].description,
            objects[expired.id].sha256,
            objects[expired.id].size_bytes,
            objects[expired.id].retention_until,
        ) == original_metadata
        assert objects[today.id].status == ObjectStatus.ACTIVE
        assert objects[future.id].status == ObjectStatus.ACTIVE
        assert objects[without_retention.id].status == ObjectStatus.ACTIVE
        assert objects[without_retention.id].retention_until is None
        assert objects[archived.id].status == ObjectStatus.ARCHIVED
        assert objects[deleted.id].status == ObjectStatus.DELETED
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == expired.id
            )
        ) == 5
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.archived",
                AuditLog.entity_id == str(expired.id),
                AuditLog.details["automatic_retention"].as_boolean(),
            )
        )
        assert audit is not None
        assert audit.user_id is None
        assert "password" not in str(audit.details).lower()
        assert "encryption" not in str(audit.details).lower()

    repeated = runner.run(now=NOW)

    assert repeated.candidate_count == 0
    assert repeated.archived_count == 0
    assert repeated.errors == ()
    with session_factory() as session:
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.archived",
                AuditLog.entity_id == str(expired.id),
            )
        ) == 1


def test_expired_filter_has_explicit_null_and_strict_date_boundary() -> None:
    filters = expired_retention_filters(NOW.date())
    assert len(filters) == 3
    assert "retention_until IS NOT NULL" in str(filters[1])
    assert "retention_until <" in str(filters[2])


def test_manual_run_requires_admin_and_audits_actual_result(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(
        session_factory, file_storage, admin, title="Ручной проход"
    )
    set_retention(session_factory, data_object.id, NOW.date() - timedelta(days=1))
    runner = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    )

    with pytest.raises(ObjectPermissionError):
        runner.run(actor=steward, now=NOW)
    result = runner.run(actor=admin, ip_address="127.0.0.1", now=NOW)

    assert result.archived_count == 1
    with session_factory() as session:
        object_audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.archived",
                AuditLog.entity_id == str(data_object.id),
            )
        )
        run_audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "retention.archive_run")
        )
        assert object_audit.user_id == admin.id
        assert run_audit.user_id == admin.id
        assert run_audit.details == {
            "trigger": "manual",
            "evaluation_date": NOW.date().isoformat(),
            "candidate_count": 1,
            "archived_count": 1,
            "error_count": 0,
            "error_object_ids": [],
            "skipped_reason": None,
        }


def test_active_backup_defers_automatic_archive(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    data_object = create_catalog_object(session_factory, file_storage, admin)
    set_retention(session_factory, data_object.id, NOW.date() - timedelta(days=1))
    with session_factory() as session:
        with session.begin():
            session.add(
                Backup(
                    backup_type=BackupType.FULL,
                    status=BackupStatus.IN_PROGRESS,
                    created_by=admin.id,
                )
            )

    result = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    ).run(now=NOW)

    assert result.archived_count == 0
    assert "backup/restore" in result.skipped_reason
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.archived"
            )
        ) == 0


def test_one_object_error_is_reported_without_stopping_other_archives(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    failing = create_catalog_object(
        session_factory, file_storage, owner, title="Ошибка"
    )
    successful = create_catalog_object(
        session_factory, file_storage, owner, title="Успех"
    )
    for data_object in (failing, successful):
        set_retention(session_factory, data_object.id, NOW.date() - timedelta(days=1))

    from app.services import retention as retention_module

    original_change_status = retention_module.change_object_status

    def fail_one_object(session, **kwargs):
        if kwargs["data_object"].id == failing.id:
            raise RuntimeError("simulated database failure")
        return original_change_status(session, **kwargs)

    monkeypatch.setattr(retention_module, "change_object_status", fail_one_object)
    result = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    ).run(now=NOW)

    assert result.candidate_count == 2
    assert result.archived_count == 1
    assert [(error.object_id, error.message) for error in result.errors] == [
        (failing.id, "Не удалось архивировать объект.")
    ]
    with session_factory() as session:
        assert session.get(DataObject, failing.id).status == ObjectStatus.ACTIVE
        assert session.get(DataObject, successful.id).status == ObjectStatus.ARCHIVED
        run_audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "retention.archive_run")
        )
        assert run_audit.details["error_count"] == 1
        assert run_audit.details["archived_count"] == 1


def test_scheduler_disabled_startup_shutdown_and_no_parallel_runner_pass(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    calls = 0

    def count_call() -> None:
        nonlocal calls
        calls += 1

    disabled = RetentionScheduler(enabled=False, interval_seconds=1, run=count_call)
    assert not disabled.start()
    disabled.stop()
    assert calls == 0

    first_pass = threading.Event()

    def controlled_call() -> None:
        nonlocal calls
        calls += 1
        first_pass.set()

    scheduler = RetentionScheduler(
        enabled=True, interval_seconds=3600, run=controlled_call
    )
    started = time.monotonic()
    assert scheduler.start()
    assert not scheduler.start()
    assert first_pass.wait(timeout=2)
    scheduler.stop()
    assert time.monotonic() - started < 2
    assert scheduler._thread is not None
    assert not scheduler._thread.is_alive()
    assert calls == 1

    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    set_retention(session_factory, data_object.id, NOW.date() - timedelta(days=1))

    class BlockingSearchService(FakeSearchService):
        def __init__(self) -> None:
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        def index_object(self, data_object, **kwargs) -> None:
            self.entered.set()
            assert self.release.wait(timeout=2)
            super().index_object(data_object, **kwargs)

    blocking_search = BlockingSearchService()
    runner = RetentionArchiveRunner(
        session_factory=session_factory, search_service=blocking_search
    )
    first_thread = threading.Thread(target=runner.run, kwargs={"now": NOW})
    first_thread.start()
    assert blocking_search.entered.wait(timeout=2)
    concurrent = runner.run(now=NOW)
    assert "уже выполняется" in concurrent.skipped_reason
    blocking_search.release.set()
    first_thread.join(timeout=2)
    assert not first_thread.is_alive()
    with session_factory() as session:
        assert session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "object.archived",
                AuditLog.entity_id == str(data_object.id),
            )
        ) == 1
