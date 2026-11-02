import logging
from pathlib import Path

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import AppSettings
from app.logging_config import configure_logging
from app.routes import health, pages
from app.routes.pages import templates

logger = logging.getLogger(__name__)
application_directory = Path(__file__).resolve().parent


def wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def create_app() -> FastAPI:
    settings = AppSettings()
    configure_logging(settings.log_level)
    application = FastAPI(title=settings.name)
    application.mount(
        "/static",
        StaticFiles(directory=application_directory / "static"),
        name="static",
    )
    application.include_router(pages.router)
    application.include_router(health.router)

    @application.exception_handler(StarletteHTTPException)
    async def handle_http_exception(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        if not wants_html(request):
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers,
            )
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "page_title": "Ошибка",
                "status_code": exc.status_code,
                "message": (
                    "Запрошенная страница не найдена."
                    if exc.status_code == status.HTTP_404_NOT_FOUND
                    else "Запрос не может быть обработан."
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
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "page_title": "Ошибка",
                "status_code": status.HTTP_500_INTERNAL_SERVER_ERROR,
                "message": "Произошла внутренняя ошибка. Попробуйте позже.",
            },
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    return application


app = create_app()
