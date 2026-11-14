from sqlalchemy.orm import Session

from app.models.user import User
from app.services.audit import record_audit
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
    return result
