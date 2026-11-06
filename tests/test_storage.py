import base64
import hashlib
from pathlib import Path

import pytest

from app.services.storage import (
    FileIntegrityError,
    FileStorage,
    FileStorageError,
    StorageConfigurationError,
    UploadValidationError,
)

TEST_KEY = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")


def storage(tmp_path: Path, *, max_size: int = 1024) -> FileStorage:
    return FileStorage(tmp_path, TEST_KEY, max_size)


def test_encryption_round_trip_and_metadata(tmp_path: Path) -> None:
    content = b"Sensitive scientific content\nSecond line\n"
    files = storage(tmp_path)

    stored = files.save(content)
    encrypted = (tmp_path / stored.path).read_bytes()

    assert encrypted != content
    assert content not in encrypted
    assert len(stored.nonce) == 12
    assert stored.size_bytes == len(content)
    assert stored.sha256 == hashlib.sha256(content).hexdigest()
    assert stored.compressed_size_bytes > 0
    assert files.load(stored.path, stored.nonce) == content


def test_identical_files_have_different_nonce_and_ciphertext(tmp_path: Path) -> None:
    files = storage(tmp_path)

    first = files.save(b"identical content")
    second = files.save(b"identical content")

    assert first.nonce != second.nonce
    assert (tmp_path / first.path).read_bytes() != (
        tmp_path / second.path
    ).read_bytes()


def test_corrupted_ciphertext_is_rejected(tmp_path: Path) -> None:
    files = storage(tmp_path)
    stored = files.save(b"authentic content")
    path = tmp_path / stored.path
    ciphertext = bytearray(path.read_bytes())
    ciphertext[-1] ^= 1
    path.write_bytes(ciphertext)

    with pytest.raises(FileIntegrityError):
        files.load(stored.path, stored.nonce)


def test_path_traversal_is_rejected(tmp_path: Path) -> None:
    files = storage(tmp_path)
    stored = files.save(b"content")

    with pytest.raises(FileStorageError):
        files.load("../outside", stored.nonce)
    with pytest.raises(FileStorageError):
        files.load("/absolute/path", stored.nonce)


def test_invalid_or_missing_key_has_controlled_error(tmp_path: Path) -> None:
    for key in ("", "not-base64", base64.b64encode(b"short").decode("ascii")):
        files = FileStorage(tmp_path, key, 1024)
        with pytest.raises(StorageConfigurationError) as error:
            files.save(b"content")
        if key:
            assert key not in str(error.value)


def test_unsupported_and_too_large_files_are_rejected(tmp_path: Path) -> None:
    files = storage(tmp_path, max_size=8)

    with pytest.raises(UploadValidationError) as too_large:
        files.save(b"123456789")
    with pytest.raises(UploadValidationError):
        files.save(b"\x00\x01\x02binary")
    with pytest.raises(UploadValidationError):
        files.save(b"")

    assert too_large.value.status_code == 413
    assert list(tmp_path.rglob("*.bin")) == []


def test_pdf_and_zip_are_detected_by_content(tmp_path: Path) -> None:
    files = storage(tmp_path)

    assert files.save(b"%PDF-1.7\ncontent").mime_type == "application/pdf"
    assert files.save(b"PK\x05\x06" + b"\x00" * 18).mime_type == "application/zip"
