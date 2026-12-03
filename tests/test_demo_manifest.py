import copy
import json
from pathlib import Path

import pytest

from app.services.imports.demo_manifest import (
    DemoManifestError,
    load_demo_manifest,
    manifest_previous_version_ids,
    manifest_primary_ids,
    validate_demo_manifest,
)

MANIFEST_PATH = (
    Path(__file__).resolve().parent.parent / "demo" / "catalog_manifest.json"
)


@pytest.fixture
def demo_manifest() -> dict:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def test_real_manifest_has_expected_composition(demo_manifest: dict) -> None:
    manifest = validate_demo_manifest(demo_manifest)

    ids = manifest_primary_ids(manifest)
    assert len(ids) == 220
    assert len(set(ids)) == 220
    assert len(manifest["departments"]) == 4
    assert all(len(item["ids"]) == 55 for item in manifest["departments"].values())
    assert len(manifest["version_families"]) == 12
    assert len(manifest_previous_version_ids(manifest)) == 12
    assert (
        sum(len(item["selected_versions"]) for item in manifest["version_families"])
        == 24
    )
    assert len(manifest["openalex"]["alternatives"]) == 25


def test_manifest_rejects_unplanned_duplicate_ids(demo_manifest: dict) -> None:
    manifest = copy.deepcopy(demo_manifest)
    first = manifest["departments"]["Анализ данных"]["ids"][0]
    manifest["departments"]["Физика и астрономия"]["ids"][0] = first

    with pytest.raises(DemoManifestError, match="не должны повторяться"):
        validate_demo_manifest(manifest)


def test_manifest_checks_version_ranges(demo_manifest: dict) -> None:
    manifest = copy.deepcopy(demo_manifest)
    manifest["version_families"] = manifest["version_families"][:9]

    with pytest.raises(DemoManifestError, match="10–15"):
        validate_demo_manifest(manifest)


def test_manifest_rejects_secrets(demo_manifest: dict) -> None:
    manifest = copy.deepcopy(demo_manifest)
    manifest["demo_password"] = "not-allowed"

    with pytest.raises(DemoManifestError, match="секрет"):
        validate_demo_manifest(manifest)


def test_manifest_rejects_html_instead_of_pdf_url(demo_manifest: dict) -> None:
    manifest = copy.deepcopy(demo_manifest)
    manifest["openalex"]["alternatives"][0]["pdf_url"] = "not-a-url"

    with pytest.raises(DemoManifestError, match="HTTPS URL"):
        validate_demo_manifest(manifest)


def test_load_and_smoke_limit_do_not_require_running_full_import() -> None:
    manifest = load_demo_manifest(MANIFEST_PATH)

    assert len(manifest_primary_ids(manifest, limit=3)) == 3
    with pytest.raises(DemoManifestError, match="Smoke-лимит"):
        manifest_primary_ids(manifest, limit=0)


def test_ci_does_not_run_full_demo_or_external_import() -> None:
    workflow = (
        MANIFEST_PATH.parent.parent / ".github" / "workflows" / "tests.yml"
    ).read_text(encoding="utf-8")

    assert "scripts.import_demo" not in workflow
    assert "import_sources" not in workflow
    assert "pytest -q" in workflow


def test_demo_artifacts_are_excluded_from_git() -> None:
    ignore_patterns = set(
        (MANIFEST_PATH.parent.parent / ".gitignore")
        .read_text(encoding="utf-8")
        .splitlines()
    )

    assert {".env", "storage/", "/backups/", "volumes/", "*.pdf", "*.tar.gz"} <= (
        ignore_patterns
    )
