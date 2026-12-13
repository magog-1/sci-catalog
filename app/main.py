import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.config import AppSettings, get_settings
from app.database import get_session_factory
from app.logging_config import configure_logging
from app.routes import (
    audit,
    auth,
    backups,
    deletion,
    duplicates,
    health,
    imports,
    lifecycle,
    lifecycle_requests,
    lineage,
    metrics,
    objects,
    pages,
    quality,
    recommendations,
    search,
    users,
)
from app.routes import (
    settings as settings_routes,
)
from app.services.backups import has_active_operation
from app.services.maintenance import maintenance_state
from app.services.retention import RetentionScheduler, get_retention_runner
from app.ui import render_template

logger = logging.getLogger(__name__)
application_directory = Path(__file__).resolve().parent


def wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def create_app() -> FastAPI:
    settings = AppSettings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        retention_settings = get_settings().retention
        scheduler = RetentionScheduler(
            enabled=retention_settings.auto_archive_enabled,
            interval_seconds=retention_settings.auto_archive_interval_seconds,
            run=get_retention_runner().run,
        )
        application.state.retention_scheduler = scheduler
        scheduler.start()
        try:
            yield
        finally:
            scheduler.stop()

    application = FastAPI(title=settings.name, lifespan=lifespan)
    application.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret_key,
        session_cookie="sci_catalog_session",
        max_age=settings.session_max_age_seconds,
        same_site="lax",
        https_only=settings.session_secure_cookie,
    )
    application.mount(
        "/static",
        StaticFiles(directory=application_directory / "static"),
        name="static",
    )
    application.include_router(auth.router)
    application.include_router(pages.router)
    application.include_router(objects.router)
    application.include_router(deletion.router)
    application.include_router(lineage.router)
    application.include_router(lifecycle.router)
    application.include_router(lifecycle_requests.router)
    application.include_router(quality.router)
    application.include_router(duplicates.router)
    application.include_router(imports.router)
    application.include_router(metrics.router)
    application.include_router(recommendations.router)
    application.include_router(settings_routes.router)
    application.include_router(users.router)
    application.include_router(audit.router)
    application.include_router(search.router)
    application.include_router(backups.router)
    application.include_router(health.router)

    @application.middleware("http")
    async def block_requests_during_backup_or_restore(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if maintenance_state.active and request.url.path not in {
            "/health/live",
            "/health/ready",
        }:
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "detail": "Выполняется восстановление. "
                    "Каталог временно недоступен."
                },
                headers={"Retry-After": "5"},
            )
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            with get_session_factory()() as session:
                operation_active = has_active_operation(session)
            if operation_active:
                return JSONResponse(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    content={
                        "detail": "Выполняется backup/restore. "
                        "Изменение данных временно заблокировано."
                    },
                    headers={"Retry-After": "5"},
                )
        return await call_next(request)

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
        if not wants_html(request):
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
        messages = {
            status.HTTP_400_BAD_REQUEST: "Проверьте параметры запроса.",
            status.HTTP_403_FORBIDDEN: "У вас недостаточно прав для этого действия.",
            status.HTTP_404_NOT_FOUND: "Запрошенная страница не найдена.",
            status.HTTP_409_CONFLICT: (
                "Действие конфликтует с текущим состоянием. Обновите страницу."
            ),
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE: (
                "Размер загружаемого файла превышает допустимый предел."
            ),
        }
        return render_template(
            request,
            "error.html",
            {
                "page_title": "Ошибка",
                "status_code": exc.status_code,
                "message": messages.get(
                    exc.status_code, "Запрос не может быть обработан."
                ),
            },
            status_code=exc.status_code,
        )

    @application.exception_handler(Exception)
    async def handle_unexpected_exception(request: Request, exc: Exception) -> Response:
        logger.error("Unhandled application error: %s", type(exc).__name__)
        if not wants_html(request):
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"detail": "Внутренняя ошибка приложения."},
            )
        return render_template(
            request,
            "error.html",
            {
                "page_title": "Ошибка",
                "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "message": "Произошла внутренняя ошибка. Попробуйте позже.",
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return application


app = create_app()
