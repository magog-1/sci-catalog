from datetime import date

from app.models.data_object import DataObject, ObjectStatus


def expired_retention_filters(evaluation_date: date) -> list[object]:
    return [
        DataObject.status == ObjectStatus.ACTIVE,
        DataObject.retention_until.is_not(None),
        DataObject.retention_until < evaluation_date,
    ]
