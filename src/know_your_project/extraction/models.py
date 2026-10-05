from pydantic import BaseModel, Field

from know_your_project.domain.artifacts import FactCandidate, Provenance
from know_your_project.infrastructure.logging import audit

MAX_SEMANTIC_CHARS = 30000


def cap_semantic_text(text: str, artifact_id: str) -> str:
    """The text a model is shown, cut to the most ParsedArtifact accepts."""
    if len(text) > MAX_SEMANTIC_CHARS:
        # Truncation silently drops knowledge, so make it visible in the audit log.
        audit("artifact_truncated", artifact_id=artifact_id, chars=len(text))
        return text[:MAX_SEMANTIC_CHARS]
    return text


class ParsedSymbol(BaseModel):
    kind: str
    name: str


class ParsedArtifact(BaseModel):
    title: str
    semantic_text: str = Field(max_length=MAX_SEMANTIC_CHARS)
    symbols: list[ParsedSymbol] = Field(default_factory=list)
    provenance: Provenance


class DeterministicFacts(BaseModel):
    """Facts a parser read straight out of a structured file (resource files,
    translation files, templates, project files), with no LLM involved.

    Returned from ArtifactParser.parse instead of a ParsedArtifact; the
    extraction service passes these through as-is. An empty list is a real
    "this file has no facts" answer, exactly like an empty LLM answer.
    """

    facts: list[FactCandidate] = Field(default_factory=list)
