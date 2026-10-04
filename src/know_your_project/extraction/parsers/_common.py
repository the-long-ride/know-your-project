"""Shared helpers for the deterministic (no-LLM) parsers."""

import re
import xml.etree.ElementTree as ET

from know_your_project.domain.artifacts import FactCandidate, Provenance, SourceArtifact

# Same cap the LLM extractor puts on a fact value (extraction/llm.py).
MAX_VALUE_LENGTH = 2000
DEFAULT_CULTURE = "default"

# ISO 639-1 language codes. A bare file name is only treated as a culture
# when its language part is a real code, so "app.json" or "env.json" never
# pass for a translation file just because they are short.
_LANGUAGES = frozenset({
    "aa", "ab", "ae", "af", "ak", "am", "an", "ar", "as", "av", "ay", "az", "ba", "be", "bg", "bh",
    "bi", "bm", "bn", "bo", "br", "bs", "ca", "ce", "ch", "co", "cr", "cs", "cu", "cv", "cy", "da",
    "de", "dv", "dz", "ee", "el", "en", "eo", "es", "et", "eu", "fa", "ff", "fi", "fj", "fo", "fr",
    "fy", "ga", "gd", "gl", "gn", "gu", "gv", "ha", "he", "hi", "ho", "hr", "ht", "hu", "hy", "hz",
    "ia", "id", "ie", "ig", "ii", "ik", "io", "is", "it", "iu", "ja", "jv", "ka", "kg", "ki", "kj",
    "kk", "kl", "km", "kn", "ko", "kr", "ks", "ku", "kv", "kw", "ky", "la", "lb", "lg", "li", "ln",
    "lo", "lt", "lu", "lv", "mg", "mh", "mi", "mk", "ml", "mn", "mr", "ms", "mt", "my", "na", "nb",
    "nd", "ne", "ng", "nl", "nn", "no", "nr", "nv", "ny", "oc", "oj", "om", "or", "os", "pa", "pi",
    "pl", "ps", "pt", "qu", "rm", "rn", "ro", "ru", "rw", "sa", "sc", "sd", "se", "sg", "si", "sk",
    "sl", "sm", "sn", "so", "sq", "sr", "ss", "st", "su", "sv", "sw", "ta", "te", "tg", "th", "ti",
    "tk", "tl", "tn", "to", "tr", "ts", "tt", "tw", "ty", "ug", "uk", "ur", "uz", "ve", "vi", "vo",
    "wa", "wo", "xh", "yi", "yo", "za", "zh", "zu",
})
_CULTURE = re.compile(r"(?P<lang>[a-z]{2})(?:[-_](?:[a-z]{4}|[a-z]{2}|\d{3}))*", re.IGNORECASE)


def culture_of(name: str) -> str | None:
    """"nb-NO" / "en" / "zh-Hans" -> itself; anything else -> None."""
    match = _CULTURE.fullmatch(name)
    if match is None or match["lang"].casefold() not in _LANGUAGES:
        return None
    return name.replace("_", "-")


def split_path(path: str) -> list[str]:
    return [part for part in path.replace("\\", "/").split("/") if part]


def file_name(path: str) -> str:
    parts = split_path(path)
    return parts[-1] if parts else path


def git_provenance(artifact: SourceArtifact) -> Provenance:
    return Provenance(
        source_kind="git", source_id=str(artifact.artifact_id),
        repository=artifact.repository, path=artifact.path, commit_sha=artifact.commit_sha,
    )


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def make_fact(
    subject: str,
    predicate: str,
    value: str,
    provenance: Provenance,
    *,
    object_ref: str | None = None,
) -> FactCandidate | None:
    """A confidence-1.0 fact, or None when any required part is blank."""
    subject, predicate = clean(subject), clean(predicate)
    value = value.strip()[:MAX_VALUE_LENGTH]
    if not (subject and predicate and value):
        return None
    return FactCandidate(
        subject=subject, predicate=predicate, value=value,
        object_ref=object_ref, confidence=1.0, provenance=provenance,
    )


_DTD = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)


def parse_xml(content: str) -> ET.Element | None:
    """Parse repository XML safely, or None if it is malformed.

    Files come from a repository, so they are untrusted. Every XML entity
    attack (billion laughs, external entities, DTD retrieval) needs a DTD;
    input carrying one is refused outright, the same policy as defusedxml's
    forbid_dtd, and resx/csproj files never legitimately contain one.
    """
    text = content.lstrip("﻿")
    if _DTD.search(text):
        return None
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def local_name(tag: str) -> str:
    """Element name without its XML namespace ("{ns}Project" -> "Project")."""
    return tag.rsplit("}", 1)[-1]
