import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.dependencies import CurrentUserDep, SessionDep, csrf_protect, require_roles
from app.models.backup import Backup, BackupType
from app.models.user import UserRole
from app.routes.auth import client_ip
from app.services.backups import (
    BackupService,
    BackupServiceError,
    RestoreService,
    get_backup,
    get_backup_service,
    get_restore_service,
    has_active_operation,
    list_backups,
)
from app.ui import render_template, set_flash

router = APIRouter(
    prefix="/admin/backups",
    tags=["backups"],
    dependencies=[Depends(require_roles(UserRole.ADMIN))],
)
BackupServiceDep = Annotated[BackupService, Depends(get_backup_service)]
RestoreServiceDep = Annotated[RestoreService, Depends(get_restore_service)]


def render_restore_form(
    request: Request,
    backup: Backup,
    chain: list[Backup],
    *,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    return render_template(
        request,
        "backups/restore.html",
        {
            "page_title": "Восстановление системы",
            "backup": backup,
            "chain": chain,
            "error": error,
        },
        status_code=status_code,
    )


def backup_or_404(session: Session, backup_id: uuid.UUID) -> Backup:
    backup = get_backup(session, backup_id)
    if backup is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return backup


def render_create_form(
    request: Request,
    session: Session,
    backup_type: str,
    *,
    error: str | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    if backup_type not in {item.value for item in BackupType}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST)
    return render_template(
        request,
        "backups/create.html",
        {
            "page_title": "Создание backup",
            "backup_type": backup_type,
            "error": error,
        },
        status_code=status_code,
    )


@router.get("", response_class=HTMLResponse)
def backups_page(request: Request, session: SessionDep) -> HTMLResponse:
    return render_template(
        request,
        "backups/list.html",
        {
            "page_title": "Резервные копии",
            "backups": list_backups(session),
            "active_operation": has_active_operation(session),
        },
    )


@router.get("/new", response_class=HTMLResponse)
def new_backup_page(request: Request, session: SessionDep, type: str) -> HTMLResponse:
    return render_create_form(request, session, type)


@router.post(
    "/create",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def create_backup_action(
    request: Request,
    session: SessionDep,
    service: BackupServiceDep,
    actor: CurrentUserDep,
    backup_type: Annotated[str, Form()],
    confirm: Annotated[bool, Form()] = False,
) -> HTMLResponse | RedirectResponse:
    try:
        parsed_type = BackupType(backup_type)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST) from exc
    if not confirm:
        return render_create_form(
            request,
            session,
            backup_type,
            error="Подтвердите создание backup и блокировку записи на время операции.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        backup = service.create_backup(
            session,
            actor=actor,
            backup_type=parsed_type,
            ip_address=client_ip(request),
        )
    except BackupServiceError as exc:
        return render_create_form(
            request,
            session,
            backup_type,
            error=str(exc),
            status_code=exc.status_code,
        )
    set_flash(
        request,
        f"Backup {backup.id} создан и прошёл проверку целостности архива. "
        "Восстановление не выполнялось.",
    )
    return RedirectResponse(
        f"/admin/backups/{backup.id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{backup_id}", response_class=HTMLResponse)
def backup_details_page(
    request: Request,
    session: SessionDep,
    service: BackupServiceDep,
    backup_id: uuid.UUID,
) -> HTMLResponse:
    backup = backup_or_404(session, backup_id)
    manifest = None
    error = None
    if backup.archive_path is not None:
        try:
            manifest = service.read_manifest(backup)
        except BackupServiceError as exc:
            error = str(exc)
    return render_template(
        request,
        "backups/details.html",
        {
            "page_title": "Сведения о backup",
            "backup": backup,
            "manifest": manifest,
            "included_preview": (
                manifest["included_files"][:100] if manifest is not None else []
            ),
            "deleted_preview": (
                manifest["deleted_files"][:100] if manifest is not None else []
            ),
            "error": error,
        },
    )


@router.get("/{backup_id}/restore", response_class=HTMLResponse)
def restore_backup_page(
    request: Request,
    session: SessionDep,
    service: RestoreServiceDep,
    backup_id: uuid.UUID,
) -> HTMLResponse:
    backup = backup_or_404(session, backup_id)
    try:
        chain = service.get_restore_chain(session, backup_id)
    except BackupServiceError as exc:
        return render_restore_form(
            request,
            backup,
            [backup],
            error=str(exc),
            status_code=exc.status_code,
        )
    return render_restore_form(request, backup, chain)


@router.post(
    "/{backup_id}/restore",
    response_class=HTMLResponse,
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def restore_backup_action(
    request: Request,
    session: SessionDep,
    service: RestoreServiceDep,
    actor: CurrentUserDep,
    backup_id: uuid.UUID,
    confirmation: Annotated[str, Form()],
) -> HTMLResponse:
    backup = backup_or_404(session, backup_id)
    if confirmation.strip() != str(backup_id):
        return render_restore_form(
            request,
            backup,
            service.get_restore_chain(session, backup_id),
            error="Введите полный UUID выбранного backup для подтверждения.",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        result = service.restore(
            session,
            actor=actor,
            backup_id=backup_id,
            ip_address=client_ip(request),
        )
    except BackupServiceError as exc:
        session.rollback()
        backup = backup_or_404(session, backup_id)
        try:
            chain = service.get_restore_chain(session, backup_id)
        except BackupServiceError:
            chain = [backup]
        return render_restore_form(
            request,
            backup,
            chain,
            error=str(exc),
            status_code=exc.status_code,
        )
    request.session.clear()
    request.state.current_user = None
    return render_template(
        request,
        "backups/restore_result.html",
        {
            "page_title": "Результат восстановления",
            "result": result,
        },
        status_code=(
            status.HTTP_200_OK
            if result.reindex_completed
            else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
    )


@router.post(
    "/{backup_id}/verify",
    response_model=None,
    dependencies=[Depends(csrf_protect)],
)
def verify_backup_action(
    request: Request,
    session: SessionDep,
    service: BackupServiceDep,
    actor: CurrentUserDep,
    backup_id: uuid.UUID,
) -> RedirectResponse:
    try:
        result = service.verify_backup(
            session,
            actor=actor,
            backup_id=backup_id,
            ip_address=client_ip(request),
        )
    except BackupServiceError as exc:
        set_flash(request, f"Проверка не пройдена: {exc}", category="error")
    else:
        set_flash(
            request,
            f"Проверка целостности архива {result.backup_id} пройдена. "
            "Это не подтверждает возможность восстановления; "
            "восстановление не выполнялось.",
        )
    return RedirectResponse(
        f"/admin/backups/{backup_id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/{backup_id}/download", response_model=None)
def download_backup(
    request: Request,
    session: SessionDep,
    service: BackupServiceDep,
    actor: CurrentUserDep,
    backup_id: uuid.UUID,
) -> FileResponse:
    try:
        path, filename = service.prepare_download(
            session,
            actor=actor,
            backup_id=backup_id,
            ip_address=client_ip(request),
        )
    except BackupServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type="application/gzip",
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )
