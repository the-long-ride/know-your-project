import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from know_your_project.domain.ids import ArtifactId, ProjectId, ReleaseId
from know_your_project.extraction.llm import ModelServerUnavailableError
from know_your_project.extraction.service import UnsupportedArtifactError
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.models import PendingArtifact, blob_fingerprint
from know_your_project.ingestion.pipeline import IngestionPipeline, PartialReleaseSyncError
from know_your_project.revisions.models import Release, RevisionPlan


def _artifact(name: str = "a", content: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        artifact_id=ArtifactId(name),
        observed_at=datetime(2026, 9, 1, tzinfo=UTC),
        content=content,
        deleted=False,
    )


def _pipeline(*, extraction=None, engine=None, revision_store=None, repository=None, checkpoints=None):
    extraction = extraction or AsyncMock()
    if not hasattr(extraction.extract, "side_effect") or extraction.extract.side_effect is None:
        extraction.extract.return_value = []
    engine = engine or Mock()
    engine.plan.return_value = RevisionPlan(mutations=[], active_versions=[])
    revision_store = revision_store or AsyncMock()
    revision_store.get_active_facts.return_value = []
    return IngestionPipeline(
        extraction=extraction,
        revision_engine=engine,
        revision_store=revision_store,
        repository=repository or AsyncMock(),
        checkpoints=checkpoints or AsyncMock(),
    )


async def test_checkpoint_still_advances_when_one_artifact_fails() -> None:
    """A single bad artifact must not make the whole repository
    unsynchronizable: the checkpoint advances past it, and the failure is
    recorded rather than raised."""
    repository = AsyncMock()
    repository.apply.side_effect = RuntimeError("graph failed")
    checkpoints = AsyncMock()
    pipeline = _pipeline(repository=repository, checkpoints=checkpoints)

    await pipeline.persist(
        project_id="p",
        repository_name="r",
        ref="refs/heads/main",
        sha="a" * 40,
        artifacts=[_artifact()],
        release=None,
    )

    checkpoints.set.assert_awaited_once_with("p", "r", "refs/heads/main", "a" * 40)


async def test_one_failing_artifact_does_not_block_a_later_artifact_in_the_same_batch() -> None:
    revision_store = AsyncMock()
    revision_store.get_active_facts.return_value = []
    extraction = AsyncMock()
    extraction.extract.side_effect = [RuntimeError("boom"), []]
    pipeline = _pipeline(extraction=extraction, revision_store=revision_store)

    await pipeline.persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="b" * 40,
        artifacts=[_artifact("bad"), _artifact("good")], release=None,
    )

    # Both artifacts were attempted despite the first one failing.
    assert extraction.extract.await_count == 2
    revision_store.replace_active_facts.assert_awaited_once()
    assert revision_store.replace_active_facts.await_args.args[1] == ArtifactId("good")


async def test_unsupported_artifact_leaves_its_previous_facts_untouched() -> None:
    revision_store = AsyncMock()
    revision_store.get_active_facts.return_value = []
    extraction = AsyncMock()
    extraction.extract.side_effect = UnsupportedArtifactError("no parser")
    repository = AsyncMock()
    pipeline = _pipeline(extraction=extraction, revision_store=revision_store, repository=repository)

    await pipeline.persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="c" * 40,
        artifacts=[_artifact()], release=None,
    )

    repository.apply.assert_not_awaited()
    revision_store.replace_active_facts.assert_not_awaited()


async def test_release_with_a_failed_artifact_raises_after_checkpoint_and_snapshot_are_persisted() -> None:
    """The release must not be reported ready when an artifact failed, but
    everything that *did* succeed (checkpoint, snapshot) must already be
    durable before the error surfaces — nothing here should need retrying."""
    repository = AsyncMock()
    repository.apply.side_effect = RuntimeError("graph failed")
    revision_store = AsyncMock()
    revision_store.get_active_facts.return_value = []
    checkpoints = AsyncMock()
    pipeline = _pipeline(repository=repository, revision_store=revision_store, checkpoints=checkpoints)
    release = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )

    with pytest.raises(PartialReleaseSyncError):
        await pipeline.persist(
            project_id="p", repository_name="r", ref="refs/tags/v1", sha="a" * 40,
            artifacts=[_artifact()], release=release,
        )

    revision_store.snapshot_release.assert_awaited_once_with(ProjectId("p"), ReleaseId("v1"))
    checkpoints.set.assert_awaited_once()


