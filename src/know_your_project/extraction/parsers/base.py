from typing import Protocol

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.extraction.models import DeterministicFacts, ParsedArtifact


class ArtifactParser(Protocol):
    def supports(self, artifact: SourceArtifact) -> bool: ...

    # A ParsedArtifact is sent to the LLM extractor; DeterministicFacts are
    # final and skip the LLM entirely.
    def parse(self, artifact: SourceArtifact) -> ParsedArtifact | DeterministicFacts: ...
