from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.backup import Backup, BackupStatus
from app.models.user import User
from app.services.audit import record_audit
from app.services.maintenance import REINDEX_REQUIRED_ERROR, maintenance_state
from app.services.search.service import ReindexResult, SearchService, SearchServiceError


def reindex_with_audit(
    session: Session,
    search: SearchService,
    *,
    actor: User | None,
    ip_address: str | None = None,
) -> ReindexResult:
    actor_id = actor.id if actor else None
    record_audit(
        session,
        user_id=actor_id,
        action="search.reindex_started",
        entity_type="search_index",
        entity_id="data_objects",
    )
    session.commit()
    try:
        result = search.reindex_all(session)
    except SearchServiceError:
        session.rollback()
        record_audit(
            session,
            user_id=actor_id,
            action="search.reindex_finished",
            entity_type="search_index",
            entity_id="data_objects",
            details={"status": "failed"},
            ip_address=ip_address,
        )
        session.commit()
        raise
    restored_backups = session.scalars(
        select(Backup).where(
            Backup.status == BackupStatus.RESTORED,
            Backup.error_message == REINDEX_REQUIRED_ERROR,
        )
    ).all()
    for backup in restored_backups:
        backup.error_message = None
    record_audit(
        session,
        user_id=actor_id,
        action="search.reindex_finished",
        entity_type="search_index",
        entity_id="data_objects",
        details={
            "status": "completed",
            "object_count": result.object_count,
            "duration_seconds": round(result.duration_seconds, 3),
        },
        ip_address=ip_address,
    )
    session.commit()
    maintenance_state.set_search_stale(False)
    return result
