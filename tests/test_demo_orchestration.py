import copy
import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.department import Department
from app.models.duplicate import DuplicateLink, DuplicateStatus
from app.models.quality import QualityResult, QualityResultStatus
from app.models.user import UserRole
from app.services.demo import (
    demo_duplicate_pair,
    openalex_external_id,
    prepare_demo_governance,
)
from app.services.imports.arxiv_service import ARXIV_API_URL, run_arxiv_import
from app.services.imports.client import SourceNetworkError
from app.services.imports.openalex import OPENALEX_API_URL
from app.services.lifecycle import lifecycle_page
from app.services.storage import FileStorage
from scripts.import_demo import run_demo_arxiv, run_demo_openalex
from tests.helpers import FakeSearchService, catalog_references, create_user
from tests.import_doubles import (
    PDF_CONTENT,
    FakeExternalClient,
    arxiv_entry,
    arxiv_feed,
    openalex_work,
)

MANIFEST_PATH = (
    Path(__file__).resolve().parent.parent / "demo" / "catalog_manifest.json"
)
pytestmark = pytest.mark.usefixtures("client")


@pytest.fixture
def manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


class QueryFeedClient(FakeExternalClient):
    def __init__(self, entries: dict[str, str], *, fail_once: set[str] | None = None):
        super().__init__()
        self.entries = entries
        self.fail_once = set(fail_once or set())

    def get_text(self, url: str, *, params: dict | None = None) -> str:
        self.calls.append(("text", url))
        external_id = params["id_list"]
        if external_id in self.fail_once:
            self.fail_once.remove(external_id)
            raise SourceNetworkError("Временная сетевая ошибка.")
        return arxiv_feed(self.entries[external_id])


def test_demo_smoke_repeat_is_idempotent(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    manifest: dict,
) -> None:
    actor = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    catalog_references(session_factory)
    ids = manifest["departments"]["Анализ данных"]["ids"][:2]
    fake = QueryFeedClient({item: arxiv_entry(item) for item in ids})
    for item in ids:
        fake.pdf_responses[f"https://arxiv.org/pdf/{item}"] = (
            PDF_CONTENT + item.encode()
        )

    with session_factory() as session:
        first = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
            limit=2,
        )
        second = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
            limit=2,
        )

    assert (first.success, first.errors) == (2, 0)
    assert (second.success, second.skipped, second.errors) == (0, 2, 0)
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 2


def test_demo_network_error_preserves_saved_records_and_resumes(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    manifest: dict,
) -> None:
    actor = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    catalog_references(session_factory)
    ids = manifest["departments"]["Анализ данных"]["ids"][:2]
    fake = QueryFeedClient(
        {item: arxiv_entry(item) for item in ids}, fail_once={ids[1]}
    )
    for item in ids:
        fake.pdf_responses[f"https://arxiv.org/pdf/{item}"] = (
            PDF_CONTENT + item.encode()
        )

    with session_factory() as session:
        failed = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
            limit=2,
        )
        assert (failed.success, failed.errors) == (1, 1)
        resumed = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
            limit=2,
        )

    assert (resumed.success, resumed.skipped, resumed.errors) == (1, 1, 0)
    with session_factory() as session:
        objects = session.scalars(select(DataObject)).all()
        assert len(objects) == 2
        assert all(item.stored_path is not None for item in objects)


