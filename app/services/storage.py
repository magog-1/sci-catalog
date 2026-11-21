import base64
import binascii
import hashlib
import os
import secrets
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import status

from app.config import get_settings


class FileStorageError(Exception):
    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR


class StorageConfigurationError(FileStorageError):
    pass


class UploadValidationError(FileStorageError):
    def __init__(
        self, message: str, status_code: int = status.HTTP_400_BAD_REQUEST
    ) -> None:
        super().__init__(message)
        self.status_code = status_code


class FileIntegrityError(FileStorageError):
    pass


class StoredFileNotFoundError(FileStorageError):
    status_code = status.HTTP_404_NOT_FOUND


@dataclass(frozen=True)
class StoredFile:
    path: str
    nonce: bytes
    mime_type: str
    size_bytes: int
    compressed_size_bytes: int
    sha256: str


@dataclass(frozen=True)
class QuarantinedFile:
    original_path: str
    quarantine_path: str


class FileStorage:
    def __init__(
        self, root: str | Path, encryption_key: str, max_upload_size_bytes: int
    ) -> None:
        self.root = Path(root).resolve()
        self.encryption_key = encryption_key
        self.max_upload_size_bytes = max_upload_size_bytes

    def _key(self) -> bytes:
        try:
            key = base64.b64decode(self.encryption_key, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise StorageConfigurationError(
                "Ключ шифрования файлов настроен некорректно. "
                "Обратитесь к администратору."
            ) from exc
        if len(key) != 32:
            raise StorageConfigurationError(
                "Ключ шифрования файлов настроен некорректно. "
                "Обратитесь к администратору."
            )
        return key

    def _path(self, stored_path: str) -> Path:
        relative_path = PurePosixPath(stored_path)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or "\\" in stored_path
        ):
            raise FileStorageError("Некорректный путь хранения файла.")
        path = (self.root / Path(*relative_path.parts)).resolve()
        if not path.is_relative_to(self.root):
            raise FileStorageError("Некорректный путь хранения файла.")
        return path

    def _validate_content(self, content: bytes) -> str:
        if len(content) > self.max_upload_size_bytes:
            raise UploadValidationError(
                "Размер файла превышает допустимый предел "
                f"{self.max_upload_size_bytes // (1024 * 1024)} МБ.",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        if not content:
            raise UploadValidationError("Загруженный файл пуст.")
        if content.startswith(b"%PDF-"):
            return "application/pdf"
        if content.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            return "application/zip"
        if b"\x00" not in content:
            try:
                text = content.decode("utf-8-sig")
            except UnicodeDecodeError:
                pass
            else:
                is_text = all(
                    character >= " " or character in "\t\n\r\f"
                    for character in text
                )
                if is_text:
                    return "text/plain; charset=utf-8"
        raise UploadValidationError(
            "Поддерживаются только корректные PDF, ZIP и текстовые файлы UTF-8."
        )

    def save(self, content: bytes) -> StoredFile:
        mime_type = self._validate_content(content)
        key = self._key()
        nonce = os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, content, None)
        relative_path = PurePosixPath("objects") / f"{uuid.uuid4().hex}.bin"
        destination = self._path(str(relative_path))
        temporary_path = destination.with_name(
            f".{destination.name}.{secrets.token_hex(6)}.tmp"
        )
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with temporary_path.open("xb") as file:
                file.write(ciphertext)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary_path, destination)
        except Exception:
            temporary_path.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            raise

        return StoredFile(
            path=str(relative_path),
            nonce=nonce,
            mime_type=mime_type,
            size_bytes=len(content),
            compressed_size_bytes=len(zlib.compress(content)),
            sha256=hashlib.sha256(content).hexdigest(),
        )

    def load(self, stored_path: str, nonce: bytes | None) -> bytes:
        if nonce is None:
            raise FileIntegrityError("Файл повреждён и не может быть расшифрован.")
        path = self._path(stored_path)
        try:
            ciphertext = path.read_bytes()
        except FileNotFoundError as exc:
            raise StoredFileNotFoundError("Хранимый файл не найден.") from exc
        except OSError as exc:
            raise FileStorageError("Не удалось прочитать хранимый файл.") from exc
        try:
            return AESGCM(self._key()).decrypt(nonce, ciphertext, None)
        except InvalidTag as exc:
            raise FileIntegrityError(
                "Файл повреждён и не может быть расшифрован."
            ) from exc

    def quarantine(self, stored_path: str) -> QuarantinedFile:
        source = self._path(stored_path)
        quarantine_path = str(
            PurePosixPath("quarantine") / f"{uuid.uuid4().hex}.bin"
        )
        destination = self._path(quarantine_path)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
        except FileNotFoundError as exc:
            raise StoredFileNotFoundError("Хранимый файл не найден.") from exc
        except OSError as exc:
            raise FileStorageError(
                "Не удалось временно переместить файл в карантин."
            ) from exc
        return QuarantinedFile(stored_path, quarantine_path)

    def restore(self, quarantined_file: QuarantinedFile) -> None:
        source = self._path(quarantined_file.quarantine_path)
        destination = self._path(quarantined_file.original_path)
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
        except OSError as exc:
            raise FileStorageError(
                "Не удалось вернуть файл из карантина после ошибки базы данных."
            ) from exc

    def delete(self, stored_path: str) -> None:
        self._path(stored_path).unlink(missing_ok=True)


def get_file_storage() -> FileStorage:
    settings = get_settings().storage
    return FileStorage(
        root=settings.storage_path,
        encryption_key=settings.encryption_key,
        max_upload_size_bytes=settings.max_upload_size_bytes,
    )
