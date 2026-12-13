import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.database import get_session_factory
from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.catalog import (
    CatalogServiceError,
    ObjectPermissionError,
    change_object_status,
)
from app.services.retention_rules import expired_retention_filters
from app.services.search import (
    SearchService,
    get_search_service,
    sync_objects_after_commit,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetentionObjectError:
    object_id: uuid.UUID
    message: str


@dataclass(frozen=True)
class RetentionRunResult:
    candidate_count: int = 0
    archived_count: int = 0
    errors: tuple[RetentionObjectError, ...] = ()
    skipped_reason: str | None = None


class RetentionArchiveRunner:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        search_service: SearchService,
    ) -> None:
        self.session_factory = session_factory
        self.search_service = search_service
        self._run_lock = threading.Lock()

    def run(
        self,
        *,
        actor: User | None = None,
        ip_address: str | None = None,
        now: datetime | None = None,
    ) -> RetentionRunResult:
        if actor is not None and actor.role != UserRole.ADMIN:
            raise ObjectPermissionError(
                "Применять правила retention вручную может только admin."
            )
        if not self._run_lock.acquire(blocking=False):
            return RetentionRunResult(
                skipped_reason="Другой проход retention уже выполняется."
            )
        try:
            return self._run(
                actor=actor,
                ip_address=ip_address,
                evaluation_date=(now or datetime.now(UTC)).date(),
            )
        finally:
            self._run_lock.release()

    def _run(
        self,
        *,
        actor: User | None,
        ip_address: str | None,
        evaluation_date: date,
    ) -> RetentionRunResult:
        from app.services.backups import has_active_operation

        with self.session_factory() as session:
            if has_active_operation(session):
                return RetentionRunResult(
                    skipped_reason=(
                        "Проход отложен: выполняется операция backup/restore."
                    )
                )
            candidate_ids = list(
                session.scalars(
                    select(DataObject.id)
                    .where(*expired_retention_filters(evaluation_date))
                    .order_by(DataObject.retention_until, DataObject.id)
                ).all()
            )

        archived_ids: list[uuid.UUID] = []
        errors: list[RetentionObjectError] = []
        skipped_reason = None
        for object_id in candidate_ids:
            with self.session_factory() as session:
                if has_active_operation(session):
                    skipped_reason = (
                        "Проход остановлен: началась операция backup/restore."
                    )
                    break
                data_object = session.scalar(
                    select(DataObject)
                    .where(
                        DataObject.id == object_id,
                        *expired_retention_filters(evaluation_date),
                    )
                    .with_for_update()
                )
                if data_object is None:
                    continue
                try:
                    attached_actor = (
                        session.get(User, actor.id) if actor is not None else None
                    )
                    if actor is not None and (
                        attached_actor is None
                        or not attached_actor.is_active
                        or attached_actor.role != UserRole.ADMIN
                    ):
                        raise ObjectPermissionError(
                            "Учётная запись admin больше не активна "
                            "или не имеет нужной роли."
                        )
                    change_object_status(
                        session,
                        data_object=data_object,
                        actor=attached_actor,
                        new_status=ObjectStatus.ARCHIVED,
                        ip_address=ip_address,
                        automatic_retention=actor is None,
                    )
                    session.commit()
                except CatalogServiceError as exc:
                    session.rollback()
                    errors.append(RetentionObjectError(object_id, str(exc)))
                    logger.warning(
                        "Retention archive rejected for object %s: %s",
                        object_id,
                        type(exc).__name__,
                    )
                    continue
                except Exception as exc:
                    session.rollback()
                    errors.append(
                        RetentionObjectError(
                            object_id, "Не удалось архивировать объект."
                        )
                    )
                    logger.warning(
                        "Retention archive failed for object %s: %s",
                        object_id,
                        type(exc).__name__,
                    )
                    continue

                archived_ids.append(object_id)
                if not sync_objects_after_commit(
                    session, self.search_service, [object_id]
                ):
                    errors.append(
                        RetentionObjectError(
                            object_id,
                            "Объект архивирован, но поисковый индекс не обновлён.",
                        )
                    )

        result = RetentionRunResult(
            candidate_count=len(candidate_ids),
            archived_count=len(archived_ids),
            errors=tuple(errors),
            skipped_reason=skipped_reason,
        )
        if actor is not None or candidate_ids or errors:
            self._record_run(
                result,
                actor=actor,
                ip_address=ip_address,
                evaluation_date=evaluation_date,
            )
        return result

    def _record_run(
        self,
        result: RetentionRunResult,
        *,
        actor: User | None,
        ip_address: str | None,
        evaluation_date: date,
    ) -> None:
        with self.session_factory() as session:
            with session.begin():
                record_audit(
                    session,
                    user_id=actor.id if actor is not None else None,
                    action="retention.archive_run",
                    entity_type="data_object",
                    details={
                        "trigger": "manual" if actor is not None else "automatic",
                        "evaluation_date": evaluation_date.isoformat(),
                        "candidate_count": result.candidate_count,
                        "archived_count": result.archived_count,
                        "error_count": len(result.errors),
                        "error_object_ids": [
                            str(error.object_id) for error in result.errors
                        ],
                        "skipped_reason": result.skipped_reason,
                    },
                    ip_address=ip_address,
                )


class RetentionScheduler:
    def __init__(
        self,
        *,
        enabled: bool,
        interval_seconds: float,
        run: Callable[[], object],
    ) -> None:
        self.enabled = enabled
        self.interval_seconds = interval_seconds
        self.run = run
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        if not self.enabled:
            return False
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name="retention-archive-scheduler",
                daemon=True,
            )
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        if thread is not None and thread.is_alive():
            logger.warning("Retention scheduler did not stop within five seconds")

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run()
            except Exception as exc:
                logger.error("Retention scheduler pass failed: %s", type(exc).__name__)
            if self._stop_event.wait(self.interval_seconds):
                break


@lru_cache
def get_retention_runner() -> RetentionArchiveRunner:
    return RetentionArchiveRunner(
        session_factory=get_session_factory(),
        search_service=get_search_service(),
    )
