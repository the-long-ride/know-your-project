"""First sync indexes the newest release in full, then fills older ones in behind it."""
from datetime import UTC, datetime

import pytest

from know_your_project.domain.artifacts import FactCandidate, Provenance, SourceArtifact
from know_your_project.domain.ids import ProjectId, ReleaseId
from know_your_project.domain.queries import KnowledgeQuery
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.models import ChangedFile, GitFile, GitRef
from know_your_project.ingestion.pipeline import IngestionPipeline
from know_your_project.ingestion.reconciliation import ReconciliationService
from know_your_project.revisions.engine import RevisionEngine
from know_your_project.revisions.store import SqliteRevisionStore
from tests.integration.support import MemoryKnowledgeRepository

_SHAS = {"1.0": "1" * 40, "2.0": "2" * 40, "3.0": "3" * 40}
_DATES = {
    "1.0": datetime(2026, 1, 1, tzinfo=UTC),
    "2.0": datetime(2026, 2, 1, tzinfo=UTC),
    "3.0": datetime(2026, 3, 1, tzinfo=UTC),
}
_TREES = {
    "1.0": {"/a.md": "color=red\nsize=S", "/b.md": "mode=x"},
    "2.0": {"/a.md": "color=red\nsize=L", "/b.md": "mode=x"},
    "3.0": {"/a.md": "color=blue\nsize=L", "/b.md": "mode=x", "/c.md": "new=1"},
}
_AT = {sha: tag for tag, sha in _SHAS.items()}


class _Client:
    """Three tagged commits of a repository, and the diffs between them."""

    def __init__(self) -> None:
        self.diff_calls: list[tuple[str, str]] = []
        self.fail_diffs = False

    async def list_refs(self, repository):
        return [GitRef(name=f"refs/tags/{tag}", object_id=sha) for tag, sha in _SHAS.items()]

    async def get_commit(self, repository, sha):
        return {"committer": {"date": _DATES[_AT[sha]].isoformat()}}

    async def list_files(self, repository, sha):
        return [GitFile(path=path, object_id=f"{path}@{sha}"[:40].ljust(40, "0"))
                for path in _TREES[_AT[sha]]]

    async def file_text(self, repository, path, version):
        return _TREES[_AT[version]][path]

    async def changed_files(self, repository, base, target):
        self.diff_calls.append((_AT[base], _AT[target]))
        if self.fail_diffs:
            raise RuntimeError("diff unavailable")
        old, new = _TREES[_AT[base]], _TREES[_AT[target]]
        changes = [
            ChangedFile(path=p, change_type="edit", object_id="e" * 40)
            for p in new if p in old and new[p] != old[p]
        ]
        changes += [
            ChangedFile(path=p, change_type="add", object_id="e" * 40)
            for p in new if p not in old
        ]
        changes += [ChangedFile(path=p, change_type="delete") for p in old if p not in new]
        return changes


class _Extraction:
    """`key=value` lines become facts about the file."""

    async def extract(self, artifact: SourceArtifact) -> list[FactCandidate]:
        if artifact.deleted:
            return []
        return [
            FactCandidate(
                subject=artifact.path or "", predicate=key, value=value, confidence=1.0,
                provenance=Provenance(source_kind="git", source_id=str(artifact.artifact_id)),
            )
            for key, value in (line.split("=") for line in artifact.content.splitlines())
        ]


class _Setup:
    def __init__(self, tmp_path) -> None:
        path = str(tmp_path / "state.db")
        self.store = SqliteRevisionStore(path)
        self.checkpoints = SqliteCheckpointStore(path)
        self.repository = MemoryKnowledgeRepository()
        self.client = _Client()
        pipeline = IngestionPipeline(
            extraction=_Extraction(),  # type: ignore[arg-type]
            revision_engine=RevisionEngine(),
            revision_store=self.store,
            repository=self.repository,
            checkpoints=self.checkpoints,
        )
        self.service = ReconciliationService(
            client=self.client,  # type: ignore[arg-type]
            checkpoints=self.checkpoints, pipeline=pipeline, revision_store=self.store,
        )

    async def initialize(self) -> "_Setup":
        await self.store.initialize()
        await self.checkpoints.initialize()
        return self

    async def facts_at(self, tag: str) -> set[str]:
        results = await self.repository.search(KnowledgeQuery(
            project_id=ProjectId("p"), text=":", as_of=_DATES[tag], scope="release", limit=50,
        ))
        return {r.summary for r in results}

    async def snapshot(self, tag: str) -> set[str]:
        facts = await self.store.get_release_snapshot(ProjectId("p"), ReleaseId(tag))
        return {f"{f.subject} {f.predicate}: {f.value}" for f in facts}

    async def statuses(self) -> dict[str, str]:
        return {str(r["release_id"]): str(r["status"]) for r in await self.store.list_releases(
            ProjectId("p")
        )}


