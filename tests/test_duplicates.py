import re
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus
from app.models.duplicate import DuplicateLink, DuplicateMatchType, DuplicateStatus
from app.models.quality import QualityResult
from app.models.user import User, UserRole
from app.services.catalog import normalize_doi
from app.services.duplicates import (
    DuplicateServiceError,
    canonical_pair,
    normalize_title,
    review_duplicate,
    scan_object_duplicates,
)
from app.services.storage import FileStorage
from tests.helpers import (
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)


def set_doi(
    factory: sessionmaker[Session], data_object: DataObject, value: str
) -> None:
    with factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            stored.doi = value
            stored.normalized_doi = normalize_doi(value)


def scan(
    factory: sessionmaker[Session], data_object: DataObject, actor: User
) -> list[DuplicateLink]:
    with factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            return scan_object_duplicates(
                session,
                data_object=stored,
                actor=actor,
                ip_address="127.0.0.1",
            )


def get_links(factory: sessionmaker[Session]) -> list[DuplicateLink]:
    with factory() as session:
        return list(session.scalars(select(DuplicateLink)).all())


@pytest.mark.parametrize(
    "value",
    [
        "10.1000/AbC",
        " https://doi.org/10.1000/AbC ",
        "http://doi.org/10.1000/AbC",
        "doi.org/10.1000/AbC",
        "DOI: 10.1000/AbC",
    ],
)
def test_common_doi_normalization(value: str) -> None:
    assert normalize_doi(value) == "10.1000/abc"


def test_title_normalization_handles_unicode_case_and_punctuation() -> None:
    assert (
        normalize_title("  Étude—Des   DONNÉES, v2! ") == "étude des données v2"
    )
    original = "Название, которое не меняется!"
    normalize_title(original)
    assert original == "Название, которое не меняется!"


def test_exact_sha256_creates_detected_candidate_without_changing_objects(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="Alpha source", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Zulu unrelated", content=b"same"
    )
    original_paths = {first.stored_path, second.stored_path}
    matches = scan(session_factory, second, owner)
    assert [(item.match_type, item.score, item.status) for item in matches] == [
        (DuplicateMatchType.SHA256, Decimal("1.0"), DuplicateStatus.DETECTED)
    ]
    with session_factory() as session:
        objects = list(session.scalars(select(DataObject)).all())
        assert {item.status for item in objects} == {ObjectStatus.ACTIVE}
        assert {item.stored_path for item in objects} == original_paths
        assert all(item.deleted_at is None for item in objects)


def test_exact_doi_after_normalization(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="First research object"
    )
    second = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Different metadata title",
        content=b"different DOI content",
    )
    set_doi(session_factory, first, "https://doi.org/10.5555/ABC")
    set_doi(session_factory, second, "doi:10.5555/abc")
    matches = scan(session_factory, second, owner)
    assert [item.match_type for item in matches] == [DuplicateMatchType.DOI]
    assert matches[0].score == Decimal("1.0")


def test_fuzzy_threshold_above_and_below(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Climate Data Analysis 2024",
        content=b"first",
    )
    similar = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Climate data analysis 2025",
        content=b"second",
    )
    matches = scan(session_factory, similar, owner)
    assert len(matches) == 1
    assert matches[0].match_type == DuplicateMatchType.FUZZY_TITLE
    assert Decimal("0.90") <= matches[0].score < Decimal("1.0")

    unrelated = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="Quantum entanglement experiments",
        content=b"third",
    )
    scan(session_factory, unrelated, owner)
    assert all(
        unrelated.id not in {link.object_id, link.candidate_id}
        for link in get_links(session_factory)
    )


def test_versions_of_same_group_are_never_candidates(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="Same work", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Same work", content=b"same"
    )
    set_doi(session_factory, first, "10.1000/versioned")
    set_doi(session_factory, second, "10.1000/versioned")
    with session_factory() as session:
        with session.begin():
            stored = session.get(DataObject, second.id)
            stored.version_group_id = first.version_group_id
            stored.is_current = False
    assert scan(session_factory, second, owner) == []
    assert get_links(session_factory) == []


def test_self_match_is_rejected() -> None:
    object_id = uuid.uuid4()
    with pytest.raises(DuplicateServiceError):
        canonical_pair(object_id, object_id)


def test_rescan_is_idempotent_and_pair_can_have_all_match_types(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="Same, Title!", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="same title", content=b"same"
    )
    set_doi(session_factory, first, "10.1000/all")
    set_doi(session_factory, second, "https://doi.org/10.1000/ALL")
    first_matches = scan(session_factory, second, owner)
    second_matches = scan(session_factory, second, owner)
    assert {item.match_type for item in first_matches} == set(DuplicateMatchType)
    assert len(second_matches) == 3
    assert len(get_links(session_factory)) == 3


def test_rejected_pair_is_not_reset_or_proposed_again(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="Same work", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Different work", content=b"same"
    )
    link = scan(session_factory, second, owner)[0]
    with session_factory() as session:
        with session.begin():
            stored_link = session.get(DuplicateLink, link.id)
            review_duplicate(
                session,
                link=stored_link,
                actor=steward,
                decision=DuplicateStatus.REJECTED,
                golden_record_id=first.id,
                ip_address="127.0.0.1",
            )
            reviewed_at = stored_link.reviewed_at
        scan_object_duplicates(
            session,
            data_object=session.get(DataObject, second.id),
            actor=steward,
            ip_address="127.0.0.1",
        )
        session.commit()
        stored_link = session.get(DuplicateLink, link.id)
        assert stored_link.status == DuplicateStatus.REJECTED
        assert stored_link.reviewed_at == reviewed_at
        assert stored_link.golden_record_id is None
        assert session.scalar(select(func.count(DuplicateLink.id))) == 1