def test_demo_selected_versions_keep_one_current_and_do_not_overwrite(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    manifest: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actor = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    catalog_references(session_factory)
    family = manifest["version_families"][0]
    primary_id = family["primary_id"]
    previous_id = f"{family['base_id']}v1"
    fake = QueryFeedClient(
        {
            primary_id: arxiv_entry(primary_id),
            previous_id: arxiv_entry(previous_id),
        }
    )
    fake.pdf_responses[f"https://arxiv.org/pdf/{primary_id}"] = PDF_CONTENT + b"v2"
    fake.pdf_responses[f"https://arxiv.org/pdf/{previous_id}"] = PDF_CONTENT + b"v1"
    monkeypatch.setattr(
        "scripts.import_demo.manifest_primary_ids",
        lambda manifest, limit=None: [primary_id],
    )
    monkeypatch.setattr(
        "scripts.import_demo.manifest_previous_version_ids",
        lambda manifest: [previous_id],
    )

    with session_factory() as session:
        first = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
        )
        second = run_demo_arxiv(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=manifest,
        )
        versions = session.scalars(
            select(DataObject).order_by(DataObject.version_number)
        ).all()

    assert first.success == 2
    assert second.skipped == 2
    assert [item.is_current for item in versions] == [False, True]
    assert len({item.version_group_id for item in versions}) == 1
    assert versions[0].sha256 != versions[1].sha256


def test_demo_openalex_alternative_preserves_arxiv_and_repeat(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    manifest: dict,
) -> None:
    actor = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    catalog_references(session_factory)
    selected = copy.deepcopy(manifest["openalex"]["alternatives"][0])
    external_id = selected["arxiv_id"]
    fake = FakeExternalClient()
    fake.text_responses[ARXIV_API_URL] = arxiv_feed(arxiv_entry(external_id))
    fake.pdf_responses[f"https://arxiv.org/pdf/{external_id}"] = PDF_CONTENT + b"arxiv"
    fake.pdf_responses[selected["pdf_url"]] = PDF_CONTENT + b"openalex"
    work = openalex_work(
        work_id=selected["work_id"],
        doi="https://doi.org/10.1000/test",
        pdf_url=selected["pdf_url"],
    )
    work["locations"][0]["source"]["id"] = selected["location_id"]
    fake.json_responses[OPENALEX_API_URL] = {"results": [work]}
    fake.json_responses[f"{OPENALEX_API_URL}/doi:10.1000%2Ftest"] = work
    selected_manifest = copy.deepcopy(manifest)
    selected_manifest["openalex"]["enrichment_ids"] = [external_id]
    selected_manifest["openalex"]["alternatives"] = [selected]

    with session_factory() as session:
        run_arxiv_import(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            query=external_id,
            limit=1,
            download_pdf=True,
            max_files=1,
        )
        original = session.scalar(select(DataObject))
        original_path = original.stored_path
        original_sha256 = original.sha256
        first = run_demo_openalex(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=selected_manifest,
        )
        second = run_demo_openalex(
            session,
            file_storage,
            fake,
            FakeSearchService(),
            actor=actor,
            manifest=selected_manifest,
        )
        objects = session.scalars(select(DataObject)).all()

    assert first.errors == 0
    assert (second.success, second.skipped, second.errors) == (0, 2, 0)
    assert len(objects) == 2
    original = next(item for item in objects if item.source_type == SourceType.ARXIV)
    alternative = next(
        item for item in objects if item.source_type == SourceType.OPENALEX
    )
    assert original.stored_path == original_path
    assert original.sha256 == original_sha256
    assert alternative.external_id == openalex_external_id(selected)
    assert alternative.version_group_id != original.version_group_id


def _create_source(
    session: Session,
    storage: FileStorage,
    actor,
    *,
    external_id: str,
    title: str,
    doi: str = "",
) -> DataObject:
    from app.services.catalog import create_object

    department = session.scalar(select(Department).limit(1))
    category = session.scalar(select(Category).where(Category.name == "Препринт"))
    data_object = create_object(
        session,
        storage,
        actor=actor,
        content=PDF_CONTENT + external_id.encode(),
        filename=f"{external_id}.pdf",
        ip_address=None,
        source_type=SourceType.ARXIV,
        external_id=external_id,
        source_metadata={"arxiv_id": external_id.rsplit("v", 1)[0]},
        title=title,
        description="Реальные обработчики качества в изолированном тесте",
        object_type="preprint",
        department_id=str(department.id),
        category_id=str(category.id),
        owner_id=str(actor.id),
        doi=doi,
        source_url=f"https://arxiv.org/abs/{external_id}",
        publication_date="2024-01-01",
        language="en",
        authors=[],
        tags=[],
    )
    session.commit()
    return data_object


