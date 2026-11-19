import hashlib

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.data_object import DataObject, SourceType
from app.models.import_job import ImportJobStatus
from app.models.quality import QualityResult
from app.models.user import User, UserRole
from app.services.imports.arxiv_service import (
    ARXIV_API_URL,
    department_for_arxiv_category,
    run_arxiv_import,
)
from app.services.storage import FileStorage
from tests.helpers import FakeSearchService, catalog_references, create_user
from tests.import_doubles import (
    PDF_CONTENT,
    FakeExternalClient,
    arxiv_entry,
    arxiv_feed,
)

pytestmark = pytest.mark.usefixtures("client")


def fake_for(*entries: str) -> FakeExternalClient:
    fake = FakeExternalClient()
    fake.text_responses[ARXIV_API_URL] = arxiv_feed(*entries)
    return fake


def run_import(
    factory: sessionmaker[Session],
    storage: FileStorage,
    actor: User,
    fake: FakeExternalClient,
    **options: object,
):
    options.setdefault("query", "2401.01234v1")
    options.setdefault("limit", 5)
    with factory() as session:
        return run_arxiv_import(
            session, storage, fake, FakeSearchService(), actor=actor, **options
        )


def test_department_mapping_and_default() -> None:
    assert department_for_arxiv_category("cs.CL") == "Анализ данных"
    assert department_for_arxiv_category("stat.ML") == "Анализ данных"
    assert department_for_arxiv_category("q-bio.QM") == "Биоинформатика"
    assert department_for_arxiv_category("hep-th") == "Физика и астрономия"
    assert department_for_arxiv_category("math.CO") == "Вычислительные методы"
    assert department_for_arxiv_category("econ.GN") == "Вычислительные методы"


def test_arxiv_pdf_uses_encrypted_storage_and_repeat_preserves_manual_edits(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = fake_for(arxiv_entry("2401.01234v1"))
    fake.pdf_responses["https://arxiv.org/pdf/2401.01234v1"] = PDF_CONTENT

    first = run_import(
        session_factory, file_storage, actor, fake, download_pdf=True
    )

    assert first.status == ImportJobStatus.COMPLETED
    assert first.success_count == 1
    with session_factory() as session:
        data_object = session.scalar(select(DataObject))
        assert data_object is not None
        assert data_object.external_id == "2401.01234v1"
        assert data_object.source_type == SourceType.ARXIV
        assert data_object.sha256 == hashlib.sha256(PDF_CONTENT).hexdigest()
        assert data_object.authors == ["Иванов, И. И."]
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == data_object.id
            )
        ) == 5
        original_path = data_object.stored_path
        encrypted = (file_storage.root / original_path).read_bytes()
        assert PDF_CONTENT not in encrypted
        data_object.title = "Ручное название"
        session.commit()

    second = run_import(
        session_factory, file_storage, actor, fake, download_pdf=True
    )

    assert second.skipped_count == 1
    with session_factory() as session:
        objects = session.scalars(select(DataObject)).all()
        assert len(objects) == 1
        assert objects[0].title == "Ручное название"
        assert objects[0].stored_path == original_path


def test_unordered_arxiv_versions_share_group_and_keep_one_current(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    run_import(
        session_factory,
        file_storage,
        actor,
        fake_for(arxiv_entry("2401.01234v2")),
    )
    run_import(
        session_factory,
        file_storage,
        actor,
        fake_for(arxiv_entry("2401.01234v1")),
    )
    repeated = run_import(
        session_factory,
        file_storage,
        actor,
        fake_for(arxiv_entry("2401.01234v2")),
        include_previous_versions=True,
    )

    assert repeated.skipped_count == 2
    with session_factory() as session:
        versions = session.scalars(
            select(DataObject).order_by(DataObject.version_number)
        ).all()
        assert [item.version_number for item in versions] == [1, 2]
        assert len({item.version_group_id for item in versions}) == 1
        assert [item.is_current for item in versions] == [False, True]


def test_one_pdf_error_does_not_rollback_other_records(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = fake_for(
        arxiv_entry("2401.00001v1", title="Первая"),
        arxiv_entry("2401.00002v1", title="Вторая"),
    )
    fake.pdf_responses["https://arxiv.org/pdf/2401.00001v1"] = PDF_CONTENT

    job = run_import(
        session_factory, file_storage, actor, fake, download_pdf=True
    )

    assert job.status == ImportJobStatus.COMPLETED_WITH_ERRORS
    assert (job.total_count, job.success_count, job.error_count) == (2, 1, 1)
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 1
        assert session.scalar(select(DataObject.title)) == "Первая"


def test_record_limit_and_metadata_only_import(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = fake_for(
        arxiv_entry("2401.00001v1"), arxiv_entry("2401.00002v1")
    )

    job = run_import(session_factory, file_storage, actor, fake, limit=1)

    assert job.total_count == 1
    assert job.success_count == 1
    with session_factory() as session:
        data_object = session.scalar(select(DataObject))
        assert data_object is not None
        assert data_object.stored_path is None
        assert data_object.sha256 is None
        assert data_object.size_bytes is None
    assert list(file_storage.root.rglob("*.bin")) == []
