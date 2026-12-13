import re
from datetime import date

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject, ObjectStatus
from app.models.lifecycle_request import (
    LifecycleRequest,
    LifecycleRequestStatus,
    LifecycleRequestType,
)
from app.models.user import User, UserRole
from app.services.lifecycle_requests import create_lifecycle_request
from app.services.retention import RetentionArchiveRunner, get_retention_runner
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)


def make_request(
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


def switch_user(client: TestClient, username: str) -> None:
    client.cookies.clear()
    response = login(client, username)
    assert response.status_code == 303


def test_owner_create_cancel_csrf_duplicate_and_escaping(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    switch_user(client, "owner")

    form_response = client.get(
        f"/objects/{data_object.id}/lifecycle-request?request_type=archive"
    )
    assert form_response.status_code == 200
    assert "Запрос владельца" in form_response.text
    csrf_token = get_csrf_token(client, "/account")
    without_csrf = client.post(
        f"/objects/{data_object.id}/lifecycle-request",
        data={"request_type": "archive", "reason": "Без CSRF"},
    )
    assert without_csrf.status_code == 403
    created_response = client.post(
        f"/objects/{data_object.id}/lifecycle-request",
        data={
            "request_type": "archive",
            "reason": "Нужно <script>alert('xss')</script> архивирование",
            "csrf_token": csrf_token,
        },
        follow_redirects=False,
    )
    assert created_response.status_code == 303
    with session_factory() as session:
        lifecycle_request = session.scalar(select(LifecycleRequest))
        assert lifecycle_request is not None
        assert lifecycle_request.status == LifecycleRequestStatus.PENDING
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
    listed = client.get("/lifecycle")
    assert "<script>alert('xss')</script>" not in listed.text
    assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in listed.text
    duplicate = client.post(
        f"/objects/{data_object.id}/lifecycle-request",
        data={
            "request_type": "delete",
            "reason": "Повторный запрос",
            "csrf_token": csrf_token,
        },
    )
    assert duplicate.status_code == 409
    without_cancel_csrf = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/cancel"
    )
    assert without_cancel_csrf.status_code == 403
    cancelled = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/cancel",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert cancelled.status_code == 303
    repeated_cancel = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/cancel",
        data={"csrf_token": csrf_token},
    )
    assert repeated_cancel.status_code == 409
    with session_factory() as session:
        stored = session.get(LifecycleRequest, lifecycle_request.id)
        assert stored.status == LifecycleRequestStatus.CANCELLED
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
        actions = set(
            session.scalars(
                select(AuditLog.action).where(
                    AuditLog.entity_id == str(lifecycle_request.id)
                )
            ).all()
        )
        assert {"lifecycle_request.created", "lifecycle_request.cancelled"} <= actions


@pytest.mark.parametrize(
    "role", [UserRole.STEWARD, UserRole.ADMIN, UserRole.AUDITOR]
)
def test_non_owner_roles_cannot_create_or_cancel_requests(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username=role.value, role=role)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = make_request(session_factory, data_object, owner)
    switch_user(client, role.value)
    csrf_token = get_csrf_token(client, "/account")

    create_response = client.post(
        f"/objects/{data_object.id}/lifecycle-request",
        data={
            "request_type": "archive",
            "reason": "Недопустимая роль",
            "csrf_token": csrf_token,
        },
    )
    cancel_response = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/cancel",
        data={"csrf_token": csrf_token},
    )
    assert create_response.status_code == 403
    assert cancel_response.status_code == 403
    assert client.get(
        f"/objects/{data_object.id}/lifecycle-request?request_type=archive"
    ).status_code == 403
    with session_factory() as session:
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.PENDING
        )


