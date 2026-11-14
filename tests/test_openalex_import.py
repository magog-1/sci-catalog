from datetime import date

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.data_object import DataObject, SourceType
from app.models.import_job import ImportJobStatus
from app.models.user import User, UserRole
from app.services.imports.arxiv_service import ARXIV_API_URL, run_arxiv_import
from app.services.imports.openalex import OPENALEX_API_URL, find_openalex_work
from app.services.imports.openalex_service import run_openalex_enrichment
from app.services.storage import FileStorage
from tests.helpers import FakeSearchService, catalog_references, create_user
from tests.import_doubles import (
    PDF_CONTENT,
    FakeExternalClient,
    arxiv_entry,
    arxiv_feed,
    openalex_work,
)

pytestmark = pytest.mark.usefixtures("client")

DOI_URL = f"{OPENALEX_API_URL}/doi:10.1000%2Ftest"


def create_arxiv_object(
    factory: sessionmaker[Session],
    storage: FileStorage,
    actor: User,
    fake: FakeExternalClient,
    *,
    doi: str = "",
) -> DataObject:
    fake.text_responses[ARXIV_API_URL] = arxiv_feed(
        arxiv_entry("2401.01234v1", doi=doi)
    )
    with factory() as session:
        job = run_arxiv_import(
            session,
            storage,
            fake,
            FakeSearchService(),
            actor=actor,
            query="2401.01234v1",
            limit=1,
        )
        assert job.success_count == 1
        return session.scalar(select(DataObject))


def enrich(
    factory: sessionmaker[Session],
    storage: FileStorage,
    actor: User,
    fake: FakeExternalClient,
    object_id,
    **options: object,
):
    with factory() as session:
        return run_openalex_enrichment(
            session,
            storage,
            fake,
            FakeSearchService(),
            actor=actor,
            object_ids=[object_id],
            limit=1,
            **options,
        )


def test_openalex_enrichment_by_doi_fills_only_empty_fields(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = FakeExternalClient()
    original = create_arxiv_object(
        session_factory, file_storage, actor, fake, doi="10.1000/test"
    )
    with session_factory() as session:
        data_object = session.get(DataObject, original.id)
        data_object.publication_date = None
        data_object.language = ""
        session.commit()
    fake.json_responses[DOI_URL] = openalex_work()

    job = enrich(session_factory, file_storage, actor, fake, original.id)

    assert job.status == ImportJobStatus.COMPLETED
    assert job.success_count == 1
    with session_factory() as session:
        updated = session.get(DataObject, original.id)
        assert updated.source_type == SourceType.ARXIV
        assert updated.doi == "10.1000/test"
        assert updated.publication_date == date(2024, 3, 4)
        assert updated.language == "en"
        assert updated.source_metadata["openalex_work_id"] == (
            "https://openalex.org/W123"
        )


def test_repeat_enrichment_preserves_manual_fields(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = FakeExternalClient()
    original = create_arxiv_object(
        session_factory, file_storage, actor, fake, doi="10.1000/test"
    )
    fake.json_responses[DOI_URL] = openalex_work()
    enrich(session_factory, file_storage, actor, fake, original.id)
    with session_factory() as session:
        data_object = session.get(DataObject, original.id)
        data_object.doi = "10.1000/manual"
        data_object.normalized_doi = "10.1000/manual"
        data_object.language = "ru"
        session.commit()
    manual_url = f"{OPENALEX_API_URL}/doi:10.1000%2Fmanual"
    fake.json_responses[manual_url] = openalex_work(
        doi="https://doi.org/10.1000/other"
    )

    job = enrich(session_factory, file_storage, actor, fake, original.id)

    assert job.skipped_count == 1
    with session_factory() as session:
        updated = session.get(DataObject, original.id)
        assert updated.doi == "10.1000/manual"
        assert updated.language == "ru"


def test_openalex_absent_and_ambiguous_matches_are_skipped(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = FakeExternalClient()
    original = create_arxiv_object(session_factory, file_storage, actor, fake)
    fake.json_responses[OPENALEX_API_URL] = {"results": []}

    absent = enrich(session_factory, file_storage, actor, fake, original.id)
    fake.json_responses[OPENALEX_API_URL] = {
        "results": [openalex_work(), openalex_work(work_id="https://openalex.org/W456")]
    }
    ambiguous = enrich(session_factory, file_storage, actor, fake, original.id)

    assert absent.skipped_count == 1
    assert "не найдено" in absent.error_details[0]["message"]
    assert ambiguous.skipped_count == 1
    assert "неоднозначно" in ambiguous.error_details[0]["message"]
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 1


def test_alternative_pdf_is_created_once_outside_arxiv_version_group(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = FakeExternalClient()
    original = create_arxiv_object(session_factory, file_storage, actor, fake)
    pdf_url = "https://example.org/alternative.pdf"
    work = openalex_work(pdf_url=pdf_url)
    fake.json_responses[OPENALEX_API_URL] = {"results": [work]}
    fake.json_responses[DOI_URL] = work
    fake.pdf_responses[pdf_url] = PDF_CONTENT

    first = enrich(
        session_factory,
        file_storage,
        actor,
        fake,
        original.id,
        download_alternatives=True,
    )
    second = enrich(
        session_factory,
        file_storage,
        actor,
        fake,
        original.id,
        download_alternatives=True,
    )

    assert first.success_count == 2
    assert second.skipped_count == 2
    with session_factory() as session:
        objects = session.scalars(select(DataObject)).all()
        assert len(objects) == 2
        alternative = next(
            item for item in objects if item.source_type == SourceType.OPENALEX
        )
        arxiv = next(item for item in objects if item.source_type == SourceType.ARXIV)
        assert alternative.version_group_id != arxiv.version_group_id
        assert alternative.version_number == 1
        assert alternative.department_id == arxiv.department_id
        assert alternative.category_id == arxiv.category_id
        assert alternative.owner_id == arxiv.owner_id
        encrypted = (file_storage.root / alternative.stored_path).read_bytes()
        assert PDF_CONTENT not in encrypted


def test_alternative_pdf_error_keeps_enriched_metadata(
    session_factory: sessionmaker[Session], file_storage: FileStorage
) -> None:
    actor = create_user(session_factory, username="owner", role=UserRole.OWNER)
    catalog_references(session_factory)
    fake = FakeExternalClient()
    original = create_arxiv_object(session_factory, file_storage, actor, fake)
    fake.json_responses[OPENALEX_API_URL] = {
        "results": [openalex_work(pdf_url="https://example.org/missing.pdf")]
    }

    job = enrich(
        session_factory,
        file_storage,
        actor,
        fake,
        original.id,
        download_alternatives=True,
    )

    assert job.status == ImportJobStatus.COMPLETED_WITH_ERRORS
    assert (job.success_count, job.error_count) == (1, 1)
    with session_factory() as session:
        updated = session.get(DataObject, original.id)
        assert updated.source_metadata["openalex_work_id"]
        assert session.scalar(select(func.count(DataObject.id))) == 1


def test_arxiv_id_is_matched_through_datacite_doi() -> None:
    fake = FakeExternalClient()
    url = f"{OPENALEX_API_URL}/doi:10.48550%2Farxiv.1706.03762"
    fake.json_responses[url] = openalex_work(
        work_id="https://openalex.org/W2626778328",
        doi="https://doi.org/10.48550/arxiv.1706.03762",
    )

    work = find_openalex_work(
        fake,
        doi=None,
        arxiv_external_id="1706.03762v7",
        mailto="",
    )

    assert work.work_id == "https://openalex.org/W2626778328"
    assert fake.calls == [("json", url)]
