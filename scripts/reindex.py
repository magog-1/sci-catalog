import argparse
import uuid

from app.database import get_session_factory
from app.models.user import User, UserRole
from app.services.search import SearchServiceError, get_search_service
from app.services.search.admin import reindex_with_audit


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Полная переиндексация каталога из PostgreSQL."
    )
    parser.add_argument("--actor-id", required=True, type=uuid.UUID)
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if (
            actor is None
            or not actor.is_active
            or actor.role != UserRole.ADMIN
        ):
            raise SystemExit("Инициатор должен быть активным администратором.")
        session.commit()
        try:
            result = reindex_with_audit(
                session, get_search_service(), actor=actor
            )
        except SearchServiceError as exc:
            raise SystemExit(
                "Переиндексация не выполнена; прежний alias сохранён."
            ) from exc
        print(
            f"Проиндексировано объектов: {result.object_count}; "
            f"время: {result.duration_seconds:.3f} с."
        )


if __name__ == "__main__":
    main()
