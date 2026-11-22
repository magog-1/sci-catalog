import enum
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.models.data_object import DataObject, ObjectStatus
from app.models.duplicate import DuplicateStatus
from app.models.quality import QualityResultStatus
from app.services.metrics import (
    MetricCalculationState,
    calculate_state_metrics,
    load_calculation_state,
    object_size,
)


class RecommendationType(str, enum.Enum):
    DETECTED_DUPLICATE = "detected_duplicate"
    CONFIRMED_DUPLICATE = "confirmed_duplicate"
    OLD_VERSION = "old_version"
    DARK_OBJECT = "dark_object"
    EXPIRED_RETENTION = "expired_retention"
    QUALITY_FAILURE = "quality_failure"
    REDUNDANT_DERIVED = "redundant_derived"


ARCHIVE_RECOMMENDATION_TYPES = {
    RecommendationType.CONFIRMED_DUPLICATE,
    RecommendationType.OLD_VERSION,
    RecommendationType.DARK_OBJECT,
    RecommendationType.EXPIRED_RETENTION,
    RecommendationType.REDUNDANT_DERIVED,
}
RECOMMENDATION_TYPE_LABELS = {
    RecommendationType.DETECTED_DUPLICATE: "Проверка кандидата в дубликаты",
    RecommendationType.CONFIRMED_DUPLICATE: "Архивация неосновного дубликата",
    RecommendationType.OLD_VERSION: "Архивация старой версии",
    RecommendationType.DARK_OBJECT: "Рассмотрение тёмного объекта",
    RecommendationType.EXPIRED_RETENTION: "Истёкший retention",
    RecommendationType.QUALITY_FAILURE: "Исправление качества",
    RecommendationType.REDUNDANT_DERIVED: "Архивация избыточной производной",
}


@dataclass(frozen=True)
class ArchiveForecast:
    delta_toxicity: float | None
    before_toxicity: float | None
    after_toxicity: float | None
    bytes_reduction: int
    annual_cost_reduction_rub: float
    energy_reduction_kwh_month: float


@dataclass(frozen=True)
class Recommendation:
    kind: RecommendationType
    reason: str
    title: str
    department_ids: tuple[uuid.UUID, ...]
    affected_bytes: int
    action_url: str
    action_label: str
    forecast: ArchiveForecast | None
    object_id: uuid.UUID | None = None
    duplicate_link_id: uuid.UUID | None = None

    @property
    def is_archive(self) -> bool:
        return self.kind in ARCHIVE_RECOMMENDATION_TYPES

    @property
    def delta_toxicity(self) -> float | None:
        return self.forecast.delta_toxicity if self.forecast else None


def forecast_archive(
    state: MetricCalculationState,
    object_id: uuid.UUID,
    *,
    before_metrics: dict[str, Any] | None = None,
) -> ArchiveForecast:
    target = next(
        (
            item
            for item in state.objects
            if item.id == object_id and item.status == ObjectStatus.ACTIVE
        ),
        None,
    )
    if target is None:
        raise ValueError("Прогноз доступен только для активного объекта.")
    before = before_metrics or calculate_state_metrics(state)
    after_state = MetricCalculationState(
        objects=tuple(item for item in state.objects if item.id != object_id),
        duplicate_links=state.duplicate_links,
        quality_rules=state.quality_rules,
        quality_results=state.quality_results,
        parameters=state.parameters,
        evaluation_at=state.evaluation_at,
    )
    after = calculate_state_metrics(after_state)
    before_toxicity = before["integral"]["toxicity"]
    after_toxicity = after["integral"]["toxicity"]
    delta_toxicity = (
        before_toxicity - after_toxicity
        if before_toxicity is not None and after_toxicity is not None
        else None
    )
    return ArchiveForecast(
        delta_toxicity=delta_toxicity,
        before_toxicity=before_toxicity,
        after_toxicity=after_toxicity,
        bytes_reduction=(before["raw"]["total_bytes"] - after["raw"]["total_bytes"]),
        annual_cost_reduction_rub=(
            before["economics"]["annual_cost_rub"]
            - after["economics"]["annual_cost_rub"]
        ),
        energy_reduction_kwh_month=(
            before["energy"]["total_kwh_month"] - after["energy"]["total_kwh_month"]
        ),
    )


def _archive_recommendation(
    state: MetricCalculationState,
    data_object: DataObject,
    *,
    kind: RecommendationType,
    reason: str,
    before_metrics: dict[str, Any],
) -> Recommendation:
    return Recommendation(
        kind=kind,
        reason=reason,
        title=data_object.title,
        department_ids=(data_object.department_id,),
        affected_bytes=object_size(data_object),
        action_url=f"/objects/{data_object.id}",
        action_label="Открыть объект",
        forecast=forecast_archive(state, data_object.id, before_metrics=before_metrics),
        object_id=data_object.id,
    )


def _recommendation_sort_key(recommendation: Recommendation) -> tuple[Any, ...]:
    delta = recommendation.delta_toxicity
    if delta is None:
        return (2, 0, -recommendation.affected_bytes, recommendation.title)
    return (
        0 if delta > 0 else 1,
        -delta,
        -recommendation.affected_bytes,
        recommendation.title,
    )


