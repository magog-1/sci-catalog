import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus
from app.models.duplicate import DuplicateStatus
from app.models.metric import MetricSnapshot
from app.models.quality import QualityResultStatus
from app.models.user import User, UserRole
from app.services.catalog import change_object_status
from app.services.metrics import (
    build_metrics,
    calculate_state_metrics,
    create_metric_snapshots,
    load_calculation_state,
)
from app.services.recommendations import (
    RecommendationType,
    build_recommendations,
    filter_recommendations,
    forecast_archive,
)
from app.services.storage import FileStorage
from tests.helpers import (
    FakeSearchService,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.test_metrics import (
    NOW,
    MetricCatalog,
    active_rules,
    add_duplicate_link,
    add_object,
    add_quality_result,
)
from tests.test_metrics import metric_catalog as metric_catalog_fixture

metric_catalog = metric_catalog_fixture


def all_recommendations(factory: sessionmaker[Session]):
    with factory() as session:
        return build_recommendations(session, evaluation_at=NOW)


def recommendation(
    factory: sessionmaker[Session],
    kind: RecommendationType,
    object_id: uuid.UUID | None = None,
):
    items = all_recommendations(factory)
    return next(
        item
        for item in items
        if item.kind == kind and (object_id is None or item.object_id == object_id)
    )


def independent_archive_metrics(
    factory: sessionmaker[Session], object_id: uuid.UUID
) -> tuple[dict, dict]:
    with factory() as session:
        state = load_calculation_state(session, evaluation_at=NOW)
        before = calculate_state_metrics(state)
        after = build_metrics(
            objects=[item for item in state.objects if item.id != object_id],
            duplicate_links=state.duplicate_links,
            quality_rules=state.quality_rules,
            quality_results=state.quality_results,
            parameters=state.parameters,
            evaluation_at=NOW,
        )
    return before, after


def test_duplicate_archive_forecast_matches_independent_numeric_example(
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

    item = recommendation(
        session_factory, RecommendationType.CONFIRMED_DUPLICATE, duplicate_id
    )
    before, after = independent_archive_metrics(session_factory, duplicate_id)

    assert before["integral"]["toxicity"] == pytest.approx(0.07772727272727272)
    assert after["integral"]["toxicity"] == pytest.approx(0.05)
    assert item.forecast is not None
    assert item.forecast.before_toxicity == pytest.approx(
        before["integral"]["toxicity"]
    )
    assert item.forecast.after_toxicity == pytest.approx(after["integral"]["toxicity"])
    assert item.forecast.delta_toxicity == pytest.approx(0.02772727272727272)
    assert item.forecast.bytes_reduction == 100_000_000
    assert item.forecast.annual_cost_reduction_rub == pytest.approx(0.12)
    assert item.forecast.energy_reduction_kwh_month == pytest.approx(0.00088704)

    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    with session_factory() as session:
        with session.begin():
            change_object_status(
                session,
                data_object=session.get(DataObject, duplicate_id),
                actor=session.get(User, steward.id),
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
        actual_after = calculate_state_metrics(
            load_calculation_state(session, evaluation_at=NOW)
        )
    assert actual_after["integral"]["toxicity"] == pytest.approx(
        item.forecast.after_toxicity
    )
    assert before["integral"]["toxicity"] - actual_after["integral"]["toxicity"] == (
        pytest.approx(item.forecast.delta_toxicity)
    )


def test_old_version_and_dark_object_forecasts(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    current_id = add_object(
        session_factory, metric_catalog, size_bytes=1000, publication_date=NOW.date()
    )
    with session_factory() as session:
        version_group_id = session.get(DataObject, current_id).version_group_id
    old_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=400,
        publication_date=NOW.date(),
        is_current=False,
        version_group_id=version_group_id,
    )
    dark_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=300,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    rule = active_rules(session_factory)[0]
    for object_id in (current_id, old_id, dark_id):
        add_quality_result(
            session_factory, object_id, rule.id, QualityResultStatus.PASS
        )

    old_item = recommendation(session_factory, RecommendationType.OLD_VERSION, old_id)
    dark_item = recommendation(session_factory, RecommendationType.DARK_OBJECT, dark_id)
    _, old_after = independent_archive_metrics(session_factory, old_id)
    _, dark_after = independent_archive_metrics(session_factory, dark_id)

    assert old_item.forecast is not None
    assert old_item.forecast.after_toxicity == pytest.approx(
        old_after["integral"]["toxicity"]
    )
    assert old_item.forecast.bytes_reduction == 400
    assert dark_item.forecast is not None
    assert dark_item.forecast.after_toxicity == pytest.approx(
        dark_after["integral"]["toxicity"]
    )
    assert dark_item.forecast.bytes_reduction == 300


def test_virtual_exclusion_recalculates_remaining_quality(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    failing_id = add_object(
        session_factory,
        metric_catalog,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    passing_id = add_object(
        session_factory, metric_catalog, publication_date=NOW.date()
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, failing_id, rule.id, QualityResultStatus.FAIL)
    add_quality_result(session_factory, passing_id, rule.id, QualityResultStatus.PASS)
    with session_factory() as session:
        state = load_calculation_state(session, evaluation_at=NOW)
        before = calculate_state_metrics(state)
        forecast = forecast_archive(state, failing_id, before_metrics=before)
        after_state = load_calculation_state(session, evaluation_at=NOW)
        after = calculate_state_metrics(after_state)

    assert before["normalized"]["quality"] == 0.5
    assert forecast.delta_toxicity is not None
    assert after["normalized"]["quality"] == 0.5
    _, independent_after = independent_archive_metrics(session_factory, failing_id)
    assert independent_after["normalized"]["quality"] == 0
    assert independent_after["raw"]["checked_quality_results"] == 1
    assert independent_after["integral"]["toxicity"] == pytest.approx(
        forecast.after_toxicity
    )


def test_negative_delta_is_preserved_and_displayed_honestly(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
) -> None:
    good_dark_id = add_object(
        session_factory,
        metric_catalog,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    failing_id = add_object(
        session_factory, metric_catalog, publication_date=NOW.date()
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, good_dark_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, failing_id, rule.id, QualityResultStatus.FAIL)

    item = recommendation(session_factory, RecommendationType.DARK_OBJECT, good_dark_id)

    assert item.delta_toxicity is not None and item.delta_toxicity < 0
    login(client, "owner")
    response = client.get("/recommendations")
    assert response.status_code == 200
    assert f"{item.delta_toxicity:.6f}".replace(".", ",") in response.text


def test_missing_quality_and_detected_duplicate_have_null_forecast(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    first_id = add_object(session_factory, metric_catalog, publication_date=NOW.date())
    second_id = add_object(
        session_factory,
        metric_catalog,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    add_duplicate_link(
        session_factory,
        first_id,
        second_id,
        golden_record_id=None,
        status=DuplicateStatus.DETECTED,
    )

    dark_item = recommendation(
        session_factory, RecommendationType.DARK_OBJECT, second_id
    )
    detected_item = recommendation(
        session_factory, RecommendationType.DETECTED_DUPLICATE
    )

    assert dark_item.delta_toxicity is None
    assert dark_item.is_archive
    assert detected_item.delta_toxicity is None
    assert not detected_item.is_archive
    assert detected_item.object_id is None


def test_quality_recommendation_has_no_invented_forecast_or_archive_action(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
) -> None:
    create_user(session_factory, username="steward", role=UserRole.STEWARD)
    object_id = add_object(session_factory, metric_catalog)
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, object_id, rule.id, QualityResultStatus.FAIL)

    item = recommendation(
        session_factory, RecommendationType.QUALITY_FAILURE, object_id
    )

    assert item.delta_toxicity is None
    assert not item.is_archive
    login(client, "steward")
    response = client.get("/recommendations")
    assert "Не прогнозируется до повторной проверки" in response.text
    assert (
        f"/recommendations/{object_id}/archive?kind=quality_failure"
        not in response.text
    )


def test_sorting_null_last_and_no_combined_effect(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
) -> None:
    dark_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=500,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    other_id = add_object(
        session_factory, metric_catalog, size_bytes=100, publication_date=NOW.date()
    )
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
        session_factory,
        dark_id,
        other_id,
        golden_record_id=None,
        status=DuplicateStatus.DETECTED,
    )
    add_duplicate_link(
        session_factory, golden_id, duplicate_id, golden_record_id=golden_id
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, dark_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, other_id, rule.id, QualityResultStatus.FAIL)
    add_quality_result(session_factory, golden_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, duplicate_id, rule.id, QualityResultStatus.PASS)

    items = all_recommendations(session_factory)
    deltas = [item.delta_toxicity for item in items]
    numeric = [value for value in deltas if value is not None]
    first_null = deltas.index(None)

    assert any(value > 0 for value in numeric)
    assert any(value < 0 for value in numeric)
    assert all(value is None for value in deltas[first_null:])
    assert numeric == sorted(numeric, reverse=True)
    archive_items = [item for item in items if item.is_archive]
    assert len({item.forecast.before_toxicity for item in archive_items}) == 1
    login(client, "owner")
    response = client.get("/recommendations")
    assert "Общий потенциал" not in response.text
    assert "Суммарный ΔT" not in response.text


def test_forecast_does_not_mutate_database_files_search_or_snapshots(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> None:
    object_id = add_object(
        session_factory,
        metric_catalog,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, object_id, rule.id, QualityResultStatus.PASS)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    with session_factory() as session:
        with session.begin():
            snapshot = create_metric_snapshots(
                session, actor=session.get(User, steward.id), evaluation_at=NOW
            )[0]
            snapshot_id = snapshot.id
        before_object = session.get(DataObject, object_id)
        before_status = before_object.status
        before_updated_at = before_object.updated_at
        before_snapshot = session.get(MetricSnapshot, snapshot_id).metrics
        before_counts = (
            session.scalar(select(func.count(DataObject.id))),
            session.scalar(select(func.count(MetricSnapshot.id))),
            session.scalar(select(func.count(AuditLog.id))),
        )
        files_before = list(file_storage.root.iterdir())
        search_before = list(search_service.indexed_ids)

    all_recommendations(session_factory)

    with session_factory() as session:
        after_object = session.get(DataObject, object_id)
        assert after_object.status == before_status
        assert after_object.updated_at == before_updated_at
        assert session.get(MetricSnapshot, snapshot_id).metrics == before_snapshot
        assert before_counts == (
            session.scalar(select(func.count(DataObject.id))),
            session.scalar(select(func.count(MetricSnapshot.id))),
            session.scalar(select(func.count(AuditLog.id))),
        )
    assert list(file_storage.root.iterdir()) == files_before
    assert search_service.indexed_ids == search_before


def test_expired_retention_and_department_type_filters(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    object_id = add_object(
        session_factory,
        metric_catalog,
        retention_until=NOW.date() - timedelta(days=1),
    )
    items = all_recommendations(session_factory)

    retention = recommendation(
        session_factory, RecommendationType.EXPIRED_RETENTION, object_id
    )
    filtered = filter_recommendations(
        items,
        kind=RecommendationType.EXPIRED_RETENTION,
        department_id=metric_catalog.department_id,
    )
    other_department = filter_recommendations(
        items, department_id=metric_catalog.other_department_id
    )

    assert retention.is_archive
    assert retention.delta_toxicity is None
    assert [item.kind for item in filtered] == [RecommendationType.EXPIRED_RETENTION]
    assert other_department == []


@pytest.mark.parametrize("role", [UserRole.STEWARD, UserRole.ADMIN])
def test_archive_application_rbac_csrf_audit_repeat_and_search_sync(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
    role: UserRole,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    actor = create_user(session_factory, username="actor", role=role)
    data_object = create_catalog_object(
        session_factory, file_storage, owner, title="Архив по рекомендации"
    )
    with session_factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            stored.created_at = NOW - timedelta(days=181)
    path = file_storage.root / data_object.stored_path
    login(client, "actor")
    page = client.get("/recommendations")
    assert page.status_code == 200
    confirmation = client.get(
        f"/recommendations/{data_object.id}/archive?kind=dark_object"
    )
    assert confirmation.status_code == 200
    without_csrf = client.post(
        f"/recommendations/{data_object.id}/archive",
        data={"kind": "dark_object"},
    )
    assert without_csrf.status_code == 403

    response = client.post(
        f"/recommendations/{data_object.id}/archive",
        data={
            "kind": "dark_object",
            "csrf_token": get_csrf_token(client, "/recommendations"),
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert search_service.indexed_ids[-1] == data_object.id
    assert path.exists()
    with session_factory() as session:
        assert session.get(DataObject, data_object.id).status == ObjectStatus.ARCHIVED
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "object.archived",
                AuditLog.entity_id == str(data_object.id),
                AuditLog.user_id == actor.id,
            )
        )
        assert audit is not None
        assert audit.details["recommendation_type"] == "dark_object"

    repeated = client.post(
        f"/recommendations/{data_object.id}/archive",
        data={
            "kind": "dark_object",
            "csrf_token": get_csrf_token(client, "/recommendations"),
        },
    )
    assert repeated.status_code == 409


@pytest.mark.parametrize(
    "username,role", [("owner", UserRole.OWNER), ("auditor", UserRole.AUDITOR)]
)
def test_owner_and_auditor_are_read_only(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
    username: str,
    role: UserRole,
) -> None:
    if role == UserRole.OWNER:
        with session_factory() as session:
            owner_id = metric_catalog.owner_id
            assert session.get(User, owner_id).username == "owner"
    else:
        create_user(session_factory, username=username, role=role)
    object_id = add_object(
        session_factory,
        metric_catalog,
        created_at=NOW - timedelta(days=181),
    )
    login(client, username)

    page = client.get("/recommendations")
    confirmation = client.get(f"/recommendations/{object_id}/archive?kind=dark_object")
    response = client.post(
        f"/recommendations/{object_id}/archive",
        data={
            "kind": "dark_object",
            "csrf_token": get_csrf_token(client, "/recommendations"),
        },
    )

    assert page.status_code == 200
    assert "Архивировать…" not in page.text
    assert confirmation.status_code == 403
    assert response.status_code == 403
    with session_factory() as session:
        assert session.get(DataObject, object_id).status == ObjectStatus.ACTIVE


def test_detected_duplicate_has_null_forecast_even_with_calculable_toxicity(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    first_id = add_object(session_factory, metric_catalog, publication_date=NOW.date())
    second_id = add_object(session_factory, metric_catalog, publication_date=NOW.date())
    add_duplicate_link(
        session_factory,
        first_id,
        second_id,
        golden_record_id=None,
        status=DuplicateStatus.DETECTED,
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, first_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, second_id, rule.id, QualityResultStatus.PASS)
    with session_factory() as session:
        before = calculate_state_metrics(
            load_calculation_state(session, evaluation_at=NOW)
        )

    item = recommendation(session_factory, RecommendationType.DETECTED_DUPLICATE)

    assert before["integral"]["toxicity"] is not None
    assert item.delta_toxicity is None
    assert item.forecast is None


def test_redundant_derived_forecast_uses_shared_calculation(
    session_factory: sessionmaker[Session], metric_catalog: MetricCatalog
) -> None:
    source_id = add_object(
        session_factory, metric_catalog, size_bytes=500, publication_date=NOW.date()
    )
    derived_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=200,
        publication_date=NOW.date(),
        derived_from_id=source_id,
        is_redundant=True,
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, source_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, derived_id, rule.id, QualityResultStatus.PASS)

    item = recommendation(
        session_factory, RecommendationType.REDUNDANT_DERIVED, derived_id
    )
    _, after = independent_archive_metrics(session_factory, derived_id)

    assert item.forecast is not None
    assert item.forecast.bytes_reduction == 200
    assert item.forecast.after_toxicity == pytest.approx(
        after["integral"]["toxicity"]
    )


def test_zero_delta_remains_numeric_and_is_not_moved_to_null_group(
    client: TestClient,
    session_factory: sessionmaker[Session],
    metric_catalog: MetricCatalog,
) -> None:
    zero_dark_id = add_object(
        session_factory,
        metric_catalog,
        size_bytes=0,
        publication_date=NOW.date(),
        created_at=NOW - timedelta(days=181),
    )
    other_id = add_object(
        session_factory, metric_catalog, size_bytes=100, publication_date=NOW.date()
    )
    rule = active_rules(session_factory)[0]
    add_quality_result(session_factory, zero_dark_id, rule.id, QualityResultStatus.PASS)
    add_quality_result(session_factory, other_id, rule.id, QualityResultStatus.PASS)

    item = recommendation(
        session_factory, RecommendationType.DARK_OBJECT, zero_dark_id
    )

    assert item.delta_toxicity == pytest.approx(0)
    assert item.forecast is not None
    assert item.forecast.bytes_reduction == 0
    login(client, "owner")
    response = client.get("/recommendations")
    assert "0,000000" in response.text