async def test_release_snapshot_is_created_before_checkpoint() -> None:
    repository = AsyncMock()
    revision_store = AsyncMock()
    revision_store.get_active_facts.return_value = []
    checkpoints = AsyncMock()
    calls: list[str] = []
    revision_store.snapshot_release.side_effect = lambda *a, **k: calls.append("snapshot")
    checkpoints.set.side_effect = lambda *a, **k: calls.append("checkpoint")
    pipeline = _pipeline(repository=repository, revision_store=revision_store, checkpoints=checkpoints)
    release = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )

    await pipeline.persist(
        project_id="p", repository_name="r", ref="refs/tags/v1", sha="a" * 40,
        artifacts=[_artifact()], release=release,
    )

    assert calls == ["snapshot", "checkpoint"]
    revision_store.snapshot_release.assert_awaited_once_with(ProjectId("p"), ReleaseId("v1"))
    checkpoints.set.assert_awaited_once()


async def test_persist_project_artifact_raises_on_failure() -> None:
    repository = AsyncMock()
    repository.apply.side_effect = RuntimeError("graph failed")
    revision_store = AsyncMock()
    revision_store.get_active_facts.return_value = []
    pipeline = _pipeline(repository=repository, revision_store=revision_store)

    with pytest.raises(RuntimeError):
        await pipeline.persist_project_artifact(ProjectId("p"), _artifact())


async def test_interrupted_sync_resumes_without_re_extracting_finished_artifacts(tmp_path) -> None:
    """A long backfill stopped part-way must not start over: artifacts that
    were fully applied before the stop are skipped on the next run, and only
    the rest are extracted."""
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    artifacts = [_artifact("one", "1"), _artifact("two", "2"), _artifact("three", "3")]

    extraction = AsyncMock()
    # asyncio.CancelledError is what Ctrl+C / shutdown delivers to the task;
    # it is a BaseException, so it escapes the per-artifact isolation.
    extraction.extract.side_effect = [[], asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=artifacts, release=None,
        )
    assert await checkpoints.get("p", "r", "refs/heads/main") is None

    extraction = AsyncMock()
    extraction.extract.return_value = []
    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=artifacts, release=None,
    )

    extracted = [call.args[0].artifact_id for call in extraction.extract.await_args_list]
    assert extracted == [ArtifactId("two"), ArtifactId("three")]
    assert await checkpoints.get("p", "r", "refs/heads/main") == "a" * 40


async def test_changed_content_is_re_extracted_even_if_previously_finished(tmp_path) -> None:
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    for content in ("v1", "v2"):
        extraction = AsyncMock()
        extraction.extract.return_value = []
        await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=[_artifact("one", content)], release=None,
        )
        extraction.extract.assert_awaited_once()


async def test_failed_artifact_is_retried_on_the_next_run(tmp_path) -> None:
    """Only successfully applied artifacts are remembered as finished, so a
    failure (timeout, model server down) is attempted again on resume."""
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()

    extraction = AsyncMock()
    extraction.extract.side_effect = RuntimeError("timeout")
    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=[_artifact("one", "1")], release=None,
    )

    extraction = AsyncMock()
    extraction.extract.return_value = []
    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="b" * 40,
        artifacts=[_artifact("one", "1")], release=None,
    )
    extraction.extract.assert_awaited_once()


async def test_finished_artifacts_are_tracked_per_ref(tmp_path) -> None:
    """Each release tag must get its own facts, so a file already finished
    for one ref is still processed for another."""
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    for ref in ("refs/tags/1.00", "refs/tags/1.01"):
        extraction = AsyncMock()
        extraction.extract.return_value = []
        await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref=ref, sha="a" * 40,
            artifacts=[_artifact("one", "1")], release=None,
        )
        extraction.extract.assert_awaited_once()


