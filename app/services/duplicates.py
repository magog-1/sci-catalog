import unicodedata
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from rapidfuzz.distance import Levenshtein
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from app.models.data_object import DataObject, ObjectStatus
from app.models.duplicate import DuplicateLink, DuplicateMatchType, DuplicateStatus
from app.models.user import User, UserRole
from app.services.audit import record_audit
from app.services.metric_settings import get_fuzzy_title_threshold

DUPLICATE_PAGE_SIZE = 25
FUZZY_TITLE_THRESHOLD = 0.90


class DuplicateServiceError(ValueError):
    status_code = 400


class DuplicatePermissionError(DuplicateServiceError):
    status_code = 403


class DuplicateStateError(DuplicateServiceError):
    status_code = 409


@dataclass(frozen=True)
class DuplicateScanResult:
    scanned: int
    failed: int
    candidates: int


def normalize_title(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).lower()
    without_punctuation = "".join(
        " " if unicodedata.category(character).startswith("P") else character
        for character in normalized
    )
    return " ".join(without_punctuation.split())


def canonical_pair(
    first_id: uuid.UUID, second_id: uuid.UUID
) -> tuple[uuid.UUID, uuid.UUID]:
    if first_id == second_id:
        raise DuplicateServiceError("Объект не может быть дубликатом самого себя.")
    return tuple(sorted((first_id, second_id), key=str))


def ensure_can_review_duplicates(actor: User) -> None:
    if actor.role not in {UserRole.STEWARD, UserRole.ADMIN}:
        raise DuplicatePermissionError(
            "Подтверждать и отклонять дубликаты могут только steward и admin."
        )


def save_candidate(
    session: Session,
    *,
    first: DataObject,
    second: DataObject,
    match_type: DuplicateMatchType,
    score: Decimal,
    existing_links: dict[
        tuple[uuid.UUID, uuid.UUID, DuplicateMatchType], DuplicateLink
    ],
) -> DuplicateLink | None:
    if first.version_group_id == second.version_group_id:
        return None
    object_id, candidate_id = canonical_pair(first.id, second.id)
    key = (object_id, candidate_id, match_type)
    existing = existing_links.get(key)
    if existing is not None:
        if existing.status == DuplicateStatus.DETECTED:
            existing.score = score
        return existing
    link = DuplicateLink(
        id=uuid.uuid4(),
        object_id=object_id,
        candidate_id=candidate_id,
        match_type=match_type,
        score=score,
        status=DuplicateStatus.DETECTED,
    )
    session.add(link)
    existing_links[key] = link
    return link


def scan_object_duplicates(
    session: Session,
    *,
    data_object: DataObject,
    actor: User,
    ip_address: str | None,
) -> list[DuplicateLink]:
    if data_object.status != ObjectStatus.ACTIVE:
        return []
    active_objects = list(
        session.scalars(
            select(DataObject).where(
                DataObject.status == ObjectStatus.ACTIVE,
                DataObject.id != data_object.id,
                DataObject.version_group_id != data_object.version_group_id,
            )
        ).all()
    )
    existing = {
        (link.object_id, link.candidate_id, link.match_type): link
        for link in session.scalars(
            select(DuplicateLink).where(
                or_(
                    DuplicateLink.object_id == data_object.id,
                    DuplicateLink.candidate_id == data_object.id,
                )
            )
        ).all()
    }
    source_title = normalize_title(data_object.title)
    fuzzy_title_threshold = get_fuzzy_title_threshold(session)
    matches: list[DuplicateLink] = []
    for candidate in active_objects:
        if data_object.sha256 and data_object.sha256 == candidate.sha256:
            link = save_candidate(
                session,
                first=data_object,
                second=candidate,
                match_type=DuplicateMatchType.SHA256,
                score=Decimal("1.0"),
                existing_links=existing,
            )
            if link is not None:
                matches.append(link)
        if (
            data_object.normalized_doi
            and data_object.normalized_doi == candidate.normalized_doi
        ):
            link = save_candidate(
                session,
                first=data_object,
                second=candidate,
                match_type=DuplicateMatchType.DOI,
                score=Decimal("1.0"),
                existing_links=existing,
            )
            if link is not None:
                matches.append(link)
        candidate_title = normalize_title(candidate.title)
        if source_title and candidate_title:
            score = Levenshtein.normalized_similarity(source_title, candidate_title)
            if score >= fuzzy_title_threshold:
                link = save_candidate(
                    session,
                    first=data_object,
                    second=candidate,
                    match_type=DuplicateMatchType.FUZZY_TITLE,
                    score=Decimal(str(round(score, 4))),
                    existing_links=existing,
                )
                if link is not None:
                    matches.append(link)
    session.flush()
    record_audit(
        session,
        user_id=actor.id,
        action="duplicates.scanned",
        entity_type="data_object",
        entity_id=str(data_object.id),
        details={
            "candidates": len(matches),
            "match_types": sorted({link.match_type.value for link in matches}),
        },
        ip_address=ip_address,
    )
    return matches


