import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from time import monotonic
from typing import Any

from elastic_transport import TransportError
from elasticsearch import Elasticsearch
from elasticsearch.helpers import BulkIndexError, bulk
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.elasticsearch_client import get_elasticsearch
from app.models.data_object import DataObject, ObjectStatus
from app.services.search.documents import (
    INDEX_ALIAS,
    INDEX_SETTINGS,
    INITIAL_INDEX,
    MAPPING_VERSION,
    data_object_to_document,
)
from app.services.search.queries import SearchParams, build_search_body

logger = logging.getLogger(__name__)
REINDEX_BATCH_SIZE = 200


class SearchServiceError(RuntimeError):
    pass


@dataclass(frozen=True)
class ReindexResult:
    object_count: int
    duration_seconds: float
    index_name: str


@dataclass(frozen=True)
class SearchResult:
    objects: list[DataObject]
    total: int
    aggregations: dict[str, list[dict[str, Any]]]
    stale_hits: int = 0


def load_search_objects(
    session: Session, object_ids: list[uuid.UUID] | None = None
) -> list[DataObject]:
    statement = (
        select(DataObject)
        .options(
            joinedload(DataObject.department),
            joinedload(DataObject.category),
            joinedload(DataObject.owner),
        )
        .where(DataObject.status != ObjectStatus.DELETED)
        .order_by(DataObject.id)
    )
    if object_ids is not None:
        statement = statement.where(DataObject.id.in_(object_ids))
    return list(session.scalars(statement).all())


