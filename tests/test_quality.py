import uuid
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.audit_log import AuditLog
from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.quality import (
    QualityResult,
    QualityResultStatus,
    QualityRule,
    QualityRuleType,
)
from app.models.user import User, UserRole
from app.services.catalog import create_object
from app.services.quality import (
    RULE_HANDLERS,
    latest_quality_results_cte,
    run_object_quality_checks,
    run_quality_batch,
)
from app.services.storage import FileStorage
from tests.helpers import (
    catalog_references,
    create_user,
    get_csrf_token,
    login,
)


def make_object(
    factory: sessionmaker[Session],
    storage: FileStorage,
    owner: User,
    *,
    title: str = "Качественный объект",
    doi: str = "",
    publication_date: str = "2025-01-15",
    version_group_id: uuid.UUID | None = None,
) -> DataObject:
    references = catalog_references(factory)
    with factory() as session:
        with session.begin():
            return create_object(
                session,
                storage,
                actor=owner,
                content=f"content-{uuid.uuid4()}".encode(),
                filename="test.txt",
                ip_address="127.0.0.1",
                title=title,
                description="Описание",
                object_type="report",
                **references,
                owner_id=str(owner.id),
                doi=doi,
                source_url="",
                publication_date=publication_date,
                language="ru",
                authors="Иванов И. И.",
                tags="тест",
                version_group_id=version_group_id,
                is_current=version_group_id is None,
            )


def test_fixed_handlers_return_binary_pass_and_fail(
    client: TestClient, session_factory: sessionmaker[Session]
) -> None:
    valid = DataObject(
        id=uuid.uuid4(),
        title="Название",
        object_type="report",
        owner_id=uuid.uuid4(),
        department_id=uuid.uuid4(),
        category_id=uuid.uuid4(),
        source_type=SourceType.UPLOAD,
        publication_date=date.today(),
        size_bytes=10,
        sha256="a" * 64,
        version_group_id=uuid.uuid4(),
        status=ObjectStatus.ACTIVE,
    )
    rule = QualityRule(
        id=uuid.uuid4(), code="test", name="Тест", description="Тест", config={}
    )
    with session_factory() as session:
        for rule_type in (
            QualityRuleType.REQUIRED_METADATA,
            QualityRuleType.PUBLICATION_DATE,
            QualityRuleType.SIZE_BYTES,
            QualityRuleType.SHA256,
        ):
            rule.rule_type = rule_type
            handler = RULE_HANDLERS[rule_type]
            assert handler(session, valid, rule)[0] == QualityResultStatus.PASS

        valid.title = ""
        rule.rule_type = QualityRuleType.REQUIRED_METADATA
        status, details = RULE_HANDLERS[rule.rule_type](session, valid, rule)
        assert status == QualityResultStatus.FAIL
        assert "название" in details

        valid.publication_date = date.today() + timedelta(days=1)
        rule.rule_type = QualityRuleType.PUBLICATION_DATE
        status, details = RULE_HANDLERS[rule.rule_type](session, valid, rule)
        assert status == QualityResultStatus.FAIL
        assert "будущем" in details

        for size in (None, 0, -1):
            valid.size_bytes = size
            rule.rule_type = QualityRuleType.SIZE_BYTES
            assert (
                RULE_HANDLERS[rule.rule_type](session, valid, rule)[0]
                == QualityResultStatus.FAIL
            )

        for digest in (None, "", "xyz", "g" * 64, "a" * 63):
            valid.sha256 = digest
            rule.rule_type = QualityRuleType.SHA256
            assert (
                RULE_HANDLERS[rule.rule_type](session, valid, rule)[0]
                == QualityResultStatus.FAIL
            )