_AT_1_0 = {"/a.md color: red", "/a.md size: S", "/b.md mode: x"}
_AT_2_0 = {"/a.md color: red", "/a.md size: L", "/b.md mode: x"}
_AT_3_0 = {"/a.md color: blue", "/a.md size: L", "/b.md mode: x", "/c.md new: 1"}


@pytest.fixture
async def setup(tmp_path) -> _Setup:
    return await _Setup(tmp_path).initialize()


async def test_every_release_answers_as_it_was_after_a_first_sync(setup: _Setup) -> None:
    await setup.service.reconcile_refs("p", "repo", set())

    assert await setup.facts_at("3.0") == _AT_3_0
    assert await setup.facts_at("2.0") == _AT_2_0
    assert await setup.facts_at("1.0") == _AT_1_0
    assert await setup.statuses() == {"1.0": "ready", "2.0": "ready", "3.0": "ready"}


async def test_release_snapshots_match_what_each_release_contained(setup: _Setup) -> None:
    await setup.service.reconcile_refs("p", "repo", set())

    assert await setup.snapshot("3.0") == _AT_3_0
    assert await setup.snapshot("2.0") == _AT_2_0
    assert await setup.snapshot("1.0") == _AT_1_0


async def test_the_newest_release_is_diffed_against_nothing_and_older_ones_against_their_successor(
    setup: _Setup,
) -> None:
    await setup.service.reconcile_refs("p", "repo", set())

    assert setup.client.diff_calls == [("3.0", "2.0"), ("2.0", "1.0")]
    releases = {r.release_id: r for r in [
        await setup.store.get_release(ProjectId("p"), ReleaseId(tag)) for tag in _SHAS
    ] if r is not None}
    # Predecessors follow the dates even though 2.0 was indexed after 3.0.
    assert releases[ReleaseId("3.0")].predecessor == "2.0"
    assert releases[ReleaseId("2.0")].predecessor == "1.0"
    assert releases[ReleaseId("1.0")].predecessor is None


async def test_the_newest_release_is_queryable_before_older_ones_are_filled_in(
    setup: _Setup,
) -> None:
    setup.client.fail_diffs = True
    with pytest.raises(RuntimeError):
        await setup.service.reconcile_refs("p", "repo", set())

    latest = await setup.store.get_latest_release(ProjectId("p"))
    assert latest is not None and latest.release_id == "3.0"
    assert await setup.facts_at("3.0") == _AT_3_0
    assert (await setup.statuses())["2.0"] == "failed"


async def test_an_interrupted_fill_in_resumes_without_redoing_the_newest_release(
    setup: _Setup,
) -> None:
    setup.client.fail_diffs = True
    with pytest.raises(RuntimeError):
        await setup.service.reconcile_refs("p", "repo", set())
    setup.client.fail_diffs = False
    setup.client.diff_calls.clear()

    await setup.service.reconcile_refs("p", "repo", set())

    assert await setup.facts_at("2.0") == _AT_2_0
    assert await setup.facts_at("1.0") == _AT_1_0
    assert await setup.facts_at("3.0") == _AT_3_0
    assert setup.client.diff_calls == [("3.0", "2.0"), ("2.0", "1.0")]


async def test_a_second_sync_changes_nothing(setup: _Setup) -> None:
    await setup.service.reconcile_refs("p", "repo", set())
    setup.client.diff_calls.clear()

    await setup.service.reconcile_refs("p", "repo", set())

    assert setup.client.diff_calls == []
    assert await setup.facts_at("2.0") == _AT_2_0
    assert await setup.facts_at("1.0") == _AT_1_0


async def test_a_single_release_is_indexed_without_any_fill_in(setup: _Setup) -> None:
    async def only_newest(repository):
        return [GitRef(name="refs/tags/3.0", object_id=_SHAS["3.0"])]

    setup.client.list_refs = only_newest  # type: ignore[method-assign]
    await setup.service.reconcile_refs("p", "repo", set())

    assert await setup.store.get_release_anchors(ProjectId("p")) == {}
    assert await setup.facts_at("3.0") == _AT_3_0
