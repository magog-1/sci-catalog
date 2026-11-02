from functools import lru_cache

from elasticsearch import Elasticsearch

from app.config import get_settings


@lru_cache
def get_elasticsearch_client() -> Elasticsearch:
    settings = get_settings().elasticsearch
    return Elasticsearch(
        settings.url,
        request_timeout=settings.request_timeout_seconds,
    )


def get_elasticsearch() -> Elasticsearch:
    return get_elasticsearch_client()
