import uuid

from sqlalchemy.orm import Session

from app.models.user import User
from app.services.duplicates import run_automatic_duplicate_scan
from app.services.quality import run_automatic_quality_checks


def run_automatic_governance_analysis(
    session: Session,
    *,
    object_id: uuid.UUID,
    actor: User,
    ip_address: str | None,
) -> bool:
    quality_succeeded = run_automatic_quality_checks(
        session,
        object_id=object_id,
        actor=actor,
        ip_address=ip_address,
    )
    duplicates_succeeded = run_automatic_duplicate_scan(
        session,
        object_id=object_id,
        actor=actor,
        ip_address=ip_address,
    )
    return quality_succeeded and duplicates_succeeded
