from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.models.backup import BackupStatus, BackupType
from app.models.data_object import ObjectStatus, ObjectType, SourceType
from app.models.import_job import ImportJobStatus, ImportSourceType
from app.models.lifecycle_request import LifecycleRequestStatus, LifecycleRequestType
from app.models.user import UserRole
from app.security import get_csrf_token
from app.services.catalog import (
    can_change_object_status,
    can_create_objects,
    can_edit_object,
)
from app.services.lifecycle import can_change_retention

ROLE_LABELS = {
    UserRole.OWNER: "Владелец",
    UserRole.STEWARD: "Куратор",
    UserRole.ADMIN: "Администратор",
    UserRole.AUDITOR: "Аудитор",
}

ACTION_LABELS = {
    "auth.login_succeeded": "Успешный вход",
    "auth.login_failed": "Неуспешный вход",
    "auth.logout": "Выход",
    "user.created": "Создание пользователя",
    "user.updated": "Изменение пользователя",
    "user.activated": "Активация пользователя",
    "user.deactivated": "Деактивация пользователя",
    "user.password_reset": "Сброс пароля",
    "object.created": "Создание объекта",
    "object.updated": "Изменение объекта",
    "object.archived": "Архивация объекта",
    "object.restored": "Возврат объекта из архива",
    "object.version_created": "Создание новой версии",
    "object.derived_created": "Создание производного объекта",
    "object.retention_updated": "Изменение срока хранения",
    "retention.archive_run": "Проход архивирования по retention",
    "lifecycle_request.created": "Создание запроса владельца",
    "lifecycle_request.cancelled": "Отмена запроса владельца",
    "lifecycle_request.approved": "Одобрение запроса владельца",
    "lifecycle_request.rejected": "Отклонение запроса владельца",
    "object.deleted": "Подтверждённое удаление объекта",
    "object.enriched": "Обогащение объекта через OpenAlex",
    "quality.checked": "Проверка качества объекта",
    "quality.batch_started": "Запуск массовой проверки качества",
    "duplicates.scanned": "Поиск дубликатов объекта",
    "duplicates.batch_started": "Запуск общего поиска дубликатов",
    "duplicate.confirmed": "Подтверждение дубликата",
    "duplicate.rejected": "Отклонение дубликата",
    "metrics.snapshots_created": "Создание снимков метрик",
    "settings.metrics_updated": "Изменение настроек расчётов",
    "import.started": "Запуск импорта",
    "import.completed": "Завершение импорта",
    "search.reindex_started": "Запуск полной переиндексации",
    "search.reindex_finished": "Результат полной переиндексации",
    "backup.create_started": "Запуск создания backup",
    "backup.create_finished": "Результат создания backup",
    "backup.verification_finished": "Проверка целостности backup",
    "backup.downloaded": "Скачивание backup",
    "backup.marked_failed": "Зависший backup отмечен сбойным",
    "backup.restore_started": "Запуск восстановления backup",
    "backup.restore_finalized": "Завершение восстановления PostgreSQL и файлов",
    "backup.restore_finished": "Результат восстановления backup",
}
BACKUP_TYPE_LABELS = {
    BackupType.FULL: "Полный",
    BackupType.INCREMENTAL: "Инкрементальный",
}
BACKUP_STATUS_LABELS = {
    BackupStatus.IN_PROGRESS: "Выполняется",
    BackupStatus.COMPLETED: "Завершён",
    BackupStatus.FAILED: "Ошибка",
    BackupStatus.RESTORING: "Восстанавливается",
    BackupStatus.RESTORED: "Восстановлен",
}
LIFECYCLE_REQUEST_TYPE_LABELS = {
    LifecycleRequestType.ARCHIVE: "Архивирование",
    LifecycleRequestType.DELETE: "Удаление",
}
LIFECYCLE_REQUEST_STATUS_LABELS = {
    LifecycleRequestStatus.PENDING: "На рассмотрении",
    LifecycleRequestStatus.APPROVED: "Одобрен",
    LifecycleRequestStatus.REJECTED: "Отклонён",
    LifecycleRequestStatus.CANCELLED: "Отменён",
}
OBJECT_TYPE_LABELS = {
    ObjectType.PREPRINT: "Препринт",
    ObjectType.ARTICLE: "Опубликованная статья",
    ObjectType.REPORT: "Отчёт",
    ObjectType.PRESENTATION: "Презентация",
    ObjectType.DATASET: "Набор данных",
    ObjectType.OTHER: "Другое",
}
SOURCE_TYPE_LABELS = {
    SourceType.UPLOAD: "Ручная загрузка",
    SourceType.ARXIV: "arXiv",
    SourceType.OPENALEX: "OpenAlex",
}
OBJECT_STATUS_LABELS = {
    ObjectStatus.ACTIVE: "Активен",
    ObjectStatus.ARCHIVED: "Архивирован",
    ObjectStatus.DELETED: "Удалён",
}
IMPORT_SOURCE_LABELS = {
    ImportSourceType.ARXIV: "arXiv",
    ImportSourceType.OPENALEX: "OpenAlex",
}
IMPORT_STATUS_LABELS = {
    ImportJobStatus.PENDING: "Ожидает",
    ImportJobStatus.RUNNING: "Выполняется",
    ImportJobStatus.COMPLETED: "Завершено",
    ImportJobStatus.COMPLETED_WITH_ERRORS: "Завершено с ошибками",
    ImportJobStatus.FAILED: "Ошибка",
}


