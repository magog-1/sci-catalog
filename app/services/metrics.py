import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.data_object import DataObject, ObjectStatus
from app.models.department import Department
from app.models.duplicate import DuplicateLink, DuplicateStatus
from app.models.metric import MetricScopeType, MetricSnapshot
from app.models.quality import QualityResult, QualityResultStatus, QualityRule
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.metric_settings import (
    GROUP_WEIGHTS,
    MODEL_VERSION,
    load_metric_parameters,
)
from app.services.quality import latest_quality_results_cte

HARRINGTON_LEVELS = (
    (0.20, "Очень низкая токсичность"),
    (0.37, "Низкая токсичность"),
    (0.63, "Средняя токсичность"),
    (0.80, "Высокая токсичность"),
)


class MetricServiceError(ValueError):
    status_code = 400


class MetricPermissionError(MetricServiceError):
    status_code = 403


def residual_relevance(age_days: float, half_life_years: float) -> float:
    return math.exp(-math.log(2) * max(0, age_days) / (365.25 * half_life_years))


def harrington_level(toxicity: float | None) -> str | None:
    if toxicity is None:
        return None
    for upper_boundary, label in HARRINGTON_LEVELS:
        if toxicity < upper_boundary:
            return label
    return "Очень высокая токсичность"


def object_size(data_object: DataObject) -> int:
    return data_object.size_bytes or 0


def reason_metrics(objects: Sequence[DataObject], total_count: int) -> dict[str, Any]:
    return {
        "object_count": len(objects),
        "object_share": len(objects) / total_count if total_count else 0,
        "bytes": sum(object_size(item) for item in objects),
    }


def build_metrics(
    *,
    objects: Sequence[DataObject],
    duplicate_links: Sequence[DuplicateLink],
    quality_rules: Sequence[QualityRule],
    quality_results: Sequence[QualityResult],
    parameters: dict[str, Any],
    evaluation_at: datetime,
    previous_total_bytes: int | None = None,
) -> dict[str, Any]:
    evaluation_at = evaluation_at.astimezone(UTC)
    evaluation_date = evaluation_at.date()
    active_objects = [item for item in objects if item.status == ObjectStatus.ACTIVE]
    objects_by_id = {item.id: item for item in active_objects}
    object_count = len(active_objects)
    total_bytes = sum(object_size(item) for item in active_objects)
    total_gb = total_bytes / 10**9
    total_tb = total_bytes / 10**12

    duplicate_ids: set[uuid.UUID] = set()
    confirmed_pairs = 0
    detected_pairs = 0
    for link in duplicate_links:
        first = objects_by_id.get(link.object_id)
        second = objects_by_id.get(link.candidate_id)
        if first is None and second is None:
            continue
        if (
            first is not None
            and second is not None
            and first.version_group_id == second.version_group_id
        ):
            continue
        if link.status == DuplicateStatus.DETECTED:
            detected_pairs += 1
        if link.status != DuplicateStatus.CONFIRMED:
            continue
        confirmed_pairs += 1
        for object_id in (link.object_id, link.candidate_id):
            if object_id in objects_by_id and object_id != link.golden_record_id:
                duplicate_ids.add(object_id)

    old_version_ids = {item.id for item in active_objects if not item.is_current}
    redundant_derived_ids = {
        item.id
        for item in active_objects
        if item.derived_from_id is not None and item.is_redundant
    }
    redundant_ids = duplicate_ids | old_version_ids | redundant_derived_ids
    redundant_bytes = sum(object_size(objects_by_id[item]) for item in redundant_ids)
    redundancy = min(1, redundant_bytes / total_bytes) if total_bytes else 0.0

    duplicate_objects = [objects_by_id[item] for item in duplicate_ids]
    old_versions = [objects_by_id[item] for item in old_version_ids]
    redundant_derivatives = [objects_by_id[item] for item in redundant_derived_ids]
    duplicate_values = reason_metrics(duplicate_objects, object_count)
    old_version_values = reason_metrics(old_versions, object_count)
    redundant_derived_values = reason_metrics(redundant_derivatives, object_count)

    ages: list[float] = []
    weighted_relevance_loss = 0.0
    dark_objects: list[DataObject] = []
    expired_retention: list[DataObject] = []
    dark_threshold = evaluation_at - timedelta(days=int(parameters["dark_days"]))
    for item in active_objects:
        content_date = item.publication_date or item.created_at.date()
        age_days = max(0, (evaluation_date - content_date).days)
        ages.append(age_days)
        half_life = float(parameters[f"half_life.{item.object_type.value}"])
        relevance = residual_relevance(age_days, half_life)
        weighted_relevance_loss += object_size(item) * (1 - relevance)
        reference_access_at = item.last_access_at or item.created_at
        if reference_access_at.astimezone(UTC) < dark_threshold:
            dark_objects.append(item)
        if item.retention_until is not None and item.retention_until < evaluation_date:
            expired_retention.append(item)

    relevance = weighted_relevance_loss / total_bytes if total_bytes else 0.0
    dark_bytes = sum(object_size(item) for item in dark_objects)
    expired_retention_bytes = sum(object_size(item) for item in expired_retention)

    compression_objects = [
        item
        for item in active_objects
        if item.size_bytes is not None
        and item.compressed_size_bytes is not None
        and item.compressed_size_bytes > 0
    ]
    compression_original_bytes = sum(object_size(item) for item in compression_objects)
    compression_compressed_bytes = sum(
        item.compressed_size_bytes or 0 for item in compression_objects
    )
    compression_ratio = (
        compression_original_bytes / compression_compressed_bytes
        if compression_objects and compression_compressed_bytes > 0
        else None
    )
    compression_coverage = (
        compression_original_bytes / total_bytes if total_bytes else 0.0
    )

    active_rule_ids = {rule.id for rule in quality_rules if rule.is_active}
    latest_results: dict[tuple[uuid.UUID, uuid.UUID], QualityResult] = {}
    for result in quality_results:
        key = (result.object_id, result.rule_id)
        if (
            result.object_id not in objects_by_id
            or result.rule_id not in active_rule_ids
        ):
            continue
        current = latest_results.get(key)
        if current is None or (result.checked_at, str(result.id)) > (
            current.checked_at,
            str(current.id),
        ):
            latest_results[key] = result

    checked_results = len(latest_results)
    failed_results = sum(
        result.status == QualityResultStatus.FAIL for result in latest_results.values()
    )
    quality = failed_results / checked_results if checked_results else None
    quality_denominator = object_count * len(active_rule_ids)
    quality_coverage = (
        checked_results / quality_denominator if quality_denominator else 0.0
    )
    failing_object_ids = {
        result.object_id
        for result in latest_results.values()
        if result.status == QualityResultStatus.FAIL
    }
    quality_by_rule = []
    for rule in sorted(quality_rules, key=lambda item: item.code):
        if rule.id not in active_rule_ids:
            continue
        rule_results = [
            result for result in latest_results.values() if result.rule_id == rule.id
        ]
        quality_by_rule.append(
            {
                "rule_id": str(rule.id),
                "code": rule.code,
                "name": rule.name,
                "checked": len(rule_results),
                "failed": sum(
                    result.status == QualityResultStatus.FAIL for result in rule_results
                ),
            }
        )

    volume = min(1, total_gb / float(parameters["storage_limit_gb"]))
    normalized = {
        "volume": max(0.0, min(1.0, volume)),
        "redundancy": max(0.0, min(1.0, redundancy)),
        "relevance": max(0.0, min(1.0, relevance)),
        "quality": quality,
    }
    if object_count == 0 or quality is None:
        toxicity = None
        eco_score = None
    else:
        toxicity = sum(
            GROUP_WEIGHTS[name] * value for name, value in normalized.items()
        )
        eco_score = 1 - toxicity

    annual_device_cost = float(parameters["device_cost_rub"]) / float(
        parameters["device_lifetime_years"]
    )
    annual_cost = (
        total_tb * annual_device_cost / float(parameters["device_usable_capacity_tb"])
    )
    monthly_cost = annual_cost / 12
    dark_byte_share = dark_bytes / total_bytes if total_bytes else 0.0
    energy_without_pue = (
        total_tb
        * float(parameters["device_average_power_w"])
        * 24
        * int(parameters["days_per_month"])
        / (1000 * float(parameters["device_usable_capacity_tb"]))
    )
    pue = float(parameters["pue"])

    return {
        "raw": {
            "object_count": object_count,
            "total_bytes": total_bytes,
            "total_gb": total_gb,
            "total_tb": total_tb,
            "average_size_bytes": total_bytes / object_count if object_count else 0,
            "archived_object_count": sum(
                item.status == ObjectStatus.ARCHIVED for item in objects
            ),
            "archived_bytes": sum(
                object_size(item)
                for item in objects
                if item.status == ObjectStatus.ARCHIVED
            ),
            "growth_absolute_bytes": (
                total_bytes - previous_total_bytes
                if previous_total_bytes is not None
                else None
            ),
            "growth_relative": (
                (total_bytes - previous_total_bytes) / previous_total_bytes
                if previous_total_bytes
                else None
            ),
            "redundant_object_count": len(redundant_ids),
            "redundant_bytes": redundant_bytes,
            "duplicate_object_count": duplicate_values["object_count"],
            "duplicate_object_share": duplicate_values["object_share"],
            "duplicate_bytes": duplicate_values["bytes"],
            "old_version_object_count": old_version_values["object_count"],
            "old_version_object_share": old_version_values["object_share"],
            "old_version_bytes": old_version_values["bytes"],
            "redundant_derived_object_count": redundant_derived_values["object_count"],
            "redundant_derived_object_share": redundant_derived_values["object_share"],
            "redundant_derived_bytes": redundant_derived_values["bytes"],
            "confirmed_duplicate_pairs": confirmed_pairs,
            "detected_duplicate_pairs": detected_pairs,
            "dark_object_count": len(dark_objects),
            "dark_object_share": len(dark_objects) / object_count
            if object_count
            else 0,
            "dark_bytes": dark_bytes,
            "dark_byte_share": dark_byte_share,
            "average_age_days": sum(ages) / len(ages) if ages else None,
            "max_age_days": max(ages) if ages else None,
            "expired_retention_count": len(expired_retention),
            "expired_retention_share": (
                len(expired_retention) / object_count if object_count else 0
            ),
            "expired_retention_bytes": expired_retention_bytes,
            "expired_retention_byte_share": (
                expired_retention_bytes / total_bytes if total_bytes else 0
            ),
            "active_quality_rules": len(active_rule_ids),
            "checked_quality_results": checked_results,
            "failed_quality_results": failed_results,
            "objects_with_quality_failures": len(failing_object_ids),
            "quality_by_rule": quality_by_rule,
        },
        "normalized": normalized,
        "integral": {
            "toxicity": toxicity,
            "eco_score": eco_score,
            "harrington_level": harrington_level(toxicity),
        },
        "economics": {
            "annual_cost_rub": annual_cost,
            "monthly_cost_rub": monthly_cost,
            "redundant_annual_cost_rub": annual_cost * redundancy,
            "dark_annual_cost_rub": annual_cost * dark_byte_share,
        },
        "energy": {
            "without_pue_kwh_month": energy_without_pue,
            "pue_addition_kwh_month": energy_without_pue * (pue - 1),
            "total_kwh_month": energy_without_pue * pue,
            "pue": pue,
        },
        "coverage": {
            "quality": quality_coverage,
            "compression": compression_coverage,
            "compression_ratio": compression_ratio,
            "compression_original_bytes": compression_original_bytes,
            "compression_compressed_bytes": compression_compressed_bytes,
        },
        "model_version": MODEL_VERSION,
    }


