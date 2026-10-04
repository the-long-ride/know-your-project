"""Angular/JS translation files (assets/i18n/nb.json etc.) -> translation facts, no LLM.

Only translation files are ever collected (see is_translation_json_path):
other JSON is configuration, which is neither worth nor safe to send to the
LLM.
"""

import json
from collections.abc import Iterator
from typing import Any

from know_your_project.domain.artifacts import FactCandidate, SourceArtifact
from know_your_project.extraction.models import DeterministicFacts

from ._common import DEFAULT_CULTURE, culture_of, git_provenance, make_fact, split_path
from .resx import translation_predicate

JSON_SUFFIX = ".json"
# Directory names that, anywhere in a path, mark the JSON below them as
# translations.
TRANSLATION_DIRECTORIES = frozenset({
    "i18n", "l10n", "locale", "locales", "translations", "translation", "lang", "langs",
    "languages",
})


def _stem(name: str) -> str:
    return name[: -len(JSON_SUFFIX)]


def is_translation_json_path(path: str) -> bool:
    lower = path.casefold()
    if not lower.endswith(JSON_SUFFIX):
        return False
    parts = split_path(lower)
    if not parts:
        return False
    return (
        culture_of(_stem(parts[-1])) is not None
        or any(part in TRANSLATION_DIRECTORIES for part in parts[:-1])
    )


def culture_for(path: str) -> str:
    """The file name's culture (nb.json), else its folder's (i18n/nb/invoice.json)."""
    parts = split_path(path)
    for candidate in (_stem(parts[-1]), *(reversed(parts[:-1]))):
        culture = culture_of(candidate)
        if culture is not None:
            return culture
        if candidate.casefold() in TRANSLATION_DIRECTORIES:
            break
    return DEFAULT_CULTURE


def _flatten(node: Any, prefix: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _flatten(value, f"{prefix}.{key}" if prefix else str(key))
    elif isinstance(node, str) and prefix:
        yield prefix, node


class TranslationJsonParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return bool(artifact.path and is_translation_json_path(artifact.path))

    def parse(self, artifact: SourceArtifact) -> DeterministicFacts:
        if artifact.path is None:
            raise ValueError("translation file path required")
        try:
            document = json.loads(artifact.content.lstrip("﻿"))
        except ValueError:
            return DeterministicFacts()
        predicate = translation_predicate(culture_for(artifact.path))
        provenance = git_provenance(artifact)
        facts: list[FactCandidate | None] = [
            make_fact(key, predicate, text, provenance) for key, text in _flatten(document)
        ]
        return DeterministicFacts(facts=[f for f in facts if f is not None])
