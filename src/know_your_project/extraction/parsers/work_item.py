from know_your_project.domain.artifacts import Provenance, SourceArtifact
from know_your_project.extraction.models import ParsedArtifact
from know_your_project.infrastructure.logging import audit

_MAX_CHARS = 30000


class WorkItemParser:
    def supports(self, artifact: SourceArtifact) -> bool:
        return artifact.kind == "work_item"

    def parse(self, artifact: SourceArtifact) -> ParsedArtifact:
        if len(artifact.content) > _MAX_CHARS:
            # Truncation silently drops knowledge, so make it visible in the audit log.
            audit(
                "artifact_truncated",
                artifact_id=str(artifact.artifact_id), chars=len(artifact.content),
            )
        return ParsedArtifact(
            title=str(artifact.artifact_id), semantic_text=artifact.content[:_MAX_CHARS],
            provenance=Provenance(
                source_kind="work_item", source_id=str(artifact.artifact_id)
            ),
        )
