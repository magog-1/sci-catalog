import base64
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import DatabaseSettings
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject
from app.models.user import User, UserRole
from app.services.backups import BackupService, BackupServiceError, RestoreService
from app.services.backups.archive import sha256_file, snapshot_files
from app.services.maintenance import maintenance_state
from app.services.search import SearchServiceError
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)


def create_backup(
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


def restore(
    factory: sessionmaker[Session],
    service: RestoreService,
    actor: User,
    backup_id: uuid.UUID,
):
    with factory() as session:
        attached_actor = session.get(User, actor.id)
        assert attached_actor is not None
        return service.restore(session, actor=attached_actor, backup_id=backup_id)


def test_full_restore_replaces_files_and_registers_safety_backup(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    original = create_catalog_object(
        session_factory, file_storage, admin, title="A", content=b"state A"
    )
    original_ciphertext = (file_storage.root / original.stored_path).read_bytes()
    target = create_backup(session_factory, backup_service, admin)
    marker = create_catalog_object(
        session_factory, file_storage, admin, title="Marker", content=b"later"
    )
    original_archive_hash = sha256_file(backup_service.get_archive_path(target))

    result = restore(session_factory, restore_service, admin, target.id)

    assert result.reindex_completed is True
    restored_files = snapshot_files(file_storage.root)
    assert len(restored_files) == 1
    assert restored_files[0].path == original.stored_path
    assert restored_files[0].sha256 == sha256_file(
        file_storage.root / original.stored_path
    )
    restored_ciphertext = (file_storage.root / original.stored_path).read_bytes()
    assert restored_ciphertext == original_ciphertext
    assert not (file_storage.root / marker.stored_path).exists()
    restored_content = file_storage.load(
        original.stored_path, original.encryption_nonce
    )
    assert restored_content == b"state A"
    assert sha256_file(backup_service.get_archive_path(target)) == original_archive_hash
    with session_factory() as session:
        restored_target = session.get(Backup, target.id)
        safety = session.get(Backup, result.safety_backup_id)
        assert restored_target.status == BackupStatus.RESTORED
        assert restored_target.restored_at is not None
        assert safety.status == BackupStatus.COMPLETED
        assert safety.backup_type == BackupType.FULL
        assert not session.scalar(
            select(Backup.id).where(
                Backup.status.in_([BackupStatus.IN_PROGRESS, BackupStatus.RESTORING])
            )
        )


def test_incremental_restore_applies_full_changes_and_deletions(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    first = create_catalog_object(
        session_factory, file_storage, admin, title="A", content=b"A"
    )
    full = create_backup(session_factory, backup_service, admin)
    second = create_catalog_object(
        session_factory, file_storage, admin, title="B", content=b"B"
    )
    incremental = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    second_file = file_storage.root / second.stored_path
    second_file.unlink()
    final = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    marker = create_catalog_object(
        session_factory, file_storage, admin, title="Later", content=b"later"
    )
    called_with: list[Path] = []
    called_hashes: list[str] = []
    expected_dump_hash = backup_service.read_manifest(incremental)["dump"]["sha256"]
    original_runner = restore_service.restore_runner

    def capture_runner(path: Path) -> None:
        called_with.append(path)
        called_hashes.append(sha256_file(path))
        original_runner(path)

    restore_service.restore_runner = capture_runner
    result = restore(session_factory, restore_service, admin, incremental.id)

    assert result.backup_id == incremental.id
    assert len(called_with) == 1
    assert called_hashes == [expected_dump_hash]
    assert (file_storage.root / first.stored_path).is_file()
    assert (file_storage.root / second.stored_path).read_bytes() != b"B"
    assert not (file_storage.root / marker.stored_path).exists()
    with session_factory() as session:
        assert session.get(Backup, full.id) is not None
        assert session.get(Backup, final.id) is not None


def test_damaged_parent_rejects_restore_before_changes(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin, title="A")
    full = create_backup(session_factory, backup_service, admin)
    incremental = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    backup_service.get_archive_path(full).write_bytes(b"not a valid archive")
    before = snapshot_files(file_storage.root)

    with pytest.raises(BackupServiceError, match="SHA-256"):
        restore(session_factory, restore_service, admin, incremental.id)

    assert snapshot_files(file_storage.root) == before
    with session_factory() as session:
        assert session.get(Backup, incremental.id).status == BackupStatus.COMPLETED
        assert session.scalar(select(func.count(Backup.id))) == 2
    assert not maintenance_state.active


def test_wrong_encryption_key_rejects_restore_before_safety_backup(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin, content=b"secret")
    target = create_backup(session_factory, backup_service, admin)
    before = snapshot_files(file_storage.root)
    file_storage.encryption_key = base64.b64encode(b"x" * 32).decode("ascii")

    with pytest.raises(BackupServiceError, match="DATA_ENCRYPTION_KEY"):
        restore(session_factory, restore_service, admin, target.id)

    assert snapshot_files(file_storage.root) == before
    with session_factory() as session:
        assert session.scalar(select(func.count(Backup.id))) == 1
    assert not maintenance_state.active


def test_pg_restore_failure_rolls_back_files_and_status(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin, title="A")
    target = create_backup(session_factory, backup_service, admin)
    create_catalog_object(session_factory, file_storage, admin, title="Current")
    before = snapshot_files(file_storage.root)

    def fail_restore(dump_path: Path) -> None:
        raise BackupServiceError("pg_restore завершился с ошибкой; откат.", 503)

    restore_service.restore_runner = fail_restore
    with pytest.raises(BackupServiceError, match="pg_restore"):
        restore(session_factory, restore_service, admin, target.id)

    assert snapshot_files(file_storage.root) == before
    assert not maintenance_state.active
    assert not maintenance_state.search_stale
    with session_factory() as session:
        assert session.get(Backup, target.id).status == BackupStatus.COMPLETED
        assert session.scalar(select(func.count(Backup.id))) == 2


def test_reindex_failure_keeps_restored_files_and_sets_readiness_state(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
    search_service: FakeSearchService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    original = create_catalog_object(
        session_factory, file_storage, admin, content=b"target"
    )
    target = create_backup(session_factory, backup_service, admin)
    create_catalog_object(session_factory, file_storage, admin, content=b"later")

    def fail_reindex(session: Session) -> None:
        raise SearchServiceError("reindex failed")

    monkeypatch.setattr(search_service, "reindex_all", fail_reindex)
    result = restore(session_factory, restore_service, admin, target.id)

    assert result.reindex_completed is False
    assert "поиск требует повторной переиндексации" in result.warning
    assert (file_storage.root / original.stored_path).is_file()
    assert maintenance_state.search_stale is True
    assert not maintenance_state.active
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 503
    with session_factory() as session:
        assert session.get(Backup, target.id).error_message is not None

    maintenance_state.set_search_stale(False)
    assert client.get("/health/ready").status_code == 503
    monkeypatch.undo()
    login(client, "admin")
    response = client.post(
        "/admin/search/reindex",
        data={
            "confirm": "true",
            "csrf_token": get_csrf_token(client, "/admin/search"),
        },
    )
    assert response.status_code == 200
    assert client.get("/health/ready").status_code == 200
    with session_factory() as session:
        assert session.get(Backup, target.id).error_message is None


def test_restore_ui_requires_csrf_confirmation_and_ends_session(
    client: TestClient,
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    target = create_backup(session_factory, backup_service, admin)
    login(client, "admin")
    page = client.get(f"/admin/backups/{target.id}/restore")
    assert page.status_code == 200
    assert str(target.id) in page.text
    assert "Цепочка от full" in page.text
    csrf_token = get_csrf_token(client, f"/admin/backups/{target.id}/restore")

    assert (
        client.post(
            f"/admin/backups/{target.id}/restore",
            data={"confirmation": str(target.id)},
        ).status_code
        == 403
    )
    wrong = client.post(
        f"/admin/backups/{target.id}/restore",
        data={"confirmation": "no", "csrf_token": csrf_token},
    )
    assert wrong.status_code == 400
    response = client.post(
        f"/admin/backups/{target.id}/restore",
        data={"confirmation": str(target.id), "csrf_token": csrf_token},
    )
    assert response.status_code == 200
    assert "PostgreSQL" in response.text
    assert "Elasticsearch" in response.text
    assert str(result_safety_id(session_factory)) in response.text
    assert client.get("/objects", follow_redirects=False).status_code == 303


def result_safety_id(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as session:
        return session.scalar(
            select(Backup.id)
            .where(Backup.status == BackupStatus.COMPLETED)
            .order_by(Backup.created_at.desc())
            .limit(1)
        )


@pytest.mark.parametrize("role", [UserRole.OWNER, UserRole.STEWARD, UserRole.AUDITOR])
def test_restore_ui_rejects_non_admin_roles(
    role: UserRole,
    client: TestClient,
    session_factory: sessionmaker[Session],
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    target = create_backup(session_factory, backup_service, admin)
    create_user(session_factory, username="user", role=role)
    login(client, "user")
    csrf_token = get_csrf_token(client, "/account")

    assert client.get(f"/admin/backups/{target.id}/restore").status_code == 403
    assert (
        client.post(
            f"/admin/backups/{target.id}/restore",
            data={"confirmation": str(target.id), "csrf_token": csrf_token},
        ).status_code
        == 403
    )


def test_real_pg_dump_and_pg_restore_replace_database_and_files(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    tmp_path: Path,
) -> None:
    database = DatabaseSettings()
    backup_service = BackupService(
        backup_root=tmp_path.parent / f"{tmp_path.name}-real-backups",
        storage_root=file_storage.root,
        database=database,
        pg_dump_timeout_seconds=30,
    )
    restore_service = RestoreService(
        backup_service=backup_service,
        file_storage=file_storage,
        search_service=search_service,
        session_factory=session_factory,
        pg_restore_timeout_seconds=30,
    )
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    original = create_catalog_object(
        session_factory, file_storage, admin, title="State A", content=b"original"
    )
    target = create_backup(session_factory, backup_service, admin)
    marker = create_catalog_object(
        session_factory, file_storage, admin, title="Post-target marker"
    )
    with session_factory() as session:
        attached = session.get(DataObject, original.id)
        attached.title = "Changed after target"
        session.commit()

    result = restore(session_factory, restore_service, admin, target.id)

    assert result.reindex_completed
    with session_factory() as session:
        assert session.get(DataObject, marker.id) is None
        assert session.get(DataObject, original.id).title == "State A"
        assert session.get(Backup, target.id).status == BackupStatus.RESTORED
        assert session.get(Backup, result.safety_backup_id) is not None
    assert not (file_storage.root / marker.stored_path).exists()
    restored_content = file_storage.load(
        original.stored_path, original.encryption_nonce
    )
    assert restored_content == b"original"


def test_manifest_nonce_allows_key_check_after_current_metadata_removal(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    from app.models.data_object import ObjectStatus

    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    original = create_catalog_object(
        session_factory, file_storage, admin, content=b"recover after deletion"
    )
    target = create_backup(session_factory, backup_service, admin)
    with session_factory() as session:
        attached = session.get(DataObject, original.id)
        attached.status = ObjectStatus.DELETED
        attached.stored_path = None
        attached.encryption_nonce = None
        session.commit()
    (file_storage.root / original.stored_path).unlink()

    result = restore(session_factory, restore_service, admin, target.id)

    assert result.reindex_completed
    assert file_storage.load(original.stored_path, original.encryption_nonce) == (
        b"recover after deletion"
    )


def test_maintenance_blocks_catalog_and_keeps_live_available(
    client: TestClient,
    restore_service: RestoreService,
) -> None:
    assert maintenance_state.acquire()
    try:
        assert client.get("/objects").status_code == 503
        assert client.post("/logout").status_code == 503
        assert client.get("/health/live").status_code == 200
        readiness = client.get("/health/ready")
        assert readiness.status_code == 503
        assert readiness.json()["checks"]["maintenance"] == "restore_active"
    finally:
        maintenance_state.release()
    assert client.get("/health/live").status_code == 200


@pytest.mark.parametrize("entry_kind", ["duplicate", "symlink", "hardlink", "unsafe"])
def test_malicious_archive_entries_rejected_before_changes(
    entry_kind: str,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    import io
    import tarfile

    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin)
    target = create_backup(session_factory, backup_service, admin)
    source = backup_service.get_archive_path(target)
    damaged = backup_service.backup_root / f"damaged-{entry_kind}.tar.gz"
    with tarfile.open(source, "r:gz") as original, tarfile.open(
        damaged, "w:gz"
    ) as output:
        for member in original.getmembers():
            extracted = original.extractfile(member) if member.isfile() else None
            output.addfile(member, extracted)
        if entry_kind == "duplicate":
            member = tarfile.TarInfo("database.dump")
            member.size = 1
            output.addfile(member, io.BytesIO(b"x"))
        elif entry_kind in {"symlink", "hardlink"}:
            member = tarfile.TarInfo("files/objects/link.bin")
            member.type = (
                tarfile.SYMTYPE if entry_kind == "symlink" else tarfile.LNKTYPE
            )
            member.linkname = "/etc/passwd"
            output.addfile(member)
        else:
            member = tarfile.TarInfo("../escape")
            member.size = 1
            output.addfile(member, io.BytesIO(b"x"))
    with session_factory() as session:
        attached = session.get(Backup, target.id)
        attached.archive_path = damaged.name
        attached.sha256 = sha256_file(damaged)
        session.commit()
    before = snapshot_files(file_storage.root)

    with pytest.raises(BackupServiceError):
        restore(session_factory, restore_service, admin, target.id)

    assert snapshot_files(file_storage.root) == before
    with session_factory() as session:
        assert session.scalar(select(func.count(Backup.id))) == 1


def test_damaged_selected_archive_rejects_restore_before_changes(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin, title="Current")
    target = create_backup(session_factory, backup_service, admin)
    backup_service.get_archive_path(target).write_bytes(b"damaged")
    before = snapshot_files(file_storage.root)

    with pytest.raises(BackupServiceError, match="SHA-256"):
        restore(session_factory, restore_service, admin, target.id)

    assert snapshot_files(file_storage.root) == before
    with session_factory() as session:
        assert session.get(Backup, target.id).status == BackupStatus.COMPLETED
        assert session.scalar(select(func.count(Backup.id))) == 1


def test_file_switch_failure_prevents_pg_restore_and_preserves_current_state(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin, title="Target")
    target = create_backup(session_factory, backup_service, admin)
    create_catalog_object(session_factory, file_storage, admin, title="Current")
    before = snapshot_files(file_storage.root)
    pg_restore_called = False

    def fail_switch(staging_root: Path) -> None:
        raise BackupServiceError("Файловое переключение отклонено.", 503)

    def unexpected_pg_restore(dump_path: Path) -> None:
        nonlocal pg_restore_called
        pg_restore_called = True

    monkeypatch.setattr(restore_service, "_switch_files", fail_switch)
    monkeypatch.setattr(restore_service, "restore_runner", unexpected_pg_restore)
    with pytest.raises(BackupServiceError, match="переключение"):
        restore(session_factory, restore_service, admin, target.id)

    assert not pg_restore_called
    assert snapshot_files(file_storage.root) == before
    assert not maintenance_state.active
    with session_factory() as session:
        assert session.get(Backup, target.id).status == BackupStatus.COMPLETED


def test_restore_rejects_broken_parent_graph_before_changes(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    backup_service: BackupService,
    restore_service: RestoreService,
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    create_catalog_object(session_factory, file_storage, admin)
    full = create_backup(session_factory, backup_service, admin)
    first = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    target = create_backup(
        session_factory, backup_service, admin, BackupType.INCREMENTAL
    )
    with session_factory() as session:
        session.get(Backup, first.id).parent_id = target.id
        session.commit()
    before = snapshot_files(file_storage.root)

    with pytest.raises(BackupServiceError, match="цикл"):
        restore(session_factory, restore_service, admin, target.id)

    assert snapshot_files(file_storage.root) == before
    with session_factory() as session:
        assert session.get(Backup, target.id).status == BackupStatus.COMPLETED
        assert session.get(Backup, full.id).status == BackupStatus.COMPLETED
