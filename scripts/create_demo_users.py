import getpass
import os
import sys

from sqlalchemy import select

from app.database import get_session_factory
from app.models.user import User, UserRole
from app.services.users import UserServiceError, create_user

DEMO_USERS = (
    ("owner", "Демонстрационный владелец", UserRole.OWNER, "DEMO_OWNER_PASSWORD"),
    ("steward", "Демонстрационный куратор", UserRole.STEWARD, "DEMO_STEWARD_PASSWORD"),
    ("auditor", "Демонстрационный аудитор", UserRole.AUDITOR, "DEMO_AUDITOR_PASSWORD"),
)


def main() -> int:
    passwords: dict[str, str] = {}
    for username, _, _, environment_name in DEMO_USERS:
        password = os.environ.get(environment_name)
        if password is None:
            password = getpass.getpass(
                f"Пароль для {username} (не менее 12 символов): "
            )
        passwords[username] = password

    with get_session_factory()() as session:
        try:
            with session.begin():
                for username, full_name, role, _ in DEMO_USERS:
                    if session.scalar(select(User.id).where(User.username == username)):
                        print(f"Пользователь {username} уже существует; пропущен.")
                        continue
                    create_user(
                        session,
                        username=username,
                        full_name=full_name,
                        password=passwords[username],
                        role=role,
                        actor_id=None,
                        ip_address=None,
                    )
                    print(f"Пользователь {username} создан.")
        except UserServiceError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
