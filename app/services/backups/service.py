import base64
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.config import BackupSettings, DatabaseSettings, get_settings
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.backups.archive import (
    DUMP_NAME,
    FORMAT_VERSION,
    ArchiveError,
    FileEntry,
    build_archive,
    parse_file_entry,
    read_manifest,
    safe_relative_path,
    sha256_file,
    snapshot_files,
    verify_archive,
)

logger = logging.getLogger(__name__)
DumpRunner = Callable[[Path], None]


class BackupServiceError(Exception):
    def __init__(
        self, message: str, status_code: int = status.HTTP_400_BAD_REQUEST
    ) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class VerificationResult:
    backup_id: uuid.UUID
    checked_at: datetime
    manifest: dict[str, Any]


def has_active_operation(session: Session) -> bool:
    return (
        session.scalar(
            select(Backup.id)
            .where(
                Backup.status.in_([BackupStatus.IN_PROGRESS, BackupStatus.RESTORING])
            )
            .limit(1)
        )
        is not None
    )


def list_backups(session: Session) -> list[Backup]:
    return list(
        session.scalars(
            select(Backup)
            .options(joinedload(Backup.parent), joinedload(Backup.creator))
            .order_by(Backup.created_at.desc(), Backup.id)
        ).all()
    )


def get_backup(session: Session, backup_id: uuid.UUID) -> Backup | None:
    return session.scalar(
        select(Backup)
        .options(joinedload(Backup.parent), joinedload(Backup.creator))
        .where(Backup.id == backup_id)
    )


