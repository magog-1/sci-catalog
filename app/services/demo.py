import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models.category import Category
from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.duplicate import DuplicateLink, DuplicateMatchType, DuplicateStatus
from app.models.user import User
from app.services.audit import record_audit
from app.services.catalog import change_object_status
from app.services.duplicates import (
    canonical_pair,
    review_duplicate,
    run_duplicate_scan,
)
from app.services.governance import run_automatic_governance_analysis
from app.services.lifecycle import update_retention
from app.services.quality import run_quality_batch
from app.services.search import SearchService, sync_objects_after_commit
from app.services.storage import FileStorage
from app.services.versions import create_derived_object, metadata_from_object


class DemoPreparationError(ValueError):
    pass


def arxiv_object(session: Session, external_id: str) -> DataObject:
    data_object = session.scalar(
        select(DataObject).where(
            DataObject.source_type == SourceType.ARXIV,
            DataObject.external_id == external_id,
        )
    )
    if data_object is None:
        raise DemoPreparationError(f"Объект {external_id} ещё не импортирован.")
    return data_object


def openalex_external_id(alternative: dict[str, Any]) -> str:
    location_key = alternative["location_id"] or alternative["pdf_url"]
    digest = hashlib.sha256(location_key.encode("utf-8")).hexdigest()[:20]
    return f"{alternative['work_id']}:{digest}"


def demo_object(session: Session, demo_key: str) -> DataObject | None:
    return session.scalar(
        select(DataObject).where(
            DataObject.source_metadata["demo_key"].astext == demo_key
        )
    )


def _report_metadata(
    session: Session, source: DataObject, *, title: str, description: str
) -> dict[str, Any]:
    category = session.scalar(
        select(Category).where(Category.name == "Отчёт", Category.is_active.is_(True))
    )
    if category is None:
        raise DemoPreparationError("Категория «Отчёт» не найдена.")
    metadata: dict[str, Any] = metadata_from_object(source)
    metadata.update(
        {
            "title": title,
            "description": description,
            "object_type": "report",
            "category_id": str(category.id),
            "doi": "",
            "authors": [],
            "tags": ["демонстрация", source.external_id or str(source.id)],
        }
    )
    return metadata


def _create_report(
    session: Session,
    storage: FileStorage,
    search: SearchService,
    *,
    actor: User,
    source: DataObject,
    demo_key: str,
    title: str,
) -> DataObject:
    existing = demo_object(session, demo_key)
    if existing is not None:
        return existing
    description = (
        "Специально подготовленный демонстрационный производный отчёт. "
        f"Источник: arXiv {source.external_id}. Это не отдельная публикация."
    )
    content = (
        "SciCatalog: демонстрационный производный отчёт.\n"
        f"Источник: https://arxiv.org/abs/{source.external_id}\n"
        f"Название источника: {source.title}\n"
        "Файл содержит только эту служебную текстовую справку.\n"
    ).encode()
    session.commit()
    with session.begin():
        report = create_derived_object(
            session,
            storage,
            source_object=source,
            actor=actor,
            content=content,
            filename=f"{demo_key}.txt",
            ip_address=None,
            **_report_metadata(session, source, title=title, description=description),
        )
        report.source_metadata = {
            "demo_scenario": True,
            "demo_key": demo_key,
            "source_arxiv_id": source.external_id,
        }
        record_audit(
            session,
            user_id=actor.id,
            action="demo.scenario_prepared",
            entity_type="data_object",
            entity_id=str(report.id),
            details={"demo_key": demo_key, "source_arxiv_id": source.external_id},
            ip_address=None,
        )
    run_automatic_governance_analysis(
        session, object_id=report.id, actor=actor, ip_address=None
    )
    sync_objects_after_commit(session, search, [report.id])
    return report


def _find_link(
    session: Session,
    *,
    first_id: uuid.UUID,
    second_id: uuid.UUID,
    match_type: DuplicateMatchType,
) -> DuplicateLink:
    object_id, candidate_id = canonical_pair(first_id, second_id)
    link = session.scalar(
        select(DuplicateLink).where(
            DuplicateLink.object_id == object_id,
            DuplicateLink.candidate_id == candidate_id,
            DuplicateLink.match_type == match_type,
        )
    )
    if link is None:
        raise DemoPreparationError(
            f"Ожидаемый кандидат {match_type.value} не обнаружен; решение не применено."
        )
    return link


def _apply_decision(
    session: Session,
    *,
    link: DuplicateLink,
    actor: User,
    decision: DuplicateStatus,
    golden_record_id: uuid.UUID | None,
    rationale: str,
) -> None:
    expected_golden = (
        golden_record_id if decision == DuplicateStatus.CONFIRMED else None
    )
    if link.status == decision and link.golden_record_id == expected_golden:
        return
    if link.status != DuplicateStatus.DETECTED:
        raise DemoPreparationError(
            "Сохранённое решение по дубликату отличается от manifest."
        )
    session.commit()
    with session.begin():
        review_duplicate(
            session,
            link=link,
            actor=actor,
            decision=decision,
            golden_record_id=golden_record_id,
            ip_address=None,
        )
        record_audit(
            session,
            user_id=actor.id,
            action="demo.duplicate_rationale",
            entity_type="duplicate_link",
            entity_id=str(link.id),
            details={"rationale": rationale},
            ip_address=None,
        )


