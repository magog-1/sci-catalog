import math
import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.config import get_settings
from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.import_job import ImportJob
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.imports.arxiv_service import run_arxiv_import
from app.services.imports.client import ExternalHttpClient, get_external_http_client
from app.services.imports.jobs import (
    IMPORT_PAGE_SIZE,
    ImportValidationError,
    get_import_job,
    list_import_jobs,
)
from app.services.imports.openalex_service import run_openalex_enrichment
from app.services.search import SearchService, get_search_service
from app.services.storage import FileStorage, get_file_storage
from app.ui import render_template

router = APIRouter(prefix="/imports", tags=["imports"])
ImportUserDep = Annotated[
    User, Depends(require_roles(UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN))
]
StorageDep = Annotated[FileStorage, Depends(get_file_storage)]
ExternalClientDep = Annotated[ExternalHttpClient, Depends(get_external_http_client)]
SearchDep = Annotated[SearchService, Depends(get_search_service)]


def render_import_list(
    request: Request,
    session: Session,
    *,
    page: int = 1,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    jobs, total = list_import_jobs(session, page=page)
    return render_template(
        request,
        "imports/list.html",
        {
            "page_title": "Импорт",
            "jobs": jobs,
            "total": total,
            "page": page,
            "total_pages": max(1, math.ceil(total / IMPORT_PAGE_SIZE)),
            "error": error,
            "import_limits": get_settings().imports,
        },
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse)
def imports_list(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    page: Annotated[int, Query(ge=1)] = 1,
) -> HTMLResponse:
    return render_import_list(request, session, page=page)


def ensure_ui_limit(limit: int) -> None:
    maximum = get_settings().imports.ui_max_records
    if not 1 <= limit <= maximum:
        raise ImportValidationError(
            f"Для веб-интерфейса лимит записей — от 1 до {maximum}."
        )


@router.post(
    "/arxiv",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def start_arxiv_import(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    http_client: ExternalClientDep,
    search: SearchDep,
    actor: ImportUserDep,
    query: Annotated[str, Form()] = "",
    category: Annotated[str, Form()] = "",
    limit: Annotated[int, Form()] = 25,
    max_files: Annotated[int, Form()] = 25,
    download_pdf: Annotated[bool, Form()] = False,
    include_previous_versions: Annotated[bool, Form()] = False,
    confirm_download: Annotated[bool, Form()] = False,
) -> HTMLResponse | RedirectResponse:
    try:
        ensure_ui_limit(limit)
        if download_pdf and not confirm_download:
            raise ImportValidationError(
                "Подтвердите загрузку файлов из внешнего источника."
            )
        job = run_arxiv_import(
            session,
            storage,
            http_client,
            search,
            actor=actor,
            query=query,
            category=category,
            limit=limit,
            max_files=max_files,
            download_pdf=download_pdf,
            include_previous_versions=include_previous_versions,
            ip_address=client_ip(request),
        )
    except ImportValidationError as exc:
        session.rollback()
        return render_import_list(
            request,
            session,
            error=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(
        f"/imports/{job.id}", status_code=status.HTTP_303_SEE_OTHER
    )


def parse_object_ids(value: str) -> list[uuid.UUID] | None:
    if not value.strip():
        return None
    try:
        return [
            uuid.UUID(item)
            for item in re.split(r"[\s,]+", value.strip())
            if item
        ]
    except ValueError as exc:
        raise ImportValidationError(
            "Идентификаторы объектов должны быть UUID через пробел или запятую."
        ) from exc


@router.post(
    "/openalex",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def start_openalex_enrichment(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    http_client: ExternalClientDep,
    search: SearchDep,
    actor: ImportUserDep,
    object_ids: Annotated[str, Form()] = "",
    limit: Annotated[int, Form()] = 25,
    max_files: Annotated[int, Form()] = 25,
    download_alternatives: Annotated[bool, Form()] = False,
    confirm_download: Annotated[bool, Form()] = False,
) -> HTMLResponse | RedirectResponse:
    try:
        ensure_ui_limit(limit)
        if download_alternatives and not confirm_download:
            raise ImportValidationError(
                "Подтвердите загрузку файлов из внешнего источника."
            )
        job = run_openalex_enrichment(
            session,
            storage,
            http_client,
            search,
            actor=actor,
            object_ids=parse_object_ids(object_ids),
            limit=limit,
            max_files=max_files,
            download_alternatives=download_alternatives,
            ip_address=client_ip(request),
        )
    except ImportValidationError as exc:
        session.rollback()
        return render_import_list(
            request,
            session,
            error=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    return RedirectResponse(
        f"/imports/{job.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{job_id}", response_class=HTMLResponse)
def import_job_details(
    request: Request,
    session: SessionDep,
    user: CurrentUserDep,
    job_id: uuid.UUID,
) -> HTMLResponse:
    job = get_import_job(session, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return job_details_response(request, job)


def job_details_response(request: Request, job: ImportJob) -> HTMLResponse:
    return render_template(
        request,
        "imports/detail.html",
        {"page_title": "Задание импорта", "job": job},
    )
