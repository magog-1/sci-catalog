import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse

from app.dependencies import SessionDep, csrf_protect, require_roles
from app.models.data_object import DataObject
from app.models.user import User, UserRole
from app.routes.auth import client_ip
from app.routes.objects import object_or_404, set_catalog_sync_flash
from app.services.catalog import CatalogServiceError
from app.services.deletion import delete_object, validate_object_deletion
from app.services.search import get_search_service, sync_deletion_after_commit
from app.services.search.service import SearchService
from app.services.storage import FileStorage, FileStorageError, get_file_storage
from app.ui import render_template

router = APIRouter(prefix="/objects", tags=["deletion"])
StorageDep = Annotated[FileStorage, Depends(get_file_storage)]
SearchDep = Annotated[SearchService, Depends(get_search_service)]
DeleteUserDep = Annotated[
    User, Depends(require_roles(UserRole.STEWARD, UserRole.ADMIN))
]


def render_delete_confirmation(
    request: Request,
    data_object: DataObject,
    *,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "objects/delete.html",
        {
            "page_title": "Подтверждение удаления",
            "data_object": data_object,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("/{object_id}/delete", response_class=HTMLResponse)
def delete_confirmation_page(
    request: Request,
    session: SessionDep,
    actor: DeleteUserDep,
    object_id: uuid.UUID,
) -> HTMLResponse:
    data_object = object_or_404(session, object_id, include_deleted=True)
    try:
        validate_object_deletion(session, data_object=data_object, actor=actor)
    except CatalogServiceError as exc:
        return render_delete_confirmation(
            request, data_object, error=str(exc), status_code=exc.status_code
        )
    return render_delete_confirmation(request, data_object)


@router.post(
    "/{object_id}/delete",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def delete_object_action(
    request: Request,
    session: SessionDep,
    storage: StorageDep,
    search: SearchDep,
    actor: DeleteUserDep,
    object_id: uuid.UUID,
    confirmation_title: Annotated[str, Form()] = "",
) -> HTMLResponse | RedirectResponse:
    data_object = object_or_404(session, object_id, include_deleted=True)
    try:
        delete_object(
            session,
            storage,
            data_object=data_object,
            actor=actor,
            confirmation_title=confirmation_title,
            ip_address=client_ip(request),
        )
    except CatalogServiceError as exc:
        session.rollback()
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return render_delete_confirmation(
            request, data_object, error=str(exc), status_code=exc.status_code
        )
    except FileStorageError as exc:
        session.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    set_catalog_sync_flash(
        request,
        "Объект удалён из каталога и управляемого файлового хранилища. "
        "Tombstone и история сохранены.",
        sync_deletion_after_commit(search, data_object.id),
    )
    return RedirectResponse(
        "/lifecycle?tab=deleted", status_code=status.HTTP_303_SEE_OTHER
    )
