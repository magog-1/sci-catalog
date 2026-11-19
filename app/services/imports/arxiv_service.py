import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.category import Category
from app.models.data_object import DataObject, SourceType
from app.models.department import Department
from app.models.import_job import ImportJob, ImportSourceType
from app.models.user import User
from app.services.catalog import create_object
from app.services.governance import run_automatic_governance_analysis
from app.services.imports.arxiv import ArxivWork, parse_arxiv_feed
from app.services.imports.client import ExternalHttpClient, ExternalSourceError
from app.services.imports.jobs import (
    ImportValidationError,
    add_job_message,
    fail_import_job,
    finish_import_job,
    record_job_outcome,
    safe_error_message,
    start_import_job,
)
from app.services.search import SearchService, sync_objects_after_commit
from app.services.storage import FileStorage

ARXIV_API_URL = "https://export.arxiv.org/api/query"
DEFAULT_DEPARTMENT = "Вычислительные методы"
CATEGORY_RE = re.compile(r"^[a-z][a-z-]*(?:\.[A-Za-z-]+)?$")
EXPLICIT_ID_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9./-]{0,199}?v[1-9][0-9]*$"
)


def department_for_arxiv_category(category: str) -> str:
    normalized = category.strip().lower()
    root = normalized.split(".", 1)[0]
    if root in {"cs", "stat"}:
        return "Анализ данных"
    if root == "q-bio":
        return "Биоинформатика"
    if root in {
        "astro-ph",
        "cond-mat",
        "gr-qc",
        "hep-ex",
        "hep-lat",
        "hep-ph",
        "hep-th",
        "math-ph",
        "nucl-ex",
        "nucl-th",
        "physics",
        "quant-ph",
    }:
        return "Физика и астрономия"
    if root == "math":
        return "Вычислительные методы"
    return DEFAULT_DEPARTMENT


def arxiv_request_params(
    *, query: str, category: str, limit: int
) -> dict[str, Any]:
    normalized_query = query.strip()
    normalized_category = category.strip()
    if bool(normalized_query) == bool(normalized_category):
        raise ImportValidationError("Укажите либо поисковый запрос, либо категорию.")
    if normalized_category and not CATEGORY_RE.fullmatch(normalized_category):
        raise ImportValidationError("Укажите корректную категорию arXiv.")
    if len(normalized_query) > 500 or len(normalized_category) > 100:
        raise ImportValidationError("Параметры запроса arXiv слишком длинные.")
    params: dict[str, Any] = {"start": 0, "max_results": limit}
    if normalized_category:
        params.update(
            {
                "search_query": f"cat:{normalized_category}",
                "sortBy": "relevance",
                "sortOrder": "descending",
            }
        )
    elif EXPLICIT_ID_RE.fullmatch(normalized_query):
        params["id_list"] = normalized_query
    else:
        params.update(
            {
                "search_query": normalized_query,
                "sortBy": "relevance",
                "sortOrder": "descending",
            }
        )
    return params


def catalog_references(
    session: Session, *, primary_category: str
) -> tuple[Department, Category]:
    department_name = department_for_arxiv_category(primary_category)
    department = session.scalar(
        select(Department).where(
            Department.name == department_name, Department.is_active.is_(True)
        )
    )
    if department is None:
        department = session.scalar(
            select(Department).where(
                Department.name == DEFAULT_DEPARTMENT,
                Department.is_active.is_(True),
            )
        )
    category = session.scalar(
        select(Category).where(
            Category.name == "Препринт", Category.is_active.is_(True)
        )
    )
    if department is None or category is None:
        raise ImportValidationError(
            "Справочники каталога не заполнены. Выполните команду seed_catalog."
        )
    return department, category