def get_latest_snapshot(
    session: Session, scope_type: MetricScopeType, scope_id: uuid.UUID | None = None
) -> MetricSnapshot | None:
    filters = [MetricSnapshot.scope_type == scope_type]
    if scope_type == MetricScopeType.SYSTEM:
        filters.append(MetricSnapshot.scope_id.is_(None))
    else:
        filters.append(MetricSnapshot.scope_id == scope_id)
    return session.scalar(
        select(MetricSnapshot)
        .where(*filters)
        .order_by(MetricSnapshot.calculated_at.desc(), MetricSnapshot.id.desc())
        .limit(1)
    )


@dataclass(frozen=True)
class MetricCalculationState:
    objects: Sequence[DataObject]
    duplicate_links: Sequence[DuplicateLink]
    quality_rules: Sequence[QualityRule]
    quality_results: Sequence[QualityResult]
    parameters: dict[str, Any]
    evaluation_at: datetime


def load_calculation_state(
    session: Session,
    *,
    scope_type: MetricScopeType = MetricScopeType.SYSTEM,
    scope_id: uuid.UUID | None = None,
    evaluation_at: datetime | None = None,
    parameters: dict[str, Any] | None = None,
) -> MetricCalculationState:
    evaluation_at = (evaluation_at or datetime.now(UTC)).astimezone(UTC)
    filters = [
        DataObject.status.in_([ObjectStatus.ACTIVE, ObjectStatus.ARCHIVED])
    ]
    if scope_type == MetricScopeType.DEPARTMENT:
        if scope_id is None:
            raise MetricServiceError("Для снимка отдела необходимо указать отдел.")
        filters.append(DataObject.department_id == scope_id)
    objects = list(session.scalars(select(DataObject).where(*filters)).all())
    active_object_ids = [
        item.id for item in objects if item.status == ObjectStatus.ACTIVE
    ]
    duplicate_links: list[DuplicateLink] = []
    latest_results: list[QualityResult] = []
    quality_rules = list(
        session.scalars(
            select(QualityRule).where(QualityRule.is_active.is_(True))
        ).all()
    )
    if active_object_ids:
        duplicate_links = list(
            session.scalars(
                select(DuplicateLink).where(
                    DuplicateLink.status.in_(
                        [DuplicateStatus.CONFIRMED, DuplicateStatus.DETECTED]
                    ),
                    or_(
                        DuplicateLink.object_id.in_(active_object_ids),
                        DuplicateLink.candidate_id.in_(active_object_ids),
                    ),
                )
            ).all()
        )
        latest = latest_quality_results_cte()
        latest_results = list(
            session.scalars(
                select(QualityResult)
                .join(latest, QualityResult.id == latest.c.id)
                .where(
                    QualityResult.object_id.in_(active_object_ids),
                    QualityResult.rule_id.in_([rule.id for rule in quality_rules]),
                )
            ).all()
        )
    return MetricCalculationState(
        objects=objects,
        duplicate_links=duplicate_links,
        quality_rules=quality_rules,
        quality_results=latest_results,
        parameters=parameters or load_metric_parameters(session),
        evaluation_at=evaluation_at,
    )