async def test_unavailable_model_server_stops_the_sync_without_advancing_checkpoint() -> None:
    """With the model server gone, every remaining artifact would fail in
    seconds and the checkpoint would then advance past all of them, leaving
    them never retried. Stopping instead keeps the ref resumable."""
    extraction = AsyncMock()
    extraction.extract.side_effect = ModelServerUnavailableError("down")
    checkpoints = AsyncMock()
    checkpoints.get_fingerprint.return_value = None
    pipeline = _pipeline(extraction=extraction, checkpoints=checkpoints)

    with pytest.raises(ModelServerUnavailableError):
        await pipeline.persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=[_artifact("one"), _artifact("two")], release=None,
        )

    assert extraction.extract.await_count == 1
    checkpoints.set.assert_not_awaited()


async def test_persist_logs_progress_with_counts_and_eta(tmp_path, monkeypatch) -> None:
    """A backfill can run for days; each finished artifact reports how far
    along the ref is and roughly how long is left."""
    from know_your_project.ingestion import pipeline as pipeline_module

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(pipeline_module, "audit", lambda event, **f: events.append((event, f)))
    ticks = iter([0.0, 60.0, 180.0, 180.0])
    monkeypatch.setattr(pipeline_module, "monotonic", lambda: next(ticks))

    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    done = _artifact("done", "0")
    await checkpoints.set_fingerprint(
        "p", "r", "refs/heads/main", "done", pipeline_module.content_fingerprint(done)
    )

    await _pipeline(checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=[done, _artifact("one", "1"), _artifact("two", "2")], release=None,
    )

    progress = [f for e, f in events if e == "sync_progress"]
    assert [(f["done"], f["total"]) for f in progress] == [(2, 3), (3, 3)]
    assert progress[0]["skipped"] == 1
    assert progress[0]["percent"] == 66.7
    assert progress[0]["elapsed"] == "1m00s"
    # One artifact extracted in 60s, one left to go.
    assert progress[0]["eta"] == "1m00s"
    assert progress[1]["eta"] == "0s"
    assert [e for e, _ in events if e in {"sync_started", "sync_finished"}] == [
        "sync_started", "sync_finished",
    ]



async def test_a_resume_reports_progress_while_it_skips_finished_files(
    tmp_path, monkeypatch
) -> None:
    """After a stop, thousands of files are skipped before the first new one;
    the display must move during that stretch instead of sitting at 0%."""
    from know_your_project.ingestion import pipeline as pipeline_module

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(pipeline_module, "audit", lambda event, **f: events.append((event, f)))
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    artifacts = [_artifact(f"a{i}", str(i)) for i in range(60)]
    for artifact in artifacts:
        await checkpoints.set_fingerprint(
            "p", "r", "refs/heads/main", str(artifact.artifact_id),
            pipeline_module.content_fingerprint(artifact),
        )

    await _pipeline(checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=artifacts, release=None,
    )

    progress = [f for e, f in events if e == "sync_progress"]
    assert [(f["done"], f["skipped"]) for f in progress] == [(25, 25), (50, 50)]
    assert progress[0]["eta"] == "–"


def _pending(name: str, blob: str, content: str = "") -> tuple[PendingArtifact, AsyncMock]:
    load = AsyncMock(return_value=_artifact(name, content))
    return PendingArtifact(
        artifact_id=ArtifactId(name), fingerprint=blob_fingerprint(blob), load=load
    ), load


async def test_load_failure_is_isolated_and_recorded(monkeypatch) -> None:
    """Downloading or converting a file can fail on its own; that must cost
    only that file, not the sync."""
    from know_your_project.ingestion import pipeline as pipeline_module

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(pipeline_module, "audit", lambda event, **f: events.append((event, f)))
    broken = PendingArtifact(
        artifact_id=ArtifactId("broken"),
        fingerprint=blob_fingerprint("1" * 40),
        load=AsyncMock(side_effect=RuntimeError("corrupt")),
    )
    good, good_load = _pending("good", "2" * 40, "2")
    revision_store = AsyncMock()
    checkpoints = AsyncMock()
    checkpoints.get_fingerprint.return_value = None
    checkpoints.list_failed.return_value = set()
    release = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )

    with pytest.raises(PartialReleaseSyncError):
        await _pipeline(revision_store=revision_store, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/tags/v1", sha="a" * 40,
            artifacts=[broken, good], release=release,
        )

    good_load.assert_awaited_once()
    revision_store.replace_active_facts.assert_awaited_once()
    assert revision_store.replace_active_facts.await_args.args[1] == ArtifactId("good")
    checkpoints.set_failed.assert_awaited_once_with("p", "r", "refs/tags/v1", "broken", True)
    assert ("artifact_load_failed", {
        "project_id": "p", "artifact_id": "broken", "error_type": "RuntimeError",
        "status": None,
    }) in events
    finished = next(f for e, f in events if e == "sync_finished")
    assert finished["failed"] == 1