def test_foreign_owner_cannot_create_or_cancel_and_other_owner_sees_no_request(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="other", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = make_request(session_factory, data_object, owner)
    switch_user(client, "other")
    csrf_token = get_csrf_token(client, "/account")

    foreign_create = client.post(
        f"/objects/{data_object.id}/lifecycle-request",
        data={
            "request_type": "archive",
            "reason": "Чужой объект",
            "csrf_token": csrf_token,
        },
    )
    foreign_cancel = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/cancel",
        data={"csrf_token": csrf_token},
    )
    assert foreign_create.status_code == 403
    assert foreign_cancel.status_code == 403
    assert client.get("/lifecycle").text.count(lifecycle_request.reason) == 0


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_steward_and_admin_approve_archive_through_ui(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    reviewer = create_user(session_factory, username=role.value, role=role)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = make_request(session_factory, data_object, owner)
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce
    switch_user(client, role.value)
    csrf_token = get_csrf_token(client, "/account")

    assert client.get(
        f"/lifecycle/requests/{lifecycle_request.id}"
    ).status_code == 200
    without_csrf = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/approve",
        data={"review_comment": "Без CSRF"},
    )
    assert without_csrf.status_code == 403
    approved = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/approve",
        data={"review_comment": "Согласовано", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    assert search_service.indexed_ids[-1] == data_object.id
    assert file_storage.load(original_path, original_nonce) == (
        b"Scientific test content"
    )
    with session_factory() as session:
        stored_request = session.get(LifecycleRequest, lifecycle_request.id)
        stored_object = session.get(DataObject, data_object.id)
        assert stored_request.status == LifecycleRequestStatus.APPROVED
        assert stored_request.reviewed_by == reviewer.id
        assert stored_object.status == ObjectStatus.ARCHIVED
        assert stored_object.stored_path == original_path
        assert stored_object.encryption_nonce == original_nonce
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.action == "lifecycle_request.approved",
                AuditLog.entity_id == str(lifecycle_request.id),
                AuditLog.user_id == reviewer.id,
            )
        ) is not None
    assert client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/approve",
        data={"csrf_token": csrf_token},
    ).status_code == 409
    assert client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/reject",
        data={"review_comment": "Повтор", "csrf_token": csrf_token},
    ).status_code == 409


@pytest.mark.parametrize("role", [UserRole.OWNER, UserRole.AUDITOR])
def test_owner_and_auditor_cannot_review_requests(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    if role == UserRole.AUDITOR:
        create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = make_request(session_factory, data_object, owner)
    switch_user(client, role.value)
    csrf_token = get_csrf_token(client, "/account")

    assert client.get(
        f"/lifecycle/requests/{lifecycle_request.id}"
    ).status_code == 403
    for action in ("approve", "reject"):
        assert client.post(
            f"/lifecycle/requests/{lifecycle_request.id}/{action}",
            data={"review_comment": "Нет права", "csrf_token": csrf_token},
        ).status_code == 403


def test_reject_requires_comment_and_preserves_active_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    lifecycle_request = make_request(session_factory, data_object, owner)
    switch_user(client, "steward")
    csrf_token = get_csrf_token(client, "/account")

    missing_comment = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/reject",
        data={"review_comment": " ", "csrf_token": csrf_token},
    )
    assert missing_comment.status_code == 400
    assert "комментарий обязателен" in missing_comment.text
    with session_factory() as session:
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.PENDING
        )
    rejected = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/reject",
        data={"review_comment": "Данные ещё нужны", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert rejected.status_code == 303
    with session_factory() as session:
        stored_request = session.get(LifecycleRequest, lifecycle_request.id)
        assert stored_request.status == LifecycleRequestStatus.REJECTED
        assert stored_request.reviewed_by == steward.id
        assert stored_request.review_comment == "Данные ещё нужны"
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
        assert session.scalar(
            select(AuditLog).where(
                AuditLog.action == "lifecycle_request.rejected",
                AuditLog.entity_id == str(lifecycle_request.id),
            )
        ) is not None


def test_delete_review_requires_title_and_syncs_tombstone(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, title="Точное название"
    )
    original_path = data_object.stored_path
    original_nonce = data_object.encryption_nonce
    lifecycle_request = make_request(
        session_factory, data_object, owner, LifecycleRequestType.DELETE
    )
    switch_user(client, "steward")
    csrf_token = get_csrf_token(client, "/account")

    wrong_title = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/approve",
        data={
            "confirmation_title": f"{data_object.title} ",
            "csrf_token": csrf_token,
        },
    )
    assert wrong_title.status_code == 400
    assert "не совпадает точно" in wrong_title.text
    assert file_storage.load(original_path, original_nonce) == (
        b"Scientific test content"
    )
    with session_factory() as session:
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.PENDING
        )
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ACTIVE
    approved = client.post(
        f"/lifecycle/requests/{lifecycle_request.id}/approve",
        data={
            "confirmation_title": data_object.title,
            "review_comment": "Подтверждаю",
            "csrf_token": csrf_token,
        },
        follow_redirects=False,
    )
    assert approved.status_code == 303
    assert search_service.deleted_ids[-1] == data_object.id
    assert not (file_storage.root / original_path).exists()
    with session_factory() as session:
        stored_object = session.get(DataObject, data_object.id)
        assert stored_object.status == ObjectStatus.DELETED
        assert stored_object.stored_path is None
        assert stored_object.encryption_nonce is None
        assert session.get(LifecycleRequest, lifecycle_request.id).status == (
            LifecycleRequestStatus.APPROVED
        )


