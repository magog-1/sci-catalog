import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import NamedTuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models.data_object import DataObject, ObjectStatus
from app.models.quality import (
    QualityResult,
    QualityResultStatus,
    QualityRule,
    QualityRuleType,
)
from app.models.user import User, UserRole
from app.services.audit import record_audit

QUALITY_BATCH_SIZE = 50
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class QualityRuleDefinition(NamedTuple):
    id: uuid.UUID
    code: str
    name: str
    description: str
    rule_type: QualityRuleType


RULE_DEFINITIONS = (
    QualityRuleDefinition(
        uuid.UUID("10000000-0000-0000-0000-000000000001"),
        "required_metadata",
        "Обязательные метаданные",
        "Проверяет название, тип, владельца, отдел, категорию и источник.",
        QualityRuleType.REQUIRED_METADATA,
    ),
    QualityRuleDefinition(
        uuid.UUID("10000000-0000-0000-0000-000000000002"),
        "publication_date_not_future",
        "Дата публикации",
        "Проверяет, что дата публикации не находится в будущем.",
        QualityRuleType.PUBLICATION_DATE,
    ),
    QualityRuleDefinition(
        uuid.UUID("10000000-0000-0000-0000-000000000003"),
        "size_bytes_positive",
        "Размер в метаданных",
        "Проверяет, что размер объекта больше нуля.",
        QualityRuleType.SIZE_BYTES,
    ),
    QualityRuleDefinition(
        uuid.UUID("10000000-0000-0000-0000-000000000004"),
        "sha256_present",
        "SHA-256 в метаданных",
        "Проверяет наличие строки из 64 шестнадцатеричных символов.",
        QualityRuleType.SHA256,
    ),
    QualityRuleDefinition(
        uuid.UUID("10000000-0000-0000-0000-000000000005"),
        "doi_no_conflict",
        "Конфликт DOI",
        "Проверяет DOI на конфликт с другим независимым объектом.",
        QualityRuleType.DOI_CONFLICT,
    ),
)


class QualityCheckError(ValueError):
    status_code = 400


class QualityPermissionError(QualityCheckError):
    status_code = 403


@dataclass(frozen=True)
class QualityBatchResult:
    checked: int
    failed: int


@dataclass(frozen=True)
class QualitySummary:
    rules: list[QualityRule]
    rule_stats: dict[uuid.UUID, dict[str, int]]
    active_objects: int
    checked_objects: int
    checked_results: int
    failed_results: int
    coverage: float
    last_checked_at: datetime | None
    failing_objects: list[DataObject]


def can_check_quality(actor: User, data_object: DataObject) -> bool:
    if data_object.status == ObjectStatus.DELETED:
        return False
    return actor.role in {UserRole.STEWARD, UserRole.ADMIN} or (
        actor.role == UserRole.OWNER and data_object.owner_id == actor.id
    )


def ensure_can_check_quality(actor: User, data_object: DataObject) -> None:
    if not can_check_quality(actor, data_object):
        raise QualityPermissionError(
            "У вас недостаточно прав для проверки этого объекта."
        )


def ensure_quality_rules(session: Session) -> list[QualityRule]:
    existing = {
        rule.code: rule
        for rule in session.scalars(select(QualityRule)).all()
    }
    for definition in RULE_DEFINITIONS:
        if definition.code not in existing:
            session.add(
                QualityRule(
                    id=definition.id,
                    code=definition.code,
                    name=definition.name,
                    description=definition.description,
                    rule_type=definition.rule_type,
                    config={},
                    is_active=True,
                )
            )
    session.flush()
    return list(
        session.scalars(
            select(QualityRule)
            .where(QualityRule.is_active.is_(True))
            .order_by(QualityRule.code)
        ).all()
    )


def check_required_metadata(
    session: Session, data_object: DataObject, rule: QualityRule
) -> tuple[QualityResultStatus, str | None]:
    del session, rule
    fields = {
        "название": data_object.title,
        "тип": data_object.object_type,
        "владелец": data_object.owner_id,
        "отдел": data_object.department_id,
        "категория": data_object.category_id,
        "источник": data_object.source_type,
    }
    missing = [label for label, value in fields.items() if not value]
    if missing:
        return QualityResultStatus.FAIL, "Не заполнены: " + ", ".join(missing) + "."
    return QualityResultStatus.PASS, None


