import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.models.data_object import ObjectStatus, ObjectType, SourceType
from app.services.lifecycle import DARK_DAYS

PAGE_SIZES = {10, 20, 50}
MAX_PAGE = 100
SORTS = {"relevance", "title", "publication_date", "size_bytes", "updated_at"}


class SearchValidationError(ValueError):
    pass


@dataclass(frozen=True)
class SearchParams:
    query: str = ""
    department_id: str = ""
    category_id: str = ""
    object_type: str = ""
    owner_id: str = ""
    source_type: str = ""
    object_status: str = "active"
    publication_year: int | None = None
    is_current: bool | None = None
    dark: bool | None = None
    retention: str = ""
    sort: str = "relevance"
    direction: str = "desc"
    page: int = 1
    page_size: int = 20


def parse_uuid_filter(values: Mapping[str, str], key: str) -> str:
    value = values.get(key, "").strip()
    if not value:
        return ""
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        message = f"Некорректный идентификатор в фильтре {key}."
        raise SearchValidationError(message) from exc


def parse_bool_filter(values: Mapping[str, str], key: str) -> bool | None:
    value = values.get(key, "").strip()
    if not value:
        return None
    if value not in {"true", "false"}:
        raise SearchValidationError(f"Некорректное значение фильтра {key}.")
    return value == "true"


def parse_enum_filter(
    values: Mapping[str, str], key: str, enum_type: type[ObjectType | SourceType]
) -> str:
    value = values.get(key, "").strip()
    if not value:
        return ""
    try:
        return enum_type(value).value
    except ValueError as exc:
        raise SearchValidationError(f"Некорректное значение фильтра {key}.") from exc


def parse_int(values: Mapping[str, str], key: str, default: int) -> int:
    raw_value = values.get(key, "").strip()
    if not raw_value:
        return default
    try:
        return int(raw_value)
    except ValueError as exc:
        message = f"Параметр {key} должен быть целым числом."
        raise SearchValidationError(message) from exc


def parse_search_params(values: Mapping[str, str]) -> SearchParams:
    query = values.get("q", "").strip()
    if len(query) > 500:
        message = "Поисковый запрос не должен превышать 500 символов."
        raise SearchValidationError(message)

    object_status = values.get("object_status", "active").strip() or "all"
    if object_status not in {"all", *ObjectStatus._value2member_map_}:
        raise SearchValidationError("Некорректный статус объекта.")
    if object_status == ObjectStatus.DELETED.value:
        raise SearchValidationError("Удалённые объекты недоступны в каталоге.")

    year = parse_int(values, "publication_year", 0) or None
    if year is not None and not 1000 <= year <= 9999:
        raise SearchValidationError("Некорректный год публикации.")

    retention = values.get("retention", "").strip()
    if retention not in {"", "expired", "current"}:
        raise SearchValidationError("Некорректный фильтр срока хранения.")

    sort = values.get("sort", "relevance").strip() or "relevance"
    if sort not in SORTS:
        raise SearchValidationError("Некорректный режим сортировки.")
    direction = values.get("direction", "").strip()
    if not direction:
        direction = "asc" if sort == "title" else "desc"
    if direction not in {"asc", "desc"}:
        raise SearchValidationError("Некорректное направление сортировки.")
    if sort == "relevance":
        direction = "desc"

    page = parse_int(values, "page", 1)
    page_size = parse_int(values, "page_size", 20)
    if not 1 <= page <= MAX_PAGE:
        raise SearchValidationError(
            f"Доступны страницы с 1 по {MAX_PAGE}. Уточните запрос или фильтры."
        )
    if page_size not in PAGE_SIZES:
        raise SearchValidationError("Размер страницы должен быть 10, 20 или 50.")

    return SearchParams(
        query=query,
        department_id=parse_uuid_filter(values, "department_id"),
        category_id=parse_uuid_filter(values, "category_id"),
        object_type=parse_enum_filter(values, "object_type", ObjectType),
        owner_id=parse_uuid_filter(values, "owner_id"),
        source_type=parse_enum_filter(values, "source_type", SourceType),
        object_status=object_status,
        publication_year=year,
        is_current=parse_bool_filter(values, "is_current"),
        dark=parse_bool_filter(values, "dark"),
        retention=retention,
        sort=sort,
        direction=direction,
        page=page,
        page_size=page_size,
    )


