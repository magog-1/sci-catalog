import re
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import UserRole
from app.services.search import SearchResult
from app.ui import format_file_size, format_number, normalized_value, parameter_value
from tests.helpers import FakeSearchService, catalog_references, create_user, login


def test_admin_navigation_groups_and_current_route(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")

    response = client.get("/metrics")

    assert response.status_code == 200
    for label in (
        "Каталог данных",
        "Управление качеством",
        "Аналитика",
        "Администрирование",
    ):
        assert f"<summary>{label}</summary>" in response.text
    assert re.search(
        r'<details class="nav-group" open>\s*<summary>Аналитика</summary>',
        response.text,
    )
    assert re.search(
        r'<a href="/metrics" aria-current="page">Метрики</a>', response.text
    )
    assert 'class="nav-secondary"' in response.text
    assert 'href="/account"' in response.text
    assert 'href="/about"' in response.text


def test_auditor_has_audit_without_admin_links_or_empty_groups(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    login(client, "auditor")

    response = client.get("/admin/audit")

    assert response.status_code == 200
    assert "<summary>Администрирование</summary>" in response.text
    assert '<a href="/admin/audit" aria-current="page">Аудит</a>' in response.text
    for path in ("/admin/users", "/admin/settings", "/admin/search", "/admin/backups"):
        assert f'href="{path}"' not in response.text


def test_owner_has_no_administration_group(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.get("/")

    assert response.status_code == 200
    assert "Администрирование" not in response.text
    assert 'href="/admin/audit"' not in response.text


def test_catalog_years_are_collapsed_and_hide_zero_buckets(
    client: TestClient,
    session_factory: sessionmaker[Session],
    search_service: FakeSearchService,
    monkeypatch,
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")
    monkeypatch.setattr(
        search_service,
        "search",
        lambda *args, **kwargs: SearchResult(
            objects=[],
            total=5,
            aggregations={
                "departments": [],
                "categories": [],
                "object_types": [],
                "sources": [],
                "publication_years": [
                    {"key": "2024", "count": 0},
                    {"key": "2025", "count": 5},
                ],
            },
        ),
    )

    response = client.get("/objects")

    assert response.status_code == 200
    assert '<details class="aggregation-years">' in response.text
    assert '<details class="aggregation-years" open>' not in response.text
    assert "<summary>Годы публикации (2)</summary>" in response.text
    assert "<span>2025</span><strong>5</strong>" in response.text
    assert "<span>2024</span>" not in response.text


def test_reindex_checkbox_has_label_and_server_fields(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="admin", role=UserRole.ADMIN)
    login(client, "admin")

    response = client.get("/admin/search")

    assert response.status_code == 200
    assert (
        '<input id="reindex-confirm" type="checkbox" name="confirm" '
        'value="true" required>' in response.text
    )
    assert '<label for="reindex-confirm">' in response.text
    assert 'class="checkbox-field confirmation-field"' in response.text


def test_recommendation_delta_hint_is_not_an_error(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.get("/recommendations")

    assert response.status_code == 200
    assert '<div class="form-hint" role="note">ΔT =' in response.text
    assert '<div class="form-error" role="note">ΔT =' not in response.text


def test_russian_number_and_decimal_file_size_formatting() -> None:
    assert format_file_size(433_092_330) == "433,1 МБ"
    assert format_file_size(1_500) == "1,5 КБ"
    assert format_file_size(2_000_000_000) == "2,0 ГБ"
    assert format_file_size(None) == "—"
    assert normalized_value(Decimal("0.193389"), 4) == "0,1934"
    assert normalized_value(Decimal("0.52"), 2) == "0,52"
    assert format_number(1_234_567, 0) == "1 234 567"
    assert normalized_value(Decimal("0.001"), 2) == "< 0,01"
    assert normalized_value(Decimal("-0.001"), 2) == "> −0,01"
    assert parameter_value(Decimal("5")) == "5"
    assert parameter_value(Decimal("180")) == "180"
    assert parameter_value(Decimal("1.54")) == "1,54"
    assert parameter_value(Decimal("0.000001")) == "0,000001"
    assert parameter_value(Decimal("0.0000001")) == "< 0,000001"
    assert parameter_value(None) == "—"


def test_user_dictionary_has_work_links_without_storage_internals(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.get("/data-dictionary")

    assert response.status_code == 200
    for term in ("Термины каталога", "Golden record", "Tombstone", "180 дней"):
        assert term in response.text
    for path in ("/objects", "/quality", "/duplicates", "/lifecycle"):
        assert f'href="{path}"' in response.text
    for internal in (
        "DataObject",
        "QualityRule",
        "QualityResult",
        "DuplicateLink",
        "stored_path",
        "encryption_nonce",
        "quarantine/",
    ):
        assert internal not in response.text


def test_metrics_scope_controls_keep_parameters_and_active_chip(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    create_user(session_factory, username="owner", role=UserRole.OWNER)
    references = catalog_references(session_factory)
    department_id = references["department_id"]
    login(client, "owner")

    response = client.get(
        "/metrics",
        params={"scope_type": "department", "scope_id": department_id},
    )

    assert response.status_code == 200
    assert 'name="scope_selector"' in response.text
    assert '<input type="hidden" name="scope_type" value="department">' in response.text
    assert (
        f'<input type="hidden" name="scope_id" value="{department_id}">'
        in response.text
    )
    chip_link = (
        rf'<a class="filter-chip" href="/metrics\?scope_type=department&amp;'
        rf'scope_id={department_id}" aria-current="page">'
    )
    assert re.search(chip_link, response.text)
