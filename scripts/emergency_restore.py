import argparse
import uuid

from app.database import get_session_factory
from app.models.user import User, UserRole
from app.services.backups import BackupServiceError, get_restore_service


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Аварийное point-in-time восстановление всего экземпляра. "
            "Перед запуском остановите app через docker compose stop app."
        )
    )
    parser.add_argument("--backup-id", required=True, type=uuid.UUID)
    parser.add_argument("--actor-id", required=True, type=uuid.UUID)
    parser.add_argument("--yes", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.yes:
        raise SystemExit(
            "Команда заменит текущие PostgreSQL и файлы выбранной точкой; "
            "более поздние изменения исчезнут. Для подтверждения укажите --yes."
        )
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if (
            actor is None
            or not actor.is_active
            or actor.role != UserRole.ADMIN
        ):
            raise SystemExit("Инициатор должен быть активным администратором.")
        try:
            result = get_restore_service().restore(
                session, actor=actor, backup_id=args.backup_id
            )
        except BackupServiceError as exc:
            raise SystemExit(str(exc)) from exc
        print(
            f"Backup {result.backup_id}: PostgreSQL и файлы восстановлены; "
            f"защитный full {result.safety_backup_id}."
        )
        if not result.reindex_completed:
            raise SystemExit(
                "Данные восстановлены, поиск требует повторной переиндексации. "
                "После запуска app войдите пользователем из восстановленного состояния."
            )
        print("Elasticsearch перестроен и проверен по идентификаторам PostgreSQL.")
        if result.warning:
            print(f"Предупреждение: {result.warning}")


if __name__ == "__main__":
    main()
