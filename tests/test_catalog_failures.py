import re
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app.models.data_object import DataObject
from app.models.user import UserRole
from app.services.storage import FileStorage
from tests.helpers import (
    catalog_references,
    create_catalog_object,
    create_user,
    get_csrf_token,
    login,
)
from tests.test_catalog import create_object_response, object_form


def test_post_without_csrf_is_rejected(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = client.post(
        "/objects/new",
        data={
            **object_form(owner, catalog_references(session_factory)),
            "submission_token": "without-csrf",
        },
        files={"file": ("test.txt", b"content", "text/plain")},
    )

    assert response.status_code == 403
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0
    assert list(file_storage.root.rglob("*.bin")) == []


def test_too_large_upload_returns_413_without_artifacts(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    file_storage.max_upload_size_bytes = 8
    login(client, "owner")

    response = create_object_response(
        client, session_factory, owner, content=b"123456789"
    )

    assert response.status_code == 413
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0
    assert list(file_storage.root.rglob("*.bin")) == []


def test_unsupported_upload_is_rejected_despite_txt_filename(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = create_object_response(
        client,
        session_factory,
        owner,
        content=b"\x00\x01\x02not-text",
        filename="pretend.txt",
    )

    assert response.status_code == 400
    assert "Поддерживаются только" in response.text
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0


def test_dangerous_filename_cannot_escape_storage(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    response = create_object_response(
        client, session_factory, owner, filename="../../outside.txt"
    )

    assert response.status_code == 303
    with session_factory() as session:
        data_object = session.scalar(select(DataObject))
        assert data_object.original_filename == "outside.txt"
        path = (file_storage.root / data_object.stored_path).resolve()
        assert path.is_relative_to(file_storage.root)
        assert path.exists()


def test_database_commit_failure_removes_encrypted_file(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    def fail_commit(session: Session) -> None:
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(Session, "commit", fail_commit)
    response = create_object_response(client, session_factory, owner)

    assert response.status_code == 500
    assert "simulated database failure" not in response.text
    assert list(file_storage.root.rglob("*.bin")) == []
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0


def test_file_save_failure_leaves_no_database_record(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
    monkeypatch,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    def fail_save(content: bytes):
        raise OSError("simulated file failure")

    monkeypatch.setattr(file_storage, "save", fail_save)
    response = create_object_response(client, session_factory, owner)

    assert response.status_code == 500
    assert "simulated file failure" not in response.text
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0


def test_corrupted_download_has_controlled_error(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    create_user(session_factory, username="auditor", role=UserRole.AUDITOR)
    data_object = create_catalog_object(session_factory, file_storage, owner)
    path = file_storage.root / data_object.stored_path
    ciphertext = bytearray(path.read_bytes())
    ciphertext[-1] ^= 1
    path.write_bytes(ciphertext)
    login(client, "auditor")

    response = client.get(f"/objects/{data_object.id}/download")

    assert response.status_code == 500
    assert b"Scientific test content" not in response.content
    assert "Traceback" not in response.text


def test_missing_encryption_key_has_no_plaintext_fallback(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    file_storage.encryption_key = ""
    login(client, "owner")

    response = create_object_response(client, session_factory, owner)

    assert response.status_code == 500
    assert "Ключ шифрования файлов настроен некорректно" in response.text
    assert list(file_storage.root.rglob("*.bin")) == []
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 0


def test_repeated_form_submission_does_not_create_copy(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")
    page = client.get("/objects/new")
    csrf_token = get_csrf_token(client, "/objects/new")
    match = re.search(r'name="submission_token" value="([^"]+)"', page.text)
    assert match is not None
    token = match.group(1)

    first = create_object_response(
        client,
        session_factory,
        owner,
        csrf_token=csrf_token,
        submission_token=token,
    )
    second = create_object_response(
        client,
        session_factory,
        owner,
        csrf_token=csrf_token,
        submission_token=token,
    )

    assert first.status_code == 303
    assert second.status_code == 409
    with session_factory() as session:
        assert session.scalar(select(func.count(DataObject.id))) == 1


def test_validation_preserves_input_and_missing_object_is_404(
    client: TestClient,
    session_factory: sessionmaker[Session],
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    login(client, "owner")

    invalid = create_object_response(
        client, session_factory, owner, title="   "
    )
    missing = client.get(f"/objects/{uuid.uuid4()}")

    assert invalid.status_code == 400
    assert "Проверьте выделенные поля формы" in invalid.text
    assert "Название должно содержать" in invalid.text
    assert missing.status_code == 404


def test_anonymous_download_requires_authentication(
    client: TestClient,
    session_factory: sessionmaker[Session],
    file_storage: FileStorage,
) -> None:
    owner = create_user(session_factory, username="owner", role=UserRole.OWNER)
    data_object = create_catalog_object(session_factory, file_storage, owner)

    response = client.get(f"/objects/{data_object.id}/download", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
