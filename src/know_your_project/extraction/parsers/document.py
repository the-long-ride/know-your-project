import re

from know_your_project.domain.artifacts import Provenance, SourceArtifact
from know_your_project.extraction.models import ParsedArtifact
from know_your_project.infrastructure.logging import audit

_MAX_CHARS = 30000


class DocumentParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return artifact.kind == "document"

    def parse(self, artifact: SourceArtifact) -> ParsedArtifact:
        text = re.sub(r"\n{3,}", "\n\n", artifact.content).strip()
        if len(text) > _MAX_CHARS:
            # Truncation silently drops knowledge, so make it visible in the audit log.
            audit("artifact_truncated", artifact_id=str(artifact.artifact_id), chars=len(text))
            text = text[:_MAX_CHARS]
        return ParsedArtifact(
            title=artifact.path or str(artifact.artifact_id), semantic_text=text,
            provenance=Provenance(
                source_kind="document", source_id=str(artifact.artifact_id), path=artifact.path
            ),
        )
