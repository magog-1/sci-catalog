import math
import secrets
import uuid
from typing import Annotated
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.access_event import AccessEventType
from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.services.catalog import (
    CatalogServiceError,
    change_object_status,
    create_object,
    ensure_can_edit,
    form_options,
    get_object,
    list_object_versions,
    record_access,
    update_object,
)
from app.services.duplicates import list_object_duplicate_links
from app.services.governance import run_automatic_governance_analysis
from app.services.lifecycle_requests import get_pending_request_for_object
from app.services.lineage import object_lineage
from app.services.quality import (
    can_check_quality,
    list_latest_object_results,
    list_object_quality_history,
)
from app.services.search import (
    SearchParams,
    SearchService,
    SearchServiceError,
    SearchValidationError,
    get_search_service,
    parse_search_params,
    sync_objects_after_commit,
)
from app.services.storage import (
    FileStorage,
    FileStorageError,
    UploadValidationError,
    get_file_storage,
)
from app.ui import (
    OBJECT_TYPE_LABELS,
    SOURCE_TYPE_LABELS,
    render_template,
    set_flash,
)

router = APIRouter(prefix="/objects", tags=["objects"])
StorageDep = Annotated[FileStorage, Depends(get_file_storage)]
SearchDep = Annotated[SearchService, Depends(get_search_service)]
CreateUserDep = Annotated[
    User, Depends(require_roles(UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN))
]
StatusUserDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]


def object_or_404(
    session: Session, object_id: uuid.UUID, *, include_deleted: bool = False
) -> DataObject:
    data_object = get_object(session, object_id, include_deleted=include_deleted)
    if data_object is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return data_object


def metadata_form(
    *,
    title: str,
    description: str,
    object_type: str,
    department_id: str,
    category_id: str,
    owner_id: str,
    doi: str,
    source_url: str,
    publication_date: str,
    language: str,
    authors: str,
    tags: str,
) -> dict[str, str]:
    return {
        "title": title,
        "description": description,
        "object_type": object_type,
        "department_id": department_id,
        "category_id": category_id,
        "owner_id": owner_id,
        "doi": doi,
        "source_url": source_url,
        "publication_date": publication_date,
        "language": language,
        "authors": authors,
        "tags": tags,
    }


def existing_object_form(data_object: DataObject) -> dict[str, str]:
    return {
        "title": data_object.title,
        "description": data_object.description or "",
        "object_type": data_object.object_type.value,
        "department_id": str(data_object.department_id),
        "category_id": str(data_object.category_id),
        "owner_id": str(data_object.owner_id),
        "doi": data_object.doi or "",
        "source_url": data_object.source_url or "",
        "publication_date": (
            data_object.publication_date.isoformat()
            if data_object.publication_date
            else ""
        ),
        "language": data_object.language or "",
        "authors": ", ".join(data_object.authors),
        "tags": ", ".join(data_object.tags),
    }


def render_object_form(
    request: Request,
    session: Session,
    *,
    edited_object: DataObject | None,
    form: dict[str, str],
    actor: User,
    error: str | None = None,
    field_errors: dict[str, str] | None = None,
    submission_token: str = "",
    form_action: str = "",
    page_title: str = "",
    source_object: DataObject | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "objects/form.html",
        {
            "page_title": page_title
            or ("Редактирование объекта" if edited_object else "Создание объекта"),
            "edited_object": edited_object,
            "form": form,
            "form_action": form_action,
            "source_object": source_object,
            "error": error,
            "field_errors": field_errors or {},
            "submission_token": submission_token,
            **form_options(session),
        },
        status_code=status_code,
    )