def format_number(value: float | int | Decimal, digits: int) -> str:
    numeric = Decimal(str(value))
    formatted = f"{numeric:,.{digits}f}"
    if numeric and Decimal(formatted.replace(",", "")) == 0:
        threshold = f"{Decimal(1).scaleb(-digits):,.{digits}f}"
        sign = "−" if numeric < 0 else ""
        relation = ">" if numeric < 0 else "<"
        return f"{relation} {sign}{threshold.replace(',', ' ').replace('.', ',')}"
    return formatted.replace(",", " ").replace(".", ",")


def format_file_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "—"
    size = Decimal(size_bytes)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if abs(size) < 1000 or unit == "ГБ":
            digits = 0 if unit == "Б" else 1
            return f"{format_number(size, digits)} {unit}"
        size /= 1000
    return f"{format_number(size, 1)} ГБ"


def normalized_value(value: float | int | Decimal | None, digits: int = 4) -> str:
    if value is None:
        return "—"
    return format_number(value, digits)


def integer_value(value: int | None) -> str:
    return "—" if value is None else format_number(value, 0)


def parameter_value(value: float | int | Decimal | None) -> str:
    if value is None:
        return "—"
    formatted = format_number(value, 6)
    if formatted.startswith(("< ", "> ")) or "," not in formatted:
        return formatted
    return formatted.rstrip("0").rstrip(",")


templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.globals["normalized_value"] = normalized_value
templates.env.globals["integer_value"] = integer_value
templates.env.globals["parameter_value"] = parameter_value
templates.env.globals["role_labels"] = ROLE_LABELS
templates.env.globals["action_labels"] = ACTION_LABELS
templates.env.globals["backup_type_labels"] = BACKUP_TYPE_LABELS
templates.env.globals["backup_status_labels"] = BACKUP_STATUS_LABELS
templates.env.globals["lifecycle_request_type_labels"] = LIFECYCLE_REQUEST_TYPE_LABELS
templates.env.globals["lifecycle_request_status_labels"] = (
    LIFECYCLE_REQUEST_STATUS_LABELS
)
templates.env.globals["object_type_labels"] = OBJECT_TYPE_LABELS
templates.env.globals["source_type_labels"] = SOURCE_TYPE_LABELS
templates.env.globals["object_status_labels"] = OBJECT_STATUS_LABELS
templates.env.globals["import_source_labels"] = IMPORT_SOURCE_LABELS
templates.env.globals["import_status_labels"] = IMPORT_STATUS_LABELS
templates.env.globals["can_create_objects"] = can_create_objects
templates.env.globals["can_edit_object"] = can_edit_object
templates.env.globals["can_change_object_status"] = can_change_object_status
templates.env.globals["can_change_retention"] = can_change_retention
templates.env.filters["datetime"] = lambda value: (
    value.strftime("%d.%m.%Y %H:%M UTC") if isinstance(value, datetime) else "—"
)
templates.env.filters["date"] = lambda value: (
    value.strftime("%d.%m.%Y") if isinstance(value, date) else "—"
)
templates.env.filters["filesize"] = format_file_size


def set_flash(request: Request, message: str, category: str = "success") -> None:
    messages = request.session.get("flash_messages", [])
    request.session["flash_messages"] = [
        *messages,
        {"message": message, "category": category},
    ]


def render_template(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = status.HTTP_200_OK,
) -> HTMLResponse:
    values = dict(context or {})
    values.update(
        {
            "current_user": getattr(request.state, "current_user", None),
            "csrf_token": get_csrf_token(request),
            "flash_messages": request.session.pop("flash_messages", []),
        }
    )
    return templates.TemplateResponse(
        request=request,
        name=name,
        context=values,
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )
