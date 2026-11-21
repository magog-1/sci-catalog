import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, ObjectType, SourceType
from app.models.department import Department
from app.models.duplicate import DuplicateLink, DuplicateMatchType, DuplicateStatus
from app.models.metric import MetricScopeType, MetricSnapshot, SystemSetting
from app.models.quality import QualityResult, QualityResultStatus, QualityRule
from app.models.user import User, UserRole
from app.services.metric_settings import (
    DEFAULT_METRIC_PARAMETERS,
    update_metric_settings,
)
from app.services.metrics import (
    MetricPermissionError,
    build_metrics,
    calculate_scope_metrics,
    create_metric_snapshots,
    harrington_level,
    residual_relevance,
)
from tests.helpers import create_user

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class MetricCatalog:
    owner_id: uuid.UUID
    department_id: uuid.UUID
    other_department_id: uuid.UUID
    category_id: uuid.UUID


@pytest.fixture
def metric_catalog(
    client: TestClient, session_factory: sessionmaker[Session]
) -> MetricCatalog:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    with session_factory() as session:
        with session.begin():
            department = Department(name="Отдел метрик")
            other_department = Department(name="Другой отдел")
            category = Category(name="Категория метрик", half_life_years=Decimal("2"))
            session.add_all([department, other_department, category])
            session.flush()
            return MetricCatalog(
                owner.id, department.id, other_department.id, category.id
            )


def add_object(
    factory: sessionmaker[Session],
    catalog: MetricCatalog,
    **overrides: Any,
) -> uuid.UUID:
    object_id = uuid.uuid4()
    values: dict[str, Any] = {
        "id": object_id,
        "title": f"Объект {object_id.hex[:8]}",
        "object_type": ObjectType.REPORT,
        "department_id": catalog.department_id,
        "category_id": catalog.category_id,
        "owner_id": catalog.owner_id,
        "source_type": SourceType.ARXIV,
        "external_id": object_id.hex,
        "publication_date": NOW.date() - timedelta(days=10),
        "size_bytes": 100,
        "compressed_size_bytes": None,
        "status": ObjectStatus.ACTIVE,
        "version_group_id": uuid.uuid4(),
        "version_number": 1,
        "is_current": True,
        "created_at": NOW - timedelta(days=10),
        "updated_at": NOW - timedelta(days=10),
    }
    values.update(overrides)
    with factory() as session:
        with session.begin():
            session.add(DataObject(**values))
    return object_id


def active_rules(factory: sessionmaker[Session]) -> list[QualityRule]:
    with factory() as session:
        return list(
            session.scalars(
                select(QualityRule)
                .where(QualityRule.is_active.is_(True))
                .order_by(QualityRule.code)
            ).all()
        )


def add_quality_result(
    factory: sessionmaker[Session],
    object_id: uuid.UUID,
    rule_id: uuid.UUID,
    status: QualityResultStatus,
    checked_at: datetime = NOW,
) -> None:
    with factory() as session:
        with session.begin():
            session.add(
                QualityResult(
                    id=uuid.uuid4(),
                    object_id=object_id,
                    rule_id=rule_id,
                    status=status,
                    checked_at=checked_at,
                )
            )


def add_duplicate_link(
    factory: sessionmaker[Session],
    first_id: uuid.UUID,
    second_id: uuid.UUID,
    *,
    golden_record_id: uuid.UUID | None,
    status: DuplicateStatus = DuplicateStatus.CONFIRMED,
) -> None:
    object_id, candidate_id = sorted((first_id, second_id), key=str)
    with factory() as session:
        with session.begin():
            session.add(
                DuplicateLink(
                    id=uuid.uuid4(),
                    object_id=object_id,
                    candidate_id=candidate_id,
                    match_type=DuplicateMatchType.SHA256,
                    score=Decimal("1"),
                    status=status,
                    golden_record_id=golden_record_id,
                    reviewed_by=(
                        factory_owner_id(factory)
                        if status != DuplicateStatus.DETECTED
                        else None
                    ),
                    reviewed_at=(NOW if status != DuplicateStatus.DETECTED else None),
                )
            )


def factory_owner_id(factory: sessionmaker[Session]) -> uuid.UUID:
    with factory() as session:
        owner_id = session.scalar(
            select(User.id).where(User.role == UserRole.OWNER).limit(1)
        )
        assert owner_id is not None
        return owner_id


def calculate(
    factory: sessionmaker[Session],
    *,
    scope_type: MetricScopeType = MetricScopeType.SYSTEM,
    scope_id: uuid.UUID | None = None,
    evaluation_at: datetime = NOW,
) -> dict[str, Any]:
    with factory() as session:
        return calculate_scope_metrics(
            session,
            scope_type=scope_type,
            scope_id=scope_id,
            evaluation_at=evaluation_at,
        )


def setting_values(**overrides: Any) -> dict[str, str]:
    values = {key: str(value) for key, value in DEFAULT_METRIC_PARAMETERS.items()}
    values.update({key: str(value) for key, value in overrides.items()})
    return values


@pytest.mark.parametrize(
    ("size_bytes", "expected"),
    [(2_000_000_000, 0.4), (10_000_000_000, 1.0)],
)
def test_volume_examples_1_and_2(
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
    size_bytes: int,
    expected: float,
) -> None:
    add_object(session_factory, metric_catalog, size_bytes=size_bytes)

    metrics = calculate(session_factory)

    assert metrics["normalized"]["volume"] == pytest.approx(expected)


def test_relevance_zero_and_exact_half_life_example_3() -> None:
    assert residual_relevance(0, 2) == 1
    assert residual_relevance(365.25 * 2, 2) == pytest.approx(0.5)
    assert 1 - residual_relevance(365.25 * 2, 2) == pytest.approx(0.5)


def test_quality_three_failures_of_twelve_example_4(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    object_ids = [add_object(session_factory, metric_catalog) for _ in range(3)]
    rules = active_rules(session_factory)[:4]
    with session_factory() as session:
        objects = list(session.scalars(select(DataObject)).all())
        results = []
        for index, (object_id, rule) in enumerate(
            (object_id, rule) for object_id in object_ids for rule in rules
        ):
            results.append(
                QualityResult(
                    id=uuid.uuid4(),
                    object_id=object_id,
                    rule_id=rule.id,
                    status=(
                        QualityResultStatus.FAIL
                        if index < 3
                        else QualityResultStatus.PASS
                    ),
                    checked_at=NOW,
                )
            )
        metrics = build_metrics(
            objects=objects,
            duplicate_links=[],
            quality_rules=rules,
            quality_results=results,
            parameters=DEFAULT_METRIC_PARAMETERS,
            evaluation_at=NOW,
        )

    assert metrics["normalized"]["quality"] == 0.25
    assert metrics["coverage"]["quality"] == 1


def test_duplicate_old_version_and_derived_are_counted_once_example_5(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    golden_id = add_object(session_factory, metric_catalog, size_bytes=100)
    duplicate_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=40,
        is_current=False,
        derived_from_id=golden_id,
        is_redundant=True,
    )
    add_duplicate_link(
        session_factory, golden_id, duplicate_id, golden_record_id=golden_id
    )

    metrics = calculate(session_factory)
    raw = metrics["raw"]

    assert raw["duplicate_object_count"] == 1
    assert raw["old_version_object_count"] == 1
    assert raw["redundant_derived_object_count"] == 1
    assert raw["redundant_object_count"] == 1
    assert raw["redundant_bytes"] == 40
    assert metrics["normalized"]["redundancy"] == pytest.approx(40 / 140)


def test_missing_quality_means_null_quality_and_integral_example_6(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(session_factory, metric_catalog)

    metrics = calculate(session_factory)

    assert metrics["normalized"]["quality"] is None
    assert metrics["integral"]["toxicity"] is None
    assert metrics["integral"]["eco_score"] is None
    assert metrics["integral"]["harrington_level"] is None
    assert metrics["coverage"]["quality"] == 0


def test_empty_catalog_has_zero_volume_and_null_integral(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    metrics = calculate(session_factory)

    assert metrics["raw"]["object_count"] == 0
    assert metrics["raw"]["total_bytes"] == 0
    assert metrics["normalized"]["volume"] == 0
    assert metrics["normalized"]["redundancy"] == 0
    assert metrics["normalized"]["relevance"] == 0
    assert metrics["normalized"]["quality"] is None
    assert metrics["integral"]["toxicity"] is None
    assert metrics["integral"]["eco_score"] is None


def test_archived_and_deleted_objects_are_excluded(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    active_id = add_object(session_factory, metric_catalog, size_bytes=100)
    archived_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=200,
        status=ObjectStatus.ARCHIVED,
    )
    add_object(
        session_factory,
        metric_catalog,
        size_bytes=300,
        status=ObjectStatus.DELETED,
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, archived_id, rule.id, QualityResultStatus.FAIL)
    add_quality_result(session_factory, active_id, rule.id, QualityResultStatus.PASS)

    metrics = calculate(session_factory)

    assert metrics["raw"]["object_count"] == 1
    assert metrics["raw"]["total_bytes"] == 100
    assert metrics["raw"]["checked_quality_results"] == 1
    assert metrics["raw"]["failed_quality_results"] == 0


def test_versions_of_one_group_are_not_duplicates(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    current_id = add_object(session_factory, metric_catalog)
    with session_factory() as session:
        version_group_id = session.get(DataObject, current_id).version_group_id
    old_id = add_object(
        session_factory,
        metric_catalog,
        is_current=False,
        version_group_id=version_group_id,
    )
    add_duplicate_link(session_factory, current_id, old_id, golden_record_id=current_id)

    raw = calculate(session_factory)["raw"]

    assert raw["duplicate_object_count"] == 0
    assert raw["duplicate_bytes"] == 0
    assert raw["confirmed_duplicate_pairs"] == 0
    assert raw["old_version_object_count"] == 1


def test_relevance_is_weighted_by_bytes(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    small_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=100,
        publication_date=NOW.date() - timedelta(days=1461),
    )
    large_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=900,
        publication_date=NOW.date(),
    )
    parameters = {**DEFAULT_METRIC_PARAMETERS, "half_life.report": 4}
    with session_factory() as session:
        objects = list(session.scalars(select(DataObject)).all())
        metrics = build_metrics(
            objects=objects,
            duplicate_links=[],
            quality_rules=[],
            quality_results=[],
            parameters=parameters,
            evaluation_at=NOW,
        )
        assert metrics["normalized"]["relevance"] == pytest.approx(0.05)
        small = session.get(DataObject, small_id)
        large = session.get(DataObject, large_id)
        small.publication_date = NOW.date()
        large.publication_date = NOW.date() - timedelta(days=1461)
        reversed_metrics = build_metrics(
            objects=[small, large],
            duplicate_links=[],
            quality_rules=[],
            quality_results=[],
            parameters=parameters,
            evaluation_at=NOW,
        )

    assert reversed_metrics["normalized"]["relevance"] == pytest.approx(0.45)


def test_future_publication_date_has_zero_age(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(
        session_factory,
        metric_catalog,
        publication_date=NOW.date() + timedelta(days=30),
        created_at=NOW - timedelta(days=400),
    )

    metrics = calculate(session_factory)

    assert metrics["raw"]["average_age_days"] == 0
    assert metrics["raw"]["max_age_days"] == 0
    assert metrics["normalized"]["relevance"] == 0


def test_dark_fallback_boundary_retention_and_no_side_effects(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    dark_id = add_object(
        session_factory,
        metric_catalog,
        created_at=NOW - timedelta(days=181),
        retention_until=NOW.date() - timedelta(days=1),
    )
    add_object(
        session_factory,
        metric_catalog,
        created_at=NOW - timedelta(days=180),
    )
    add_object(
        session_factory,
        metric_catalog,
        created_at=NOW - timedelta(days=400),
        last_access_at=NOW - timedelta(days=180),
    )
    with session_factory() as session:
        before = {
            item.id: (item.status, item.updated_at, item.retention_until)
            for item in session.scalars(select(DataObject)).all()
        }
        quality_count = session.scalar(select(func.count(QualityResult.id)))
        settings_count = session.scalar(select(func.count(SystemSetting.key)))
        metrics = calculate_scope_metrics(session, evaluation_at=NOW)
        after = {
            item.id: (item.status, item.updated_at, item.retention_until)
            for item in session.scalars(select(DataObject)).all()
        }
        assert after == before
        assert session.scalar(select(func.count(QualityResult.id))) == quality_count
        assert session.scalar(select(func.count(SystemSetting.key))) == settings_count
        assert session.get(DataObject, dark_id).status == ObjectStatus.ACTIVE

    assert metrics["raw"]["dark_object_count"] == 1
    assert metrics["raw"]["dark_bytes"] == 100
    assert metrics["raw"]["expired_retention_count"] == 1
    assert metrics["raw"]["expired_retention_bytes"] == 100


def test_quality_partial_coverage_and_only_latest_results(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    object_id = add_object(session_factory, metric_catalog)
    first_rule, second_rule = active_rules(session_factory)[:2]
    add_quality_result(
        session_factory,
        object_id,
        first_rule.id,
        QualityResultStatus.FAIL,
        NOW - timedelta(days=2),
    )
    add_quality_result(
        session_factory,
        object_id,
        first_rule.id,
        QualityResultStatus.PASS,
        NOW - timedelta(days=1),
    )
    add_quality_result(
        session_factory,
        object_id,
        second_rule.id,
        QualityResultStatus.FAIL,
        NOW,
    )

    metrics = calculate(session_factory)

    assert metrics["raw"]["checked_quality_results"] == 2
    assert metrics["raw"]["failed_quality_results"] == 1
    assert metrics["normalized"]["quality"] == 0.5
    assert metrics["coverage"]["quality"] == pytest.approx(2 / 5)
    assert metrics["raw"]["objects_with_quality_failures"] == 1


def test_compression_with_partial_coverage(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(
        session_factory,
        metric_catalog,
        size_bytes=100,
        compressed_size_bytes=50,
    )
    add_object(session_factory, metric_catalog, size_bytes=300)

    metrics = calculate(session_factory)

    assert metrics["coverage"]["compression_ratio"] == 2
    assert metrics["coverage"]["compression"] == 0.25
    assert metrics["coverage"]["compression_original_bytes"] == 100
    assert metrics["coverage"]["compression_compressed_bytes"] == 50


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "Очень низкая токсичность"),
        (0.199999, "Очень низкая токсичность"),
        (0.20, "Низкая токсичность"),
        (0.36, "Низкая токсичность"),
        (0.37, "Средняя токсичность"),
        (0.62, "Средняя токсичность"),
        (0.63, "Высокая токсичность"),
        (0.79, "Высокая токсичность"),
        (0.80, "Очень высокая токсичность"),
        (1.0, "Очень высокая токсичность"),
        (None, None),
    ],
)
def test_harrington_boundaries(value: float | None, expected: str | None) -> None:
    assert harrington_level(value) == expected


def test_cost_and_energy_numeric_example(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(session_factory, metric_catalog, size_bytes=10**12)

    metrics = calculate(session_factory)

    assert metrics["economics"]["annual_cost_rub"] == pytest.approx(1200)
    assert metrics["economics"]["monthly_cost_rub"] == pytest.approx(100)
    assert metrics["energy"]["without_pue_kwh_month"] == pytest.approx(5.76)
    assert metrics["energy"]["pue_addition_kwh_month"] == pytest.approx(3.1104)
    assert metrics["energy"]["total_kwh_month"] == pytest.approx(8.8704)


def test_zero_previous_volume_has_absolute_but_null_relative_growth(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(session_factory, metric_catalog, size_bytes=100)
    with session_factory() as session:
        previous = MetricSnapshot(
            scope_type=MetricScopeType.SYSTEM,
            scope_id=None,
            period_start=NOW - timedelta(days=1),
            period_end=NOW - timedelta(days=1),
            calculated_at=NOW - timedelta(days=1),
            metrics={"raw": {"total_bytes": 0}},
            parameters={},
        )
        metrics = calculate_scope_metrics(
            session, evaluation_at=NOW, previous_snapshot=previous
        )

    assert metrics["raw"]["growth_absolute_bytes"] == 100
    assert metrics["raw"]["growth_relative"] is None


def test_department_scope_contains_only_own_objects(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(session_factory, metric_catalog, size_bytes=100)
    add_object(
        session_factory,
        metric_catalog,
        department_id=metric_catalog.other_department_id,
        size_bytes=200,
    )

    system = calculate(session_factory)
    department = calculate(
        session_factory,
        scope_type=MetricScopeType.DEPARTMENT,
        scope_id=metric_catalog.department_id,
    )

    assert system["raw"]["object_count"] == 2
    assert system["raw"]["total_bytes"] == 300
    assert department["raw"]["object_count"] == 1
    assert department["raw"]["total_bytes"] == 100


def test_snapshots_copy_parameters_and_old_values_never_change(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    add_object(session_factory, metric_catalog, size_bytes=2_000_000_000)
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    with session_factory() as session:
        with session.begin():
            first = create_metric_snapshots(
                session, actor=session.get(User, admin.id), evaluation_at=NOW
            )[0]
            first_id = first.id
        with session.begin():
            update_metric_settings(
                session,
                actor=session.get(User, admin.id),
                values=setting_values(storage_limit_gb=10),
                ip_address=None,
            )
        with session.begin():
            second = create_metric_snapshots(
                session,
                actor=session.get(User, admin.id),
                evaluation_at=NOW + timedelta(days=1),
            )[0]
            second_id = second.id
        stored_first = session.get(MetricSnapshot, first_id)
        stored_second = session.get(MetricSnapshot, second_id)
        assert stored_first.parameters["storage_limit_gb"] == 5
        assert stored_first.parameters["group_weights"] == {
            "volume": 0.25,
            "redundancy": 0.25,
            "relevance": 0.25,
            "quality": 0.25,
        }
        assert stored_first.parameters["evaluation_date"] == NOW.date().isoformat()
        assert stored_first.metrics["normalized"]["volume"] == pytest.approx(0.4)
        assert stored_second.parameters["storage_limit_gb"] == 10
        assert stored_second.metrics["normalized"]["volume"] == pytest.approx(0.2)
        assert session.scalar(select(func.count(MetricSnapshot.id))) == 6
        assert (
            session.scalar(
                select(func.count(AuditLog.id)).where(
                    AuditLog.action == "metrics.snapshots_created"
                )
            )
            == 2
        )


def test_snapshot_permissions_in_service(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    auditor = create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    with session_factory() as session:
        with pytest.raises(MetricPermissionError):
            create_metric_snapshots(
                session, actor=session.get(User, metric_catalog.owner_id)
            )
        session.rollback()
        with pytest.raises(MetricPermissionError):
            create_metric_snapshots(session, actor=session.get(User, auditor.id))
        session.rollback()
        assert session.scalar(select(func.count(MetricSnapshot.id))) == 0


def test_virtual_duplicate_removal_recalculates_without_database_mutation_example_8(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    golden_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=1_000_000_000,
        publication_date=NOW.date(),
    )
    duplicate_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=100_000_000,
        publication_date=NOW.date(),
    )
    add_duplicate_link(
        session_factory, golden_id, duplicate_id, golden_record_id=golden_id
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, golden_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, duplicate_id, rule.id, QualityResultStatus.PASS)
    with session_factory() as session:
        objects = list(session.scalars(select(DataObject)).all())
        links = list(session.scalars(select(DuplicateLink)).all())
        results = list(session.scalars(select(QualityResult)).all())
        before = build_metrics(
            objects=objects,
            duplicate_links=links,
            quality_rules=[rule],
            quality_results=results,
            parameters=DEFAULT_METRIC_PARAMETERS,
            evaluation_at=NOW,
        )
        after = build_metrics(
            objects=[item for item in objects if item.id != duplicate_id],
            duplicate_links=links,
            quality_rules=[rule],
            quality_results=results,
            parameters=DEFAULT_METRIC_PARAMETERS,
            evaluation_at=NOW,
        )
        assert session.scalar(select(func.count(DataObject.id))) == 2
        assert session.get(DataObject, duplicate_id).status == ObjectStatus.ACTIVE
        assert session.scalar(select(func.count(DuplicateLink.id))) == 1

    assert before["normalized"] == {
        "volume": pytest.approx(0.22),
        "redundancy": pytest.approx(100_000_000 / 1_100_000_000),
        "relevance": 0,
        "quality": 0,
    }
    assert after["normalized"] == {
        "volume": pytest.approx(0.2),
        "redundancy": 0,
        "relevance": 0,
        "quality": 0,
    }
    assert after["integral"]["toxicity"] == pytest.approx(0.05)