def test_demo_governance_uses_business_decisions_and_real_quality(
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    manifest: dict,
) -> None:
    actor = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    catalog_references(session_factory)
    configured = copy.deepcopy(manifest)
    with session_factory() as session:
        for scenario in configured["demo_scenarios"].values():
            external_id = scenario["source_id"]
            if session.scalar(
                select(DataObject.id).where(DataObject.external_id == external_id)
            ):
                continue
            title = (
                "Iteration-complexity of an inexact proximal accelerated augmented "
                "Lagrangian method for solving linearly constrained smooth nonconvex "
                "composite optimization problems"
                if external_id == "2006.08048v1"
                else f"Source {external_id}"
            )
            _create_source(
                session,
                file_storage,
                actor,
                external_id=external_id,
                title=title,
            )
        confirmed = configured["duplicate_decisions"][0]
        _create_source(
            session,
            file_storage,
            actor,
            external_id=confirmed["arxiv_id"],
            title="Confirmed source",
            doi="10.1000/test",
        )
        alternative_config = configured["openalex"]["alternatives"][0]
        alternative = _create_source(
            session,
            file_storage,
            actor,
            external_id=confirmed["arxiv_id"] + "-temporary",
            title="Confirmed alternative",
            doi="10.1000/test",
        )
        alternative.source_type = SourceType.OPENALEX
        alternative.external_id = openalex_external_id(alternative_config)
        session.commit()

        result = prepare_demo_governance(
            session,
            file_storage,
            FakeSearchService(),
            actor=actor,
            manifest=configured,
        )
        repeated = prepare_demo_governance(
            session,
            file_storage,
            FakeSearchService(),
            actor=actor,
            manifest=configured,
        )

        confirmed_original, confirmed_alternative = demo_duplicate_pair(
            session, configured, decision="confirmed"
        )
        rejected_original, rejected_report = demo_duplicate_pair(
            session, configured, decision="rejected"
        )
        confirmed_link = session.scalar(
            select(DuplicateLink).where(
                DuplicateLink.status == DuplicateStatus.CONFIRMED,
                DuplicateLink.golden_record_id == confirmed_original.id,
            )
        )
        rejected_link = session.scalar(
            select(DuplicateLink).where(
                DuplicateLink.status == DuplicateStatus.REJECTED,
                DuplicateLink.object_id.in_([rejected_original.id, rejected_report.id]),
                DuplicateLink.candidate_id.in_(
                    [rejected_original.id, rejected_report.id]
                ),
            )
        )
        active_ids = session.scalars(
            select(DataObject.id).where(DataObject.status == ObjectStatus.ACTIVE)
        ).all()
        quality_rows = session.scalars(
            select(QualityResult).where(QualityResult.object_id.in_(active_ids))
        ).all()
        dark = lifecycle_page(session, tab="dark", page=1)
        archived = lifecycle_page(session, tab="archived", page=1)
        rationale_audits = session.scalar(
            select(func.count(AuditLog.id)).where(
                AuditLog.action == "demo.duplicate_rationale"
            )
        )
        object_count = session.scalar(select(func.count(DataObject.id)))

    assert result["demo_objects"] == 3
    assert repeated["demo_objects"] == 3
    assert object_count == 9
    assert confirmed_link is not None
    assert {confirmed_original.id, confirmed_alternative.id} == {
        confirmed_link.object_id,
        confirmed_link.candidate_id,
    }
    assert rejected_link is not None and rejected_link.golden_record_id is None
    assert rejected_report.derived_from_id == rejected_original.id
    assert dark.total == 1
    assert archived.total == 1
    assert len(quality_rows) >= len(active_ids) * 5 * 2
    assert any(
        row.status == QualityResultStatus.FAIL
        for row in quality_rows
        if str(row.rule_id) == "10000000-0000-0000-0000-000000000005"
        and row.object_id in {confirmed_original.id, confirmed_alternative.id}
    )
    assert rationale_audits == 2