def check_publication_date(
    session: Session, data_object: DataObject, rule: QualityRule
) -> tuple[QualityResultStatus, str | None]:
    del session, rule
    if data_object.publication_date and data_object.publication_date > date.today():
        publication_date = data_object.publication_date.isoformat()
        return (
            QualityResultStatus.FAIL,
            f"Дата публикации {publication_date} находится в будущем.",
        )
    return QualityResultStatus.PASS, None


def check_size_bytes(
    session: Session, data_object: DataObject, rule: QualityRule
) -> tuple[QualityResultStatus, str | None]:
    del session, rule
    if data_object.size_bytes is None or data_object.size_bytes <= 0:
        return (
            QualityResultStatus.FAIL,
            "Размер в метаданных не задан или не положителен.",
        )
    return QualityResultStatus.PASS, None


def check_sha256(
    session: Session, data_object: DataObject, rule: QualityRule
) -> tuple[QualityResultStatus, str | None]:
    del session, rule
    if not data_object.sha256 or not SHA256_RE.fullmatch(data_object.sha256):
        return (
            QualityResultStatus.FAIL,
            "SHA-256 должен содержать 64 шестнадцатеричных символа.",
        )
    return QualityResultStatus.PASS, None


def check_doi_conflict(
    session: Session, data_object: DataObject, rule: QualityRule
) -> tuple[QualityResultStatus, str | None]:
    del rule
    if not data_object.normalized_doi:
        return QualityResultStatus.PASS, None
    conflict = session.scalar(
        select(DataObject.title)
        .where(
            DataObject.id != data_object.id,
            DataObject.normalized_doi == data_object.normalized_doi,
            DataObject.version_group_id != data_object.version_group_id,
            DataObject.status != ObjectStatus.DELETED,
        )
        .limit(1)
    )
    if conflict is not None:
        return (
            QualityResultStatus.FAIL,
            f"Нормализованный DOI совпадает с независимым объектом «{conflict}».",
        )
    return QualityResultStatus.PASS, None


RULE_HANDLERS = {
    QualityRuleType.REQUIRED_METADATA: check_required_metadata,
    QualityRuleType.PUBLICATION_DATE: check_publication_date,
    QualityRuleType.SIZE_BYTES: check_size_bytes,
    QualityRuleType.SHA256: check_sha256,
    QualityRuleType.DOI_CONFLICT: check_doi_conflict,
}


def run_object_quality_checks(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    ip_address: str | None,
) -> list[QualityResult]:
    ensure_can_check_quality(actor, data_object)
    rules = ensure_quality_rules(session)
    checked_at = datetime.now(UTC)
    results = []
    for rule in rules:
        handler = RULE_HANDLERS[rule.rule_type]
        status, details = handler(session, data_object, rule)
        result = QualityResult(
            object_id=data_object.id,
            rule_id=rule.id,
            status=status,
            details=details,
            checked_at=checked_at,
        )
        session.add(result)
        results.append(result)
    record_audit(
        session,
        user_id=actor.id,
        action="quality.checked",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={
            "checked_rules": len(results),
            "failed_rules": sum(
                result.status == QualityResultStatus.FAIL for result in results
            ),
            "checked_at": checked_at.isoformat(),
        },
        ip_address=ip_address,
    )
    return results


def run_quality_batch(
    session: Session,
    *,
    actor: User,
    ip_address: str | None,
    batch_size: int = QUALITY_BATCH_SIZE,
) -> QualityBatchResult:
    if actor.role not in {UserRole.OWNER, UserRole.STEWARD, UserRole.ADMIN}:
        raise QualityPermissionError("У вас недостаточно прав для запуска проверок.")
    ensure_quality_rules(session)
    filters = [DataObject.status == ObjectStatus.ACTIVE]
    if actor.role == UserRole.OWNER:
        filters.append(DataObject.owner_id == actor.id)
    object_ids = list(
        session.scalars(
            select(DataObject.id).where(*filters).order_by(DataObject.id)
        ).all()
    )
    record_audit(
        session,
        user_id=actor.id,
        action="quality.batch_started",
        entity_type="quality_check",
        details={"selected_objects": len(object_ids)},
        ip_address=ip_address,
    )
    session.commit()
    checked = 0
    failed = 0
    for offset in range(0, len(object_ids), batch_size):
        for object_id in object_ids[offset : offset + batch_size]:
            data_object = session.get(DataObject, object_id)
            if data_object is None or data_object.status != ObjectStatus.ACTIVE:
                continue
            try:
                run_object_quality_checks(
                    session,
                    data_object=data_object,
                    actor=actor,
                    ip_address=ip_address,
                )
                session.commit()
                checked += 1
            except Exception:
                session.rollback()
                failed += 1
    return QualityBatchResult(checked=checked, failed=failed)


