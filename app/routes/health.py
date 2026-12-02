import logging
from typing import Annotated

from elasticsearch import Elasticsearch
from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.elasticsearch_client import get_elasticsearch
from app.models.backup import Backup, BackupStatus
from app.services.health import check_elasticsearch, check_postgresql
from app.services.maintenance import REINDEX_REQUIRED_ERROR, maintenance_state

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
    if maintenance_state.active:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "unavailable",
                "checks": {**checks, "maintenance": "restore_active"},
            },
            headers={"Cache-Control": "no-store"},
        )
    if maintenance_state.search_stale:
        checks["elasticsearch"] = "reindex_required"

    try:
        check_postgresql(session)
        reindex_required = session.scalar(
            select(Backup.id)
            .where(
                Backup.status == BackupStatus.RESTORED,
                Backup.error_message == REINDEX_REQUIRED_ERROR,
            )
            .limit(1)
        )
        if reindex_required is not None:
            checks["elasticsearch"] = "reindex_required"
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
