import hashlib
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.import_job import ImportJob, ImportSourceType
from app.models.user import User
from app.services.audit import record_audit
from app.services.catalog import create_object, normalize_doi
from app.services.governance import run_automatic_governance_analysis
from app.services.imports.client import ExternalHttpClient
from app.services.imports.jobs import (
    ImportValidationError,
    add_job_message,
    fail_import_job,
    finish_import_job,
    record_job_outcome,
    safe_error_message,
    start_import_job,
)
from app.services.imports.openalex import (
    OpenAlexMatchError,
    OpenAlexWork,
    find_openalex_work,
)
from app.services.search import SearchService, sync_objects_after_commit
from app.services.storage import FileStorage


def select_arxiv_objects(
    session: Session, *, object_ids: list[uuid.UUID] | None, limit: int
) -> list[DataObject]:
    if object_ids:
        objects = list(
            session.scalars(
                select(DataObject).where(
                    DataObject.id.in_(object_ids),
                    DataObject.source_type == SourceType.ARXIV,
                    DataObject.status != ObjectStatus.DELETED,
                )
            ).all()
        )
        if len(objects) != len(set(object_ids)):
            raise ImportValidationError(
                "Выберите существующие объекты arXiv для обогащения."
            )
        by_id = {data_object.id: data_object for data_object in objects}
        return [by_id[object_id] for object_id in dict.fromkeys(object_ids)]
    return list(
        session.scalars(
            select(DataObject)
            .where(
                DataObject.source_type == SourceType.ARXIV,
                DataObject.status == ObjectStatus.ACTIVE,
                DataObject.is_current.is_(True),
            )
            .order_by(DataObject.created_at.desc(), DataObject.id)
            .limit(limit)
        ).all()
    )


def enrich_object(
    session: Session,
    *,
    data_object: DataObject,
    work: OpenAlexWork,
    actor: User,
    ip_address: str | None,
) -> bool:
    changed_fields = []
    if not data_object.doi and work.doi:
        data_object.doi = work.doi
        data_object.normalized_doi = normalize_doi(work.doi)
        changed_fields.append("doi")
    if data_object.publication_date is None and work.publication_date:
        data_object.publication_date = work.publication_date
        changed_fields.append("publication_date")
    if not data_object.language and work.language:
        data_object.language = work.language
        changed_fields.append("language")
    source_metadata = dict(data_object.source_metadata)
    if not source_metadata.get("openalex_work_id"):
        source_metadata["openalex_work_id"] = work.work_id
        data_object.source_metadata = source_metadata
        changed_fields.append("openalex_work_id")
    if not changed_fields:
        return False
    record_audit(
        session,
        user_id=actor.id,
        action="object.enriched",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={"changed_fields": changed_fields, "openalex_work_id": work.work_id},
        ip_address=ip_address,
    )
    return True


def alternative_external_id(work: OpenAlexWork) -> str:
    assert work.pdf_location is not None
    location_key = work.pdf_location.location_id or work.pdf_location.pdf_url
    digest = hashlib.sha256(location_key.encode("utf-8")).hexdigest()[:20]
    return f"{work.work_id}:{digest}"


def import_alternative(
    session: Session,
    storage: FileStorage,
    http_client: ExternalHttpClient,
    *,
    original: DataObject,
    work: OpenAlexWork,
    actor: User,
    ip_address: str | None,
) -> tuple[str, uuid.UUID | None]:
    if work.pdf_location is None:
        return "skipped", None
    external_id = alternative_external_id(work)
    stored_path = None
    try:
        existing = session.scalar(
            select(DataObject).where(
                DataObject.source_type == SourceType.OPENALEX,
                DataObject.external_id == external_id,
            )
        )
        if existing is not None:
            session.commit()
            return "skipped", None
        content = http_client.download_pdf(
            work.pdf_location.pdf_url, max_bytes=storage.max_upload_size_bytes
        )
        data_object = create_object(
            session,
            storage,
            actor=actor,
            content=content,
            filename=f"openalex_{digest_for_filename(external_id)}.pdf",
            ip_address=ip_address,
            source_type=SourceType.OPENALEX,
            external_id=external_id,
            source_metadata={
                "openalex_work_id": work.work_id,
                "openalex_location_id": work.pdf_location.location_id,
                "pdf_url": work.pdf_location.pdf_url,
            },
            version_group_id=uuid.uuid4(),
            version_number=1,
            is_current=True,
            allow_inherited_owner=True,
            title=work.title or original.title,
            description=original.description or "",
            object_type="article",
            department_id=str(original.department_id),
            category_id=str(original.category_id),
            owner_id=str(original.owner_id),
            doi=work.doi or original.doi or "",
            source_url=(
                work.pdf_location.landing_page_url or work.pdf_location.pdf_url
            ),
            publication_date=(
                (work.publication_date or original.publication_date).isoformat()
                if work.publication_date or original.publication_date
                else ""
            ),
            language=work.language or original.language or "",
            authors=work.authors or original.authors,
            tags=original.tags,
        )
        stored_path = data_object.stored_path
        session.commit()
        return "success", data_object.id
    except Exception:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        raise


def digest_for_filename(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:20]


