import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from app.services.imports.arxiv import split_arxiv_id
from app.services.imports.arxiv_service import department_for_arxiv_category
from app.services.imports.client import SourceResponseError

MAX_MANIFEST_BYTES = 1_000_000
EXPECTED_SCENARIOS = {
    "fuzzy_rejected_report",
    "dark_retention_report",
    "archived_report",
    "incremental_report",
}


class DemoManifestError(ValueError):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DemoManifestError(message)


def _validate_arxiv_id(value: object) -> str:
    _require(isinstance(value, str), "Идентификатор arXiv должен быть строкой.")
    try:
        base_id, version = split_arxiv_id(value)
    except SourceResponseError as exc:
        raise DemoManifestError(f"Некорректный идентификатор arXiv: {value}.") from exc
    _require(value == f"{base_id}v{version}", f"Неканонический arXiv ID: {value}.")
    return value


def _validate_url(value: object, *, field: str, host: str | None = None) -> str:
    _require(isinstance(value, str), f"Поле {field} должно содержать URL.")
    parsed = urlparse(value)
    _require(
        parsed.scheme == "https" and bool(parsed.hostname),
        f"Поле {field} должно содержать HTTPS URL.",
    )
    if host is not None:
        _require(parsed.hostname == host, f"Неожиданный хост в поле {field}.")
    return value