def calculate_state_metrics(
    state: MetricCalculationState, *, previous_total_bytes: int | None = None
) -> dict[str, Any]:
    return build_metrics(
        objects=state.objects,
        duplicate_links=state.duplicate_links,
        quality_rules=state.quality_rules,
        quality_results=state.quality_results,
        parameters=state.parameters,
        evaluation_at=state.evaluation_at,
        previous_total_bytes=previous_total_bytes,
    )


def calculate_scope_metrics(
    session: Session,
    *,
    scope_type: MetricScopeType = MetricScopeType.SYSTEM,
    scope_id: uuid.UUID | None = None,
    evaluation_at: datetime | None = None,
    previous_snapshot: MetricSnapshot | None = None,
    parameters: dict[str, Any] | None = None,
) -> dict[str, Any]:
    state = load_calculation_state(
        session,
        scope_type=scope_type,
        scope_id=scope_id,
        evaluation_at=evaluation_at,
        parameters=parameters,
    )
    if previous_snapshot is None:
        previous_snapshot = get_latest_snapshot(session, scope_type, scope_id)
    previous_total_bytes = (
        previous_snapshot.metrics["raw"]["total_bytes"] if previous_snapshot else None
    )
    return calculate_state_metrics(
        state, previous_total_bytes=previous_total_bytes
    )


def list_metric_snapshots(
    session: Session,
    *,
    scope_type: MetricScopeType,
    scope_id: uuid.UUID | None = None,
    limit: int = 100,
) -> list[MetricSnapshot]:
    filters = [MetricSnapshot.scope_type == scope_type]
    if scope_type == MetricScopeType.SYSTEM:
        filters.append(MetricSnapshot.scope_id.is_(None))
    else:
        filters.append(MetricSnapshot.scope_id == scope_id)
    return list(
        session.scalars(
            select(MetricSnapshot)
            .where(*filters)
            .order_by(MetricSnapshot.calculated_at.desc(), MetricSnapshot.id.desc())
            .limit(limit)
        ).all()
    )


def create_metric_snapshots(
    session: Session,
    *,
    actor: User,
    evaluation_at: datetime | None = None,
    ip_address: str | None = None,
) -> list[MetricSnapshot]:
    if not actor.is_active or actor.role not in {UserRole.STEWARD, UserRole.ADMIN}:
        raise MetricPermissionError("Рассчитывать снимки могут только steward и admin.")
    calculated_at = (evaluation_at or datetime.now(UTC)).astimezone(UTC)
    parameters = {
        **load_metric_parameters(session),
        "group_weights": GROUP_WEIGHTS,
        "evaluation_date": calculated_at.date().isoformat(),
        "evaluation_at": calculated_at.isoformat(),
    }
    scopes = [(MetricScopeType.SYSTEM, None)]
    departments = list(
        session.scalars(
            select(Department).order_by(Department.name, Department.id)
        ).all()
    )
    scopes.extend(
        (MetricScopeType.DEPARTMENT, department.id) for department in departments
    )
    snapshots = []
    for scope_type, scope_id in scopes:
        previous = get_latest_snapshot(session, scope_type, scope_id)
        metrics = calculate_scope_metrics(
            session,
            scope_type=scope_type,
            scope_id=scope_id,
            evaluation_at=calculated_at,
            previous_snapshot=previous,
            parameters=parameters,
        )
        snapshot = MetricSnapshot(
            scope_type=scope_type,
            scope_id=scope_id,
            period_start=previous.calculated_at if previous else calculated_at,
            period_end=calculated_at,
            calculated_at=calculated_at,
            metrics=metrics,
            parameters=parameters,
        )
        session.add(snapshot)
        snapshots.append(snapshot)
    session.flush()
    record_audit(
        session,
        user_id=actor.id,
        action="metrics.snapshots_created",
        entity_type="metric_snapshot",
        entity_id=str(snapshots[0].id),
        details={
            "snapshot_count": len(snapshots),
            "department_count": len(departments),
            "calculated_at": calculated_at.isoformat(),
            "model_version": MODEL_VERSION,
        },
        ip_address=ip_address,
    )
    return snapshots
