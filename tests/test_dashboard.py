import json
import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, ObjectType, SourceType
from app.models.department import Department
from app.models.user import User, UserRole
from app.services.metrics import create_metric_snapshots
from tests.helpers import create_user, login

NOW = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)


def create_snapshot_catalog(
    factory: sessionmaker[Session], *, department_name: str = "Отдел дашборда"
) -> tuple[User, uuid.UUID]:
    owner = create_user(factory, username="owner", role=UserRole.OWNER)
    steward = create_user(factory, username="steward", role=UserRole.STEWARD)
    with factory() as session:
        with session.begin():
            department = Department(name=department_name)
            category = Category(name="Категория дашборда", half_life_years=2)
            session.add_all([department, category])
            session.flush()
            object_id = uuid.uuid4()
            session.add(
                DataObject(
                    id=object_id,
                    title="Объект дашборда",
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
        with session.begin():
            create_metric_snapshots(
                session, actor=session.get(User, steward.id), evaluation_at=NOW
            )
    return steward, object_id


def chart_data(response_text: str) -> dict:
    match = re.search(
        r'<script type="application/json" id="dashboard-chart-data">(.*?)</script>',
        response_text,
        re.DOTALL,
    )
    assert match is not None
    return json.loads(match.group(1))


def test_dashboard_uses_latest_saved_snapshot_without_live_recalculation(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    steward, object_id = create_snapshot_catalog(session_factory)
    with session_factory() as session:
        with session.begin():
            session.get(DataObject, object_id).size_bytes = 200
        with session.begin():
            create_metric_snapshots(
                session,
                actor=session.get(User, steward.id),
                evaluation_at=NOW + timedelta(days=1),
            )
        with session.begin():
            session.get(DataObject, object_id).size_bytes = 900

    login(client, "owner")
    response = client.get("/")

    assert response.status_code == 200
    assert "200 Б" in response.text
    assert "900 Б" not in response.text
    assert "02.02.2026 12:00 UTC" in response.text
    data = chart_data(response.text)
    assert data["history"]["volume_gb"] == [1e-7, 2e-7]
    assert response.text.count("<canvas") == 4


def test_dashboard_without_snapshot_has_no_fake_zero_charts(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)

    login(client, "owner")
    response = client.get("/")

    assert response.status_code == 200
    assert "Снимков ещё нет" in response.text
    assert "dashboard-chart-data" not in response.text
    assert "<canvas" not in response.text
    assert "chart.umd.min.js" not in response.text
    assert "Рассчитать снимок" not in response.text


def test_dashboard_preserves_null_toxicity_and_quality_in_chart_json(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_snapshot_catalog(session_factory)

    login(client, "owner")
    response = client.get("/")

    assert response.status_code == 200
    data = chart_data(response.text)
    assert data["history"]["toxicity"] == [None]
    assert data["components"]["values"][3] is None
    assert "Недостаточно результатов качества" in response.text
    assert re.search(r'"toxicity":\s*\[null\]', response.text)


def test_dashboard_chart_json_escapes_xss_department_name(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    malicious_name = '</script><script>alert("xss")</script>'
    create_snapshot_catalog(session_factory, department_name=malicious_name)

    login(client, "owner")
    response = client.get("/")

    assert response.status_code == 200
    assert malicious_name not in response.text
    data = chart_data(response.text)
    assert data["departments"]["labels"] == [malicious_name]
    assert "\\u003c/script\\u003e" in response.text