def raise_service_http_error(exc: CatalogServiceError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def active_catalog_filters(
    request: Request,
    params: SearchParams,
    labels: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    filters: list[dict[str, str]] = []

    def add(key: str, label: str, value: str) -> None:
        url = request.url.include_query_params(page=1).include_query_params(
            **{key: ""}
        )
        filters.append({"label": label, "value": value, "url": str(url)})

    if params.query:
        add("q", "Запрос", params.query)
    for key, label in (
        ("department_id", "Отдел"),
        ("category_id", "Категория"),
        ("object_type", "Тип"),
        ("owner_id", "Владелец"),
        ("source_type", "Источник"),
    ):
        value = getattr(params, key)
        if value:
            add(key, label, labels[key].get(value, value))
    if params.object_status != "active":
        add(
            "object_status",
            "Статус",
            {"archived": "Архивирован", "all": "Все"}.get(
                params.object_status, params.object_status
            ),
        )
    if params.publication_year:
        add("publication_year", "Год", str(params.publication_year))
    if params.is_current is not None:
        add("is_current", "Версия", "Текущая" if params.is_current else "Не текущая")
    if params.dark is not None:
        add("dark", "Обращения", "Тёмный" if params.dark else "Недавние")
    if params.retention:
        add(
            "retention",
            "Retention",
            "Истёк" if params.retention == "expired" else "Не истёк или не задан",
        )
    return filters


@router.get("", response_class=HTMLResponse)
def catalog(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    user: CurrentUserDep,
) -> HTMLResponse:
    try:
        params = parse_search_params(request.query_params)
    except SearchValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    search_unavailable = False
    try:
        result = search.search(session, params)
    except SearchServiceError:
        result = None
        search_unavailable = True
    total = result.total if result else 0
    options = form_options(session)
    aggregation_labels = {
        "departments": {str(item.id): item.name for item in options["departments"]},
        "categories": {str(item.id): item.name for item in options["categories"]},
        "object_types": {
            value.value: label for value, label in OBJECT_TYPE_LABELS.items()
        },
        "owner_id": {str(item.id): item.full_name for item in options["owners"]},
        "sources": {value.value: label for value, label in SOURCE_TYPE_LABELS.items()},
        "publication_years": {},
    }
    aggregation_labels["department_id"] = aggregation_labels["departments"]
    aggregation_labels["category_id"] = aggregation_labels["categories"]
    aggregation_labels["object_type"] = aggregation_labels["object_types"]
    aggregation_labels["source_type"] = aggregation_labels["sources"]
    return render_template(
        request,
        "objects/list.html",
        {
            "page_title": "Каталог",
            "objects": result.objects if result else [],
            "selected_status": params.object_status,
            "total": total,
            "page": params.page,
            "total_pages": max(1, math.ceil(total / params.page_size)),
            "params": params,
            "aggregations": result.aggregations if result else {},
            "aggregation_titles": {
                "departments": "Отделы",
                "categories": "Категории",
                "object_types": "Типы",
                "sources": "Источники",
                "publication_years": "Годы публикации",
            },
            "aggregation_labels": aggregation_labels,
            "active_filters": active_catalog_filters(
                request, params, aggregation_labels
            ),
            "stale_hits": result.stale_hits if result else 0,
            "search_unavailable": search_unavailable,
            **options,
        },
        status_code=(
            status.HTTP_503_SERVICE_UNAVAILABLE
            if search_unavailable
            else status.HTTP_200_OK
        ),
    )


@router.get("/new", response_class=HTMLResponse)
def new_object_page(
    request: Request, session: SessionDep, actor: CreateUserDep
) -> HTMLResponse:
    return render_object_form(
        request,
        session,
        edited_object=None,
        form={"owner_id": str(actor.id)},
        actor=actor,
        submission_token=secrets.token_urlsafe(24),
    )


@router.post(
    "/new",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def create_object_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: CreateUserDep,
    title: Annotated[str, Form()],
    description: Annotated[str, Form()],
    object_type: Annotated[str, Form()],
    department_id: Annotated[str, Form()],
    category_id: Annotated[str, Form()],
    owner_id: Annotated[str, Form()] = "",
    doi: Annotated[str, Form()] = "",
    source_url: Annotated[str, Form()] = "",
    publication_date: Annotated[str, Form()] = "",
    language: Annotated[str, Form()] = "",
    authors: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
    submission_token: Annotated[str, Form()] = "",
    file: Annotated[UploadFile | None, File()] = None,
) -> HTMLResponse | RedirectResponse:
    form = metadata_form(
        title=title,
        description=description,
        object_type=object_type,
        department_id=department_id,
        category_id=category_id,
        owner_id=owner_id,
        doi=doi,
        source_url=source_url,
        publication_date=publication_date,
        language=language,
        authors=authors,
        tags=tags,
    )
    completed_submissions = request.session.get("completed_object_submissions", [])
    if not submission_token:
        form_error = CatalogServiceError("Повторите отправку формы создания объекта.")
    elif submission_token in completed_submissions:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Эта форма уже была отправлена.",
        )
    else:
        form_error = None
    if form_error is not None:
        return render_object_form(
            request,
            session,
            edited_object=None,
            form=form,
            actor=actor,
            error=str(form_error),
            submission_token=submission_token,
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    stored_path = None
    try:
        if file is None:
            raise UploadValidationError(
                "Выберите файл для загрузки.",
            )
        content = file.file.read(storage.max_upload_size_bytes + 1)
        data_object = create_object(
            session,
            storage,
            actor=actor,
            content=content,
            filename=file.filename or "",
            ip_address=client_ip(request),
            **form,
        )
        stored_path = data_object.stored_path
        session.commit()
    except UploadValidationError as exc:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        return render_object_form(
            request,
            session,
            edited_object=None,
            form=form,
            actor=actor,
            error=str(exc),
            field_errors={"file": str(exc)},
            submission_token=submission_token,
            status_code=exc.status_code,
        )
    except CatalogServiceError as exc:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        if exc.status_code != status.HTTP_400_BAD_REQUEST:
            raise_service_http_error(exc)
        return render_object_form(
            request,
            session,
            edited_object=None,
            form=form,
            actor=actor,
            error=str(exc),
            field_errors=exc.field_errors,
            submission_token=submission_token,
            status_code=exc.status_code,
        )
    except FileStorageError as exc:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        return render_object_form(
            request,
            session,
            edited_object=None,
            form=form,
            actor=actor,
            error=str(exc),
            field_errors={"file": str(exc)},
            submission_token=submission_token,
            status_code=exc.status_code,
        )
    except Exception:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        raise

    request.session["completed_object_submissions"] = [
        *completed_submissions[-19:],
        submission_token,
    ]
    if not run_automatic_governance_analysis(
        session,
        object_id=data_object.id,
        actor=actor,
        ip_address=client_ip(request),
    ):
        set_flash(
            request,
            "Объект сохранён, но проверка качества или анализ "
            "дубликатов не завершились.",
            category="error",
        )
    if sync_objects_after_commit(session, search, [data_object.id]):
        set_flash(request, "Объект создан, файл сохранён в зашифрованном виде.")
    else:
        set_flash(
            request,
            "Объект сохранён, но поисковый индекс временно не обновлён. "
            "Администратору следует выполнить полную переиндексацию.",
            category="error",
        )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{object_id}", response_class=HTMLResponse)
def object_details(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    user: CurrentUserDep,
    object_id: uuid.UUID,
) -> HTMLResponse:
    data_object = object_or_404(session, object_id, include_deleted=True)
    if data_object.status != ObjectStatus.DELETED:
        record_access(
            session,
            data_object=data_object,
            user=user,
            event_type=AccessEventType.VIEW,
            ip_address=client_ip(request),
        )
        session.commit()
        if not sync_objects_after_commit(session, search, [data_object.id]):
            set_flash(
                request,
                "Сведения сохранены, но поисковый индекс временно не обновлён.",
                category="error",
            )
    return render_template(
        request,
        "objects/detail.html",
        {
            "page_title": data_object.title,
            "data_object": data_object,
            "versions": list_object_versions(session, data_object),
            "quality_results": list_latest_object_results(session, data_object),
            "quality_history": list_object_quality_history(session, data_object),
            "duplicate_links": list_object_duplicate_links(session, data_object),
            "pending_lifecycle_request": (
                get_pending_request_for_object(session, data_object.id)
                if user.role == UserRole.OWNER
                and data_object.owner_id == user.id
                else None
            ),
            "can_check_quality": can_check_quality,
            **object_lineage(session, data_object),
        },
    )


@router.get("/{object_id}/edit", response_class=HTMLResponse)
def edit_object_page(
    request: Request,
    session: SessionDep,
    actor: CurrentUserDep,
    object_id: uuid.UUID,
) -> HTMLResponse:
    data_object = object_or_404(session, object_id)
    try:
        ensure_can_edit(actor, data_object)
    except CatalogServiceError as exc:
        raise_service_http_error(exc)
    return render_object_form(
        request,
        session,
        edited_object=data_object,
        form=existing_object_form(data_object),
        actor=actor,
    )


@router.post(
    "/{object_id}/edit",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def edit_object_action(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: CurrentUserDep,
    object_id: uuid.UUID,
    title: Annotated[str, Form()],
    description: Annotated[str, Form()],
    object_type: Annotated[str, Form()],
    department_id: Annotated[str, Form()],
    category_id: Annotated[str, Form()],
    owner_id: Annotated[str, Form()] = "",
    doi: Annotated[str, Form()] = "",
    source_url: Annotated[str, Form()] = "",
    publication_date: Annotated[str, Form()] = "",
    language: Annotated[str, Form()] = "",
    authors: Annotated[str, Form()] = "",
    tags: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    data_object = object_or_404(session, object_id)
    form = metadata_form(
        title=title,
        description=description,
        object_type=object_type,
        department_id=department_id,
        category_id=category_id,
        owner_id=owner_id,
        doi=doi,
        source_url=source_url,
        publication_date=publication_date,
        language=language,
        authors=authors,
        tags=tags,
    )
    try:
        update_object(
            session,
            data_object=data_object,
            actor=actor,
            ip_address=client_ip(request),
            **form,
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        if exc.status_code != status.HTTP_400_BAD_REQUEST:
            raise_service_http_error(exc)
        return render_object_form(
            request,
            session,
            edited_object=data_object,
            form=form,
            actor=actor,
            error=str(exc),
            field_errors=exc.field_errors,
            status_code=exc.status_code,
        )
    if not run_automatic_governance_analysis(
        session,
        object_id=data_object.id,
        actor=actor,
        ip_address=client_ip(request),
    ):
        set_flash(
            request,
            "Метаданные сохранены, но проверка качества или анализ "
            "дубликатов не завершились.",
            category="error",
        )
    set_catalog_sync_flash(
        request,
        "Метаданные объекта сохранены. Файл не изменён.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


def set_catalog_sync_flash(
    request: Request, success_message: str, synchronized: bool
) -> None:
    if synchronized:
        set_flash(request, success_message)
    else:
        set_flash(
            request,
            f"{success_message} Поисковый индекс временно не обновлён; "
            "требуется полная переиндексация.",
            category="error",
        )


@router.post(
    "/{object_id}/archive", dependencies=[Depends(csrf_protect)], response_model=None
)
def archive_object(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: StatusUserDep,
    object_id: uuid.UUID,
) -> RedirectResponse:
    data_object = object_or_404(session, object_id)
    try:
        change_object_status(
            session,
            data_object=data_object,
            actor=actor,
            new_status=ObjectStatus.ARCHIVED,
            ip_address=client_ip(request),
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        raise_service_http_error(exc)
    set_catalog_sync_flash(
        request,
        "Объект архивирован. Файл сохранён.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post(
    "/{object_id}/restore", dependencies=[Depends(csrf_protect)], response_model=None
)
def restore_object(
    request: Request,
    session: SessionDep,
    search: SearchDep,
    actor: StatusUserDep,
    object_id: uuid.UUID,
) -> RedirectResponse:
    data_object = object_or_404(session, object_id)
    try:
        change_object_status(
            session,
            data_object=data_object,
            actor=actor,
            new_status=ObjectStatus.ACTIVE,
            ip_address=client_ip(request),
        )
        session.commit()
    except CatalogServiceError as exc:
        session.rollback()
        raise_service_http_error(exc)
    set_catalog_sync_flash(
        request,
        "Объект возвращён из архива.",
        sync_objects_after_commit(session, search, [data_object.id]),
    )
    return RedirectResponse(
        f"/objects/{data_object.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{object_id}/download", response_model=None)
def download_object(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    user: CurrentUserDep,
    object_id: uuid.UUID,
) -> Response:
    data_object = object_or_404(session, object_id)
    if data_object.stored_path is None or data_object.original_filename is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Для этого объекта файл не загружался.",
        )
    try:
        content = storage.load(
            data_object.stored_path, data_object.encryption_nonce
        )
    except FileStorageError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    record_access(
        session,
        data_object=data_object,
        user=user,
        event_type=AccessEventType.DOWNLOAD,
        ip_address=client_ip(request),
    )
    session.commit()
    sync_objects_after_commit(session, search, [data_object.id])
    ascii_filename = (
        data_object.original_filename.encode("ascii", "ignore")
        .decode("ascii")
        .replace('"', "")
        .replace("\r", "")
        .replace("\n", "")
    )
    if not ascii_filename:
        ascii_filename = "download"
    disposition = (
        f'attachment; filename="{ascii_filename}"; '
        f"filename*=UTF-8''{quote(data_object.original_filename, safe='')}"
    )
    return Response(
        content=content,
        media_type=data_object.mime_type,
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "private, no-store",
        },
    )
