import argparse
import uuid

from app.config import get_settings
from app.database import get_session_factory
from app.models.import_job import ImportJob
from app.models.user import User
from app.services.imports.arxiv_service import run_arxiv_import
from app.services.imports.client import ExternalHttpClient
from app.services.imports.jobs import ImportValidationError
from app.services.imports.openalex_service import run_openalex_enrichment
from app.services.search import get_search_service
from app.services.storage import get_file_storage


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Небольшой воспроизводимый импорт arXiv и обогащение OpenAlex."
    )
    parser.add_argument("--actor-id", required=True, type=uuid.UUID)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--query")
    source.add_argument("--category")
    parser.add_argument("--limit", type=int, default=3)
    parser.add_argument("--max-files", type=int)
    parser.add_argument("--download-pdf", action="store_true")
    parser.add_argument("--include-previous-versions", action="store_true")
    parser.add_argument("--openalex", action="store_true")
    parser.add_argument("--openalex-alternatives", action="store_true")
    return parser.parse_args()


def print_result(job: ImportJob) -> None:
    print(
        f"{job.source_type.value}: {job.status.value}; всего={job.total_count}, "
        f"успешно={job.success_count}, пропущено={job.skipped_count}, "
        f"ошибок={job.error_count}."
    )
    for item in job.error_details[:5]:
        print(f"- {item['record']}: {item['message']}")


def main() -> None:
    args = parse_args()
    settings = get_settings()
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if actor is None or not actor.is_active:
            raise SystemExit("Инициатор импорта не найден или деактивирован.")
        session.commit()
        with ExternalHttpClient(settings.imports) as http_client:
            try:
                arxiv_job = run_arxiv_import(
                    session,
                    get_file_storage(),
                    http_client,
                    get_search_service(),
                    actor=actor,
                    query=args.query or "",
                    category=args.category or "",
                    limit=args.limit,
                    max_files=args.max_files,
                    download_pdf=args.download_pdf,
                    include_previous_versions=args.include_previous_versions,
                )
            except ImportValidationError as exc:
                raise SystemExit(str(exc)) from exc
            print_result(arxiv_job)
            if args.openalex:
                openalex_job = run_openalex_enrichment(
                    session,
                    get_file_storage(),
                    http_client,
                    get_search_service(),
                    actor=actor,
                    limit=args.limit,
                    max_files=args.max_files,
                    download_alternatives=args.openalex_alternatives,
                )
                print_result(openalex_job)


if __name__ == "__main__":
    main()
