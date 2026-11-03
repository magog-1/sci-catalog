from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import UserRole
from app.services.audit import record_audit
from tests.helpers import create_user, login


def test_audit_pagination_and_filters(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    auditor = create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    with session_factory() as session:
        with session.begin():
            for index in range(30):
                record_audit(
                    session,
                    user_id=auditor.id,
                    action="auth.logout" if index % 2 else "auth.login_succeeded",
                    entity_type="user",
                    entity_id=str(auditor.id),
                    details={"sequence": index},
                )
    login(client, "auditor")

    first_page = client.get("/admin/audit")
    second_page = client.get("/admin/audit?page=2")
    filtered = client.get("/admin/audit?action=auth.logout&user_id=" + str(auditor.id))

    assert first_page.status_code == 200
    assert "Найдено событий: 31" in first_page.text
    assert "Страница 1 из 2" in first_page.text
    assert second_page.status_code == 200
    assert "Страница 2 из 2" in second_page.text
    assert filtered.status_code == 200
    assert "Найдено событий: 15" in filtered.text


def test_audit_date_filter_rejects_invalid_date(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")

    response = client.get("/admin/audit?date_from=not-a-date")

    assert response.status_code == 400
    assert "Traceback" not in response.text


def test_audit_period_filter(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    auditor = create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    old_date = datetime.now(UTC) - timedelta(days=10)
    with session_factory() as session:
        with session.begin():
            entry = record_audit(
                session,
                user_id=auditor.id,
                action="auth.logout",
                entity_type="user",
                entity_id=str(auditor.id),
            )
            entry.created_at = old_date
    login(client, "auditor")

    response = client.get(
        f"/admin/audit?date_from={old_date.date().isoformat()}&date_to={old_date.date().isoformat()}"
    )

    assert response.status_code == 200
    assert "Найдено событий: 1" in response.text
