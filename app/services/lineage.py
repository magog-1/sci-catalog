import uuid
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from app.models.data_object import DataObject, ObjectStatus
from app.models.lineage import LineageEvent, LineageEventType
from app.models.user import User


def record_lineage_event(
    session: Session,
    *,
    event_type: LineageEventType,
    description: str,
    actor: User | None,
    source_object_id: uuid.UUID | None = None,
    target_object_id: uuid.UUID | None = None,
) -> LineageEvent:
    event = LineageEvent(
        id=uuid.uuid4(),
        source_object_id=source_object_id,
        target_object_id=target_object_id,
        event_type=event_type,
        description=description,
        actor_id=actor.id if actor else None,
    )
    session.add(event)
    return event


def object_lineage(
    session: Session, data_object: DataObject
) -> dict[str, Any]:
    parent = (
        session.get(DataObject, data_object.derived_from_id)
        if data_object.derived_from_id
        else None
    )
    derivatives = list(
        session.scalars(
            select(DataObject)
            .where(
                DataObject.derived_from_id == data_object.id,
                DataObject.status != ObjectStatus.DELETED,
            )
            .order_by(DataObject.created_at, DataObject.id)
        ).all()
    )
    events = list(
        session.scalars(
            select(LineageEvent)
            .options(
                joinedload(LineageEvent.source_object),
                joinedload(LineageEvent.target_object),
                joinedload(LineageEvent.actor),
            )
            .where(
                or_(
                    LineageEvent.source_object_id == data_object.id,
                    LineageEvent.target_object_id == data_object.id,
                )
            )
            .order_by(LineageEvent.created_at.desc(), LineageEvent.id)
            .limit(20)
        ).all()
    )
    return {"parent": parent, "derivatives": derivatives, "events": events}