def test_doi_rule_allows_versions_and_rejects_independent_conflict(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    first = make_object(
        session_factory,
        file_storage,
        owner,
        title="Первая версия",
        doi="https://doi.org/10.1000/Test",
    )
    second = make_object(
        session_factory,
        file_storage,
        owner,
        title="Вторая версия",
        doi="doi:10.1000/test",
        version_group_id=first.version_group_id,
    )
    third = make_object(
        session_factory,
        file_storage,
        owner,
        title="Независимый объект",
        doi="DOI: 10.1000/TEST",
    )
    with session_factory() as session:
        rules = {
            rule.rule_type: rule
            for rule in session.scalars(select(QualityRule)).all()
        }
        rule = rules[QualityRuleType.DOI_CONFLICT]
        handler = RULE_HANDLERS[QualityRuleType.DOI_CONFLICT]
        assert handler(session, first, rule)[0] == QualityResultStatus.FAIL
        assert handler(session, second, rule)[0] == QualityResultStatus.FAIL
        assert handler(session, third, rule)[0] == QualityResultStatus.FAIL
        stored_third = session.get(DataObject, third.id)
        stored_third.normalized_doi = "10.1000/other"
        session.flush()
        assert handler(session, first, rule)[0] == QualityResultStatus.PASS
        assert handler(session, second, rule)[0] == QualityResultStatus.PASS


def test_repeated_checks_preserve_history_and_select_latest(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = make_object(session_factory, file_storage, owner)
    with session_factory() as session:
        with session.begin():
            stored = session.get(DataObject, data_object.id)
            run_object_quality_checks(
                session,
                data_object=stored,
                actor=owner,
                ip_address="127.0.0.1",
            )
        assert all(
            result.status == QualityResultStatus.PASS
            for result in session.scalars(
                select(QualityResult).where(QualityResult.object_id == data_object.id)
            )
        )
        stored = session.get(DataObject, data_object.id)
        stored.publication_date = date.today() + timedelta(days=1)
        run_object_quality_checks(
            session,
            data_object=stored,
            actor=owner,
            ip_address="127.0.0.1",
        )
        session.commit()
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == data_object.id
            )
        ) == 10
        latest = latest_quality_results_cte()
        latest_rows = session.scalars(
            select(QualityResult)
            .join(latest, QualityResult.id == latest.c.id)
            .where(QualityResult.object_id == data_object.id)
        ).all()
        assert len(latest_rows) == 5
        assert sum(
            result.status == QualityResultStatus.FAIL for result in latest_rows
        ) == 1


def test_batch_error_does_not_interrupt_other_objects(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    make_object(session_factory, file_storage, owner, title="Сломанный объект")
    healthy = make_object(session_factory, file_storage, owner, title="Обычный объект")
    original = RULE_HANDLERS[QualityRuleType.SHA256]

    def failing_handler(session, data_object, rule):
        if data_object.title == "Сломанный объект":
            raise RuntimeError("test failure")
        return original(session, data_object, rule)

    monkeypatch.setitem(RULE_HANDLERS, QualityRuleType.SHA256, failing_handler)
    with session_factory() as session:
        result = run_quality_batch(
            session, actor=owner, ip_address="127.0.0.1", batch_size=1
        )
        assert result.checked == 1
        assert result.failed == 1
        assert session.scalar(
            select(func.count(QualityResult.id)).where(
                QualityResult.object_id == healthy.id
            )
        ) == 5


def test_quality_rbac_csrf_audit_and_auditor_read_only(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    other = create_user(session_factory, username="other", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    own = make_object(session_factory, file_storage, owner, title="Свой объект")
    foreign = make_object(session_factory, file_storage, other, title="Чужой объект")

    assert login(client, "owner").status_code == 303
    csrf_token = get_csrf_token(client, "/quality")
    response = client.post(
        f"/quality/objects/{foreign.id}/check",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 403
    response = client.post(
        f"/quality/objects/{own.id}/check",
        data={"csrf_token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    response = client.post(
        f"/quality/objects/{own.id}/check", data={}, follow_redirects=False
    )
    assert response.status_code == 403

    with session_factory() as session:
        audit = session.scalar(
            select(AuditLog).where(
                AuditLog.action == "quality.checked",
                AuditLog.entity_id == str(own.id),
            )
        )
        assert audit is not None
        assert audit.user_id == owner.id

    client.cookies.clear()
    assert login(client, "auditor").status_code == 303
    response = client.get("/quality")
    assert response.status_code == 200
    assert "Проверить активные объекты" not in response.text
    response = client.post(
        "/quality/run",
        data={"csrf_token": get_csrf_token(client, "/quality")},
        follow_redirects=False,
    )
    assert response.status_code == 403