async def test_model_server_unavailable_during_load_propagates() -> None:
    down = PendingArtifact(
        artifact_id=ArtifactId("down"),
        fingerprint=blob_fingerprint("1" * 40),
        load=AsyncMock(side_effect=ModelServerUnavailableError("down")),
    )
    checkpoints = AsyncMock()
    checkpoints.get_fingerprint.return_value = None
    checkpoints.list_failed.return_value = set()

    with pytest.raises(ModelServerUnavailableError):
        await _pipeline(checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=[down], release=None,
        )

    checkpoints.set.assert_not_awaited()


async def test_finished_pending_artifact_is_skipped_without_downloading_it(tmp_path) -> None:
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    await checkpoints.set_fingerprint(
        "p", "r", "refs/heads/main", "one", blob_fingerprint("1" * 40)
    )
    finished, finished_load = _pending("one", "1" * 40, "1")
    fresh, fresh_load = _pending("two", "2" * 40, "2")
    extraction = AsyncMock()
    extraction.extract.return_value = []

    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=[finished, fresh], release=None,
    )

    finished_load.assert_not_awaited()
    fresh_load.assert_awaited_once()
    extraction.extract.assert_awaited_once()
    assert await checkpoints.get_fingerprint(
        "p", "r", "refs/heads/main", "two"
    ) == blob_fingerprint("2" * 40)


async def test_content_hash_record_is_upgraded_to_blob_id_without_re_extracting(tmp_path) -> None:
    """Progress recorded before blob ids were used is a content hash: the
    file is downloaded once to confirm it's unchanged, then re-recorded by
    blob id so later resumes skip it without any download."""
    from know_your_project.ingestion import pipeline as pipeline_module

    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    legacy, load = _pending("one", "1" * 40, "1")
    await checkpoints.set_fingerprint(
        "p", "r", "refs/heads/main", "one",
        pipeline_module.content_fingerprint(_artifact("one", "1")),
    )
    extraction = AsyncMock()

    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=[legacy], release=None,
    )

    load.assert_awaited_once()
    extraction.extract.assert_not_awaited()
    assert await checkpoints.get_fingerprint(
        "p", "r", "refs/heads/main", "one"
    ) == blob_fingerprint("1" * 40)


async def test_previously_failed_artifacts_are_retried_after_new_work(tmp_path) -> None:
    """A resume must not spend its first minutes re-failing known-bad files
    (each can burn a full LLM timeout) before reaching unfinished work."""
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()

    extraction = AsyncMock()
    # Fails "bad", then is stopped before reaching the rest.
    extraction.extract.side_effect = [RuntimeError("timeout"), asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=[_artifact("bad", "1"), _artifact("next", "2")], release=None,
        )

    extraction = AsyncMock()
    extraction.extract.return_value = []
    await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
        project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
        artifacts=[_artifact("bad", "1"), _artifact("next", "2")], release=None,
    )

    order = [call.args[0].artifact_id for call in extraction.extract.await_args_list]
    assert order == [ArtifactId("next"), ArtifactId("bad")]
    # It succeeded this time, so it is no longer remembered as failed.
    assert await checkpoints.list_failed("p", "r", "refs/heads/main") == set()



async def test_failure_logs_how_many_attempts_the_file_has_had(tmp_path, monkeypatch) -> None:
    from know_your_project.ingestion import pipeline as pipeline_module

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(pipeline_module, "audit", lambda event, **f: events.append((event, f)))
    checkpoints = SqliteCheckpointStore(str(tmp_path / "state.db"))
    await checkpoints.initialize()
    for _ in range(2):
        extraction = AsyncMock()
        extraction.extract.side_effect = RuntimeError("bad answer")
        await _pipeline(extraction=extraction, checkpoints=checkpoints).persist(
            project_id="p", repository_name="r", ref="refs/heads/main", sha="a" * 40,
            artifacts=[_artifact("bad", "1")], release=None,
        )

    recorded = [f["attempts"] for e, f in events if e == "artifact_failure_recorded"]
    assert recorded == [1, 2]
