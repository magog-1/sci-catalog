import io
import tarfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject
from app.models.user import User, UserRole
from app.services.backups import BackupService, BackupServiceError
from app.services.backups.archive import read_manifest, sha256_file
from app.services.deletion import delete_object
from app.services.storage import FileStorage
from tests.helpers import (
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)


def create_with_service(
    factory: sessionmaker[Session],
    service: BackupService,
    actor: User,
    backup_type: BackupType = BackupType.FULL,
) -> Backup:
    with factory() as session:
        attached_actor = session.get(User, actor.id)
        assert attached_actor is not None
        return service.create_backup(
            session, actor=attached_actor, backup_type=backup_type
        )


def verify_with_service(
    factory: sessionmaker[Session],
    service: BackupService,
    actor: User,
    backup_id: uuid.UUID,
) -> None:
    with factory() as session:
        attached_actor = session.get(User, actor.id)
        assert attached_actor is not None
        service.verify_backup(session, actor=attached_actor, backup_id=backup_id)


def test_full_and_two_incrementals_have_correct_chain_and_encrypted_content(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    first = create_catalog_object(
        session_factory,
        file_storage,
        admin,
        title="Первый",
        content=b"first plain text",
    )
    second = create_catalog_object(
        session_factory,
        file_storage,
        admin,
        title="Второй",
        content=b"second plain text",
    )
    first_ciphertext = (file_storage.root / first.stored_path).read_bytes()

    full = create_with_service(session_factory, backup_service, admin)
    full_archive = backup_service.get_archive_path(full)
    full_manifest = read_manifest(full_archive)
    full_bytes = full_archive.read_bytes()

    assert full.status == BackupStatus.COMPLETED
    assert full.parent_id is None
    assert full.sha256 == sha256_file(full_archive)
    assert full.size_bytes == full_archive.stat().st_size
    assert len(full_manifest["files_state"]) == 2
    assert {entry["path"] for entry in full_manifest["included_files"]} == {
        first.stored_path,
        second.stored_path,
    }
    assert full_manifest["deleted_files"] == []
    with tarfile.open(full_archive, "r:gz") as archive:
        names = archive.getnames()
        assert "manifest.json" in names
        assert "database.dump" in names
        encrypted_member = archive.extractfile(f"files/{first.stored_path}")
        assert encrypted_member is not None
        assert encrypted_member.read() == first_ciphertext
        assert first_ciphertext != b"first plain text"
        assert not any(
            ".env" in name or "backup-" in name or "elasticsearch" in name
            for name in names
        )

    third = create_catalog_object(
        session_factory,
        file_storage,
        admin,
        title="Третий",
        content=b"third plain text",
    )
    incremental = create_with_service(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    incremental_manifest = read_manifest(backup_service.get_archive_path(incremental))

    assert incremental.parent_id == full.id
    assert [entry["path"] for entry in incremental_manifest["included_files"]] == [
        third.stored_path
    ]
    assert len(incremental_manifest["files_state"]) == 3
    assert incremental_manifest["deleted_files"] == []

    with session_factory() as session:
        with session.begin():
            attached_second = session.get(DataObject, second.id)
            attached_admin = session.get(User, admin.id)
            assert attached_second is not None and attached_admin is not None
            delete_object(
                session,
                file_storage,
                data_object=attached_second,
                actor=attached_admin,
                confirmation_title=attached_second.title,
                ip_address="127.0.0.1",
            )
    second_incremental = create_with_service(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    second_manifest = read_manifest(backup_service.get_archive_path(second_incremental))

    assert second_incremental.parent_id == incremental.id
    assert second_manifest["included_files"] == []
    assert second_manifest["deleted_files"] == [second.stored_path]
    assert len(second_manifest["files_state"]) == 2

    with session_factory() as session:
        before = list(
            session.execute(
                select(DataObject.id, DataObject.title, DataObject.status).order_by(
                    DataObject.id
                )
            ).all()
        )
    for backup in (full, incremental, second_incremental):
        verify_with_service(session_factory, backup_service, admin, backup.id)
    with session_factory() as session:
        after = list(
            session.execute(
                select(DataObject.id, DataObject.title, DataObject.status).order_by(
                    DataObject.id
                )
            ).all()
        )
    assert after == before

    repeated_full = create_with_service(session_factory, backup_service, admin)
    assert repeated_full.id != full.id
    assert repeated_full.archive_path != full.archive_path
    assert full_archive.read_bytes() == full_bytes


def test_incremental_detects_changed_encrypted_file_by_content(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    unchanged = create_catalog_object(
        session_factory, file_storage, admin, title="Без изменений"
    )
    changed = create_catalog_object(
        session_factory, file_storage, admin, title="Изменённый"
    )
    create_with_service(session_factory, backup_service, admin)
    with (file_storage.root / changed.stored_path).open("ab") as file:
        file.write(b"ciphertext changed")

    incremental = create_with_service(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    manifest = read_manifest(backup_service.get_archive_path(incremental))

    assert [entry["path"] for entry in manifest["included_files"]] == [
        changed.stored_path
    ]
    assert unchanged.stored_path not in {
        entry["path"] for entry in manifest["included_files"]
    }


def test_incremental_without_parent_is_rejected(
    session_factory: sessionmaker[Session], backup_service: BackupService
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)

    with pytest.raises(BackupServiceError) as error:
        create_with_service(
            session_factory, backup_service, admin, BackupType.INCREMENTAL
        )

    assert error.value.status_code == 409
    with session_factory() as session:
        assert session.scalar(select(func.count(Backup.id))) == 0


@pytest.mark.parametrize(
    "active_status", [BackupStatus.IN_PROGRESS, BackupStatus.RESTORING]
)
def test_single_active_operation_and_documented_stale_completion(
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
    active_status: BackupStatus,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    with session_factory() as session:
        attached_admin = session.get(User, admin.id)
        if active_status == BackupStatus.RESTORING:
            active = create_with_service(
                session_factory, backup_service, admin, BackupType.FULL
            )
            attached_active = session.get(Backup, active.id)
            attached_active.status = BackupStatus.RESTORING
            active = attached_active
        else:
            active = Backup(
                backup_type=BackupType.FULL,
                status=active_status,
                created_by=admin.id,
            )
            session.add(active)
        session.commit()
        with pytest.raises(BackupServiceError) as error:
            backup_service.create_backup(
                session, actor=attached_admin, backup_type=BackupType.FULL
            )
        assert error.value.status_code == 409
        backup_service.mark_stale_failed(
            session, actor=attached_admin, backup_id=active.id
        )
        assert active.status == BackupStatus.FAILED
        if active_status == BackupStatus.IN_PROGRESS:
            assert active.archive_path is None
        completed = backup_service.create_backup(
            session, actor=attached_admin, backup_type=BackupType.FULL
        )
        assert completed.status == BackupStatus.COMPLETED


def test_failed_dump_marks_backup_failed_and_cleans_temporary_files(
    session_factory: sessionmaker[Session], backup_service: BackupService
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)

    def fail_dump(destination: Path) -> None:
        raise BackupServiceError("pg_dump завершился с ошибкой (код 1).", 503)

    backup_service.dump_runner = fail_dump
    with pytest.raises(BackupServiceError):
        create_with_service(session_factory, backup_service, admin)

    with session_factory() as session:
        backup = session.scalar(select(Backup))
        assert backup is not None
        assert backup.status == BackupStatus.FAILED
        assert backup.archive_path is None
        assert backup.error_message == "pg_dump завершился с ошибкой (код 1)."
        audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "backup.create_finished")
        )
        assert audit.details["status"] == "failed"
    assert list(backup_service.backup_root.iterdir()) == []


def test_completed_database_row_requires_archive_components(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    with session_factory() as session:
        session.add(
            Backup(
                backup_type=BackupType.FULL,
                status=BackupStatus.COMPLETED,
                created_by=admin.id,
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()


def rewrite_archive(source: Path, destination: Path, mode: str) -> None:
    with tarfile.open(source, "r:gz") as original:
        members = []
        if mode != "missing_manifest":
            manifest_member = original.getmember("manifest.json")
            manifest_file = original.extractfile(manifest_member)
            assert manifest_file is not None
            members.append((manifest_member, manifest_file.read()))
        if mode != "missing_dump":
            dump_member = original.getmember("database.dump")
            dump_file = original.extractfile(dump_member)
            assert dump_file is not None
            members.append((dump_member, dump_file.read()))
    with tarfile.open(destination, "w:gz") as archive:
        for member, content in members:
            archive.addfile(member, io.BytesIO(content))
        if mode == "unsafe":
            member = tarfile.TarInfo("../escape")
            member.size = 1
            archive.addfile(member, io.BytesIO(b"x"))


@pytest.mark.parametrize(
    "mode", ["corrupted", "missing_manifest", "missing_dump", "unsafe"]
)
def test_verification_rejects_damaged_copy_and_missing_or_unsafe_components(
    mode: str,
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    backup = create_with_service(session_factory, backup_service, admin)
    original = backup_service.get_archive_path(backup)
    damaged = backup_service.backup_root / f"damaged-{mode}.tar.gz"
    if mode == "corrupted":
        content = bytearray(original.read_bytes())
        content[-1] ^= 1
        damaged.write_bytes(content)
    else:
        rewrite_archive(original, damaged, mode)

    with session_factory() as session:
        attached_backup = session.get(Backup, backup.id)
        attached_backup.archive_path = damaged.name
        if mode != "corrupted":
            attached_backup.sha256 = sha256_file(damaged)
        session.commit()
        attached_admin = session.get(User, admin.id)
        with pytest.raises(BackupServiceError):
            backup_service.verify_backup(
                session, actor=attached_admin, backup_id=backup.id
            )
        audit = session.scalar(
            select(AuditLog).where(AuditLog.action == "backup.verification_finished")
        )
        assert audit.details["status"] == "failed"
        assert audit.details["restore_tested"] is False
    assert original.is_file()


def test_admin_ui_csrf_verification_download_and_audit(
    client: TestClient,
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
) -> None:
    create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")
    path = "/admin/backups/new?type=full"

    assert (
        client.post(
            "/admin/backups/create", data={"backup_type": "full", "confirm": "true"}
        ).status_code
        == 403
    )
    csrf_token = get_csrf_token(client, path)
    without_confirmation = client.post(
        "/admin/backups/create",
        data={"backup_type": "full", "csrf_token": csrf_token},
    )
    created = client.post(
        "/admin/backups/create",
        data={"backup_type": "full", "csrf_token": csrf_token, "confirm": "true"},
        follow_redirects=False,
    )

    assert without_confirmation.status_code == 400
    assert created.status_code == 303
    details_url = created.headers["location"]
    details = client.get(details_url)
    assert details.status_code == 200
    assert "Manifest" in details.text
    assert "не является тестом восстановления" in details.text

    verified = client.post(
        details_url + "/verify", data={"csrf_token": csrf_token}, follow_redirects=True
    )
    assert verified.status_code == 200
    assert "Проверка целостности архива" in verified.text
    assert "не подтверждает возможность восстановления" in verified.text

    with session_factory() as session:
        backup = session.scalar(select(Backup))
        expected_content = backup_service.get_archive_path(backup).read_bytes()
    downloaded = client.get(details_url + "/download")
    assert downloaded.status_code == 200
    assert downloaded.content == expected_content
    assert downloaded.headers["content-disposition"].startswith("attachment;")
    assert str(backup_service.backup_root) not in downloaded.headers.get(
        "content-disposition", ""
    )

    with session_factory() as session:
        actions = set(
            session.scalars(
                select(AuditLog.action).where(AuditLog.entity_type == "backup")
            ).all()
        )
        assert {
            "backup.create_started",
            "backup.create_finished",
            "backup.verification_finished",
            "backup.downloaded",
        } <= actions


@pytest.mark.parametrize("role", [UserRole.OWNER, UserRole.STEWARD, UserRole.AUDITOR])
def test_non_admin_roles_cannot_create_verify_or_download(
    role: UserRole,
    client: TestClient,
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    backup = create_with_service(session_factory, backup_service, admin)
    create_user(session_factory, username="user", role=role)
    login(client, "user")
    csrf_token = get_csrf_token(client, "/account")

    assert client.get("/admin/backups").status_code == 403
    assert client.get(f"/admin/backups/{backup.id}").status_code == 403
    assert client.get(f"/admin/backups/{backup.id}/download").status_code == 403
    assert (
        client.post(
            "/admin/backups/create",
            data={"backup_type": "full", "confirm": "true", "csrf_token": csrf_token},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/admin/backups/{backup.id}/verify", data={"csrf_token": csrf_token}
        ).status_code
        == 403
    )


def test_write_lock_allows_reads_and_healthchecks(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")
    csrf_token = get_csrf_token(client, "/account")
    with session_factory() as session:
        owner = session.scalar(select(User).where(User.username == "owner"))
        session.add(
            Backup(
                backup_type=BackupType.FULL,
                status=BackupStatus.IN_PROGRESS,
                created_by=owner.id,
            )
        )
        session.commit()

    assert client.get("/objects").status_code == 200
    assert client.get("/health/live").status_code == 200
    blocked = client.post("/logout", data={"csrf_token": csrf_token})
    assert blocked.status_code == 503
    assert "временно заблокировано" in blocked.json()["detail"]