def _validate_no_secrets(value: Any, *, path: str = "manifest") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = key.lower()
            _require(
                not any(
                    forbidden in normalized
                    for forbidden in ("password", "secret", "token", "encryption_key")
                ),
                f"Поле {path}.{key} может содержать секрет.",
            )
            _validate_no_secrets(item, path=f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _validate_no_secrets(item, path=f"{path}[{index}]")


def validate_demo_manifest(manifest: object) -> dict[str, Any]:
    _require(isinstance(manifest, dict), "Manifest должен быть JSON-объектом.")
    assert isinstance(manifest, dict)
    _require(manifest.get("schema_version") == 1, "Поддерживается manifest версии 1.")
    _validate_no_secrets(manifest)

    raw_departments = manifest.get("departments")
    _require(
        isinstance(raw_departments, dict) and len(raw_departments) == 4,
        "Manifest должен содержать ровно четыре отдела.",
    )
    primary_ids: list[str] = []
    for department, values in raw_departments.items():
        _require(
            isinstance(values, dict), f"Некорректное описание отдела {department}."
        )
        category = values.get("arxiv_category")
        ids = values.get("ids")
        _require(
            isinstance(category, str), f"Не указана категория отдела {department}."
        )
        _require(
            department_for_arxiv_category(category) == department,
            f"Категория {category} не соответствует отделу {department}.",
        )
        _require(isinstance(ids, list) and bool(ids), f"Пустой отдел {department}.")
        validated_ids = [_validate_arxiv_id(item) for item in ids]
        _require(
            len(validated_ids) == len(set(validated_ids)),
            f"Повторяющиеся ID в отделе {department}.",
        )
        primary_ids.extend(validated_ids)
    _require(
        200 <= len(primary_ids) <= 300,
        "Полный набор должен содержать 200–300 основных работ.",
    )
    _require(
        len(primary_ids) == len(set(primary_ids)),
        "Основные arXiv ID не должны повторяться между отделами.",
    )
    primary_set = set(primary_ids)
    base_ids = [item.rsplit("v", 1)[0] for item in primary_ids]
    _require(
        len(base_ids) == len(set(base_ids)),
        "Каждая основная работа должна встречаться только один раз.",
    )
    limits = manifest.get("limits")
    _require(isinstance(limits, dict), "Отсутствуют ограничения набора.")
    _require(
        limits.get("primary_count") == len(primary_ids),
        "limits.primary_count не совпадает с manifest.",
    )

    metadata_only = manifest.get("metadata_only_ids")
    _require(
        isinstance(metadata_only, list) and len(metadata_only) == 1,
        "Нужна ровно одна metadata-only запись для реальных ошибок качества.",
    )
    _require(
        _validate_arxiv_id(metadata_only[0]) in primary_set,
        "Metadata-only запись должна входить в основной набор.",
    )

    families = manifest.get("version_families")
    _require(
        isinstance(families, list) and 10 <= len(families) <= 15,
        "Нужно 10–15 семейств версий.",
    )
    family_bases: set[str] = set()
    version_file_count = 0
    for family in families:
        _require(isinstance(family, dict), "Некорректное семейство версий.")
        primary_id = _validate_arxiv_id(family.get("primary_id"))
        _require(primary_id in primary_set, "Семейство не входит в основной набор.")
        base_id, current_version = split_arxiv_id(primary_id)
        _require(family.get("base_id") == base_id, "base_id не совпадает с primary_id.")
        _require(base_id not in family_bases, "Семейство версий повторяется.")
        family_bases.add(base_id)
        versions = family.get("selected_versions")
        _require(
            isinstance(versions, list)
            and all(
                isinstance(item, int) and not isinstance(item, bool)
                for item in versions
            )
            and len(versions) == 2
            and versions[0] == 1
            and versions[1] == current_version
            and versions[0] < versions[1],
            f"Для {base_id} нужны явно выбранные версии 1 и {current_version}.",
        )
        version_file_count += len(versions)
    _require(
        20 <= version_file_count <= 30,
        "Семейства должны содержать 20–30 файлов версий.",
    )
    _require(
        limits.get("version_family_count") == len(families)
        and limits.get("files_per_family") == 2,
        "Лимиты семейств версий не совпадают с manifest.",
    )

    openalex = manifest.get("openalex")
    _require(isinstance(openalex, dict), "Отсутствует раздел OpenAlex.")
    enrichment_ids = [
        _validate_arxiv_id(item) for item in openalex.get("enrichment_ids", [])
    ]
    _require(
        len(enrichment_ids) == len(set(enrichment_ids))
        and set(enrichment_ids) <= primary_set,
        "OpenAlex enrichment содержит повторы или чужие arXiv ID.",
    )
    alternatives = openalex.get("alternatives")
    _require(
        isinstance(alternatives, list) and 15 <= len(alternatives) <= 25,
        "Нужно выбрать 15–25 альтернатив OpenAlex.",
    )
    alternative_ids: set[str] = set()
    alternative_locations: set[tuple[str, str]] = set()
    for alternative in alternatives:
        _require(isinstance(alternative, dict), "Некорректная альтернатива OpenAlex.")
        arxiv_id = _validate_arxiv_id(alternative.get("arxiv_id"))
        _require(
            arxiv_id in primary_set and arxiv_id in enrichment_ids,
            "Альтернатива должна относиться к основной enrichment-записи.",
        )
        _require(arxiv_id not in alternative_ids, "Альтернатива arXiv повторяется.")
        alternative_ids.add(arxiv_id)
        work_id = _validate_url(
            alternative.get("work_id"), field="work_id", host="openalex.org"
        )
        pdf_url = _validate_url(alternative.get("pdf_url"), field="pdf_url")
        location = (work_id, pdf_url)
        _require(
            location not in alternative_locations,
            "Выбранная OpenAlex location повторяется.",
        )
        alternative_locations.add(location)
        location_id = alternative.get("location_id")
        _require(
            location_id is None or isinstance(location_id, str),
            "location_id должен быть строкой или null.",
        )

    decisions = manifest.get("duplicate_decisions")
    _require(isinstance(decisions, list), "Отсутствуют решения по дубликатам.")
    _require(
        {item.get("decision") for item in decisions if isinstance(item, dict)}
        == {"confirmed", "rejected"},
        "Нужны явные confirmed и rejected решения.",
    )
    _require(len(decisions) == 2, "Допускаются только два проверенных решения.")
    for decision in decisions:
        arxiv_id = _validate_arxiv_id(decision.get("arxiv_id"))
        _require(arxiv_id in primary_set, "Решение ссылается на чужой arXiv ID.")
        _require(
            isinstance(decision.get("rationale"), str)
            and len(decision["rationale"].strip()) >= 20,
            "Для решения по дубликату нужно содержательное обоснование.",
        )
        if decision["decision"] == "confirmed":
            _require(
                decision.get("match_type") == "doi"
                and decision.get("golden") == "arxiv"
                and decision.get("openalex_arxiv_id") in alternative_ids,
                "Confirmed-решение должно ссылаться на выбранную OpenAlex DOI-пару.",
            )
        else:
            _require(
                decision.get("match_type") == "fuzzy_title"
                and isinstance(decision.get("demo_key"), str),
                "Rejected-решение должно ссылаться на демонстрационную fuzzy-пару.",
            )

    scenarios = manifest.get("demo_scenarios")
    _require(
        isinstance(scenarios, dict) and set(scenarios) == EXPECTED_SCENARIOS,
        "Набор демонстрационных сценариев неполон.",
    )
    demo_keys: set[str] = set()
    for name, scenario in scenarios.items():
        _require(isinstance(scenario, dict), f"Некорректный сценарий {name}.")
        _require(
            _validate_arxiv_id(scenario.get("source_id")) in primary_set,
            f"Источник сценария {name} отсутствует в основном наборе.",
        )
        demo_key = scenario.get("demo_key")
        _require(
            isinstance(demo_key, str) and demo_key and demo_key not in demo_keys,
            "demo_key сценариев должны быть непустыми и уникальными.",
        )
        demo_keys.add(demo_key)
        if name == "dark_retention_report":
            age_days = scenario.get("age_days")
            _require(
                isinstance(age_days, int) and 181 <= age_days <= 3650,
                "Возраст dark-сценария должен быть от 181 до 3650 дней.",
            )
    rejected = next(item for item in decisions if item["decision"] == "rejected")
    _require(
        rejected["demo_key"] == scenarios["fuzzy_rejected_report"]["demo_key"]
        and rejected["arxiv_id"] == scenarios["fuzzy_rejected_report"]["source_id"],
        "Rejected-решение не соответствует fuzzy-сценарию.",
    )
    return manifest


def load_demo_manifest(path: str | Path) -> dict[str, Any]:
    manifest_path = Path(path)
    _require(
        manifest_path.is_file() and manifest_path.stat().st_size <= MAX_MANIFEST_BYTES,
        "Manifest отсутствует или превышает 1 МБ.",
    )
    try:
        value = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise DemoManifestError("Не удалось прочитать JSON manifest.") from exc
    return validate_demo_manifest(value)


def manifest_primary_ids(
    manifest: dict[str, Any], *, limit: int | None = None
) -> list[str]:
    ids = [
        item
        for department in manifest["departments"].values()
        for item in department["ids"]
    ]
    if limit is not None:
        _require(1 <= limit <= len(ids), "Smoke-лимит вне диапазона manifest.")
        return ids[:limit]
    return ids


def manifest_previous_version_ids(manifest: dict[str, Any]) -> list[str]:
    result = []
    for family in manifest["version_families"]:
        primary_version = split_arxiv_id(family["primary_id"])[1]
        result.extend(
            f"{family['base_id']}v{version}"
            for version in family["selected_versions"]
            if version != primary_version
        )
    return result
