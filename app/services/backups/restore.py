import base64
import binascii
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import status
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.database import get_session_factory
from app.models.backup import Backup, BackupStatus, BackupType
from app.models.data_object import DataObject
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.backups.archive import (
    DUMP_NAME,
    FORMAT_VERSION,
    ArchiveError,
    FileEntry,
    parse_file_entry,
    safe_relative_path,
    sha256_file,
    snapshot_files,
)
from app.services.backups.service import (
    BackupService,
    BackupServiceError,
    has_active_operation,
)
from app.services.maintenance import REINDEX_REQUIRED_ERROR, maintenance_state
from app.services.search import SearchService, SearchServiceError, reindex_with_audit
from app.services.storage import FileStorage, FileStorageError

logger = logging.getLogger(__name__)
RestoreRunner = Callable[[Path], None]


@dataclass
class RestoreResult:
    backup_id: uuid.UUID
    backup_created_at: datetime
    safety_backup_id: uuid.UUID
    restored_at: datetime
    reindex_completed: bool
    warning: str | None = None


@dataclass(frozen=True)
class SafetyBackup:
    id: uuid.UUID
    archive_path: str
    size_bytes: int
    sha256: str
    created_at: datetime
    completed_at: datetime


class RestoreService:
    def __init__(
        self,
        *,
        backup_service: BackupService,
        file_storage: FileStorage,
        search_service: SearchService,
        session_factory: sessionmaker[Session],
        pg_restore_timeout_seconds: int,
        restore_runner: RestoreRunner | None = None,
    ) -> None:
        self.backup_service = backup_service
        self.file_storage = file_storage
        self.search_service = search_service
        self.session_factory = session_factory
        self.database = backup_service.database
        self.pg_restore_timeout_seconds = pg_restore_timeout_seconds
        self.restore_runner = restore_runner or self._run_pg_restore
        self.storage_root = backup_service.storage_root
        if self.file_storage.root != self.storage_root:
            raise ValueError("Backup and file storage roots must match")

    def get_restore_chain(
        self, session: Session, backup_id: uuid.UUID
    ) -> list[Backup]:
        backup = session.get(Backup, backup_id)
        if backup is None:
            raise BackupServiceError("Backup не найден.", status.HTTP_404_NOT_FOUND)
        if backup.status not in {BackupStatus.COMPLETED, BackupStatus.RESTORED}:
            raise BackupServiceError(
                "Восстанавливать можно только завершённый backup.",
                status.HTTP_409_CONFLICT,
            )
        chain: list[Backup] = []
        seen: set[uuid.UUID] = set()
        current = backup
        while True:
            if current.id in seen:
                raise BackupServiceError("Цепочка parent_id содержит цикл.")
            seen.add(current.id)
            if current.format_version != FORMAT_VERSION:
                raise BackupServiceError("Версия формата backup не поддерживается.")
            chain.append(current)
            if current.backup_type == BackupType.FULL:
                if current.parent_id is not None:
                    raise BackupServiceError("Полный backup не должен иметь parent.")
                break
            if current.parent_id is None:
                raise BackupServiceError("Инкрементальный backup не содержит parent.")
            parent = session.get(Backup, current.parent_id)
            if parent is None or parent.status not in {
                BackupStatus.COMPLETED,
                BackupStatus.RESTORED,
            }:
                raise BackupServiceError(
                    "Родительский backup отсутствует или не завершён."
                )
            current = parent
        chain.reverse()
        return chain

    def restore(
        self,
        session: Session,
        *,
        actor: User,
        backup_id: uuid.UUID,
        ip_address: str | None = None,
    ) -> RestoreResult:
        self._ensure_admin(actor)
        actor_id = actor.id
        work_root: Path | None = None
        rollback_root: Path | None = None
        result: RestoreResult | None = None
        safety: SafetyBackup | None = None
        target_metadata: dict[str, Any] | None = None
        original_status = BackupStatus.COMPLETED
        maintenance_acquired = False
        files_switched = False
        database_replaced = False

        try:
            session.commit()
            if has_active_operation(session):
                raise BackupServiceError(
                    "Другая операция backup/restore уже выполняется.",
                    status.HTTP_409_CONFLICT,
                )
            chain = self.get_restore_chain(session, backup_id)
            target = chain[-1]
            target_metadata = {
                "created_at": target.created_at,
                "completed_at": target.completed_at,
                "archive_path": target.archive_path,
                "size_bytes": target.size_bytes,
                "sha256": target.sha256,
            }
            original_status = target.status
            current_schema = session.scalar(
                text("SELECT version_num FROM alembic_version")
            )
            manifests = self._verify_chain(
                session,
                actor=actor,
                chain=chain,
                current_schema=current_schema,
                ip_address=ip_address,
            )
            self.storage_root.mkdir(parents=True, exist_ok=True)
            self._check_available_space(chain, manifests)
            work_root = Path(
                tempfile.mkdtemp(
                    prefix=f".restore-{backup_id.hex}.", dir=self.storage_root
                )
            )
            staging_root = work_root / "staging"
            (staging_root / "objects").mkdir(parents=True)
            dump_path = work_root / DUMP_NAME
            self._verify_encryption_key(
                session, chain, manifests, work_root / "key-check"
            )
            self._prepare_staging(chain, manifests, staging_root, dump_path)
            safety_backup = self.backup_service.create_backup(
                session,
                actor=actor,
                backup_type=BackupType.FULL,
                ip_address=ip_address,
            )
            safety = self._safety_snapshot(safety_backup)
        except Exception as exc:
            self._record_preflight_failure(
                session,
                actor_id=actor_id,
                backup_id=backup_id,
                exc=exc,
                ip_address=ip_address,
            )
            raise self._safe_error(exc, "Preflight восстановления не пройден.") from exc

        try:
            maintenance_acquired = maintenance_state.acquire()
            if not maintenance_acquired:
                raise BackupServiceError(
                    "Другой restore уже входит в деструктивную фазу.",
                    status.HTTP_409_CONFLICT,
                )
            session.rollback()
            target = session.get(Backup, backup_id)
            if (
                target is None
                or target.status not in {BackupStatus.COMPLETED, BackupStatus.RESTORED}
                or has_active_operation(session)
            ):
                raise BackupServiceError(
                    "Состояние backup изменилось; повторите preflight.",
                    status.HTTP_409_CONFLICT,
                )
            original_status = target.status
            target.status = BackupStatus.RESTORING
            target.error_message = None
            record_audit(
                session,
                user_id=actor_id,
                action="backup.restore_started",
                entity_type="backup",
                entity_id=str(backup_id),
                details={"safety_backup_id": str(safety.id)},
                ip_address=ip_address,
            )
            session.commit()
            session.close()
            self._dispose_connections()

            rollback_root = self._switch_files(staging_root)
            files_switched = True
            self.restore_runner(dump_path)
            database_replaced = True
            self._verify_current_files(manifests[backup_id])
            result = self._finalize_restored_database(
                backup_id=backup_id,
                target_metadata=target_metadata,
                actor_id=actor_id,
                safety=safety,
                ip_address=ip_address,
            )
            try:
                self._reindex(actor_id=actor_id, ip_address=ip_address)
            except SearchServiceError as exc:
                maintenance_state.set_search_stale(True)
                result.reindex_completed = False
                result.warning = (
                    "Данные восстановлены, поиск требует повторной переиндексации. "
                    "Прежнее файловое состояние сохранено в rollback-каталоге."
                )
                self._record_restore_result(
                    backup_id=backup_id,
                    actor_id=actor_id,
                    result=result,
                    status_value="reindex_failed",
                    ip_address=ip_address,
                )
                logger.warning("Restore reindex failed: %s", type(exc).__name__)
                return result

            maintenance_state.set_search_stale(False)
            self._record_restore_result(
                backup_id=backup_id,
                actor_id=actor_id,
                result=result,
                status_value="completed",
                ip_address=ip_address,
            )
            if rollback_root is not None and rollback_root.exists():
                try:
                    shutil.rmtree(rollback_root)
                except OSError:
                    result.warning = (
                        "Восстановление завершено, но rollback-каталог не удалён. "
                        "Проверьте и удалите его после контрольной проверки."
                    )
                    logger.warning("Could not remove restore rollback directory")
            return result
        except Exception as exc:
            if database_replaced:
                maintenance_state.set_search_stale(True)
                logger.error(
                    "Restore finalization failed after database replacement: %s",
                    type(exc).__name__,
                )
                raise BackupServiceError(
                    "PostgreSQL и файлы заменены, но завершающие действия "
                    "не выполнены. "
                    "Проверьте реестр backup и выполните переиндексацию.",
                    status.HTTP_503_SERVICE_UNAVAILABLE,
                ) from exc

            rollback_error = False
            if files_switched:
                try:
                    self._rollback_files(rollback_root)
                except OSError:
                    rollback_error = True
                    logger.error("Could not roll back restored file storage")
            self._mark_restore_failed(
                backup_id=backup_id,
                actor_id=actor_id,
                original_status=original_status,
                exc=exc,
                rollback_error=rollback_error,
                ip_address=ip_address,
            )
            message = str(self._safe_error(exc, "Восстановление не выполнено."))
            if rollback_error:
                message += (
                    " Автоматический откат файлов не завершён; требуется проверка."
                )
            raise BackupServiceError(
                message, status.HTTP_503_SERVICE_UNAVAILABLE
            ) from exc
        finally:
            session.close()
            if maintenance_acquired:
                maintenance_state.release()
            if work_root is not None and work_root.exists():
                try:
                    shutil.rmtree(work_root)
                except OSError:
                    logger.warning("Could not remove restore staging directory")
                    if result is not None:
                        result.warning = (
                            result.warning
                            or "Восстановление завершено с предупреждением."
                        ) + " Временный staging-каталог требует ручной проверки."

    def _verify_chain(
        self,
        session: Session,
        *,
        actor: User,
        chain: list[Backup],
        current_schema: str | None,
        ip_address: str | None,
    ) -> dict[uuid.UUID, dict[str, Any]]:
        manifests: dict[uuid.UUID, dict[str, Any]] = {}
        for backup in chain:
            result = self.backup_service.verify_backup(
                session,
                actor=actor,
                backup_id=backup.id,
                ip_address=ip_address,
            )
            manifest = result.manifest
            if manifest.get("schema_version") != current_schema:
                raise BackupServiceError(
                    "Версия схемы backup несовместима с текущей схемой приложения."
                )
            manifests[backup.id] = manifest
        return manifests

    def _check_available_space(
        self,
        chain: list[Backup],
        manifests: dict[uuid.UUID, dict[str, Any]],
    ) -> None:
        current_size = sum(
            entry.size_bytes for entry in snapshot_files(self.storage_root)
        )
        included_size = sum(
            entry.size_bytes
            for backup in chain
            for entry in self._entries(manifests[backup.id], "included_files")
        )
        dump_size = int(manifests[chain[-1].id]["dump"]["size_bytes"])
        required = current_size + included_size + dump_size
        required += max(1024 * 1024, required // 10)
        if shutil.disk_usage(self.storage_root).free < required:
            raise BackupServiceError(
                "Недостаточно свободного места для staging и rollback.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def _verify_encryption_key(
        self,
        session: Session,
        chain: list[Backup],
        manifests: dict[uuid.UUID, dict[str, Any]],
        check_root: Path,
    ) -> None:
        target_entries = self._entries(manifests[chain[-1].id], "files_state")
        if not target_entries:
            return
        paths = [entry.path for entry in target_entries]
        rows = session.execute(
            select(DataObject.stored_path, DataObject.encryption_nonce).where(
                DataObject.stored_path.in_(paths),
                DataObject.encryption_nonce.is_not(None),
            )
        ).all()
        nonces = {path: nonce for path, nonce in rows if path is not None}
        for value in manifests[chain[-1].id]["files_state"]:
            encoded_nonce = value.get("encryption_nonce")
            if encoded_nonce is None:
                continue
            try:
                nonce = base64.b64decode(encoded_nonce, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise BackupServiceError(
                    "Manifest содержит некорректный encryption_nonce."
                ) from exc
            if len(nonce) != 12:
                raise BackupServiceError(
                    "Manifest содержит некорректный encryption_nonce."
                )
            nonces[value["path"]] = nonce
        for entry in target_entries:
            nonce = nonces.get(entry.path)
            if nonce is None:
                continue
            check_root.mkdir(parents=True)
            self._extract_target_file(
                chain, manifests, entry.path, check_root / entry.path
            )
            try:
                checker = FileStorage(
                    check_root,
                    self.file_storage.encryption_key,
                    self.file_storage.max_upload_size_bytes,
                )
                plaintext = checker.load(entry.path, nonce)
                del plaintext
            except FileStorageError as exc:
                raise BackupServiceError(
                    "DATA_ENCRYPTION_KEY отсутствует, неверен или не подходит "
                    "для файлов выбранного backup."
                ) from exc
            finally:
                shutil.rmtree(check_root, ignore_errors=True)
            return
        raise BackupServiceError(
            "Невозможно проверить ключ: в текущей БД нет nonce ни одного "
            "файла выбранного состояния. Восстановление отменено до изменений."
        )

    def _prepare_staging(
        self,
        chain: list[Backup],
        manifests: dict[uuid.UUID, dict[str, Any]],
        staging_root: Path,
        dump_path: Path,
    ) -> None:
        try:
            for backup in chain:
                manifest = manifests[backup.id]
                archive_path = self.backup_service.get_archive_path(backup)
                for entry in self._entries(manifest, "included_files"):
                    self._extract_regular_member(
                        archive_path,
                        f"files/{entry.path}",
                        staging_root / entry.path,
                    )
                for value in manifest["deleted_files"]:
                    relative = safe_relative_path(value)
                    if not relative.startswith("objects/"):
                        raise ArchiveError("Удаляемый путь не относится к objects/.")
                    (staging_root / relative).unlink(missing_ok=True)
            self._extract_regular_member(
                self.backup_service.get_archive_path(chain[-1]),
                DUMP_NAME,
                dump_path,
            )
            expected = self._entries(manifests[chain[-1].id], "files_state")
            actual = snapshot_files(staging_root)
            if actual != expected:
                raise BackupServiceError(
                    "Staging не совпадает с files_state выбранного backup."
                )
            if sha256_file(dump_path) != manifests[chain[-1].id]["dump"]["sha256"]:
                raise BackupServiceError("SHA-256 выбранного дампа не совпадает.")
        except (ArchiveError, OSError, tarfile.TarError) as exc:
            raise BackupServiceError(
                "Не удалось подготовить безопасное файловое staging-состояние."
            ) from exc

    def _extract_target_file(
        self,
        chain: list[Backup],
        manifests: dict[uuid.UUID, dict[str, Any]],
        path: str,
        destination: Path,
    ) -> None:
        for backup in reversed(chain):
            if path in {
                entry.path
                for entry in self._entries(manifests[backup.id], "included_files")
            }:
                self._extract_regular_member(
                    self.backup_service.get_archive_path(backup),
                    f"files/{path}",
                    destination,
                )
                return
        raise BackupServiceError("Файл для проверки ключа отсутствует в цепочке.")

    @staticmethod
    def _extract_regular_member(
        archive_path: Path, member_name: str, destination: Path
    ) -> None:
        safe_relative_path(member_name)
        with tarfile.open(archive_path, "r:gz") as archive:
            member = archive.getmember(member_name)
            if not member.isfile() or member.islnk() or member.issym():
                raise ArchiveError("Компонент архива не является обычным файлом.")
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ArchiveError("Не удалось извлечь компонент архива.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with destination.open("wb") as output:
                shutil.copyfileobj(extracted, output, length=1024 * 1024)

    def _switch_files(self, staging_root: Path) -> Path | None:
        objects_root = self.storage_root / "objects"
        staging_objects = staging_root / "objects"
        rollback_root = self.storage_root / f".rollback-{uuid.uuid4().hex}.restore"
        had_objects = objects_root.exists()
        try:
            if had_objects:
                os.replace(objects_root, rollback_root)
            try:
                os.replace(staging_objects, objects_root)
            except OSError:
                if had_objects:
                    os.replace(rollback_root, objects_root)
                raise
            return rollback_root if had_objects else None
        except OSError as exc:
            raise BackupServiceError(
                "Не удалось атомарно переключить файловое хранилище; "
                "pg_restore не запускался.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ) from exc

    def _rollback_files(self, rollback_root: Path | None) -> None:
        objects_root = self.storage_root / "objects"
        failed_root = self.storage_root / f".failed-{uuid.uuid4().hex}.restore"
        if objects_root.exists():
            os.replace(objects_root, failed_root)
        try:
            if rollback_root is not None and rollback_root.exists():
                os.replace(rollback_root, objects_root)
        except OSError:
            if failed_root.exists() and not objects_root.exists():
                os.replace(failed_root, objects_root)
            raise
        shutil.rmtree(failed_root, ignore_errors=True)

    def _verify_current_files(self, target_manifest: dict[str, Any]) -> None:
        if snapshot_files(self.storage_root) != self._entries(
            target_manifest, "files_state"
        ):
            raise BackupServiceError(
                "Файловое хранилище после переключения не совпадает с files_state."
            )

    def _finalize_restored_database(
        self,
        *,
        backup_id: uuid.UUID,
        target_metadata: dict[str, Any],
        actor_id: uuid.UUID,
        safety: SafetyBackup,
        ip_address: str | None,
    ) -> RestoreResult:
        restored_at = datetime.now(UTC)
        with self.session_factory() as session:
            stale_backups = session.scalars(
                select(Backup).where(
                    Backup.status.in_(
                        [BackupStatus.IN_PROGRESS, BackupStatus.RESTORING]
                    )
                )
            ).all()
            for backup in stale_backups:
                backup.status = BackupStatus.FAILED
                backup.error_message = (
                    "Активный статус унаследован из дампа и нормализован "
                    "после восстановления; архив не удалён."
                )
            target = session.get(Backup, backup_id)
            if target is None:
                raise BackupServiceError(
                    "Выбранный backup отсутствует в восстановленной БД."
                )
            target.archive_path = target_metadata["archive_path"]
            target.size_bytes = target_metadata["size_bytes"]
            target.sha256 = target_metadata["sha256"]
            target.completed_at = target_metadata["completed_at"]
            target.status = BackupStatus.RESTORED
            target.restored_at = restored_at
            target.error_message = None

            actor_exists = session.get(User, actor_id) is not None
            safety_creator_id = actor_id if actor_exists else target.created_by
            if session.get(Backup, safety.id) is None:
                safety_backup = Backup(
                    id=safety.id,
                    backup_type=BackupType.FULL,
                    parent_id=None,
                    status=BackupStatus.COMPLETED,
                    archive_path=safety.archive_path,
                    size_bytes=safety.size_bytes,
                    sha256=safety.sha256,
                    format_version=FORMAT_VERSION,
                    created_by=safety_creator_id,
                    created_at=safety.created_at,
                    completed_at=safety.completed_at,
                )
                session.add(safety_backup)
            record_audit(
                session,
                user_id=actor_id if actor_exists else None,
                action="backup.restore_finalized",
                entity_type="backup",
                entity_id=str(backup_id),
                details={
                    "safety_backup_id": str(safety.id),
                    "safety_creator_substituted": not actor_exists,
                    "normalized_inherited_active_statuses": len(stale_backups),
                },
                ip_address=ip_address,
            )
            session.commit()
            if has_active_operation(session):
                raise BackupServiceError(
                    "После восстановления осталась активная операция backup/restore."
                )
        return RestoreResult(
            backup_id=backup_id,
            backup_created_at=target_metadata["created_at"],
            safety_backup_id=safety.id,
            restored_at=restored_at,
            reindex_completed=True,
        )

    def _reindex(self, *, actor_id: uuid.UUID, ip_address: str | None) -> None:
        with self.session_factory() as session:
            actor = session.get(User, actor_id)
            reindex_with_audit(
                session,
                self.search_service,
                actor=actor,
                ip_address=ip_address,
            )
            self.search_service.verify_index_matches_database(session)

    def _record_restore_result(
        self,
        *,
        backup_id: uuid.UUID,
        actor_id: uuid.UUID,
        result: RestoreResult,
        status_value: str,
        ip_address: str | None,
    ) -> None:
        with self.session_factory() as session:
            actor_exists = session.get(User, actor_id) is not None
            if status_value == "reindex_failed":
                target = session.get(Backup, backup_id)
                if target is None:
                    raise BackupServiceError(
                        "Восстановленный backup отсутствует при фиксации reindex."
                    )
                target.error_message = REINDEX_REQUIRED_ERROR
            record_audit(
                session,
                user_id=actor_id if actor_exists else None,
                action="backup.restore_finished",
                entity_type="backup",
                entity_id=str(backup_id),
                details={
                    "status": status_value,
                    "database_restored": True,
                    "files_restored": True,
                    "reindex_completed": result.reindex_completed,
                    "safety_backup_id": str(result.safety_backup_id),
                },
                ip_address=ip_address,
            )
            session.commit()

    def _run_pg_restore(self, dump_path: Path) -> None:
        command = [
            "pg_restore",
            "--clean",
            "--if-exists",
            "--no-owner",
            "--no-privileges",
            "--exit-on-error",
            "--single-transaction",
            f"--host={self.database.host}",
            f"--port={self.database.port}",
            f"--username={self.database.user}",
            f"--dbname={self.database.name}",
            str(dump_path),
        ]
        environment = os.environ.copy()
        environment["PGPASSWORD"] = self.database.password
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=self.pg_restore_timeout_seconds,
                check=False,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise BackupServiceError(
                "Утилита pg_restore недоступна в контейнере приложения.", 503
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise BackupServiceError(
                "Восстановление PostgreSQL превысило допустимое время.", 503
            ) from exc
        if completed.returncode != 0:
            raise BackupServiceError(
                f"pg_restore завершился с ошибкой (код {completed.returncode}); "
                "транзакция PostgreSQL откачена.",
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    def _safety_snapshot(self, backup: Backup) -> SafetyBackup:
        if (
            backup.status != BackupStatus.COMPLETED
            or backup.archive_path is None
            or backup.size_bytes is None
            or backup.sha256 is None
            or backup.completed_at is None
        ):
            raise BackupServiceError("Защитный full backup не завершён.")
        path = self.backup_service.get_archive_path(backup)
        if not path.is_file() or sha256_file(path) != backup.sha256:
            raise BackupServiceError("Защитный full backup не прошёл контроль SHA-256.")
        return SafetyBackup(
            id=backup.id,
            archive_path=backup.archive_path,
            size_bytes=backup.size_bytes,
            sha256=backup.sha256,
            created_at=backup.created_at,
            completed_at=backup.completed_at,
        )

    def _mark_restore_failed(
        self,
        *,
        backup_id: uuid.UUID,
        actor_id: uuid.UUID,
        original_status: BackupStatus,
        exc: Exception,
        rollback_error: bool,
        ip_address: str | None,
    ) -> None:
        message = str(self._safe_error(exc, "Восстановление не выполнено."))
        with self.session_factory() as session:
            session.rollback()
            target = session.get(Backup, backup_id)
            if target is not None and target.status == BackupStatus.RESTORING:
                target.status = original_status
                target.error_message = message[:500]
            actor_exists = session.get(User, actor_id) is not None
            record_audit(
                session,
                user_id=actor_id if actor_exists else None,
                action="backup.restore_finished",
                entity_type="backup",
                entity_id=str(backup_id),
                details={
                    "status": "failed",
                    "reason": message[:500],
                    "database_restored": False,
                    "files_rollback_failed": rollback_error,
                },
                ip_address=ip_address,
            )
            session.commit()

    def _record_preflight_failure(
        self,
        session: Session,
        *,
        actor_id: uuid.UUID,
        backup_id: uuid.UUID,
        exc: Exception,
        ip_address: str | None,
    ) -> None:
        session.rollback()
        record_audit(
            session,
            user_id=actor_id,
            action="backup.restore_finished",
            entity_type="backup",
            entity_id=str(backup_id),
            details={
                "status": "preflight_failed",
                "reason": str(self._safe_error(exc, "Preflight не пройден."))[:500],
                "database_restored": False,
                "files_restored": False,
            },
            ip_address=ip_address,
        )
        session.commit()

    def _dispose_connections(self) -> None:
        bind = self.session_factory.kw.get("bind")
        if bind is not None:
            bind.dispose()

    @staticmethod
    def _entries(manifest: dict[str, Any], key: str) -> list[FileEntry]:
        try:
            return [parse_file_entry(value) for value in manifest[key]]
        except (KeyError, ArchiveError) as exc:
            raise BackupServiceError(
                "Manifest содержит некорректный список файлов."
            ) from exc

    @staticmethod
    def _ensure_admin(actor: User) -> None:
        if not actor.is_active or actor.role != UserRole.ADMIN:
            raise BackupServiceError(
                "Восстановление доступно только активному администратору.", 403
            )

    @staticmethod
    def _safe_error(exc: Exception, fallback: str) -> Exception:
        if isinstance(exc, BackupServiceError):
            return exc
        if isinstance(exc, ArchiveError | FileStorageError):
            return BackupServiceError(str(exc))
        logger.error("Restore operation failed: %s", type(exc).__name__)
        return BackupServiceError(fallback, status.HTTP_503_SERVICE_UNAVAILABLE)


def get_restore_service() -> RestoreService:
    from app.services.backups.service import get_backup_service
    from app.services.search import get_search_service
    from app.services.storage import get_file_storage

    settings = get_settings()
    return RestoreService(
        backup_service=get_backup_service(),
        file_storage=get_file_storage(),
        search_service=get_search_service(),
        session_factory=get_session_factory(),
        pg_restore_timeout_seconds=settings.backup.pg_restore_timeout_seconds,
    )
