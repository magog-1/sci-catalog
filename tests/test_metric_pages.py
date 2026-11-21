import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.metric import MetricSnapshot, SystemSetting
from app.models.user import User, UserRole
from app.services.metric_settings import (
    DEFAULT_METRIC_PARAMETERS,
    SETTING_DEFINITIONS,
)
from app.services.metrics import create_metric_snapshots
from tests.helpers import create_user, get_csrf_token, login

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def settings_form(**overrides: Any) -> dict[str, str]:
    values = {**DEFAULT_METRIC_PARAMETERS, **overrides}
    return {
        definition.form_name: str(values[definition.key])
        for definition in SETTING_DEFINITIONS
    }


def test_empty_catalog_ui_does_not_claim_high_eco_score_example_7(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    with session_factory() as session:
        with session.begin():
            create_metric_snapshots(
                session, actor=session.get(User, steward.id), evaluation_at=NOW
            )

    login(client, "owner")
    response = client.get("/metrics")

    assert response.status_code == 200
    assert "Нет данных для интегральной оценки" in response.text
    assert "высокая экологичность не присваивается" in response.text
    assert "Очень низкая токсичность" not in response.text
    assert "Рассчитать снимок" not in response.text


def test_metrics_ui_null_quality_history_and_department_selection(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    with session_factory() as session:
        with session.begin():
            from app.models.category import Category
            from app.models.data_object import (
                DataObject,
                ObjectStatus,
                ObjectType,
                SourceType,
            )
            from app.models.department import Department

            department = Department(name="Отдел интерфейса")
            category = Category(name="Категория интерфейса", half_life_years=2)
            session.add_all([department, category])
            session.flush()
            object_id = uuid.uuid4()
            session.add(
                DataObject(
                    id=object_id,
                    title="Объект интерфейса",
                    object_type=ObjectType.REPORT,
                    department_id=department.id,
                    category_id=category.id,
                    owner_id=owner.id,
                    source_type=SourceType.ARXIV,
                    external_id=object_id.hex,
                    size_bytes=100,
                    status=ObjectStatus.ACTIVE,
                    version_group_id=uuid.uuid4(),
                    version_number=1,
                    is_current=True,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            department_id = department.id
        with session.begin():
            create_metric_snapshots(
                session, actor=session.get(User, steward.id), evaluation_at=NOW
            )

    login(client, "steward")
    response = client.get(f"/metrics?scope_type=department&scope_id={department_id}")

    assert response.status_code == 200
    assert "Отдел интерфейса" in response.text
    assert "Нет результатов проверок качества" in response.text
    assert "История снимков" in response.text
    assert "Рассчитать снимок" in response.text
    assert "chart.js" not in response.text.lower()
    assert "ΔT" not in response.text


def test_snapshot_rbac_csrf_audit_and_repeat_creates_history(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    create_user(session_factory, username="steward", role=UserRole.STEWARD)

    for username in ("owner", "auditor"):
        client.cookies.clear()
        login(client, username)
        response = client.post(
            "/metrics/snapshots",
            data={
                "scope_type": "system",
                "csrf_token": get_csrf_token(client, "/metrics"),
            },
        )
        assert response.status_code == 403

    client.cookies.clear()
    login(client, "steward")
    assert client.post("/metrics/snapshots", data={}).status_code == 403
    assert client.get("/metrics").status_code == 200
    csrf_token = get_csrf_token(client, "/metrics")
    first = client.post(
        "/metrics/snapshots",
        data={"scope_type": "system", "csrf_token": csrf_token},
        follow_redirects=False,
    )
    second = client.post(
        "/metrics/snapshots",
        data={"scope_type": "system", "csrf_token": csrf_token},
        follow_redirects=False,
    )

    assert first.status_code == 303
    assert second.status_code == 303
    with session_factory() as session:
        assert session.scalar(select(func.count(MetricSnapshot.id))) == 2
        audits = list(
            session.scalars(
                select(AuditLog).where(AuditLog.action == "metrics.snapshots_created")
            ).all()
        )
        assert len(audits) == 2
        assert all(audit.user_id is not None for audit in audits)


def test_settings_admin_validation_csrf_audit_and_rbac(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)

    for username in ("owner", "auditor"):
        client.cookies.clear()
        login(client, username)
        assert client.get("/admin/settings").status_code == 403
        response = client.post(
            "/admin/settings",
            data={
                **settings_form(),
                "csrf_token": get_csrf_token(client, "/metrics"),
            },
        )
        assert response.status_code == 403

    client.cookies.clear()
    login(client, "admin")
    assert client.post("/admin/settings", data=settings_form()).status_code == 403
    page = client.get("/admin/settings")
    assert page.status_code == 200
    assert "оценочный сценарий" in page.text
    csrf_token = get_csrf_token(client, "/admin/settings")
    invalid = client.post(
        "/admin/settings",
        data={**settings_form(pue=0), "csrf_token": csrf_token},
    )
    assert invalid.status_code == 400
    assert "PUE" in invalid.text

    valid = client.post(
        "/admin/settings",
        data={
            **settings_form(storage_limit_gb=10, fuzzy_title_threshold=0.95),
            "csrf_token": csrf_token,
        },
        follow_redirects=False,
    )
    assert valid.status_code == 303
    with session_factory() as session:
        assert session.get(SystemSetting, "storage_limit_gb").value == 10
        assert session.get(SystemSetting, "fuzzy_title_threshold").value == 0.95
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "settings.metrics_updated",
                AuditLog.user_id == admin.id,
            )
        )
        assert audit is not None
        assert audit.details["changed"]["storage_limit_gb"] == {
            "old": 5,
            "new": 10.0,
        }
