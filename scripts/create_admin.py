import getpass
import os
import sys

from app.database import get_session_factory
from app.models.user import UserRole
from app.services.users import UserServiceError, create_user


def main() -> int:
    username = os.environ.get("ADMIN_USERNAME") or input("Имя пользователя: ").strip()
    full_name = os.environ.get("ADMIN_FULL_NAME") or input("ФИО: ").strip()
    password = os.environ.get("ADMIN_PASSWORD")
    if password is None:
        password = getpass.getpass("Пароль (не менее 12 символов): ")
        confirmation = getpass.getpass("Подтверждение пароля: ")
        if password != confirmation:
            print("Пароль и подтверждение не совпадают.", file=sys.stderr)
            return 1

    with get_session_factory()() as session:
        try:
            with session.begin():
                user = create_user(
                    session,
                    username=username,
                    full_name=full_name,
                    password=password,
                    role=UserRole.ADMIN,
                    actor_id=None,
                    ip_address=None,
                )
        except UserServiceError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print(f"Администратор {user.username} создан.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