def test_confirmation_preserves_golden_and_objects_during_rescan(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    first = create_catalog_object(
        session_factory, file_storage, owner, title="First title", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Second title", content=b"same"
    )
    link = scan(session_factory, second, owner)[0]
    with session_factory() as session:
        with session.begin():
            stored_link = session.get(DuplicateLink, link.id)
            review_duplicate(
                session,
                link=stored_link,
                actor=steward,
                decision=DuplicateStatus.CONFIRMED,
                golden_record_id=first.id,
                ip_address="127.0.0.1",
            )
        scan(session_factory, second, steward)
        session.expire_all()
        stored_link = session.get(DuplicateLink, link.id)
        assert stored_link.status == DuplicateStatus.CONFIRMED
        assert stored_link.golden_record_id == first.id
        assert stored_link.reviewed_by == steward.id
        assert all(
            item.status == ObjectStatus.ACTIVE
            for item in session.scalars(select(DataObject)).all()
        )


def test_golden_record_must_belong_to_pair(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    create_catalog_object(
        session_factory, file_storage, owner, title="First title", content=b"same"
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Second title", content=b"same"
    )
    link = scan(session_factory, second, owner)[0]
    with session_factory() as session:
        stored_link = session.get(DuplicateLink, link.id)
        with pytest.raises(DuplicateServiceError):
            review_duplicate(
                session,
                link=stored_link,
                actor=steward,
                decision=DuplicateStatus.CONFIRMED,
                golden_record_id=uuid.uuid4(),
                ip_address="127.0.0.1",
            )
        session.rollback()


def test_duplicate_queue_rbac_csrf_audit_golden_and_xss(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    steward = create_user(session_factory, username="steward", role=UserRole.STEWARD)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    first = create_catalog_object(
        session_factory,
        file_storage,
        owner,
        title="<script>alert('x')</script>",
        content=b"same",
    )
    second = create_catalog_object(
        session_factory, file_storage, owner, title="Ordinary title", content=b"same"
    )
    link = scan(session_factory, second, owner)[0]

    assert login(client, "owner").status_code == 303
    response = client.post(
        f"/duplicates/{link.id}/decision",
        data={
            "csrf_token": get_csrf_token(client, "/duplicates"),
            "decision": "confirmed",
            "golden_record_id": str(first.id),
        },
    )
    assert response.status_code == 403

    client.cookies.clear()
    assert login(client, "auditor").status_code == 303
    response = client.get("/duplicates")
    assert response.status_code == 200
    assert "Подтвердить и выбрать golden record" not in response.text
    assert "Найти дубликаты" not in response.text
    response = client.post(
        f"/duplicates/{link.id}/decision",
        data={
            "csrf_token": get_csrf_token(client, "/duplicates"),
            "decision": "rejected",
        },
    )
    assert response.status_code == 403

    client.cookies.clear()
    assert login(client, "steward").status_code == 303
    response = client.get("/duplicates")
    assert response.status_code == 200
    assert "<script>alert('x')</script>" not in response.text
    assert "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt;" in response.text
    csrf_token = get_csrf_token(client, "/duplicates")
    response = client.post(
        f"/duplicates/{link.id}/decision",
        data={"csrf_token": csrf_token, "decision": "confirmed"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory() as session:
        assert session.get(DuplicateLink, link.id).status == DuplicateStatus.DETECTED
    response = client.post(
        f"/duplicates/{link.id}/decision",
        data={
            "csrf_token": csrf_token,
            "decision": "confirmed",
            "golden_record_id": str(first.id),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory() as session:
        stored_link = session.get(DuplicateLink, link.id)
        assert stored_link.status == DuplicateStatus.CONFIRMED
        assert stored_link.golden_record_id == first.id
        assert stored_link.reviewed_by == steward.id
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "duplicate.confirmed",
                AuditLog.entity_id == str(link.id),
            )
        )
        assert audit is not None
        assert audit.user_id == steward.id

    response = client.post(
        "/duplicates/scan", data={}, follow_redirects=False
    )
    assert response.status_code == 403


def test_scanner_failure_does_not_rollback_created_object(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)

    def fail_scan(*args, **kwargs):
        raise RuntimeError("scanner failed")

    monkeypatch.setattr("app.services.duplicates.scan_object_duplicates", fail_scan)
    assert login(client, "owner").status_code == 303
    page = client.get("/objects/new")
    csrf_token = get_csrf_token(client, "/objects/new")
    submission_token = re.search(
        r'name="submission_token" value="([^"]+)"', page.text
    ).group(1)
    references = catalog_references(session_factory)
    response = client.post(
        "/objects/new",
        data={
            "csrf_token": csrf_token,
            "submission_token": submission_token,
            "title": "Сохранённый несмотря на сбой",
            "description": "Описание",
            "object_type": "report",
            **references,
            "owner_id": str(owner.id),
            "doi": "",
            "source_url": "",
            "publication_date": "2025-01-15",
            "language": "ru",
            "authors": "Иванов",
            "tags": "тест",
        },
        files={"file": ("test.txt", b"scientific content", "text/plain")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with session_factory() as session:
        stored = session.scalar(
            select(DataObject).where(
                DataObject.title == "Сохранённый несмотря на сбой"
            )
        )
        assert stored is not None
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == stored.id
            )
        ) == 5
