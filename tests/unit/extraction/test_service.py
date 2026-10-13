from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from know_your_project.domain.artifacts import FactCandidate, Provenance, SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.converters import Redactor
from know_your_project.extraction.models import DeterministicFacts, ParsedArtifact
from know_your_project.extraction.service import ExtractionService, UnsupportedArtifactError


class _Parser:
    def supports(self, artifact):
        return True

    def parse(self, artifact):
        return ParsedArtifact(
            title=artifact.path or "Secret.cs",
            semantic_text=artifact.content,
            provenance=Provenance(source_kind="git", source_id="secret"),
        )


def _artifact() -> SourceArtifact:
    return SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId("secret"), kind="source",
        revision="1",
        content="private void HighlySensitiveImplementationSecret() {}",
        observed_at=datetime.now(UTC), path="/src/private/Secret.cs",
    )


async def test_unsupported_artifact_raises_instead_of_reporting_empty() -> None:
    # A missing parser must never be reported the same way as "genuinely zero
    # facts": the caller uses that signal to retire previously known facts,
    # and "we don't know how to parse this" says nothing about whether the
    # artifact's content changed.
    extractor = AsyncMock()
    service = ExtractionService([], extractor)
    with pytest.raises(UnsupportedArtifactError):
        await service.extract(SourceArtifact(
            project_id=ProjectId("p"), artifact_id=ArtifactId("asset"), kind="source",
            revision="1", content="SECRET", observed_at=datetime.now(UTC), path="asset.bin",
        ))
    extractor.extract.assert_not_called()


async def test_extraction_producing_no_facts_returns_an_empty_list() -> None:
    # Unlike the unsupported-artifact case above, a parser that ran and an
    # extractor that genuinely found nothing is a legitimate empty result.
    extractor = AsyncMock()
    extractor.extract.return_value = []
    service = ExtractionService([_Parser()], extractor)
    assert await service.extract(_artifact()) == []


def _artifact_with(content: str) -> SourceArtifact:
    return _artifact().model_copy(update={"content": content})


async def test_secrets_and_user_info_never_reach_the_model_by_default() -> None:
    extractor = AsyncMock()
    extractor.extract.return_value = []
    service = ExtractionService([_Parser()], extractor)

    await service.extract(_artifact_with("password=Hunter2xyz owner ola@example.no"))

    sent = extractor.extract.await_args.args[0]
    assert sent.semantic_text == "password=[secret] owner [email]"


async def test_the_model_sees_what_the_settings_allow() -> None:
    extractor = AsyncMock()
    extractor.extract.return_value = []
    service = ExtractionService(
        [_Parser()], extractor, Redactor(mask_secrets=False, mask_user_info=False)
    )

    await service.extract(_artifact_with("password=Hunter2xyz owner ola@example.no"))

    assert extractor.extract.await_args.args[0].semantic_text == (
        "password=Hunter2xyz owner ola@example.no"
    )


async def test_deleted_artifact_is_not_sent_to_llm() -> None:
    extractor = AsyncMock()
    service = ExtractionService([], extractor)
    result = await service.extract(SourceArtifact(
        project_id=ProjectId("p"), artifact_id=ArtifactId("old"), kind="source",
        revision="2", content="", observed_at=datetime.now(UTC), path="Old.cs", deleted=True,
    ))
    assert result == []
    extractor.extract.assert_not_called()


@pytest.mark.parametrize("echo_field", ["subject", "predicate", "value", "object_ref"])
async def test_verbatim_source_echo_in_any_public_fact_field_is_rejected(echo_field: str) -> None:
    extractor = AsyncMock()
    fields = {
        "subject": "Payment retry",
        "predicate": "behavior",
        "value": "Retries a failed payment",
        "object_ref": None,
    }
    fields[echo_field] = "private void HighlySensitiveImplementationSecret() {}"
    extractor.extract.return_value = [FactCandidate(
        **fields,
        confidence=1.0,
        provenance=Provenance(source_kind="git", source_id="secret"),
    )]
    service = ExtractionService([_Parser()], extractor)
    assert await service.extract(_artifact()) == []


async def test_internal_source_path_echo_is_rejected() -> None:
    extractor = AsyncMock()
    extractor.extract.return_value = [FactCandidate(
        subject="Payment retry",
        predicate="implemented_in",
        value="Implemented in /src/private/Secret.cs",
        confidence=1.0,
        provenance=Provenance(source_kind="git", source_id="secret"),
    )]
    service = ExtractionService([_Parser()], extractor)
    assert await service.extract(_artifact()) == []


async def test_internal_source_basename_echo_is_rejected() -> None:
    extractor = AsyncMock()
    extractor.extract.return_value = [FactCandidate(
        subject="Payment retry",
        predicate="implemented_in",
        value="Implemented in Secret.cs",
        confidence=1.0,
        provenance=Provenance(source_kind="git", source_id="secret"),
    )]
    service = ExtractionService([_Parser()], extractor)
    assert await service.extract(_artifact()) == []


async def test_prefixed_verbatim_source_excerpt_is_rejected() -> None:
    extractor = AsyncMock()
    extractor.extract.return_value = [FactCandidate(
        subject="Payment retry",
        predicate="implementation",
        value="Implementation: private void HighlySensitiveImplementationSecret() {}",
        confidence=1.0,
        provenance=Provenance(source_kind="git", source_id="secret"),
    )]
    service = ExtractionService([_Parser()], extractor)
    assert await service.extract(_artifact()) == []


class _DeterministicParser:
    def supports(self, artifact):
        return True

    def parse(self, artifact):
        return DeterministicFacts(facts=[FactCandidate(
            subject="Common.LongText",
            predicate="translation [nb-NO]",
            # Appears verbatim in the file, which the LLM echo filter rejects.
            value="private void HighlySensitiveImplementationSecret() {}",
            confidence=1.0,
            provenance=Provenance(source_kind="git", source_id="secret"),
        )])


async def test_deterministic_facts_skip_the_llm_and_the_echo_filter() -> None:
    extractor = AsyncMock()
    service = ExtractionService([_DeterministicParser()], extractor)
    facts = await service.extract(_artifact())
    assert [f.subject for f in facts] == ["Common.LongText"]
    extractor.extract.assert_not_called()


async def test_empty_deterministic_result_is_a_legitimate_empty_list() -> None:
    class _Empty(_DeterministicParser):
        def parse(self, artifact):
            return DeterministicFacts()

    extractor = AsyncMock()
    assert await ExtractionService([_Empty()], extractor).extract(_artifact()) == []
    extractor.extract.assert_not_called()
