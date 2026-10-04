from datetime import UTC, datetime

import pytest

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.parsers.i18n_json import (
    TranslationJsonParser,
    culture_for,
    is_translation_json_path,
)


def _artifact(path: str, content: str) -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId(f"git:r:{path}"), kind="source",
        revision="1", content=content, observed_at=datetime.now(UTC), path=path,
    )


@pytest.mark.parametrize("path", [
    "/web/src/assets/i18n/nb.json",
    "/web/src/assets/i18n/en-US.json",
    "/web/src/assets/i18n/invoice/nb.json",
    "/web/src/locales/nb/invoice.json",
    "/web/translations/messages.json",
    "/web/nb-NO.json",
])
def test_translation_files_are_recognised(path: str) -> None:
    assert is_translation_json_path(path)


@pytest.mark.parametrize("path", [
    "/web/package.json",
    "/web/tsconfig.json",
    "/web/angular.json",
    "/Api/appsettings.Development.json",
    "/web/src/app.json",
    "/web/src/assets/i18n/nb.ts",
])
def test_configuration_json_is_not_a_translation_file(path: str) -> None:
    assert not is_translation_json_path(path)


def test_culture_comes_from_file_name_then_folder() -> None:
    assert culture_for("/assets/i18n/nb.json") == "nb"
    assert culture_for("/assets/i18n/en_GB.json") == "en-GB"
    assert culture_for("/locales/nb/invoice.json") == "nb"
    assert culture_for("/assets/i18n/messages.json") == "default"


def test_nested_keys_are_flattened_with_dots() -> None:
    content = """{
      "common": {"save": "Lagre", "cancel": "Avbryt"},
      "invoice": {"send": "Send faktura", "count": 3, "tags": ["a"], "dialog": {"title": "Ny"}},
      "top": "Topp"
    }"""
    parsed = TranslationJsonParser().parse(_artifact("/assets/i18n/nb.json", content))
    assert {(f.subject, f.predicate, f.value) for f in parsed.facts} == {
        ("common.save", "translation [nb]", "Lagre"),
        ("common.cancel", "translation [nb]", "Avbryt"),
        ("invoice.send", "translation [nb]", "Send faktura"),
        ("invoice.dialog.title", "translation [nb]", "Ny"),
        ("top", "translation [nb]", "Topp"),
    }
    assert all(f.confidence == 1.0 for f in parsed.facts)


def test_invalid_json_yields_no_facts() -> None:
    assert TranslationJsonParser().parse(_artifact("/assets/i18n/nb.json", "{nope")).facts == []


def test_does_not_claim_configuration_json() -> None:
    assert not TranslationJsonParser().supports(_artifact("/web/package.json", "{}"))