def build_recommendations(
    session: Session, *, evaluation_at: datetime | None = None
) -> list[Recommendation]:
    state = load_calculation_state(session, evaluation_at=evaluation_at)
    before_metrics = calculate_state_metrics(state)
    objects_by_id = {item.id: item for item in state.objects}
    active_objects = [
        item for item in state.objects if item.status == ObjectStatus.ACTIVE
    ]
    recommendations: list[Recommendation] = []
    confirmed_targets: dict[uuid.UUID, DataObject] = {}

    for link in state.duplicate_links:
        first = objects_by_id.get(link.object_id)
        second = objects_by_id.get(link.candidate_id)
        if first is None or second is None:
            continue
        if first.version_group_id == second.version_group_id:
            continue
        if link.status == DuplicateStatus.DETECTED:
            involved = [
                item for item in (first, second) if item.status == ObjectStatus.ACTIVE
            ]
            if involved:
                recommendations.append(
                    Recommendation(
                        kind=RecommendationType.DETECTED_DUPLICATE,
                        reason=(
                            "Кандидат требует подтверждения или отклонения; "
                            "объём сам по себе не меняется."
                        ),
                        title=f"{first.title} ↔ {second.title}",
                        department_ids=tuple(
                            dict.fromkeys(item.department_id for item in involved)
                        ),
                        affected_bytes=sum(object_size(item) for item in involved),
                        action_url="/duplicates?status_filter=detected",
                        action_label="Проверить пару",
                        forecast=None,
                        duplicate_link_id=link.id,
                    )
                )
        elif link.status == DuplicateStatus.CONFIRMED:
            for item in (first, second):
                if (
                    item.status == ObjectStatus.ACTIVE
                    and item.id != link.golden_record_id
                ):
                    confirmed_targets[item.id] = item

    for data_object in confirmed_targets.values():
        recommendations.append(
            _archive_recommendation(
                state,
                data_object,
                kind=RecommendationType.CONFIRMED_DUPLICATE,
                reason=(
                    "Объект подтверждён как не-golden дубликат. "
                    "Golden record не архивируется этой рекомендацией."
                ),
                before_metrics=before_metrics,
            )
        )

    dark_threshold = state.evaluation_at.astimezone(UTC) - timedelta(
        days=int(state.parameters["dark_days"])
    )
    evaluation_date = state.evaluation_at.astimezone(UTC).date()
    for data_object in active_objects:
        if not data_object.is_current:
            recommendations.append(
                _archive_recommendation(
                    state,
                    data_object,
                    kind=RecommendationType.OLD_VERSION,
                    reason=(
                        "Активная запись не является текущей версией; "
                        "прежний файл сохранится в архиве."
                    ),
                    before_metrics=before_metrics,
                )
            )
        reference_access_at = data_object.last_access_at or data_object.created_at
        if reference_access_at.astimezone(UTC) < dark_threshold:
            recommendations.append(
                _archive_recommendation(
                    state,
                    data_object,
                    kind=RecommendationType.DARK_OBJECT,
                    reason=(
                        f"Нет обращений более {state.parameters['dark_days']} дней; "
                        "требуется решение об архивации."
                    ),
                    before_metrics=before_metrics,
                )
            )
        if (
            data_object.retention_until is not None
            and data_object.retention_until < evaluation_date
        ):
            recommendations.append(
                _archive_recommendation(
                    state,
                    data_object,
                    kind=RecommendationType.EXPIRED_RETENTION,
                    reason=(
                        "Срок хранения истёк "
                        f"{data_object.retention_until.strftime('%d.%m.%Y')}; "
                        "автоматическая архивация не выполняется."
                    ),
                    before_metrics=before_metrics,
                )
            )
        if data_object.derived_from_id is not None and data_object.is_redundant:
            recommendations.append(
                _archive_recommendation(
                    state,
                    data_object,
                    kind=RecommendationType.REDUNDANT_DERIVED,
                    reason=(
                        "Производный объект отмечен избыточным; "
                        "исходный объект остаётся без изменений."
                    ),
                    before_metrics=before_metrics,
                )
            )

    failing_object_ids = {
        result.object_id
        for result in state.quality_results
        if result.status == QualityResultStatus.FAIL
    }
    for object_id in failing_object_ids:
        data_object = objects_by_id[object_id]
        recommendations.append(
            Recommendation(
                kind=RecommendationType.QUALITY_FAILURE,
                reason=(
                    "Есть последние неуспешные проверки. Прогноз появится только "
                    "после реального исправления и повторной проверки."
                ),
                title=data_object.title,
                department_ids=(data_object.department_id,),
                affected_bytes=object_size(data_object),
                action_url=f"/objects/{data_object.id}",
                action_label="Открыть объект",
                forecast=None,
                object_id=data_object.id,
            )
        )
    return sorted(recommendations, key=_recommendation_sort_key)


def filter_recommendations(
    recommendations: list[Recommendation],
    *,
    kind: RecommendationType | None = None,
    department_id: uuid.UUID | None = None,
) -> list[Recommendation]:
    return [
        item
        for item in recommendations
        if (kind is None or item.kind == kind)
        and (department_id is None or department_id in item.department_ids)
    ]


def find_archive_recommendation(
    recommendations: list[Recommendation],
    *,
    object_id: uuid.UUID,
    kind: RecommendationType,
) -> Recommendation | None:
    if kind not in ARCHIVE_RECOMMENDATION_TYPES:
        return None
    return next(
        (
            item
            for item in recommendations
            if item.object_id == object_id and item.kind == kind and item.is_archive
        ),
        None,
    )