def test_admin_manual_retention_run_csrf_rbac_result_and_replay(
    application: FastAPI,
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    with session_factory() as session:
        with session.begin():
            session.get(DataObject, data_object.id).retention_until = date(2000, 1, 1)
    runner = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    )
    application.dependency_overrides[get_retention_runner] = lambda: runner

    for username in ("owner", "steward", "auditor"):
        switch_user(client, username)
        response = client.post(
            "/lifecycle/retention/apply",
            data={
                "submission_token": "role-test",
                "csrf_token": get_csrf_token(client, "/account"),
            },
        )
        assert response.status_code == 403
        assert "Применить правила retention сейчас" not in client.get(
            "/lifecycle"
        ).text
    switch_user(client, "admin")
    page = client.get("/lifecycle")
    token_match = re.search(r'name="submission_token" value="([^"]+)"', page.text)
    assert token_match is not None
    submission_token = token_match.group(1)
    csrf_token = get_csrf_token(client, "/account")
    without_csrf = client.post(
        "/lifecycle/retention/apply",
        data={"submission_token": submission_token},
    )
    assert without_csrf.status_code == 403
    applied = client.post(
        "/lifecycle/retention/apply",
        data={"submission_token": submission_token, "csrf_token": csrf_token},
    )
    assert applied.status_code == 200
    assert "кандидатов 1" in applied.text
    assert "архивировано 1" in applied.text
    assert "ошибок 0" in applied.text
    assert file_storage.load(data_object.stored_path, data_object.encryption_nonce) == (
        b"Scientific test content"
    )
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ARCHIVED
        run_audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "retention.archive_run")
        )
        assert run_audit is not None
        assert run_audit.user_id == admin.id
        assert run_audit.details["trigger"] == "manual"
        assert run_audit.details["archived_count"] == 1
    replay = client.post(
        "/lifecycle/retention/apply",
        data={"submission_token": submission_token, "csrf_token": csrf_token},
    )
    assert replay.status_code == 409


def test_manual_retention_run_is_blocked_by_active_backup(
    application: FastAPI,
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    switch_user(client, "admin")
    with session_factory() as session:
        with session.begin():
            session.add(
                Backup(
                    backup_type=BackupType.FULL,
                    status=BackupStatus.IN_PROGRESS,
                    created_by=admin.id,
                )
            )
    runner = RetentionArchiveRunner(
        session_factory=session_factory, search_service=search_service
    )
    application.dependency_overrides[get_retention_runner] = lambda: runner
    response = client.post(
        "/lifecycle/retention/apply",
        data={
            "submission_token": "backup-test",
            "csrf_token": get_csrf_token(client, "/account"),
        },
    )
    assert response.status_code == 503
    assert search_service.indexed_ids == []
