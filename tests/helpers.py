import re
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, sessionmaker

from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus
from app.models.department import Department
from app.models.user import User, UserRole
from app.security import hash_password
from app.services.catalog import create_object
from app.services.search import ReindexResult, SearchParams, SearchResult
from app.services.storage import FileStorage
from scripts.seed_catalog import seed_catalog

TEST_PASSWORD = "integration-test-password"
TEST_NEW_PASSWORD = "integration-test-new-password"


def create_user(
    factory: sessionmaker[Session],
    *,
    username: str,
    role: UserRole,
    is_active: bool = True,
    password: str = TEST_PASSWORD,
) -> User:
    with factory() as session:
        with session.begin():
            user = User(
                username=username,
                full_name=f"Тестовый пользователь {username}",
                password_hash=hash_password(password),
                role=role,
                is_active=is_active,
            )
            session.add(user)
            session.flush()
        return user


def get_csrf_token(client: TestClient, path: str = "/login") -> str:
    response = client.get(path)
    assert response.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match is not None
    return match.group(1)


def login(
    client: TestClient,
    username: str,
    password: str = TEST_PASSWORD,
):
    csrf_token = get_csrf_token(client)
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf_token},
        follow_redirects=False,
    )


def catalog_references(factory: sessionmaker[Session]) -> dict[str, str]:
    with factory() as session:
        with session.begin():
            seed_catalog(session)
        department = session.scalar(
            select(Department).order_by(Department.name).limit(1)
        )
        category = session.scalar(select(Category).order_by(Category.name).limit(1))
        assert department is not None
        assert category is not None
        return {"department_id": str(department.id), "category_id": str(category.id)}


def create_catalog_object(
    factory: sessionmaker[Session],
    storage: FileStorage,
    owner: User,
    *,
    title: str = "Тестовый объект",
    content: bytes = b"Scientific test content",
) -> DataObject:
    references = catalog_references(factory)
    with factory() as session:
        with session.begin():
            data_object = create_object(
                session,
                storage,
                actor=owner,
                content=content,
                filename="test.txt",
                ip_address="127.0.0.1",
                title=title,
                description="Описание тестового объекта",
                object_type="report",
                **references,
                owner_id=str(owner.id),
                doi="",
                source_url="",
                publication_date="2025-01-15",
                language="ru",
                authors="Иванов И. И.",
                tags="тест, наука",
            )
        return data_object


class FakeSearchService:
    def __init__(self) -> None:
        self.indexed_ids: list[uuid.UUID] = []
        self.deleted_ids: list[uuid.UUID] = []
        self.bulk_calls = 0

    def index_object(self, data_object: DataObject, **kwargs: object) -> None:
        self.indexed_ids.append(data_object.id)

    def index_objects(
        self, data_objects: list[DataObject], **kwargs: object
    ) -> int:
        self.indexed_ids.extend(item.id for item in data_objects)
        self.bulk_calls += 1
        return len(data_objects)

    def reindex_all(self, session: Session) -> ReindexResult:
        object_count = session.scalar(
            select(func.count(DataObject.id)).where(
                DataObject.status != ObjectStatus.DELETED
            )
        ) or 0
        return ReindexResult(object_count, 0.0, "fake_data_objects_v1")

    def verify_index_matches_database(self, session: Session) -> None:
        return None

    def delete_by_id(self, object_id: uuid.UUID, **kwargs: object) -> None:
        self.deleted_ids.append(object_id)

    def search(self, session: Session, params: SearchParams) -> SearchResult:
        filters = []
        if params.object_status != "all":
            filters.append(DataObject.status == ObjectStatus(params.object_status))
        else:
            filters.append(DataObject.status != ObjectStatus.DELETED)
        total = session.scalar(select(func.count(DataObject.id)).where(*filters)) or 0
        objects = session.scalars(
            select(DataObject)
            .options(
                joinedload(DataObject.department),
                joinedload(DataObject.category),
                joinedload(DataObject.owner),
            )
            .where(*filters)
            .order_by(DataObject.updated_at.desc(), DataObject.id)
            .offset((params.page - 1) * params.page_size)
            .limit(params.page_size)
        ).all()
        return SearchResult(
            objects=list(objects),
            total=total,
            aggregations={
                "departments": [],
                "categories": [],
                "object_types": [],
                "sources": [],
                "publication_years": [],
            },
        )
