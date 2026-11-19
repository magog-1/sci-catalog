import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import SessionDep, csrf_protect, require_roles
from app.models.data_object import DataObject, ObjectStatus
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.routes.objects import (
    existing_object_form,
    metadata_form,
    object_or_404,
    raise_service_http_error,
    render_object_form,
    set_catalog_sync_flash,
)
from app.services.catalog import (
    CatalogServiceError,
    ObjectStatusError,
    ensure_can_edit,
    list_object_versions,
)
from app.services.governance import run_automatic_governance_analysis
from app.services.search import (
    SearchService,
    get_search_service,
    sync_objects_after_commit,
)
from app.services.storage import FileStorage, FileStorageError, get_file_storage
from app.services.versions import create_derived_object, create_new_version
from app.ui import render_template, set_flash

router = APIRouter(prefix="/objects", tags=["lineage"])
StorageDep = Annotated[FileStorage, Depends(get_file_storage)]
SearchDep = Annotated[SearchService, Depends(get_search_service)]
CreateUserDep = Annotated[
    User, Depends(require_roles(UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN))
]


def render_version_form(
    request: Request,
    *,
    data_object: DataObject,
    description: str,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "objects/version_form.html",
        {
            "page_title": "Новая версия",
            "data_object": data_object,
            "description": description,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/{object_id}/versions/new", response_class=HTMLResponse)
def new_version_page(
    request: Request,
    session: SessionDep,
    actor: CreateUserDep,
    object_id: uuid.UUID,
) -> HTMLResponse:
    data_object = object_or_404(session, object_id)
    try:
        ensure_can_edit(actor, data_object)
        if data_object.status != ObjectStatus.ACTIVE:
            raise ObjectStatusError(
                "Новую версию можно создать только для активного объекта."
            )
    except CatalogServiceError as exc:
        raise_service_http_error(exc)
    return render_version_form(
        request, data_object=data_object, description=data_object.description or ""
    )


@router.post(
    "/{object_id}/versions/new",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def new_version_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: CreateUserDep,
    object_id: uuid.UUID,
    description: Annotated[str, Form()] = "",
    file: Annotated[UploadFile | None, File()] = None,
) -> HTMLResponse | RedirectResponse:
    data_object = object_or_404(session, object_id)
    stored_path = None
    try:
        if file is None:
            raise CatalogServiceError("Выберите файл новой версии.")
        content = file.file.read(storage.max_upload_size_bytes + 1)
        new_version = create_new_version(
            session,
            storage,
            data_object=data_object,
            actor=actor,
            content=content,
            filename=file.filename or "",
            description=description,
            ip_address=client_ip(request),
        )
        stored_path = new_version.stored_path
        session.commit()
    except (CatalogServiceError, FileStorageError) as exc:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        if exc.status_code != status.HTTP_400_BAD_REQUEST:
            raise_service_http_error(exc)
        return render_version_form(
            request,
            data_object=data_object,
            description=description,
            error=str(exc),
            status_code=exc.status_code,
        )
    except Exception:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        raise

    new_version_id = new_version.id
    if not run_automatic_governance_analysis(
        session,
        object_id=new_version_id,
        actor=actor,
        ip_address=client_ip(request),
    ):
        set_flash(
            request,
            "Версия сохранена, но проверка качества или анализ дубликатов "
            "не завершились.",
            category="error",
        )
    version_ids = [
        item.id for item in list_object_versions(session, new_version)
    ]
    set_catalog_sync_flash(
        request,
        f"Версия v{new_version.version_number} создана. Прежние файлы сохранены.",
        sync_objects_after_commit(session, search, version_ids),
    )
    return RedirectResponse(
        f"/objects/{new_version_id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{object_id}/derive", response_class=HTMLResponse)
def derive_object_page(
    request: Request,
    session: SessionDep,
    actor: CreateUserDep,
    object_id: uuid.UUID,
) -> HTMLResponse:
    source_object = object_or_404(session, object_id)
    try:
        ensure_can_edit(actor, source_object)
    except CatalogServiceError as exc:
        raise_service_http_error(exc)
    form = existing_object_form(source_object)
    return render_object_form(
        request,
        session,
        edited_object=None,
        form=form,
        actor=actor,
        form_action=f"/objects/{source_object.id}/derive",
        page_title="Создание производного объекта",
        source_object=source_object,
    )


@router.post(
    "/{object_id}/derive",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def derive_object_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: CreateUserDep,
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
    file: Annotated[UploadFile | None, File()] = None,
) -> HTMLResponse | RedirectResponse:
    source_object = object_or_404(session, object_id)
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
    stored_path = None
    try:
        if file is None:
            raise CatalogServiceError("Выберите файл производного объекта.")
        content = file.file.read(storage.max_upload_size_bytes + 1)
        derived = create_derived_object(
            session,
            storage,
            source_object=source_object,
            actor=actor,
            content=content,
            filename=file.filename or "",
            ip_address=client_ip(request),
            **form,
        )
        stored_path = derived.stored_path
        session.commit()
    except (CatalogServiceError, FileStorageError) as exc:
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
            field_errors=getattr(exc, "field_errors", {}),
            form_action=f"/objects/{source_object.id}/derive",
            page_title="Создание производного объекта",
            source_object=source_object,
            status_code=exc.status_code,
        )
    except Exception:
        session.rollback()
        if stored_path is not None:
            storage.delete(stored_path)
        raise

    derived_id = derived.id
    if not run_automatic_governance_analysis(
        session,
        object_id=derived_id,
        actor=actor,
        ip_address=client_ip(request),
    ):
        set_flash(
            request,
            "Производный объект сохранён, но проверка качества или анализ "
            "дубликатов не завершились.",
            category="error",
        )
    set_catalog_sync_flash(
        request,
        "Производный объект создан и связан с источником.",
        sync_objects_after_commit(session, search, [derived_id]),
    )
    return RedirectResponse(
        f"/objects/{derived_id}", status_code=status.HTTP_303_SEE_OTHER
    )