def dark_condition(cutoff: str) -> dict[str, Any]:
    return {
        "bool": {
            "should": [
                {"range": {"last_access_at": {"lt": cutoff}}},
                {
                    "bool": {
                        "must_not": {"exists": {"field": "last_access_at"}},
                        "filter": {"range": {"created_at": {"lt": cutoff}}},
                    }
                },
            ],
            "minimum_should_match": 1,
        }
    }


def retention_condition(today: str) -> dict[str, Any]:
    return {"range": {"retention_until": {"lt": today}}}


def build_filters(params: SearchParams, now: datetime) -> list[dict[str, Any]]:
    filters: list[dict[str, Any]] = []
    for key in (
        "department_id",
        "category_id",
        "object_type",
        "owner_id",
        "source_type",
    ):
        value = getattr(params, key)
        if value:
            filters.append({"term": {key: value}})
    if params.object_status != "all":
        filters.append({"term": {"status": params.object_status}})
    else:
        filters.append(
            {"bool": {"must_not": {"term": {"status": ObjectStatus.DELETED.value}}}}
        )
    if params.publication_year is not None:
        filters.append(
            {
                "range": {
                    "publication_date": {
                        "gte": f"{params.publication_year:04d}-01-01",
                        "lte": f"{params.publication_year:04d}-12-31",
                    }
                }
            }
        )
    if params.is_current is not None:
        filters.append({"term": {"is_current": params.is_current}})

    utc_now = now.astimezone(UTC)
    if params.dark is not None:
        filters.append({"term": {"status": ObjectStatus.ACTIVE.value}})
        condition = dark_condition((utc_now - timedelta(days=DARK_DAYS)).isoformat())
        if params.dark:
            filters.append(condition)
        else:
            filters.append({"bool": {"must_not": condition}})
    if params.retention:
        filters.append({"term": {"status": ObjectStatus.ACTIVE.value}})
        condition = retention_condition(utc_now.date().isoformat())
        if params.retention == "expired":
            filters.append(condition)
        else:
            filters.append({"bool": {"must_not": condition}})
    return filters


def build_sort(params: SearchParams) -> list[dict[str, Any]]:
    if params.sort == "relevance" and params.query:
        return [{"_score": {"order": "desc"}}, {"updated_at": {"order": "desc"}}]
    if params.sort == "relevance":
        return [{"updated_at": {"order": "desc"}}]
    field = "title.raw" if params.sort == "title" else params.sort
    return [{field: {"order": params.direction, "missing": "_last"}}]


def build_search_body(params: SearchParams, *, now: datetime) -> dict[str, Any]:
    text_query: dict[str, Any]
    if params.query:
        text_query = {
            "multi_match": {
                "query": params.query,
                "type": "best_fields",
                "fields": [
                    "title^5",
                    "authors^3",
                    "description",
                    "tags^2",
                    "doi^3",
                    "doi.raw^4",
                    "normalized_doi^4",
                    "external_id^4",
                    "external_id.text^3",
                ],
            }
        }
    else:
        text_query = {"match_all": {}}
    return {
        "from": (params.page - 1) * params.page_size,
        "size": params.page_size,
        "track_total_hits": True,
        "query": {
            "bool": {
                "must": text_query,
                "filter": build_filters(params, now),
            }
        },
        "sort": [*build_sort(params), {"id": {"order": "asc"}}],
        "aggs": {
            "departments": {"terms": {"field": "department_id", "size": 100}},
            "categories": {"terms": {"field": "category_id", "size": 100}},
            "object_types": {"terms": {"field": "object_type", "size": 20}},
            "sources": {"terms": {"field": "source_type", "size": 20}},
            "publication_years": {
                "date_histogram": {
                    "field": "publication_date",
                    "calendar_interval": "year",
                    "format": "yyyy",
                    "order": {"_key": "desc"},
                }
            },
        },
    }
