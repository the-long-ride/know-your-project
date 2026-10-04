""".NET .resx resource files -> one translation fact per key, no LLM."""

from know_your_project.domain.artifacts import FactCandidate, SourceArtifact
from know_your_project.extraction.models import DeterministicFacts

from ._common import (
    DEFAULT_CULTURE,
    culture_of,
    file_name,
    git_provenance,
    make_fact,
    parse_xml,
)

RESX_SUFFIX = ".resx"


def is_resx_path(path: str) -> bool:
    return path.casefold().endswith(RESX_SUFFIX)


def resource_set_and_culture(path: str) -> tuple[str, str]:
    """"Common.nb-NO.resx" -> ("Common", "nb-NO"); "Common.resx" -> ("Common", "default").

    The resource set is the file name without culture, which is also the
    name of the generated strongly typed class (Resources.Common.Save), so
    keys qualified by it match what templates reference.
    """
    stem = file_name(path)[: -len(RESX_SUFFIX)]
    base, _, last = stem.rpartition(".")
    culture = culture_of(last) if base else None
    if culture is None:
        return stem, DEFAULT_CULTURE
    return base, culture


def translation_predicate(culture: str) -> str:
    return f"translation [{culture}]"


class ResxParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return bool(artifact.path and is_resx_path(artifact.path))

    def parse(self, artifact: SourceArtifact) -> DeterministicFacts:
        if artifact.path is None:
            raise ValueError("resx path required")
        root = parse_xml(artifact.content)
        if root is None:
            return DeterministicFacts()
        resource_set, culture = resource_set_and_culture(artifact.path)
        provenance = git_provenance(artifact)
        facts: list[FactCandidate | None] = []
        for data in root.iter("data"):
            name = (data.get("name") or "").strip()
            # type=/mimetype= mark non-string resources: embedded images,
            # icons, ResXFileRef links to other files. Only text is a label.
            if not name or data.get("type") or data.get("mimetype"):
                continue
            key = f"{resource_set}.{name}"
            facts.append(make_fact(
                key, translation_predicate(culture), data.findtext("value") or "", provenance
            ))
            facts.append(make_fact(
                key, f"translator comment [{culture}]", data.findtext("comment") or "", provenance
            ))
        return DeterministicFacts(facts=[f for f in facts if f is not None])
