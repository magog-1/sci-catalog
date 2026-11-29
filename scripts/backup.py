import argparse
import uuid

from app.database import get_session_factory
from app.models.backup import BackupType
from app.models.user import User
from app.services.backups import BackupServiceError, get_backup_service


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Создание и проверка backup без восстановления данных."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create", help="Создать full или incremental backup")
    create.add_argument("--actor-id", required=True, type=uuid.UUID)
    create.add_argument(
        "--type", required=True, choices=[item.value for item in BackupType]
    )

    verify = subparsers.add_parser("verify", help="Проверить целостность архива")
    verify.add_argument("--actor-id", required=True, type=uuid.UUID)
    verify.add_argument("--backup-id", required=True, type=uuid.UUID)

    fail_stale = subparsers.add_parser(
        "fail-stale",
        help="Отметить зависший in_progress сбойным после остановки процесса",
    )
    fail_stale.add_argument("--actor-id", required=True, type=uuid.UUID)
    fail_stale.add_argument("--backup-id", required=True, type=uuid.UUID)
    fail_stale.add_argument("--confirm-process-stopped", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    with get_session_factory()() as session:
        actor = session.get(User, args.actor_id)
        if actor is None:
            raise SystemExit("Инициатор не найден.")
        service = get_backup_service()
        try:
            if args.command == "create":
                backup = service.create_backup(
                    session,
                    actor=actor,
                    backup_type=BackupType(args.type),
                )
                print(
                    f"Backup {backup.id}: {backup.status.value}; "
                    f"размер {backup.size_bytes} байт; SHA-256 {backup.sha256}."
                )
            elif args.command == "verify":
                result = service.verify_backup(
                    session, actor=actor, backup_id=args.backup_id
                )
                print(
                    f"Архив {result.backup_id} прошёл проверку целостности. "
                    "Восстановление не выполнялось и не проверялось."
                )
            else:
                if not args.confirm_process_stopped:
                    raise SystemExit(
                        "Подтвердите остановку процесса флагом "
                        "--confirm-process-stopped."
                    )
                service.mark_stale_failed(
                    session, actor=actor, backup_id=args.backup_id
                )
                print(
                    "Запись отмечена failed. Архивы и временные данные "
                    "автоматически не удалены."
                )
        except BackupServiceError as exc:
            raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
