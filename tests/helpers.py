import re

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.models.category import Category
from app.models.data_object import DataObject
from app.models.department import Department
from app.models.user import User, UserRole
from app.security import hash_password
from app.services.catalog import create_object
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
