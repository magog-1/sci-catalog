from datetime import date, datetime
from typing import Any

from app.models.data_object import DataObject

INDEX_ALIAS = "data_objects"
MAPPING_VERSION = 1
INITIAL_INDEX = f"{INDEX_ALIAS}_v{MAPPING_VERSION}"

INDEX_SETTINGS: dict[str, Any] = {
    "settings": {"number_of_shards": 1, "number_of_replicas": 0},
    "mappings": {
        "_meta": {"mapping_version": MAPPING_VERSION},
        "dynamic": "strict",
        "properties": {
            "id": {"type": "keyword"},
            "title": {
                "type": "text",
                "analyzer": "standard",
                "fields": {"raw": {"type": "keyword"}},
            },
            "description": {"type": "text", "analyzer": "standard"},
            "authors": {"type": "text", "analyzer": "standard"},
            "tags": {"type": "text", "analyzer": "standard"},
            "doi": {
                "type": "text",
                "analyzer": "standard",
                "fields": {"raw": {"type": "keyword", "ignore_above": 255}},
            },
            "normalized_doi": {"type": "keyword", "ignore_above": 255},
            "external_id": {
                "type": "keyword",
                "ignore_above": 255,
                "fields": {"text": {"type": "text", "analyzer": "standard"}},
            },
            "source_type": {"type": "keyword"},
            "source_url": {"type": "keyword", "index": False},
            "department_id": {"type": "keyword"},
            "department_name": {"type": "keyword"},
            "category_id": {"type": "keyword"},
            "category_name": {"type": "keyword"},
            "object_type": {"type": "keyword"},
            "owner_id": {"type": "keyword"},
            "owner_name": {"type": "keyword"},
            "status": {"type": "keyword"},
            "publication_date": {"type": "date"},
            "created_at": {"type": "date"},
            "updated_at": {"type": "date"},
            "last_access_at": {"type": "date"},
            "size_bytes": {"type": "long"},
            "version_group_id": {"type": "keyword"},
            "version_number": {"type": "integer"},
            "is_current": {"type": "boolean"},
            "retention_until": {"type": "date"},
        },
    },
}


def iso_date(value: date | datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def data_object_to_document(data_object: DataObject) -> dict[str, Any]:
    return {
        "id": str(data_object.id),
        "title": data_object.title,
        "description": data_object.description,
        "authors": list(data_object.authors),
        "tags": list(data_object.tags),
        "doi": data_object.doi,
        "normalized_doi": data_object.normalized_doi,
        "external_id": data_object.external_id,
        "source_type": data_object.source_type.value,
        "source_url": data_object.source_url,
        "department_id": str(data_object.department_id),
        "department_name": data_object.department.name,
        "category_id": str(data_object.category_id),
        "category_name": data_object.category.name,
        "object_type": data_object.object_type.value,
        "owner_id": str(data_object.owner_id),
        "owner_name": data_object.owner.full_name,
        "status": data_object.status.value,
        "publication_date": iso_date(data_object.publication_date),
        "created_at": iso_date(data_object.created_at),
        "updated_at": iso_date(data_object.updated_at),
        "last_access_at": iso_date(data_object.last_access_at),
        "size_bytes": data_object.size_bytes,
        "version_group_id": str(data_object.version_group_id),
        "version_number": data_object.version_number,
        "is_current": data_object.is_current,
        "retention_until": iso_date(data_object.retention_until),
    }
