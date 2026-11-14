import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.catalog import CatalogServiceError
from app.services.imports.client import ExternalSourceError
from app.services.storage import FileStorageError

IMPORT_PAGE_SIZE = 25
MAX_JOB_MESSAGES = 20


class ImportValidationError(ValueError):
    pass


def ensure_can_import(actor: User) -> None:
    if not actor.is_active or actor.role not in {
        UserRole.OWNER,
        UserRole.STEWARD,
        UserRole.ADMIN,
    }:
        raise ImportValidationError("У вас недостаточно прав для запуска импорта.")


def start_import_job(
    session: Session,
    *,
    source_type: ImportSourceType,
    actor: User,
    parameters: dict[str, Any],
    ip_address: str | None,
) -> ImportJob:
    ensure_can_import(actor)
    job = ImportJob(
        source_type=source_type,
        status=ImportJobStatus.PENDING,
        parameters=parameters,
        created_by=actor.id,
    )
    session.add(job)
    session.flush()
    record_audit(
        session,
        user_id=actor.id,
        action="import.started",
        entity_type="import_job",
        entity_id=str(job.id),
        details={"source_type": source_type.value, "parameters": parameters},
        ip_address=ip_address,
    )
    job.status = ImportJobStatus.RUNNING
    job.started_at = datetime.now(UTC)
    session.commit()
    return job


def add_job_message(
    job: ImportJob, *, record: str, message: str, kind: str = "error"
) -> None:
    messages = list(job.error_details)
    if len(messages) < MAX_JOB_MESSAGES:
        messages.append(
            {"record": record[:255], "message": message[:500], "kind": kind}
        )
        job.error_details = messages


def safe_error_message(exc: Exception) -> str:
    if isinstance(exc, ExternalSourceError | CatalogServiceError | FileStorageError):
        return str(exc)
    return "Не удалось обработать запись внешнего источника."


def record_job_outcome(
    session: Session,
    job: ImportJob,
    *,
    outcome: str,
    record: str,
    message: str | None = None,
) -> None:
    job.total_count += 1
    if outcome == "success":
        job.success_count += 1
    elif outcome == "skipped":
        job.skipped_count += 1
    else:
        job.error_count += 1
    if message:
        add_job_message(
            job,
            record=record,
            message=message,
            kind="skipped" if outcome == "skipped" else "error",
        )
    session.commit()


def finish_import_job(
    session: Session,
    job: ImportJob,
    *,
    actor: User,
    ip_address: str | None,
    failed: bool = False,
) -> ImportJob:
    if failed:
        job.status = ImportJobStatus.FAILED
    elif job.error_count or any(
        item.get("kind") == "error" for item in job.error_details
    ):
        job.status = ImportJobStatus.COMPLETED_WITH_ERRORS
    else:
        job.status = ImportJobStatus.COMPLETED
    job.finished_at = datetime.now(UTC)
    record_audit(
        session,
        user_id=actor.id,
        action="import.completed",
        entity_type="import_job",
        entity_id=str(job.id),
        details={
            "source_type": job.source_type.value,
            "status": job.status.value,
            "total_count": job.total_count,
            "success_count": job.success_count,
            "skipped_count": job.skipped_count,
            "error_count": job.error_count,
        },
        ip_address=ip_address,
    )
    session.commit()
    return job


def fail_import_job(
    session: Session,
    job: ImportJob,
    *,
    actor: User,
    ip_address: str | None,
    exc: Exception,
) -> ImportJob:
    session.rollback()
    job.error_count += 1
    add_job_message(job, record="request", message=safe_error_message(exc))
    return finish_import_job(
        session, job, actor=actor, ip_address=ip_address, failed=True
    )


def list_import_jobs(
    session: Session, *, page: int
) -> tuple[list[ImportJob], int]:
    total = session.scalar(select(func.count(ImportJob.id))) or 0
    jobs = session.scalars(
        select(ImportJob)
        .options(joinedload(ImportJob.creator))
        .order_by(ImportJob.created_at.desc(), ImportJob.id)
        .offset((page - 1) * IMPORT_PAGE_SIZE)
        .limit(IMPORT_PAGE_SIZE)
    ).all()
    return list(jobs), total


def get_import_job(session: Session, job_id: uuid.UUID) -> ImportJob | None:
    return session.scalar(
        select(ImportJob)
        .options(joinedload(ImportJob.creator))
        .where(ImportJob.id == job_id)
    )
