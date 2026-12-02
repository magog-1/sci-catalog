import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from alembic.config import Config

os.environ.setdefault(
    "APP_SESSION_SECRET_KEY", "test-only-session-secret-key-with-32-characters"
)
os.environ.setdefault(
    "DATA_ENCRYPTION_KEY", "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
)

from app.config import DatabaseSettings, get_settings  # noqa: E402
from app.database import get_db  # noqa: E402
from app.main import create_app  # noqa: E402
from app.services.backups import (  # noqa: E402
    BackupService,
    RestoreService,
    get_backup_service,
    get_restore_service,
)
from app.services.search import get_search_service  # noqa: E402
from app.services.storage import FileStorage, get_file_storage  # noqa: E402
from tests.helpers import FakeSearchService  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def database_url(database_name: str) -> str:
    settings = DatabaseSettings()
    return settings.model_copy(update={"name": database_name}).sqlalchemy_url


@pytest.fixture(scope="session")
def session_factory() -> Iterator[sessionmaker[Session]]:
    test_database_name = f"sci_catalog_test_{uuid.uuid4().hex}"
    admin_engine = create_engine(database_url("postgres"), isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{test_database_name}"'))

    original_database_name = os.environ.get("POSTGRES_DB")
    os.environ["POSTGRES_DB"] = test_database_name
    get_settings.cache_clear()
    alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    alembic_config.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))
    command.upgrade(alembic_config, "head")

    test_engine = create_engine(database_url(test_database_name), pool_pre_ping=True)
    factory = sessionmaker(bind=test_engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        test_engine.dispose()
        with admin_engine.connect() as connection:
            connection.execute(
                text(f'DROP DATABASE IF EXISTS "{test_database_name}" WITH (FORCE)')
            )
        admin_engine.dispose()
        if original_database_name is None:
            os.environ.pop("POSTGRES_DB", None)
        else:
            os.environ["POSTGRES_DB"] = original_database_name
        get_settings.cache_clear()


@pytest.fixture(scope="session")
def application(session_factory: sessionmaker[Session]) -> Iterator[FastAPI]:
    app = create_app()

    def override_db() -> Iterator[Session]:
        with session_factory() as session:
            yield session

    app.state.db_override = override_db
    app.dependency_overrides[get_db] = override_db
    with TestClient(app, raise_server_exceptions=False) as test_client:
        app.state.test_client = test_client
        yield app


@pytest.fixture
def file_storage(application: FastAPI, tmp_path: Path) -> Iterator[FileStorage]:
    storage = FileStorage(
        tmp_path,
        "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=",
        100 * 1024 * 1024,
    )
    application.dependency_overrides[get_file_storage] = lambda: storage
    yield storage
    application.dependency_overrides.pop(get_file_storage, None)


@pytest.fixture
def search_service(application: FastAPI) -> FakeSearchService:
    service = FakeSearchService()
    application.dependency_overrides[get_search_service] = lambda: service
    return service


@pytest.fixture
def client(
    application: FastAPI,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    search_service: FakeSearchService,
) -> Iterator[TestClient]:
    test_client: TestClient = application.state.test_client
    test_client.cookies.clear()
    with session_factory() as session:
        session.execute(
            text(
                "TRUNCATE TABLE backups, access_events, data_objects, import_jobs, "
                "metric_snapshots, system_settings, audit_logs, users, "
                "departments, categories RESTART IDENTITY CASCADE"
            )
        )
        session.commit()
    yield test_client
    test_client.cookies.clear()
    application.dependency_overrides.clear()
    application.dependency_overrides[get_db] = application.state.db_override


@pytest.fixture
def backup_service(
    application: FastAPI,
    client: TestClient,
    file_storage: FileStorage,
    tmp_path: Path,
) -> Iterator[BackupService]:
    def dump_database(destination: Path) -> None:
        destination.write_bytes(b"PGDMP\x00test-only-custom-dump")

    service = BackupService(
        backup_root=tmp_path.parent / f"{tmp_path.name}-backup-archives",
        storage_root=file_storage.root,
        database=DatabaseSettings(),
        pg_dump_timeout_seconds=5,
        dump_runner=dump_database,
    )
    application.dependency_overrides[get_backup_service] = lambda: service
    yield service
    application.dependency_overrides.pop(get_backup_service, None)


@pytest.fixture
def restore_service(
    application: FastAPI,
    backup_service: BackupService,
    file_storage: FileStorage,
    search_service: FakeSearchService,
    session_factory: sessionmaker[Session],
) -> Iterator[RestoreService]:
    from app.services.maintenance import maintenance_state

    service = RestoreService(
        backup_service=backup_service,
        file_storage=file_storage,
        search_service=search_service,
        session_factory=session_factory,
        pg_restore_timeout_seconds=5,
        restore_runner=lambda dump_path: None,
    )
    application.dependency_overrides[get_restore_service] = lambda: service
    yield service
    maintenance_state.set_search_stale(False)
    application.dependency_overrides.pop(get_restore_service, None)
