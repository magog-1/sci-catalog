import sys
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models.user import UserRole
from app.services.backups import RestoreResult
from scripts import emergency_restore
from tests.helpers import create_user


def test_emergency_cli_requires_explicit_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "emergency_restore",
            "--backup-id",
            str(uuid.uuid4()),
            "--actor-id",
            str(uuid.uuid4()),
        ],
    )

    with pytest.raises(SystemExit, match="--yes"):
        emergency_restore.main()


def test_emergency_cli_uses_restore_service_and_admin_actor(
    client: TestClient,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    admin = create_user(session_factory, username="admin", role=UserRole.ADMIN)
    backup_id = uuid.uuid4()
    safety_id = uuid.uuid4()
    calls: list[tuple[uuid.UUID, uuid.UUID]] = []

    class FakeRestoreService:
        def restore(
            self, session: Session, *, actor, backup_id: uuid.UUID
        ) -> RestoreResult:
            calls.append((actor.id, backup_id))
            return RestoreResult(
                backup_id=backup_id,
                backup_created_at=datetime.now(UTC),
                safety_backup_id=safety_id,
                restored_at=datetime.now(UTC),
                reindex_completed=True,
            )

    monkeypatch.setattr(
        emergency_restore, "get_restore_service", lambda: FakeRestoreService()
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "emergency_restore",
            "--backup-id",
            str(backup_id),
            "--actor-id",
            str(admin.id),
            "--yes",
        ],
    )

    emergency_restore.main()

    assert calls == [(admin.id, backup_id)]
    assert "PostgreSQL и файлы восстановлены" in capsys.readouterr().out


def test_emergency_cli_rejects_non_admin(
    client: TestClient,
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "emergency_restore",
            "--backup-id",
            str(uuid.uuid4()),
            "--actor-id",
            str(owner.id),
            "--yes",
        ],
    )

    with pytest.raises(SystemExit, match="активным администратором"):
        emergency_restore.main()