def run_duplicate_scan(
    session: Session,
    *,
    actor: User,
    ip_address: str | None,
) -> DuplicateScanResult:
    ensure_can_review_duplicates(actor)
    object_ids = list(
        session.scalars(
            select(DataObject.id)
            .where(DataObject.status == ObjectStatus.ACTIVE)
            .order_by(DataObject.id)
        ).all()
    )
    record_audit(
        session,
        user_id=actor.id,
        action="duplicates.batch_started",
        entity_type="duplicate_scan",
        details={"selected_objects": len(object_ids)},
        ip_address=ip_address,
    )
    session.commit()
    scanned = 0
    failed = 0
    candidates = 0
    for object_id in object_ids:
        try:
            data_object = session.get(DataObject, object_id)
            if data_object is None or data_object.status != ObjectStatus.ACTIVE:
                continue
            matches = scan_object_duplicates(
                session,
                data_object=data_object,
                actor=actor,
                ip_address=ip_address,
            )
            session.commit()
            scanned += 1
            candidates += len(matches)
        except Exception:
            session.rollback()
            failed += 1
    return DuplicateScanResult(scanned=scanned, failed=failed, candidates=candidates)


def run_automatic_duplicate_scan(
    session: Session,
    *,
    object_id: uuid.UUID,
    actor: User,
    ip_address: str | None,
) -> bool:
    try:
        data_object = session.get(DataObject, object_id)
        if data_object is None:
            return False
        scan_object_duplicates(
            session,
            data_object=data_object,
            actor=actor,
            ip_address=ip_address,
        )
        session.commit()
        return True
    except Exception:
        session.rollback()
        return False


def review_duplicate(
    session: Session,
    *,
    link: DuplicateLink,
    actor: User,
    decision: DuplicateStatus,
    golden_record_id: uuid.UUID | None,
    ip_address: str | None,
) -> None:
    ensure_can_review_duplicates(actor)
    if link.status != DuplicateStatus.DETECTED:
        raise DuplicateStateError("Решение по этой паре уже принято.")
    if decision not in {DuplicateStatus.CONFIRMED, DuplicateStatus.REJECTED}:
        raise DuplicateServiceError("Выберите подтверждение или отклонение пары.")
    if decision == DuplicateStatus.CONFIRMED and golden_record_id not in {
        link.object_id,
        link.candidate_id,
    }:
        raise DuplicateServiceError(
            "Golden record должен быть одним из двух объектов пары."
        )
    link.status = decision
    link.golden_record_id = (
        golden_record_id if decision == DuplicateStatus.CONFIRMED else None
    )
    link.reviewed_by = actor.id
    link.reviewed_at = datetime.now(UTC)
    record_audit(
        session,
        user_id=actor.id,
        action=f"duplicate.{decision.value}",
        entity_type="duplicate_link",
        entity_id=str(link.id),
        details={
            "object_id": str(link.object_id),
            "candidate_id": str(link.candidate_id),
            "match_type": link.match_type.value,
            "golden_record_id": (
                str(golden_record_id)
                if decision == DuplicateStatus.CONFIRMED
                else None
            ),
        },
        ip_address=ip_address,
    )


def get_duplicate_link(session: Session, link_id: uuid.UUID) -> DuplicateLink | None:
    return session.scalar(
        select(DuplicateLink)
        .options(
            joinedload(DuplicateLink.data_object),
            joinedload(DuplicateLink.candidate),
            joinedload(DuplicateLink.reviewer),
        )
        .where(DuplicateLink.id == link_id)
    )


def list_duplicate_links(
    session: Session,
    *,
    status: DuplicateStatus,
    match_type: DuplicateMatchType | None,
    page: int,
) -> tuple[list[DuplicateLink], int]:
    filters = [DuplicateLink.status == status]
    if match_type is not None:
        filters.append(DuplicateLink.match_type == match_type)
    total = session.scalar(select(func.count(DuplicateLink.id)).where(*filters)) or 0
    links = session.scalars(
        select(DuplicateLink)
        .options(
            joinedload(DuplicateLink.data_object),
            joinedload(DuplicateLink.candidate),
            joinedload(DuplicateLink.reviewer),
        )
        .where(*filters)
        .order_by(DuplicateLink.created_at.desc(), DuplicateLink.id)
        .offset((page - 1) * DUPLICATE_PAGE_SIZE)
        .limit(DUPLICATE_PAGE_SIZE)
    ).all()
    return list(links), total


def list_object_duplicate_links(
    session: Session, data_object: DataObject
) -> list[DuplicateLink]:
    return list(
        session.scalars(
            select(DuplicateLink)
            .options(
                joinedload(DuplicateLink.data_object),
                joinedload(DuplicateLink.candidate),
                joinedload(DuplicateLink.reviewer),
            )
            .where(
                or_(
                    DuplicateLink.object_id == data_object.id,
                    DuplicateLink.candidate_id == data_object.id,
                )
            )
            .order_by(DuplicateLink.created_at.desc(), DuplicateLink.id)
            .limit(50)
        ).all()
    )
