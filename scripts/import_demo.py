import argparse
import math
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.database import get_session_factory
from app.models.data_object import DataObject, ObjectStatus, SourceType
from app.models.department import Department
from app.models.duplicate import DuplicateLink, DuplicateStatus
from app.models.import_job import ImportJob
from app.models.metric import MetricScopeType
from app.models.user import User, UserRole
from app.services.demo import (
    DemoPreparationError,
    arxiv_object,
    create_incremental_demo_report,
    openalex_external_id,
    prepare_demo_governance,
)
from app.services.imports.arxiv_service import run_arxiv_import
from app.services.imports.client import ExternalHttpClient
from app.services.imports.demo_manifest import (
    DemoManifestError,
    load_demo_manifest,
    manifest_previous_version_ids,
    manifest_primary_ids,
)
from app.services.imports.openalex import find_openalex_work
from app.services.imports.openalex_service import run_openalex_enrichment
from app.services.metrics import (
    create_metric_snapshots,
    get_latest_snapshot,
)
from app.services.quality import quality_summary
from app.services.recommendations import build_recommendations
from app.services.search import get_search_service
from app.services.search.admin import reindex_with_audit
from app.services.storage import get_file_storage
from scripts.seed_catalog import seed_catalog

DEFAULT_MANIFEST = Path("demo/catalog_manifest.json")


@dataclass
class StageTotals:
    total: int = 0
    success: int = 0
    skipped: int = 0
    errors: int = 0
    jobs: int = 0

    def add(self, job: ImportJob) -> None:
        self.total += job.total_count
        self.success += job.success_count
        self.skipped += job.skipped_count
        self.errors += job.error_count
        self.jobs += 1

    def print(self, label: str) -> None:
        print(
            f"{label}: заданий={self.jobs}, записей={self.total}, "
            f"успешно={self.success}, пропущено={self.skipped}, ошибок={self.errors}."
        )


def _run_arxiv_batch(
    session: Session,
    storage: Any,
    http_client: ExternalHttpClient,
    search: Any,
    *,
    actor: User,
    external_ids: list[str],
    metadata_only_ids: set[str],
    totals: StageTotals,
    label: str,
) -> None:
    for index, external_id in enumerate(external_ids, start=1):
        job = run_arxiv_import(
            session,
            storage,
            http_client,
            search,
            actor=actor,
            query=external_id,
            limit=1,
            download_pdf=external_id not in metadata_only_ids,
            max_files=1,
        )
        totals.add(job)
        if index % 10 == 0 or index == len(external_ids):
            print(f"{label}: обработано {index}/{len(external_ids)}.")


def run_demo_arxiv(
    session: Session,
    storage: Any,
    http_client: ExternalHttpClient,
    search: Any,
    *,
    actor: User,
    manifest: dict[str, Any],
    limit: int | None = None,
) -> StageTotals:
    totals = StageTotals()
    primary_ids = manifest_primary_ids(manifest, limit=limit)
    _run_arxiv_batch(
        session,
        storage,
        http_client,
        search,
        actor=actor,
        external_ids=primary_ids,
        metadata_only_ids=set(manifest["metadata_only_ids"]),
        totals=totals,
        label="arXiv основные",
    )
    if limit is None:
        _run_arxiv_batch(
            session,
            storage,
            http_client,
            search,
            actor=actor,
            external_ids=manifest_previous_version_ids(manifest),
            metadata_only_ids=set(),
            totals=totals,
            label="arXiv предыдущие версии",
        )
    totals.print("arXiv итог")
    return totals