def run_automatic_quality_checks(
    session: Session,
    *,
    object_id: uuid.UUID,
    actor: User,
    ip_address: str | None,
) -> bool:
    try:
        data_object = session.get(DataObject, object_id)
        if data_object is None:
            return False
        run_object_quality_checks(
            session,
            data_object=data_object,
            actor=actor,
            ip_address=ip_address,
        )
        session.commit()
        return True
    except Exception:
        session.rollback()
        return False


def latest_quality_results_cte():
    return (
        select(QualityResult)
        .distinct(QualityResult.object_id, QualityResult.rule_id)
        .order_by(
            QualityResult.object_id,
            QualityResult.rule_id,
            QualityResult.checked_at.desc(),
            QualityResult.id.desc(),
        )
        .cte("latest_quality_results")
    )


def list_latest_object_results(
    session: Session, data_object: DataObject
) -> list[QualityResult]:
    latest = latest_quality_results_cte()
    return list(
        session.scalars(
            select(QualityResult)
            .join(latest, QualityResult.id == latest.c.id)
            .options(joinedload(QualityResult.rule))
            .where(QualityResult.object_id == data_object.id)
            .order_by(QualityResult.checked_at.desc(), QualityResult.rule_id)
        ).all()
    )


def list_object_quality_history(
    session: Session, data_object: DataObject, limit: int = 100
) -> list[QualityResult]:
    return list(
        session.scalars(
            select(QualityResult)
            .options(joinedload(QualityResult.rule))
            .where(QualityResult.object_id == data_object.id)
            .order_by(QualityResult.checked_at.desc(), QualityResult.id.desc())
            .limit(limit)
        ).all()
    )


def quality_summary(session: Session) -> QualitySummary:
    rules = ensure_quality_rules(session)
    latest = latest_quality_results_cte()
    rows = list(
        session.execute(
            select(latest, DataObject.id)
            .join(DataObject, DataObject.id == latest.c.object_id)
            .where(DataObject.status == ObjectStatus.ACTIVE)
        ).all()
    )
    active_rules = {rule.id for rule in rules}
    rows = [row for row in rows if row.rule_id in active_rules]
    active_objects = session.scalar(
        select(func.count(DataObject.id)).where(
            DataObject.status == ObjectStatus.ACTIVE
        )
    ) or 0
    checked_object_ids = {row.object_id for row in rows}
    failing_object_ids = {
        row.object_id for row in rows if row.status == QualityResultStatus.FAIL
    }
    failing_objects = []
    if failing_object_ids:
        failing_objects = list(
            session.scalars(
                select(DataObject)
                .options(joinedload(DataObject.owner))
                .where(DataObject.id.in_(failing_object_ids))
                .order_by(DataObject.title, DataObject.id)
            ).all()
        )
    rule_stats = {
        rule.id: {
            "checked": sum(row.rule_id == rule.id for row in rows),
            "failed": sum(
                row.rule_id == rule.id and row.status == QualityResultStatus.FAIL
                for row in rows
            ),
        }
        for rule in rules
    }
    denominator = active_objects * len(rules)
    return QualitySummary(
        rules=rules,
        rule_stats=rule_stats,
        active_objects=active_objects,
        checked_objects=len(checked_object_ids),
        checked_results=len(rows),
        failed_results=sum(row.status == QualityResultStatus.FAIL for row in rows),
        coverage=len(rows) / denominator if denominator else 0.0,
        last_checked_at=max((row.checked_at for row in rows), default=None),
        failing_objects=failing_objects,
    )