class SearchService:
    def __init__(self, client: Elasticsearch) -> None:
        self.client = client

    def _ensure_index(self) -> None:
        try:
            if self.client.indices.exists_alias(name=INDEX_ALIAS):
                return
            if not self.client.indices.exists(index=INITIAL_INDEX):
                self.client.indices.create(
                    index=INITIAL_INDEX,
                    body={**INDEX_SETTINGS, "aliases": {INDEX_ALIAS: {}}},
                )
            elif not self.client.indices.exists_alias(name=INDEX_ALIAS):
                self.client.indices.put_alias(index=INITIAL_INDEX, name=INDEX_ALIAS)
        except TransportError as exc:
            raise SearchServiceError("Поисковый индекс недоступен.") from exc

    def _alias_indices(self) -> list[str]:
        if not self.client.indices.exists_alias(name=INDEX_ALIAS):
            return []
        return list(self.client.indices.get_alias(name=INDEX_ALIAS))

    def index_object(
        self, data_object: DataObject, *, refresh: bool | str = "wait_for"
    ) -> None:
        self._ensure_index()
        try:
            self.client.index(
                index=INDEX_ALIAS,
                id=str(data_object.id),
                document=data_object_to_document(data_object),
                refresh=refresh,
            )
        except TransportError as exc:
            raise SearchServiceError("Не удалось обновить поисковый индекс.") from exc

    def index_objects(
        self, data_objects: list[DataObject], *, refresh: bool = True
    ) -> int:
        self._ensure_index()
        if not data_objects:
            return 0
        actions = (
            {
                "_op_type": "index",
                "_index": INDEX_ALIAS,
                "_id": str(data_object.id),
                "_source": data_object_to_document(data_object),
            }
            for data_object in data_objects
        )
        try:
            indexed_count, _ = bulk(
                self.client,
                actions,
                chunk_size=REINDEX_BATCH_SIZE,
                refresh=refresh,
                raise_on_error=True,
                stats_only=True,
            )
        except (TransportError, BulkIndexError) as exc:
            raise SearchServiceError("Не удалось обновить поисковый индекс.") from exc
        return indexed_count

    def delete_object(
        self, data_object: DataObject, *, refresh: bool | str = "wait_for"
    ) -> None:
        self.delete_by_id(data_object.id, refresh=refresh)

    def delete_by_id(
        self, object_id: uuid.UUID, *, refresh: bool | str = "wait_for"
    ) -> None:
        self._ensure_index()
        try:
            self.client.delete(
                index=INDEX_ALIAS,
                id=str(object_id),
                ignore=[404],
                refresh=refresh,
            )
        except TransportError as exc:
            raise SearchServiceError("Не удалось удалить документ из индекса.") from exc

    def search(
        self, session: Session, params: SearchParams, *, now: datetime | None = None
    ) -> SearchResult:
        self._ensure_index()
        try:
            response = self.client.search(
                index=INDEX_ALIAS,
                body=build_search_body(params, now=now or datetime.now(UTC)),
            )
        except TransportError as exc:
            raise SearchServiceError("Поисковый сервис недоступен.") from exc
        body = response.body
        hit_ids = [uuid.UUID(hit["_id"]) for hit in body["hits"]["hits"]]
        objects_by_id = {
            data_object.id: data_object
            for data_object in load_search_objects(session, hit_ids)
        }
        objects = [
            objects_by_id[object_id]
            for object_id in hit_ids
            if object_id in objects_by_id
        ]
        total_value = body["hits"]["total"]
        total = (
            total_value["value"] if isinstance(total_value, dict) else total_value
        )
        aggregations = {
            name: [
                {
                    "key": bucket.get("key_as_string", str(bucket["key"])),
                    "count": bucket["doc_count"],
                }
                for bucket in body.get("aggregations", {})
                .get(name, {})
                .get("buckets", [])
            ]
            for name in (
                "departments",
                "categories",
                "object_types",
                "sources",
                "publication_years",
            )
        }
        return SearchResult(
            objects=objects,
            total=total,
            aggregations=aggregations,
            stale_hits=len(hit_ids) - len(objects),
        )

    def reindex_all(self, session: Session) -> ReindexResult:
        started_at = monotonic()
        data_objects = load_search_objects(session)
        documents = [data_object_to_document(item) for item in data_objects]
        timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S%f")
        new_index = (
            f"{INDEX_ALIAS}_v{MAPPING_VERSION}_{timestamp}_{uuid.uuid4().hex[:8]}"
        )
        created = False
        try:
            old_indices = self._alias_indices()
            self.client.indices.create(index=new_index, body=INDEX_SETTINGS)
            created = True
            for start in range(0, len(documents), REINDEX_BATCH_SIZE):
                batch = documents[start : start + REINDEX_BATCH_SIZE]
                bulk(
                    self.client,
                    (
                        {
                            "_op_type": "index",
                            "_index": new_index,
                            "_id": document["id"],
                            "_source": document,
                        }
                        for document in batch
                    ),
                    chunk_size=REINDEX_BATCH_SIZE,
                    refresh=False,
                    raise_on_error=True,
                    stats_only=True,
                )
            self.client.indices.refresh(index=new_index)
            indexed_count = self.client.count(index=new_index)["count"]
            if indexed_count != len(documents):
                raise SearchServiceError(
                    "Количество документов в новом индексе не совпадает с PostgreSQL."
                )
            actions = [
                {"remove": {"index": old_index, "alias": INDEX_ALIAS}}
                for old_index in old_indices
            ]
            actions.append({"add": {"index": new_index, "alias": INDEX_ALIAS}})
            self.client.indices.update_aliases(body={"actions": actions})
        except SearchServiceError:
            self._discard_failed_index(new_index, created=created)
            raise
        except (TransportError, BulkIndexError) as exc:
            self._discard_failed_index(new_index, created=created)
            raise SearchServiceError(
                "Полная переиндексация не выполнена; прежний alias сохранён."
            ) from exc

        for old_index in old_indices:
            try:
                self.client.indices.delete(index=old_index, ignore=[404])
            except TransportError:
                logger.warning("Could not remove superseded search index")
        return ReindexResult(
            object_count=len(documents),
            duration_seconds=monotonic() - started_at,
            index_name=new_index,
        )

    def verify_index_matches_database(self, session: Session) -> None:
        expected_ids = {str(item.id) for item in load_search_objects(session)}
        indexed_ids: set[str] = set()
        search_after: list[object] | None = None
        try:
            while True:
                body: dict[str, Any] = {
                    "size": 1000,
                    "_source": False,
                    "sort": [{"id": "asc"}],
                }
                if search_after is not None:
                    body["search_after"] = search_after
                response = self.client.search(index=INDEX_ALIAS, body=body)
                hits = response.body["hits"]["hits"]
                indexed_ids.update(hit["_id"] for hit in hits)
                if len(hits) < 1000:
                    break
                search_after = hits[-1]["sort"]
        except TransportError as exc:
            raise SearchServiceError(
                "Не удалось проверить соответствие поискового индекса PostgreSQL."
            ) from exc
        if indexed_ids != expected_ids:
            raise SearchServiceError(
                "Поисковый индекс содержит лишние или отсутствующие документы."
            )

    def _discard_failed_index(self, index_name: str, *, created: bool) -> None:
        if not created:
            return
        try:
            self.client.indices.delete(index=index_name, ignore=[404])
        except TransportError:
            logger.warning("Could not clean up failed search index")


@lru_cache
def get_search_service() -> SearchService:
    return SearchService(get_elasticsearch())


def sync_objects_after_commit(
    session: Session,
    search: SearchService,
    object_ids: list[uuid.UUID],
    *,
    bulk_refresh: bool = False,
) -> bool:
    if not object_ids:
        return True
    try:
        objects = load_search_objects(session, list(dict.fromkeys(object_ids)))
        if bulk_refresh:
            search.index_objects(objects)
        else:
            for data_object in objects:
                search.index_object(data_object)
    except SearchServiceError:
        logger.warning(
            "Search synchronization failed for %d object(s); PostgreSQL is unchanged",
            len(object_ids),
        )
        return False
    return True


def sync_deletion_after_commit(search: SearchService, object_id: uuid.UUID) -> bool:
    try:
        search.delete_by_id(object_id)
    except SearchServiceError:
        logger.warning(
            "Search deletion failed for object %s; PostgreSQL is unchanged", object_id
        )
        return False
    return True