def run_demo_openalex(
    session: Session,
    storage: Any,
    http_client: ExternalHttpClient,
    search: Any,
    *,
    actor: User,
    manifest: dict[str, Any],
) -> StageTotals:
    totals = StageTotals()
    alternatives = {
        item["arxiv_id"]: item for item in manifest["openalex"]["alternatives"]
    }
    settings = get_settings().imports
    enrichment_ids = manifest["openalex"]["enrichment_ids"]
    for index, external_id in enumerate(enrichment_ids, start=1):
        original = arxiv_object(session, external_id)
        original_path = original.stored_path
        original_sha256 = original.sha256
        alternative = alternatives.get(external_id)
        if alternative is not None:
            try:
                work = find_openalex_work(
                    http_client,
                    doi=original.normalized_doi or original.doi,
                    arxiv_external_id=external_id,
                    mailto=settings.openalex_mailto,
                )
                location = work.pdf_location
                if (
                    work.work_id != alternative["work_id"]
                    or location is None
                    or location.pdf_url != alternative["pdf_url"]
                    or location.location_id != alternative["location_id"]
                ):
                    raise DemoPreparationError(
                        "OpenAlex location изменилась; нужен пересмотр manifest."
                    )
            except Exception as exc:
                session.rollback()
                totals.errors += 1
                print(f"OpenAlex precheck {external_id}: {exc}")
                continue
        job = run_openalex_enrichment(
            session,
            storage,
            http_client,
            search,
            actor=actor,
            object_ids=[original.id],
            limit=1,
            download_alternatives=alternative is not None,
            max_files=1,
        )
        totals.add(job)
        session.expire_all()
        preserved = arxiv_object(session, external_id)
        if (
            preserved.stored_path != original_path
            or preserved.sha256 != original_sha256
        ):
            raise DemoPreparationError("OpenAlex изменил исходный arXiv-файл.")
        if alternative is not None and job.error_count == 0:
            expected_id = openalex_external_id(alternative)
            created = session.scalar(
                select(DataObject).where(
                    DataObject.source_type == SourceType.OPENALEX,
                    DataObject.external_id == expected_id,
                )
            )
            if (
                created is None
                or created.stored_path is None
                or created.sha256 is None
                or created.source_metadata.get("pdf_url") != alternative["pdf_url"]
            ):
                totals.errors += 1
                print(f"OpenAlex alternative {external_id}: выбранный PDF не сохранён.")
        if index % 5 == 0 or index == len(enrichment_ids):
            print(f"OpenAlex: обработано {index}/{len(enrichment_ids)}.")
    totals.print("OpenAlex итог")
    return totals


def finalize_demo(session: Session, *, actor: User) -> None:
    result = reindex_with_audit(session, get_search_service(), actor=actor)
    get_search_service().verify_index_matches_database(session)
    print(
        f"Reindex: {result.object_count} объектов; "
        "ID PostgreSQL/Elasticsearch совпадают."
    )
    snapshots = create_metric_snapshots(session, actor=actor)
    session.commit()
    print(f"Метрические снимки: {len(snapshots)} (система и четыре отдела).")


def _print_system_metrics(metrics: dict[str, Any]) -> None:
    raw = metrics["raw"]
    normalized = metrics["normalized"]
    integral = metrics["integral"]
    economics = metrics["economics"]
    energy = metrics["energy"]
    print(
        "Метрики системы: "
        f"S={raw['total_bytes']}; Tvol={normalized['volume']:.12g}; "
        f"Tred={normalized['redundancy']:.12g}; "
        f"Tact={normalized['relevance']:.12g}; "
        f"Tq={normalized['quality']:.12g}; "
        f"Coverage_q={metrics['coverage']['quality']:.12g}; "
        f"T={integral['toxicity']:.12g}; E={integral['eco_score']:.12g}; "
        f"стоимость={economics['annual_cost_rub']:.12g} руб/год; "
        f"энергия={energy['total_kwh_month']:.12g} кВт·ч/мес."
    )


