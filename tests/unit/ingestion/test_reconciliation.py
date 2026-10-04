from unittest.mock import AsyncMock

from know_your_project.extraction.converters import DocumentConverters
from know_your_project.ingestion.models import ChangedFile, GitFile, blob_fingerprint
from know_your_project.ingestion.reconciliation import ReconciliationService


async def test_markdown_and_html_are_classified_before_pipeline() -> None:
    client = AsyncMock()
    client.changed_files.return_value = [
        ChangedFile(path="/docs/spec.md", change_type="edit", object_id="1" * 40),
        ChangedFile(path="/mockups/retry.html", change_type="edit", object_id="2" * 40),
    ]
    client.file_text.side_effect = ["# Spec", "<button>Retry</button>"]
    svc = ReconciliationService(client=client, checkpoints=AsyncMock(), pipeline=AsyncMock())
    pending = await svc.collect_git_artifacts("p", "r", "a" * 40, "b" * 40)
    artifacts = [await p.load() for p in pending]
    assert [a.kind for a in artifacts] == ["document", "html"]


async def test_deleted_source_is_emitted_as_deleted_artifact_without_fetching_content() -> None:
    client = AsyncMock()
    client.changed_files.return_value = [
        ChangedFile(path="/src/OldService.cs", change_type="delete"),
    ]
    svc = ReconciliationService(client=client, checkpoints=AsyncMock(), pipeline=AsyncMock())
    pending = await svc.collect_git_artifacts("p", "r", "a" * 40, "b" * 40)
    assert len(pending) == 1
    artifact = await pending[0].load()
    assert artifact.deleted is True
    client.file_text.assert_not_awaited()


async def test_collection_downloads_nothing_until_an_artifact_is_loaded() -> None:
    """Finished files are skipped by blob id, so a resumed sync must not pay
    to download them first; unsupported files are dropped without a fetch."""
    client = AsyncMock()
    client.list_files.return_value = [
        GitFile(path="/src/App.cs", object_id="1" * 40),
        GitFile(path="/image.png", object_id="2" * 40),
    ]
    client.file_text.return_value = "class App {}"
    svc = ReconciliationService(client=client, checkpoints=AsyncMock(), pipeline=AsyncMock())

    pending = await svc.collect_full_artifacts("p", "r", "b" * 40)

    client.file_text.assert_not_awaited()
    assert [p.fingerprint for p in pending] == [blob_fingerprint("1" * 40)]
    artifact = await pending[0].load()
    assert artifact.content == "class App {}"
    client.file_text.assert_awaited_once_with("r", "/src/App.cs", "b" * 40)


class _FakeConverter:
    def __init__(self, suffixes: tuple[str, ...], output: str) -> None:
        self.suffixes = suffixes
        self._output = output

    async def convert(self, data: bytes, name: str) -> str:
        return self._output


async def test_converted_files_are_collected_and_converted() -> None:
    client = AsyncMock()
    client.list_files.return_value = [GitFile(path="/docs/Budget.xlsx", object_id="1" * 40)]
    client.file_bytes.return_value = b"xlsx-bytes"
    converters = DocumentConverters([_FakeConverter((".xlsx",), "## Sheet")])
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(), converters=converters
    )

    pending = await svc.collect_full_artifacts("p", "r", "b" * 40)
    artifact = await pending[0].load()

    assert pending[0].fingerprint == blob_fingerprint("1" * 40)
    assert artifact.kind == "document"
    assert artifact.content == "## Sheet"
    client.file_bytes.assert_awaited_once_with("r", "/docs/Budget.xlsx", "b" * 40)
    client.file_text.assert_not_awaited()


async def test_converted_suffixes_match_case_insensitively() -> None:
    client = AsyncMock()
    client.list_files.return_value = [GitFile(path="/img/Diagram.PNG", object_id="1" * 40)]
    converters = DocumentConverters([_FakeConverter((".png",), "a diagram")])
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(), converters=converters
    )

    assert len(await svc.collect_full_artifacts("p", "r", "b" * 40)) == 1


async def test_binary_files_ignored_when_conversion_disabled() -> None:
    client = AsyncMock()
    client.list_files.return_value = [GitFile(path="/docs/Budget.xlsx", object_id="1" * 40)]
    svc = ReconciliationService(client=client, checkpoints=AsyncMock(), pipeline=AsyncMock())

    assert await svc.collect_full_artifacts("p", "r", "b" * 40) == []


async def test_deleted_converted_file_loads_empty_without_fetching() -> None:
    client = AsyncMock()
    client.changed_files.return_value = [
        ChangedFile(path="/docs/Budget.xlsx", change_type="delete"),
    ]
    converters = DocumentConverters([_FakeConverter((".xlsx",), "## Sheet")])
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(), converters=converters
    )

    pending = await svc.collect_git_artifacts("p", "r", "a" * 40, "b" * 40)
    artifact = await pending[0].load()

    assert artifact.deleted is True
    assert artifact.content == ""
    client.file_bytes.assert_not_awaited()
    client.file_text.assert_not_awaited()
