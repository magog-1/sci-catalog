import uuid
from datetime import UTC, date, datetime
from unittest.mock import MagicMock

import pytest

from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, ObjectType, SourceType
from app.models.department import Department
from app.models.user import User, UserRole
from app.services.search import (
    INDEX_SETTINGS,
    SearchService,
    SearchServiceError,
    SearchValidationError,
    build_search_body,
    data_object_to_document,
    parse_search_params,
)

NOW = datetime(2025, 7, 15, 12, 0, tzinfo=UTC)


def search_document() -> dict[str, object]:
    owner = User(
        id=uuid.uuid4(),
        username="owner",
        full_name="Иванов Иван",
        role=UserRole.OWNER,
        password_hash="not-indexed",
    )
    data_object = DataObject(
        id=uuid.uuid4(),
        title="Исследование данных",
        description="Описание",
        object_type=ObjectType.REPORT,
        department=Department(id=uuid.uuid4(), name="Анализ данных"),
        category=Category(id=uuid.uuid4(), name="Отчёт"),
        owner=owner,
        source_type=SourceType.UPLOAD,
        doi="https://doi.org/10.1000/Test",
        normalized_doi="10.1000/test",
        external_id=None,
        source_url="https://example.org/source",
        publication_date=date(2025, 1, 2),
        authors=["Иванов И. И."],
        tags=["наука"],
        stored_path="private/path.bin",
        mime_type="text/plain",
        sha256="a" * 64,
        encryption_nonce=b"secret-nonce",
        status=ObjectStatus.ACTIVE,
        version_group_id=uuid.uuid4(),
        version_number=1,
        is_current=True,
        retention_until=date(2026, 1, 1),
        created_at=NOW,
        updated_at=NOW,
    )
    data_object.department_id = data_object.department.id
    data_object.category_id = data_object.category.id
    data_object.owner_id = owner.id
    return data_object_to_document(data_object)


def test_document_contains_only_allowed_metadata() -> None:
    document = search_document()

    assert set(document) == set(INDEX_SETTINGS["mappings"]["properties"])
    assert document["title"] == "Исследование данных"
    assert document["owner_name"] == "Иванов Иван"
    assert document["normalized_doi"] == "10.1000/test"
    forbidden_values = {"private/path.bin", "text/plain", "a" * 64, "not-indexed"}
    assert forbidden_values.isdisjoint(str(value) for value in document.values())
    assert INDEX_SETTINGS["mappings"]["_meta"]["mapping_version"] == 1


def test_text_search_fields_and_default_relevance_sort() -> None:
    params = parse_search_params({"q": "10.1000/test", "object_status": "all"})

    body = build_search_body(params, now=NOW)

    fields = body["query"]["bool"]["must"]["multi_match"]["fields"]
    assert "title^5" in fields
    assert "authors^3" in fields
    assert "normalized_doi^4" in fields
    assert "external_id^4" in fields
    assert body["sort"][0] == {"_score": {"order": "desc"}}


def test_all_exact_filters_are_combined() -> None:
    department_id = str(uuid.uuid4())
    category_id = str(uuid.uuid4())
    owner_id = str(uuid.uuid4())
    params = parse_search_params(
        {
            "department_id": department_id,
            "category_id": category_id,
            "owner_id": owner_id,
            "object_type": "article",
            "source_type": "arxiv",
            "object_status": "archived",
            "publication_year": "2024",
            "is_current": "false",
        }
    )

    filters = build_search_body(params, now=NOW)["query"]["bool"]["filter"]

    assert {"term": {"department_id": department_id}} in filters
    assert {"term": {"category_id": category_id}} in filters
    assert {"term": {"owner_id": owner_id}} in filters
    assert {"term": {"object_type": "article"}} in filters
    assert {"term": {"source_type": "arxiv"}} in filters
    assert {"term": {"status": "archived"}} in filters
    assert {"term": {"is_current": False}} in filters


def test_dark_filter_uses_access_date_or_creation_date() -> None:
    params = parse_search_params({"dark": "true"})

    filters = build_search_body(params, now=NOW)["query"]["bool"]["filter"]
    condition = filters[-1]["bool"]

    assert {"range": {"last_access_at": {"lt": "2025-01-16T12:00:00+00:00"}}} in (
        condition["should"]
    )
    fallback = condition["should"][1]["bool"]
    assert fallback["must_not"] == {"exists": {"field": "last_access_at"}}
    assert fallback["filter"]["range"]["created_at"]["lt"] == (
        "2025-01-16T12:00:00+00:00"
    )


def test_retention_filter_uses_current_date() -> None:
    params = parse_search_params({"retention": "expired"})

    filters = build_search_body(params, now=NOW)["query"]["bool"]["filter"]

    assert {"range": {"retention_until": {"lt": "2025-07-15"}}} in filters
    assert {"term": {"status": "active"}} in filters


@pytest.mark.parametrize(
    "values",
    [
        {"department_id": "not-a-uuid"},
        {"object_type": "unknown"},
        {"publication_year": "year"},
        {"is_current": "yes"},
        {"sort": "title;drop"},
        {"direction": "sideways"},
        {"page": "101"},
        {"page_size": "1000"},
        {"q": "x" * 501},
    ],
)
def test_invalid_parameters_are_rejected(values: dict[str, str]) -> None:
    with pytest.raises(SearchValidationError):
        parse_search_params(values)


def test_sort_and_pagination_are_bounded() -> None:
    params = parse_search_params(
        {"sort": "title", "direction": "asc", "page": "3", "page_size": "10"}
    )

    body = build_search_body(params, now=NOW)

    assert body["from"] == 20
    assert body["size"] == 10
    assert body["sort"][0] == {"title.raw": {"order": "asc", "missing": "_last"}}


def test_failed_reindex_keeps_previous_alias(monkeypatch) -> None:
    client = MagicMock()
    client.indices.exists_alias.return_value = True
    client.indices.get_alias.return_value = {"data_objects_v1": {}}
    client.count.return_value = {"count": 1}
    monkeypatch.setattr(
        "app.services.search.service.load_search_objects", lambda session: []
    )
    service = SearchService(client)

    with pytest.raises(SearchServiceError):
        service.reindex_all(MagicMock())

    client.indices.update_aliases.assert_not_called()
    deleted_index = client.indices.delete.call_args.kwargs["index"]
    assert deleted_index.startswith("data_objects_v1_")
