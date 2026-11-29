import hashlib
import json
import os
import re
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

FORMAT_VERSION = 1
DUMP_NAME = "database.dump"
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class ArchiveError(Exception):
    pass


@dataclass(frozen=True)
class FileEntry:
    path: str
    size_bytes: int
    sha256: str

    def as_dict(self) -> dict[str, str | int]:
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise ArchiveError("Архив содержит некорректный относительный путь.")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or ".." in path.parts
        or "." in path.parts
        or not path.parts
        or ":" in path.parts[0]
    ):
        raise ArchiveError("Архив содержит небезопасный путь.")
    return str(path)


def parse_file_entry(value: object) -> FileEntry:
    if not isinstance(value, dict):
        raise ArchiveError("Manifest содержит некорректное описание файла.")
    path = safe_relative_path(value.get("path"))
    size_bytes = value.get("size_bytes")
    sha256 = value.get("sha256")
    if (
        not path.startswith("objects/")
        or isinstance(size_bytes, bool)
        or not isinstance(size_bytes, int)
        or size_bytes < 0
        or not isinstance(sha256, str)
        or not SHA256_PATTERN.fullmatch(sha256)
    ):
        raise ArchiveError("Manifest содержит некорректные метаданные файла.")
    return FileEntry(path=path, size_bytes=size_bytes, sha256=sha256)


def snapshot_files(storage_root: Path) -> list[FileEntry]:
    objects_root = (storage_root / "objects").resolve()
    root = storage_root.resolve()
    if not objects_root.is_relative_to(root):
        raise ArchiveError("Каталог файлового хранилища настроен некорректно.")
    if not objects_root.exists():
        return []

    entries: list[FileEntry] = []
    for directory, directory_names, file_names in os.walk(objects_root):
        directory_path = Path(directory)
        for name in directory_names:
            if (directory_path / name).is_symlink():
                raise ArchiveError("Символические ссылки в хранилище недопустимы.")
        for name in file_names:
            source = directory_path / name
            relative = source.relative_to(root)
            relative_path = PurePosixPath(relative.as_posix())
            if any(part.startswith(".") for part in relative_path.parts):
                continue
            if source.is_symlink() or not source.is_file():
                raise ArchiveError(
                    "Хранилище содержит неподдерживаемый файловый объект."
                )
            entries.append(
                FileEntry(
                    path=str(relative_path),
                    size_bytes=source.stat().st_size,
                    sha256=sha256_file(source),
                )
            )
    return sorted(entries, key=lambda entry: entry.path)


def build_archive(
    archive_path: Path,
    *,
    dump_path: Path,
    manifest: dict[str, Any],
    included_files: list[FileEntry],
    storage_root: Path,
) -> None:
    manifest_path = archive_path.parent / MANIFEST_NAME
    manifest_path.write_bytes(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2).encode(
            "utf-8"
        )
    )
    try:
        with tarfile.open(archive_path, "w:gz") as archive:
            archive.add(dump_path, arcname=DUMP_NAME, recursive=False)
            for entry in included_files:
                source = (storage_root / entry.path).resolve()
                if not source.is_relative_to(storage_root.resolve()):
                    raise ArchiveError("Некорректный путь включаемого файла.")
                archive.add(
                    source,
                    arcname=f"files/{entry.path}",
                    recursive=False,
                )
            archive.add(manifest_path, arcname=MANIFEST_NAME, recursive=False)
    finally:
        manifest_path.unlink(missing_ok=True)


def _hash_member(file: BinaryIO) -> str:
    digest = hashlib.sha256()
    for chunk in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(
    archive: tarfile.TarFile, members: dict[str, tarfile.TarInfo]
) -> dict[str, Any]:
    member = members.get(MANIFEST_NAME)
    if member is None or not member.isfile() or member.size > MAX_MANIFEST_BYTES:
        raise ArchiveError("В архиве отсутствует корректный manifest.json.")
    file = archive.extractfile(member)
    if file is None:
        raise ArchiveError("Не удалось прочитать manifest.json.")
    content = file.read(MAX_MANIFEST_BYTES + 1)
    if len(content) > MAX_MANIFEST_BYTES:
        raise ArchiveError("Manifest превышает допустимый размер.")
    try:
        manifest = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveError("Manifest повреждён.") from exc
    if not isinstance(manifest, dict):
        raise ArchiveError("Manifest имеет некорректную структуру.")
    return manifest


def _manifest_entries(manifest: dict[str, Any], key: str) -> list[FileEntry]:
    values = manifest.get(key)
    if not isinstance(values, list):
        raise ArchiveError(f"В manifest отсутствует список {key}.")
    entries = [parse_file_entry(value) for value in values]
    paths = [entry.path for entry in entries]
    if len(paths) != len(set(paths)):
        raise ArchiveError(f"Список {key} содержит повторяющиеся пути.")
    return entries