def run_openalex_enrichment(
    session: Session,
    storage: FileStorage,
    http_client: ExternalHttpClient,
    search: SearchService,
    *,
    actor: User,
    object_ids: list[uuid.UUID] | None = None,
    limit: int = 25,
    download_alternatives: bool = False,
    max_files: int | None = None,
    ip_address: str | None = None,
) -> ImportJob:
    settings = get_settings().imports
    if not 1 <= limit <= settings.max_records:
        raise ImportValidationError(
            f"Лимит записей должен быть от 1 до {settings.max_records}."
        )
    if object_ids and len(set(object_ids)) > limit:
        raise ImportValidationError("Количество выбранных объектов превышает лимит.")
    file_limit = max_files if max_files is not None else settings.max_files
    if not 1 <= file_limit <= settings.max_files:
        raise ImportValidationError(
            f"Лимит PDF должен быть от 1 до {settings.max_files}."
        )
    parameters = {
        "object_ids": [str(object_id) for object_id in object_ids or []],
        "limit": limit,
        "download_alternatives": download_alternatives,
        "max_files": file_limit,
    }
    job = start_import_job(
        session,
        source_type=ImportSourceType.OPENALEX,
        actor=actor,
        parameters=parameters,
        ip_address=ip_address,
    )
    try:
        objects = select_arxiv_objects(session, object_ids=object_ids, limit=limit)
        session.commit()
    except Exception as exc:
        return fail_import_job(
            session, job, actor=actor, ip_address=ip_address, exc=exc
        )

    downloaded_files = 0
    changed_object_ids: list[uuid.UUID] = []
    for selected in objects:
        work = None
        try:
            work = find_openalex_work(
                http_client,
                doi=selected.normalized_doi or selected.doi,
                arxiv_external_id=selected.external_id or "",
                mailto=settings.openalex_mailto,
            )
        except OpenAlexMatchError as exc:
            record_job_outcome(
                session,
                job,
                outcome="skipped",
                record=selected.external_id or str(selected.id),
                message=str(exc),
            )
            continue
        except Exception as exc:
            record_job_outcome(
                session,
                job,
                outcome="error",
                record=selected.external_id or str(selected.id),
                message=safe_error_message(exc),
            )
            continue

        try:
            original = session.get(DataObject, selected.id)
            if original is None:
                raise ImportValidationError("Исходный объект больше недоступен.")
            changed = enrich_object(
                session,
                data_object=original,
                work=work,
                actor=actor,
                ip_address=ip_address,
            )
            session.commit()
            if changed:
                changed_object_ids.append(original.id)
            record_job_outcome(
                session,
                job,
                outcome="success" if changed else "skipped",
                record=selected.external_id or str(selected.id),
                message=None if changed else "Дополняемые поля уже заполнены.",
            )
            if changed and not run_automatic_governance_analysis(
                session,
                object_id=original.id,
                actor=actor,
                ip_address=ip_address,
            ):
                add_job_message(
                    job,
                    record=selected.external_id or str(selected.id),
                    message=(
                        "Метаданные сохранены, но проверка качества или анализ "
                        "дубликатов не завершились."
                    ),
                )
                session.commit()
        except Exception as exc:
            session.rollback()
            record_job_outcome(
                session,
                job,
                outcome="error",
                record=selected.external_id or str(selected.id),
                message=safe_error_message(exc),
            )
            continue

        if not download_alternatives:
            continue
        if work.pdf_location is None:
            record_job_outcome(
                session,
                job,
                outcome="skipped",
                record=work.work_id,
                message="OpenAlex не предоставил доступный PDF.",
            )
            continue
        if downloaded_files >= file_limit:
            record_job_outcome(
                session,
                job,
                outcome="error",
                record=work.work_id,
                message="Достигнут лимит загружаемых PDF для задания.",
            )
            continue
        try:
            original = session.get(DataObject, selected.id)
            if original is None:
                raise ImportValidationError("Исходный объект больше недоступен.")
            outcome, alternative_id = import_alternative(
                session,
                storage,
                http_client,
                original=original,
                work=work,
                actor=actor,
                ip_address=ip_address,
            )
            downloaded_files += int(outcome == "success")
            if alternative_id is not None:
                changed_object_ids.append(alternative_id)
            record_job_outcome(
                session,
                job,
                outcome=outcome,
                record=work.work_id,
                message=(
                    "Альтернативная версия уже присутствует в каталоге."
                    if outcome == "skipped"
                    else None
                ),
            )
            if alternative_id is not None and not run_automatic_governance_analysis(
                session,
                object_id=alternative_id,
                actor=actor,
                ip_address=ip_address,
            ):
                add_job_message(
                    job,
                    record=work.work_id,
                    message=(
                        "Альтернативный объект сохранён, но проверка качества "
                        "или анализ дубликатов не завершились."
                    ),
                )
                session.commit()
        except Exception as exc:
            record_job_outcome(
                session,
                job,
                outcome="error",
                record=work.work_id,
                message=(
                    "Метаданные сохранены; PDF не загружен: "
                    f"{safe_error_message(exc)}"
                ),
            )
    if not sync_objects_after_commit(
        session, search, changed_object_ids, bulk_refresh=True
    ):
        add_job_message(
            job,
            record="search",
            message=(
                "Объекты сохранены в PostgreSQL, но поисковый индекс не обновлён. "
                "Выполните полную переиндексацию."
            ),
        )
        session.commit()
    return finish_import_job(session, job, actor=actor, ip_address=ip_address)