class BackupService:
    def __init__(
        self,
        *,
        backup_root: str | Path,
        storage_root: str | Path,
        database: DatabaseSettings,
        pg_dump_timeout_seconds: int,
        dump_runner: DumpRunner | None = None,
    ) -> None:
        self.backup_root = Path(backup_root).resolve()
        self.storage_root = Path(storage_root).resolve()
        self.database = database
        self.pg_dump_timeout_seconds = pg_dump_timeout_seconds
        self.dump_runner = dump_runner or self._run_pg_dump

    def _run_pg_dump(self, destination: Path) -> None:
        command = [
            "pg_dump",
            "--format=custom",
            f"--file={destination}",
            f"--host={self.database.host}",
            f"--port={self.database.port}",
            f"--username={self.database.user}",
            f"--dbname={self.database.name}",
        ]
        environment = os.environ.copy()
        environment["PGPASSWORD"] = self.database.password
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self.pg_dump_timeout_seconds,
                check=False,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise BackupServiceError(
                "Утилита pg_dump недоступна в контейнере приложения.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BackupServiceError(
                "Создание дампа PostgreSQL превысило допустимое время.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc
        if result.returncode != 0:
            raise BackupServiceError(
                f"pg_dump завершился с ошибкой (код {result.returncode}).",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        if not destination.is_file() or destination.stat().st_size == 0:
            raise BackupServiceError(
                "pg_dump не создал заполненный дамп PostgreSQL.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def get_archive_path(self, backup: Backup) -> Path:
        if backup.archive_path is None:
            raise BackupServiceError("Для этой записи архив ещё не создан.")
        try:
            relative_path = safe_relative_path(backup.archive_path)
        except ArchiveError as exc:
            raise BackupServiceError("Путь архива в реестре некорректен.") from exc
        path = (self.backup_root / relative_path).resolve()
        if not path.is_relative_to(self.backup_root):
            raise BackupServiceError("Путь архива выходит за пределы хранилища.")
        return path

    def read_manifest(self, backup: Backup) -> dict[str, Any]:
        try:
            manifest = read_manifest(self.get_archive_path(backup))
        except ArchiveError as exc:
            raise BackupServiceError(str(exc)) from exc
        self._validate_manifest_identity(backup, manifest)
        return manifest

    def create_backup(
        self,
        session: Session,
        *,
        actor: User,
        backup_type: BackupType,
        ip_address: str | None = None,
    ) -> Backup:
        self._ensure_admin(actor)
        session.commit()
        parent = None
        if backup_type == BackupType.INCREMENTAL:
            parent = session.scalar(
                select(Backup)
                .where(Backup.status == BackupStatus.COMPLETED)
                .order_by(Backup.created_at.desc(), Backup.id.desc())
                .limit(1)
            )
            if parent is None:
                raise BackupServiceError(
                    "Инкрементальный backup невозможен: "
                "нет завершённого родительского архива.",
                    status.HTTP_409_CONFLICT,
                )

        backup = Backup(
            backup_type=backup_type,
            parent_id=parent.id if parent else None,
            status=BackupStatus.IN_PROGRESS,
            format_version=FORMAT_VERSION,
            created_by=actor.id,
        )
        session.add(backup)
        try:
            session.flush()
            record_audit(
                session,
                user_id=actor.id,
                action="backup.create_started",
                entity_type="backup",
                entity_id=str(backup.id),
                details={
                    "backup_type": backup_type.value,
                    "parent_id": str(parent.id) if parent else None,
                },
                ip_address=ip_address,
            )
            session.commit()
        except IntegrityError as exc:
            session.rollback()
            raise BackupServiceError(
                "Другая операция backup/restore уже выполняется.",
                status.HTTP_409_CONFLICT,
            ) from exc

        published_path: Path | None = None
        try:
            published_path = self._build_backup(session, backup, parent)
            return backup
        except Exception as exc:
            session.rollback()
            if published_path is not None:
                published_path.unlink(missing_ok=True)
            safe_message = self._safe_error_message(exc)
            self._mark_failed(
                session,
                backup_id=backup.id,
                actor_id=actor.id,
                message=safe_message,
                ip_address=ip_address,
            )
            if isinstance(exc, BackupServiceError):
                raise
            logger.error("Backup creation failed: %s", type(exc).__name__)
            raise BackupServiceError(
                "Не удалось создать backup. Временные файлы очищены.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

    def _build_backup(
        self, session: Session, backup: Backup, parent: Backup | None
    ) -> Path:
        self.backup_root.mkdir(parents=True, exist_ok=True)
        final_path = self.backup_root / f"backup-{backup.id}.tar.gz"
        published = False
        try:
            with tempfile.TemporaryDirectory(
                prefix=f".{backup.id}.", dir=self.backup_root
            ) as temporary_directory:
                temporary_path = Path(temporary_directory)
                files_state = snapshot_files(self.storage_root)
                previous_state = self._parent_files_state(parent) if parent else []
                included_files, deleted_files = self._file_changes(
                    files_state, previous_state
                )
                self._check_available_space(session, included_files)
                nonces = self._file_nonces(session, files_state)

                dump_path = temporary_path / DUMP_NAME
                self.dump_runner(dump_path)
                if not dump_path.is_file() or dump_path.stat().st_size == 0:
                    raise BackupServiceError(
                        "Дамп PostgreSQL не создан.",
                        status.HTTP_503_SERVICE_UNAVAILABLE,
                    )
                completed_at = datetime.now(UTC)
                dump_sha256 = sha256_file(dump_path)
                schema_version = session.scalar(
                    text("SELECT version_num FROM alembic_version")
                )
                session.commit()
                manifest = {
                    "format_version": FORMAT_VERSION,
                    "backup_id": str(backup.id),
                    "backup_type": backup.backup_type.value,
                    "parent_id": str(parent.id) if parent else None,
                    "created_at": backup.created_at.isoformat(),
                    "completed_at": completed_at.isoformat(),
                    "application_version": "1",
                    "schema_version": schema_version,
                    "dump": {
                        "name": DUMP_NAME,
                        "size_bytes": dump_path.stat().st_size,
                        "sha256": dump_sha256,
                    },
                    "files_state": [
                        self._manifest_file_entry(entry, nonces)
                        for entry in files_state
                    ],
                    "included_files": [
                        {
                            **self._manifest_file_entry(entry, nonces),
                            "archive_path": f"files/{entry.path}",
                        }
                        for entry in included_files
                    ],
                    "deleted_files": deleted_files,
                    "components": {
                        DUMP_NAME: dump_sha256,
                        **{
                            f"files/{entry.path}": entry.sha256
                            for entry in included_files
                        },
                    },
                }
                temporary_archive = temporary_path / "backup.tar.gz.tmp"
                build_archive(
                    temporary_archive,
                    dump_path=dump_path,
                    manifest=manifest,
                    included_files=included_files,
                    storage_root=self.storage_root,
                )
                verify_archive(temporary_archive)
                archive_sha256 = sha256_file(temporary_archive)
                archive_size = temporary_archive.stat().st_size
                os.replace(temporary_archive, final_path)

                backup.archive_path = final_path.name
                backup.size_bytes = archive_size
                backup.sha256 = archive_sha256
                backup.completed_at = completed_at
                backup.status = BackupStatus.COMPLETED
                backup.error_message = None
                record_audit(
                    session,
                    user_id=backup.created_by,
                    action="backup.create_finished",
                    entity_type="backup",
                    entity_id=str(backup.id),
                    details={
                        "status": BackupStatus.COMPLETED.value,
                        "backup_type": backup.backup_type.value,
                        "parent_id": str(parent.id) if parent else None,
                        "size_bytes": archive_size,
                        "sha256": archive_sha256,
                        "files_state_count": len(files_state),
                        "included_files_count": len(included_files),
                        "deleted_files_count": len(deleted_files),
                    },
                )
                session.commit()
                published = True
                return final_path
        except ArchiveError as exc:
            raise BackupServiceError(str(exc)) from exc
        except OSError as exc:
            raise BackupServiceError(
                "Файловая операция создания backup завершилась ошибкой.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc
        finally:
            if not published:
                final_path.unlink(missing_ok=True)

    def _parent_files_state(self, parent: Backup) -> list[FileEntry]:
        try:
            manifest = read_manifest(self.get_archive_path(parent))
        except ArchiveError as exc:
            raise BackupServiceError(
                "Не удалось прочитать manifest родительского backup."
            ) from exc
        values = manifest.get("files_state")
        if not isinstance(values, list):
            raise BackupServiceError("Manifest родителя не содержит files_state.")
        try:
            return [parse_file_entry(value) for value in values]
        except ArchiveError as exc:
            raise BackupServiceError("Manifest родителя повреждён.") from exc

    @staticmethod
    def _file_changes(
        current: list[FileEntry], previous: list[FileEntry]
    ) -> tuple[list[FileEntry], list[str]]:
        current_by_path = {entry.path: entry for entry in current}
        previous_by_path = {entry.path: entry for entry in previous}
        included = [
            entry for entry in current if previous_by_path.get(entry.path) != entry
        ]
        deleted = sorted(set(previous_by_path) - set(current_by_path))
        return included, deleted

    @staticmethod
    def _file_nonces(
        session: Session, entries: list[FileEntry]
    ) -> dict[str, bytes]:
        if not entries:
            return {}
        rows = session.execute(
            select(DataObject.stored_path, DataObject.encryption_nonce).where(
                DataObject.stored_path.in_([entry.path for entry in entries]),
                DataObject.encryption_nonce.is_not(None),
            )
        ).all()
        return {path: nonce for path, nonce in rows if path is not None}

    @staticmethod
    def _manifest_file_entry(
        entry: FileEntry, nonces: dict[str, bytes]
    ) -> dict[str, Any]:
        value = entry.as_dict()
        nonce = nonces.get(entry.path)
        if nonce is not None:
            value["encryption_nonce"] = base64.b64encode(nonce).decode("ascii")
        return value

    def _check_available_space(
        self, session: Session, included_files: list[FileEntry]
    ) -> None:
        database_size = session.scalar(
            text("SELECT pg_database_size(current_database())")
        )
        session.commit()
        estimated_size = int(database_size or 0) + sum(
            entry.size_bytes for entry in included_files
        )
        required_space = estimated_size + max(1024 * 1024, estimated_size // 10)
        if shutil.disk_usage(self.backup_root).free < required_space:
            raise BackupServiceError(
                "Недостаточно свободного места для создания backup.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def verify_backup(
        self,
        session: Session,
        *,
        actor: User,
        backup_id: uuid.UUID,
        ip_address: str | None = None,
    ) -> VerificationResult:
        self._ensure_admin(actor)
        backup = get_backup(session, backup_id)
        if backup is None:
            raise BackupServiceError("Backup не найден.", status.HTTP_404_NOT_FOUND)
        try:
            if backup.status not in {BackupStatus.COMPLETED, BackupStatus.RESTORED}:
                raise BackupServiceError("Проверять можно только завершённый backup.")
            if backup.sha256 is None:
                raise BackupServiceError("В реестре отсутствует SHA-256 архива.")
            manifest = verify_archive(self.get_archive_path(backup), backup.sha256)
            self._validate_manifest_identity(backup, manifest)
            self._validate_parent_chain(session, backup)
            result = VerificationResult(backup.id, datetime.now(UTC), manifest)
            details = {
                "status": "completed",
                "included_files_count": len(manifest["included_files"]),
                "deleted_files_count": len(manifest["deleted_files"]),
                "restore_tested": False,
            }
        except (ArchiveError, BackupServiceError) as exc:
            session.rollback()
            record_audit(
                session,
                user_id=actor.id,
                action="backup.verification_finished",
                entity_type="backup",
                entity_id=str(backup.id),
                details={
                    "status": "failed",
                    "reason": str(exc),
                    "restore_tested": False,
                },
                ip_address=ip_address,
            )
            session.commit()
            if isinstance(exc, BackupServiceError):
                raise
            raise BackupServiceError(str(exc)) from exc

        record_audit(
            session,
            user_id=actor.id,
            action="backup.verification_finished",
            entity_type="backup",
            entity_id=str(backup.id),
            details=details,
            ip_address=ip_address,
        )
        session.commit()
        return result

    def prepare_download(
        self,
        session: Session,
        *,
        actor: User,
        backup_id: uuid.UUID,
        ip_address: str | None = None,
    ) -> tuple[Path, str]:
        self._ensure_admin(actor)
        backup = get_backup(session, backup_id)
        if backup is None:
            raise BackupServiceError("Backup не найден.", status.HTTP_404_NOT_FOUND)
        if backup.status not in {BackupStatus.COMPLETED, BackupStatus.RESTORED}:
            raise BackupServiceError("Скачивать можно только завершённый backup.")
        path = self.get_archive_path(backup)
        if not path.is_file():
            raise BackupServiceError(
                "Файл архива отсутствует.", status.HTTP_404_NOT_FOUND
            )
        record_audit(
            session,
            user_id=actor.id,
            action="backup.downloaded",
            entity_type="backup",
            entity_id=str(backup.id),
            details={"sha256": backup.sha256},
            ip_address=ip_address,
        )
        session.commit()
        return path, f"sci-catalog-backup-{backup.id}.tar.gz"

    def mark_stale_failed(
        self,
        session: Session,
        *,
        actor: User,
        backup_id: uuid.UUID,
    ) -> None:
        self._ensure_admin(actor)
        backup = session.get(Backup, backup_id)
        if backup is None:
            raise BackupServiceError("Backup не найден.", status.HTTP_404_NOT_FOUND)
        if backup.status not in {BackupStatus.IN_PROGRESS, BackupStatus.RESTORING}:
            raise BackupServiceError(
                "Только зависшую операцию in_progress/restoring "
                "можно отметить сбойной.",
                status.HTTP_409_CONFLICT,
            )
        previous_status = backup.status
        backup.status = BackupStatus.FAILED
        backup.error_message = (
            "Операция отмечена сбойной администратором "
            "после подтверждения остановки процесса."
        )
        record_audit(
            session,
            user_id=actor.id,
            action="backup.marked_failed",
            entity_type="backup",
            entity_id=str(backup.id),
            details={
                "reason": f"stale_{previous_status.value}",
                "archives_deleted": False,
            },
        )
        session.commit()

    @staticmethod
    def _validate_manifest_identity(backup: Backup, manifest: dict[str, Any]) -> None:
        expected_parent = str(backup.parent_id) if backup.parent_id else None
        if (
            manifest.get("backup_id") != str(backup.id)
            or manifest.get("backup_type") != backup.backup_type.value
            or manifest.get("parent_id") != expected_parent
        ):
            raise BackupServiceError("Manifest не соответствует записи backup.")

    @staticmethod
    def _validate_parent_chain(session: Session, backup: Backup) -> None:
        seen = {backup.id}
        parent_id = backup.parent_id
        while parent_id is not None:
            if parent_id in seen:
                raise BackupServiceError("Цепочка parent_id содержит цикл.")
            seen.add(parent_id)
            parent = session.get(Backup, parent_id)
            if parent is None or parent.status not in {
                BackupStatus.COMPLETED,
                BackupStatus.RESTORED,
            }:
                raise BackupServiceError(
                    "Родительский backup отсутствует или не завершён."
                )
            if parent.backup_type == BackupType.FULL:
                if parent.parent_id is not None:
                    raise BackupServiceError("Полный parent не должен иметь предка.")
                return
            parent_id = parent.parent_id
        if backup.backup_type == BackupType.INCREMENTAL:
            raise BackupServiceError(
                "Цепочка incremental не приводит к полному backup."
            )

    @staticmethod
    def _ensure_admin(actor: User) -> None:
        if not actor.is_active or actor.role != UserRole.ADMIN:
            raise BackupServiceError(
                "Операции backup доступны только активному администратору.",
                status.HTTP_403_FORBIDDEN,
            )

    def _mark_failed(
        self,
        session: Session,
        *,
        backup_id: uuid.UUID,
        actor_id: uuid.UUID,
        message: str,
        ip_address: str | None,
    ) -> None:
        backup = session.get(Backup, backup_id)
        if backup is None:
            return
        backup.status = BackupStatus.FAILED
        backup.error_message = message[:500]
        record_audit(
            session,
            user_id=actor_id,
            action="backup.create_finished",
            entity_type="backup",
            entity_id=str(backup.id),
            details={"status": BackupStatus.FAILED.value, "reason": message[:500]},
            ip_address=ip_address,
        )
        session.commit()

    @staticmethod
    def _safe_error_message(exc: Exception) -> str:
        if isinstance(exc, BackupServiceError):
            return str(exc)
        if isinstance(exc, ArchiveError):
            return str(exc)
        return "Внутренняя ошибка создания backup."


def get_backup_service() -> BackupService:
    settings = get_settings()
    return backup_service_from_settings(settings.backup, settings)


def backup_service_from_settings(
    backup: BackupSettings, settings: Any
) -> BackupService:
    return BackupService(
        backup_root=backup.storage_path,
        storage_root=settings.storage.storage_path,
        database=settings.database,
        pg_dump_timeout_seconds=backup.pg_dump_timeout_seconds,
    )
