from pydantic import BaseModel, Field

from know_your_project.domain.artifacts import FactCandidate, Provenance


class ParsedSymbol(BaseModel):
    kind: str
    name: str


class ParsedArtifact(BaseModel):
    title: str
    semantic_text: str = Field(max_length=30000)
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