def read_manifest(archive_path: Path) -> dict[str, Any]:
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            members: dict[str, tarfile.TarInfo] = {}
            for member in archive.getmembers():
                name = safe_relative_path(member.name)
                if name in members:
                    raise ArchiveError("Архив содержит повторяющиеся имена.")
                if not (member.isfile() or member.isdir()):
                    raise ArchiveError("Архив содержит небезопасный тип записи.")
                members[name] = member
            return _read_manifest(archive, members)
    except ArchiveError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise ArchiveError("Архив повреждён или недоступен.") from exc


def verify_archive(
    archive_path: Path, expected_sha256: str | None = None
) -> dict[str, Any]:
    try:
        if expected_sha256 is not None and sha256_file(archive_path) != expected_sha256:
            raise ArchiveError("SHA-256 архива не совпадает со значением в реестре.")
        with tarfile.open(archive_path, "r:gz") as archive:
            members: dict[str, tarfile.TarInfo] = {}
            for member in archive.getmembers():
                name = safe_relative_path(member.name)
                if name in members:
                    raise ArchiveError("Архив содержит повторяющиеся имена.")
                if not (member.isfile() or member.isdir()):
                    raise ArchiveError("Архив содержит небезопасный тип записи.")
                members[name] = member

            manifest = _read_manifest(archive, members)
            if manifest.get("format_version") != FORMAT_VERSION:
                raise ArchiveError("Версия формата архива не поддерживается.")
            dump = manifest.get("dump")
            if (
                not isinstance(dump, dict)
                or dump.get("name") != DUMP_NAME
                or not isinstance(dump.get("sha256"), str)
                or not SHA256_PATTERN.fullmatch(dump["sha256"])
                or isinstance(dump.get("size_bytes"), bool)
                or not isinstance(dump.get("size_bytes"), int)
                or dump["size_bytes"] < 1
            ):
                raise ArchiveError("Manifest содержит некорректное описание дампа.")
            dump_member = members.get(DUMP_NAME)
            if dump_member is None or not dump_member.isfile():
                raise ArchiveError("В архиве отсутствует дамп PostgreSQL.")

            files_state = _manifest_entries(manifest, "files_state")
            included_files = _manifest_entries(manifest, "included_files")
            deleted_files = manifest.get("deleted_files")
            if not isinstance(deleted_files, list):
                raise ArchiveError("В manifest отсутствует deleted_files.")
            deleted_paths = [safe_relative_path(value) for value in deleted_files]
            if len(deleted_paths) != len(set(deleted_paths)):
                raise ArchiveError("Список deleted_files содержит повторы.")

            state_by_path = {entry.path: entry for entry in files_state}
            included_by_path = {entry.path: entry for entry in included_files}
            if any(
                state_by_path.get(path) != entry
                for path, entry in included_by_path.items()
            ):
                raise ArchiveError("included_files не соответствует files_state.")
            if any(path in state_by_path for path in deleted_paths):
                raise ArchiveError("deleted_files противоречит files_state.")
            if manifest.get("backup_type") == "full":
                if manifest.get("parent_id") is not None or deleted_paths:
                    raise ArchiveError("Полный архив содержит некорректную цепочку.")
                if included_by_path != state_by_path:
                    raise ArchiveError(
                        "Полный архив содержит не все файлы files_state."
                    )
            elif manifest.get("backup_type") == "incremental":
                if not isinstance(manifest.get("parent_id"), str):
                    raise ArchiveError("Инкрементальный архив не содержит parent_id.")
            else:
                raise ArchiveError("Manifest содержит неизвестный тип backup.")

            expected_components = {
                DUMP_NAME: dump["sha256"],
                **{f"files/{entry.path}": entry.sha256 for entry in included_files},
            }
            if manifest.get("components") != expected_components:
                raise ArchiveError("Список компонентных SHA-256 некорректен.")
            actual_regular_files = {
                name for name, member in members.items() if member.isfile()
            }
            expected_regular_files = {MANIFEST_NAME, *expected_components}
            if actual_regular_files != expected_regular_files:
                raise ArchiveError("Состав файлов архива не соответствует manifest.")

            for name, expected_hash in expected_components.items():
                member = members[name]
                extracted = archive.extractfile(member)
                if extracted is None or _hash_member(extracted) != expected_hash:
                    raise ArchiveError("SHA-256 компонента архива не совпадает.")
                expected_size = (
                    dump["size_bytes"]
                    if name == DUMP_NAME
                    else included_by_path[name.removeprefix("files/")].size_bytes
                )
                if member.size != expected_size:
                    raise ArchiveError("Размер компонента архива не совпадает.")
            return manifest
    except ArchiveError:
        raise
    except (KeyError, OSError, tarfile.TarError) as exc:
        raise ArchiveError("Архив повреждён или имеет некорректную структуру.") from exc