def prepare_demo_governance(
    session: Session,
    storage: FileStorage,
    search: SearchService,
    *,
    actor: User,
    manifest: dict[str, Any],
) -> dict[str, int]:
    scenarios = manifest["demo_scenarios"]
    fuzzy = scenarios["fuzzy_rejected_report"]
    fuzzy_source = arxiv_object(session, fuzzy["source_id"])
    _create_report(
        session,
        storage,
        search,
        actor=actor,
        source=fuzzy_source,
        demo_key=fuzzy["demo_key"],
        title=f"{fuzzy_source.title} — отчёт",
    )

    dark = scenarios["dark_retention_report"]
    dark_report = _create_report(
        session,
        storage,
        search,
        actor=actor,
        source=arxiv_object(session, dark["source_id"]),
        demo_key=dark["demo_key"],
        title="Демонстрационный отчёт с истёкшим retention",
    )
    if dark_report.created_at > datetime.now(UTC) - timedelta(days=180):
        session.commit()
        with session.begin():
            dark_report.created_at = datetime.now(UTC) - timedelta(
                days=int(dark["age_days"])
            )
            retention_until = datetime.now(UTC).date() - timedelta(days=1)
            update_retention(
                session,
                data_object=dark_report,
                actor=actor,
                retention_until=retention_until.isoformat(),
                ip_address=None,
            )
            record_audit(
                session,
                user_id=actor.id,
                action="demo.dark_age_simulated",
                entity_type="data_object",
                entity_id=str(dark_report.id),
                details={"age_days": int(dark["age_days"]), "simulated": True},
                ip_address=None,
            )
        sync_objects_after_commit(session, search, [dark_report.id])

    archived = scenarios["archived_report"]
    archived_report = _create_report(
        session,
        storage,
        search,
        actor=actor,
        source=arxiv_object(session, archived["source_id"]),
        demo_key=archived["demo_key"],
        title="Демонстрационный архивный производный отчёт",
    )
    if archived_report.status == ObjectStatus.ACTIVE:
        session.commit()
        with session.begin():
            change_object_status(
                session,
                data_object=archived_report,
                actor=actor,
                new_status=ObjectStatus.ARCHIVED,
                ip_address=None,
            )
        sync_objects_after_commit(session, search, [archived_report.id])

    scan = run_duplicate_scan(session, actor=actor, ip_address=None)
    if scan.failed:
        raise DemoPreparationError("Не все объекты прошли анализ дубликатов.")
    for decision in manifest["duplicate_decisions"]:
        original = arxiv_object(session, decision["arxiv_id"])
        if decision["decision"] == "confirmed":
            alternative = next(
                item
                for item in manifest["openalex"]["alternatives"]
                if item["arxiv_id"] == decision["openalex_arxiv_id"]
            )
            other = session.scalar(
                select(DataObject).where(
                    DataObject.source_type == SourceType.OPENALEX,
                    DataObject.external_id == openalex_external_id(alternative),
                )
            )
            if other is None:
                raise DemoPreparationError(
                    "Выбранная OpenAlex-альтернатива отсутствует."
                )
            link = _find_link(
                session,
                first_id=original.id,
                second_id=other.id,
                match_type=DuplicateMatchType.DOI,
            )
            _apply_decision(
                session,
                link=link,
                actor=actor,
                decision=DuplicateStatus.CONFIRMED,
                golden_record_id=original.id,
                rationale=decision["rationale"],
            )
        else:
            report = demo_object(session, decision["demo_key"])
            if report is None:
                raise DemoPreparationError("Демонстрационный fuzzy-отчёт отсутствует.")
            link = _find_link(
                session,
                first_id=original.id,
                second_id=report.id,
                match_type=DuplicateMatchType.FUZZY_TITLE,
            )
            _apply_decision(
                session,
                link=link,
                actor=actor,
                decision=DuplicateStatus.REJECTED,
                golden_record_id=None,
                rationale=decision["rationale"],
            )
    quality = run_quality_batch(session, actor=actor, ip_address=None)
    if quality.failed:
        raise DemoPreparationError("Не все активные объекты прошли проверки качества.")
    return {
        "demo_objects": len(scenarios) - 1,
        "duplicate_candidates": scan.candidates,
        "quality_checked": quality.checked,
    }


def create_incremental_demo_report(
    session: Session,
    storage: FileStorage,
    search: SearchService,
    *,
    actor: User,
    manifest: dict[str, Any],
) -> tuple[DataObject, bool]:
    scenario = manifest["demo_scenarios"]["incremental_report"]
    existing = demo_object(session, scenario["demo_key"])
    if existing is not None:
        return existing, False
    source = arxiv_object(session, scenario["source_id"])
    report = _create_report(
        session,
        storage,
        search,
        actor=actor,
        source=source,
        demo_key=scenario["demo_key"],
        title="Демонстрационный объект для incremental backup",
    )
    return report, True


def demo_duplicate_pair(
    session: Session, manifest: dict[str, Any], *, decision: str
) -> tuple[DataObject, DataObject]:
    configured = next(
        item for item in manifest["duplicate_decisions"] if item["decision"] == decision
    )
    original = arxiv_object(session, configured["arxiv_id"])
    if decision == "confirmed":
        alternative = next(
            item
            for item in manifest["openalex"]["alternatives"]
            if item["arxiv_id"] == configured["openalex_arxiv_id"]
        )
        other = session.scalar(
            select(DataObject).where(
                DataObject.source_type == SourceType.OPENALEX,
                DataObject.external_id == openalex_external_id(alternative),
            )
        )
    else:
        other = demo_object(session, configured["demo_key"])
    if other is None:
        raise DemoPreparationError("Вторая запись выбранной пары отсутствует.")
    return original, other


def demo_duplicate_links(
    session: Session, object_ids: list[uuid.UUID]
) -> list[DuplicateLink]:
    return list(
        session.scalars(
            select(DuplicateLink).where(
                or_(
                    DuplicateLink.object_id.in_(object_ids),
                    DuplicateLink.candidate_id.in_(object_ids),
                )
            )
        ).all()
    )