def print_demo_report(session: Session, manifest: dict[str, Any]) -> None:
    primary_ids = manifest_primary_ids(manifest)
    previous_ids = manifest_previous_version_ids(manifest)
    primary = list(
        session.scalars(
            select(DataObject).where(
                DataObject.source_type == SourceType.ARXIV,
                DataObject.external_id.in_(primary_ids),
            )
        ).all()
    )
    previous = list(
        session.scalars(
            select(DataObject).where(
                DataObject.source_type == SourceType.ARXIV,
                DataObject.external_id.in_(previous_ids),
            )
        ).all()
    )
    alternative_ids = [
        openalex_external_id(item) for item in manifest["openalex"]["alternatives"]
    ]
    alternatives = list(
        session.scalars(
            select(DataObject).where(
                DataObject.source_type == SourceType.OPENALEX,
                DataObject.external_id.in_(alternative_ids),
            )
        ).all()
    )
    all_files = session.scalar(
        select(func.count(DataObject.id)).where(DataObject.stored_path.is_not(None))
    )
    all_bytes = session.scalar(
        select(func.coalesce(func.sum(DataObject.size_bytes), 0)).where(
            DataObject.status != ObjectStatus.DELETED
        )
    )
    quality = quality_summary(session)
    duplicate_counts = {
        status.value: session.scalar(
            select(func.count(DuplicateLink.id)).where(DuplicateLink.status == status)
        )
        or 0
        for status in DuplicateStatus
    }
    print(
        f"Состав manifest: основных={len(primary)}/{len(primary_ids)} "
        f"(с PDF={sum(item.stored_path is not None for item in primary)}), "
        f"прежних версий={len(previous)}/{len(previous_ids)}, "
        f"OpenAlex alternatives={len(alternatives)}/{len(alternative_ids)}."
    )
    print(
        f"Файлы экземпляра: {all_files}; объём активных и архивных данных: "
        f"{all_bytes} байт. Дубликаты: {duplicate_counts}."
    )
    print(
        "Качество: "
        f"покрыто объектов={quality.checked_objects}/{quality.active_objects}, "
        f"последних результатов={quality.checked_results}, "
        f"ошибок={quality.failed_results}, coverage={quality.coverage:.12g}."
    )
    snapshot = get_latest_snapshot(session, MetricScopeType.SYSTEM)
    if snapshot is not None:
        _print_system_metrics(snapshot.metrics)
    for department in session.scalars(select(Department).order_by(Department.name)):
        department_snapshot = get_latest_snapshot(
            session, MetricScopeType.DEPARTMENT, department.id
        )
        if department_snapshot is not None:
            metrics = department_snapshot.metrics
            integral = metrics["integral"]
            print(
                f"Отдел {department.name}: S={metrics['raw']['total_bytes']}; "
                f"T={integral['toxicity']}; E={integral['eco_score']}."
            )
    recommendations = build_recommendations(session)
    forecast_item = next(
        (
            item
            for item in recommendations
            if item.forecast is not None and item.delta_toxicity is not None
        ),
        None,
    )
    if forecast_item is not None:
        forecast = forecast_item.forecast
        assert forecast is not None
        if not math.isclose(
            forecast.delta_toxicity,
            forecast.before_toxicity - forecast.after_toxicity,
            rel_tol=0,
            abs_tol=1e-15,
        ):
            raise DemoPreparationError("Нарушено тождество ΔT = T_before − T_after.")
        print(
            f"ΔT без применения: тип={forecast_item.kind.value}; "
            f"object_id={forecast_item.object_id}; "
            f"T_before={forecast.before_toxicity:.15g}; "
            f"T_after={forecast.after_toxicity:.15g}; "
            f"ΔT={forecast.delta_toxicity:.15g}."
        )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Воспроизводимый полный демонстрационный набор по manifest."
    )
    parser.add_argument("--actor-id", required=True, type=uuid.UUID)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument(
        "--stage",
        choices=(
            "all",
            "arxiv",
            "openalex",
            "governance",
            "finalize",
            "incremental-change",
            "report",
        ),
        default="all",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Smoke-импорт только первых основных записей arXiv, без DG и OpenAlex.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.limit is not None and args.stage not in {"all", "arxiv"}:
        raise SystemExit("--limit совместим только со stage all/arxiv.")
    try:
        manifest = load_demo_manifest(args.manifest)
    except DemoManifestError as exc:
        raise SystemExit(str(exc)) from exc
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if actor is None or not actor.is_active or actor.role != UserRole.ADMIN:
            raise SystemExit("Инициатор должен быть активным администратором.")
        seed_catalog(session)
        session.commit()
        storage = get_file_storage()
        search = get_search_service()
        try:
            with ExternalHttpClient(get_settings().imports) as http_client:
                if args.limit is not None or args.stage in {"all", "arxiv"}:
                    totals = run_demo_arxiv(
                        session,
                        storage,
                        http_client,
                        search,
                        actor=actor,
                        manifest=manifest,
                        limit=args.limit,
                    )
                    if totals.errors:
                        print(
                            "Есть ошибки; исправьте сеть и повторите "
                            "команду для resume."
                        )
                        return 1
                if args.limit is not None:
                    return 0
                if args.stage in {"all", "openalex"}:
                    totals = run_demo_openalex(
                        session,
                        storage,
                        http_client,
                        search,
                        actor=actor,
                        manifest=manifest,
                    )
                    if totals.errors:
                        print("OpenAlex завершился с ошибками; повторите для resume.")
                        return 1
                if args.stage in {"all", "governance"}:
                    result = prepare_demo_governance(
                        session,
                        storage,
                        search,
                        actor=actor,
                        manifest=manifest,
                    )
                    print(f"DG-состояния подготовлены: {result}.")
                if args.stage == "incremental-change":
                    report, created = create_incremental_demo_report(
                        session,
                        storage,
                        search,
                        actor=actor,
                        manifest=manifest,
                    )
                    print(
                        f"Incremental demo object: {report.id}; "
                        f"создан={str(created).lower()}."
                    )
            if args.stage in {"all", "finalize"}:
                finalize_demo(session, actor=actor)
            if args.stage in {"all", "report", "finalize"}:
                print_demo_report(session, manifest)
        except (DemoPreparationError, DemoManifestError) as exc:
            raise SystemExit(str(exc)) from exc
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
