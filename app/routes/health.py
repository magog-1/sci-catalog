import logging
from typing import Annotated

from elasticsearch import Elasticsearch
from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.elasticsearch_client import get_elasticsearch
from app.services.health import check_elasticsearch, check_postgresql

router = APIRouter(prefix="/health", tags=["health"])
logger = logging.getLogger(__name__)


@router.get("/live")
def liveness() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def readiness(
    session: Annotated[Session, Depends(get_db)],
    elasticsearch: Annotated[Elasticsearch, Depends(get_elasticsearch)],
) -> JSONResponse:
    checks = {"postgresql": "ok", "elasticsearch": "ok"}

    try:
        check_postgresql(session)
    except Exception as exc:
        checks["postgresql"] = "unavailable"
        logger.warning("PostgreSQL readiness failed: %s", type(exc).__name__)

    try:
        check_elasticsearch(elasticsearch)
    except Exception as exc:
        checks["elasticsearch"] = "unavailable"
        logger.warning("Elasticsearch readiness failed: %s", type(exc).__name__)

    is_ready = all(value == "ok" for value in checks.values())
    return JSONResponse(
        status_code=(
            status.HTTP_200_OK if is_ready else status.HTTP_503_SERVICE_UNAVAILABLE
        ),
        content={"status": "ok" if is_ready else "unavailable", "checks": checks},
        headers={"Cache-Control": "no-store"},
    )