def import_arxiv_version(
    session: Session,
    storage: FileStorage,
    http_client: ExternalHttpClient,
    *,
    actor: User,
    work: ArxivWork,
    version: int,
    download_pdf: bool,
    allow_file_download: bool,
    ip_address: str | None,
) -> tuple[str, bool, list[uuid.UUID]]:
    external_id = f"{work.base_id}v{version}"
    stored_path = None
    try:
        existing = session.scalar(
            select(DataObject).where(
                DataObject.source_type == SourceType.ARXIV,
                DataObject.external_id == external_id,
            )
        )
        if existing is not None:
            session.commit()
            return "skipped", False, []
        if download_pdf and not allow_file_download:
            raise ExternalSourceError("Достигнут лимит загружаемых PDF для задания.")
        content = None
        if download_pdf:
            pdf_url = work.pdf_url.replace(work.external_id, external_id)
            content = http_client.download_pdf(
                pdf_url, max_bytes=storage.max_upload_size_bytes
            )
        siblings = list(
            session.scalars(
                select(DataObject).where(
                    DataObject.source_type == SourceType.ARXIV,
                    DataObject.source_metadata["arxiv_id"].astext == work.base_id,
                )
            ).all()
        )
        is_current = not siblings or version > max(
            sibling.version_number for sibling in siblings
        )
        changed_object_ids = []
        if is_current:
            for sibling in siblings:
                if sibling.is_current:
                    sibling.is_current = False
                    changed_object_ids.append(sibling.id)
            session.flush()
        version_group_id = (
            siblings[0].version_group_id if siblings else uuid.uuid4()
        )
        department, category = catalog_references(
            session, primary_category=work.primary_category
        )
        data_object = create_object(
            session,
            storage,
            actor=actor,
            content=content,
            filename=f"{external_id.replace('/', '_')}.pdf" if content else None,
            ip_address=ip_address,
            source_type=SourceType.ARXIV,
            external_id=external_id,
            source_metadata={"arxiv_id": work.base_id},
            version_group_id=version_group_id,
            version_number=version,
            is_current=is_current,
            title=work.title,
            description=work.description or "",
            object_type="preprint",
            department_id=str(department.id),
            category_id=str(category.id),
            owner_id=str(actor.id),
            doi=work.doi or "",
            source_url=f"https://arxiv.org/abs/{external_id}",
            publication_date=(
                work.content_date.isoformat() if work.content_date else ""
            ),
            language="en",
            authors=work.authors,
            tags=work.categories,
        )
        stored_path = data_object.stored_path
        session.commit()
        changed_object_ids.append(data_object.id)
        return "success", content is not None, changed_object_ids
    except Exception:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        raise


def run_arxiv_import(
    session: Session,
    storage: FileStorage,
    http_client: ExternalHttpClient,
    search: SearchService,
    *,
    actor: User,
    query: str = "",
    category: str = "",
    limit: int = 25,
    download_pdf: bool = False,
    include_previous_versions: bool = False,
    max_files: int | None = None,
    ip_address: str | None = None,
) -> ImportJob:
    settings = get_settings().imports
    if not 1 <= limit <= settings.max_records:
        raise ImportValidationError(
            f"Лимит записей должен быть от 1 до {settings.max_records}."
        )
    file_limit = max_files if max_files is not None else settings.max_files
    if not 1 <= file_limit <= settings.max_files:
        raise ImportValidationError(
            f"Лимит PDF должен быть от 1 до {settings.max_files}."
        )
    request_params = arxiv_request_params(query=query, category=category, limit=limit)
    parameters = {
        "query": query.strip(),
        "category": category.strip(),
        "limit": limit,
        "download_pdf": download_pdf,
        "include_previous_versions": include_previous_versions,
        "max_files": file_limit,
    }
    job = start_import_job(
        session,
        source_type=ImportSourceType.ARXIV,
        actor=actor,
        parameters=parameters,
        ip_address=ip_address,
    )
    try:
        feed = parse_arxiv_feed(
            http_client.get_text(ARXIV_API_URL, params=request_params)
        )
        catalog_references(session, primary_category=DEFAULT_DEPARTMENT)
        session.commit()
    except Exception as exc:
        return fail_import_job(
            session, job, actor=actor, ip_address=ip_address, exc=exc
        )

    for error in feed.errors:
        record_job_outcome(
            session, job, outcome="error", record="entry", message=error
        )
    downloaded_files = 0
    changed_object_ids: list[uuid.UUID] = []
    for work in feed.works[:limit]:
        versions = (
            list(range(1, work.version + 1))
            if include_previous_versions
            else [work.version]
        )
        for version in versions:
            try:
                outcome, downloaded, changed_ids = import_arxiv_version(
                    session,
                    storage,
                    http_client,
                    actor=actor,
                    work=work,
                    version=version,
                    download_pdf=download_pdf,
                    allow_file_download=downloaded_files < file_limit,
                    ip_address=ip_address,
                )
                downloaded_files += int(downloaded)
                changed_object_ids.extend(changed_ids)
                record_job_outcome(
                    session,
                    job,
                    outcome=outcome,
                    record=f"{work.base_id}v{version}",
                    message=(
                        "Эта версия уже присутствует в каталоге."
                        if outcome == "skipped"
                        else None
                    ),
                )
                if outcome == "success" and not run_automatic_governance_analysis(
                    session,
                    object_id=changed_ids[-1],
                    actor=actor,
                    ip_address=ip_address,
                ):
                    add_job_message(
                        job,
                        record=f"{work.base_id}v{version}",
                        message=(
                            "Объект сохранён, но проверка качества или анализ "
                            "дубликатов не завершились."
                        ),
                    )
                    session.commit()
            except Exception as exc:
                record_job_outcome(
                    session,
                    job,
                    outcome="error",
                    record=f"{work.base_id}v{version}",
                    message=safe_error_message(exc),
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
