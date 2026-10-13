from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from know_your_project.domain.ids import ProjectId, ReleaseId
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.models import ChangedFile, GitFile, GitRef
from know_your_project.ingestion.reconciliation import ReconciliationService
from know_your_project.revisions.models import Release
from know_your_project.revisions.store import SqliteRevisionStore


async def test_initial_branch_sync_backfills_supported_repository_files() -> None:
    client = AsyncMock()
    client.list_files.return_value = [
        GitFile(path="/src/App.cs", object_id="1" * 40),
        GitFile(path="/README.md", object_id="2" * 40),
        GitFile(path="/image.png", object_id="3" * 40),
    ]
    client.file_text.side_effect = ["class App {}", "# Readme"]
    pipeline = AsyncMock()
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    await svc.sync_ref("p", "r", "refs/heads/main", None, "b" * 40)

    persisted = pipeline.persist.await_args.kwargs
    loaded = [await pending.load() for pending in persisted["artifacts"]]
    assert [a.path for a in loaded] == ["/src/App.cs", "/README.md"]
    assert persisted["release"] is None


async def test_release_tag_uses_previous_release_commit_and_records_release() -> None:
    client = AsyncMock()
    client.get_commit.return_value = {
        "committer": {"date": "2026-09-12T01:02:03Z"}
    }
    client.changed_files.return_value = [ChangedFile(path="/src/App.cs", change_type="edit")]
    client.file_text.return_value = "class App {}"
    store = AsyncMock()
    store.get_release.return_value = None  # no existing row: this is a first sync
    store.get_latest_release.return_value = Release(
        project_id="p",
        release_id="v1.0.0",
        tag="v1.0.0",
        commit_sha="a" * 40,
        effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    pipeline = AsyncMock()
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=pipeline, revision_store=store
    )

    await svc.sync_ref("p", "r", "refs/tags/v1.1.0", "0" * 40, "b" * 40)

    release = pipeline.persist.await_args.kwargs["release"]
    assert release.release_id == "v1.1.0"
    assert release.predecessor == "v1.0.0"
    client.changed_files.assert_awaited_once_with("r", "a" * 40, "b" * 40)
    store.set_release_status.assert_any_await("p", "v1.1.0", "ready")


async def test_sync_ref_is_a_no_op_when_new_sha_already_checkpointed() -> None:
    """Guards against webhook replay: reprocessing an already-applied update
    must not touch the pipeline or the client at all."""
    client = AsyncMock()
    pipeline = AsyncMock()
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "b" * 40
    checkpoints.retryable_failures.return_value = frozenset()
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    await svc.sync_ref("p", "r", "refs/heads/main", "a" * 40, "b" * 40)

    pipeline.persist.assert_not_awaited()
    client.changed_files.assert_not_awaited()
    client.list_files.assert_not_awaited()


async def test_sync_ref_uses_checkpoint_not_webhook_supplied_old_sha_as_diff_base() -> None:
    """The diff base must come from our own checkpoint, not from a value the
    webhook payload claims, so a stale/forged old_sha cannot steer which
    commit range gets diffed."""
    client = AsyncMock()
    client.changed_files.return_value = []
    pipeline = AsyncMock()
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "known" + "c" * 35

    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    await svc.sync_ref("p", "r", "refs/heads/main", "attacker" + "d" * 32, "b" * 40)

    client.changed_files.assert_awaited_once_with("r", "known" + "c" * 35, "b" * 40)


async def test_re_syncing_an_already_ready_tag_keeps_its_original_predecessor(tmp_path) -> None:
    """A force-moved or redelivered tag push must not recompute the
    predecessor from "current latest ready release", because by the time of
    the re-sync that could resolve to the release itself — making it its
    own predecessor and permanently emptying its release-changes diff."""
    db_path = str(tmp_path / "state.db")
    revision_store = SqliteRevisionStore(db_path)
    await revision_store.initialize()
    checkpoints = SqliteCheckpointStore(db_path)
    await checkpoints.initialize()

    for tag, sha in (("v1.0.0", "a" * 40), ("v1.1.0", "b" * 40)):
        release = Release(
            project_id=ProjectId("p"), release_id=ReleaseId(tag), tag=tag,
            commit_sha=sha, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
            predecessor=ReleaseId("v1.0.0") if tag == "v1.1.0" else None,
        )
        await revision_store.save_release(release)
        await revision_store.set_release_status(ProjectId("p"), ReleaseId(tag), "ready")
    # v1.1.0 is now ready and latest, exactly the state a re-sync starts from.

    client = AsyncMock()
    client.get_commit.return_value = {"committer": {"date": "2026-09-12T01:02:03Z"}}
    client.changed_files.return_value = []
    pipeline = AsyncMock()
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=revision_store
    )

    await svc.sync_ref("p", "r", "refs/tags/v1.1.0", None, "b" * 40)

    release = pipeline.persist.await_args.kwargs["release"]
    assert release.release_id == "v1.1.0"
    assert release.predecessor == "v1.0.0"  # unchanged, not "v1.1.0" (itself)


async def test_retrying_a_partial_release_keeps_its_original_predecessor(tmp_path) -> None:
    """A release that finished with failed files is "partial", not "ready". A
    retry used to look for an existing record among ready releases only, find
    none, and take the latest ready-or-partial release as its predecessor:
    itself."""
    db_path = str(tmp_path / "state.db")
    revision_store = SqliteRevisionStore(db_path)
    await revision_store.initialize()
    checkpoints = SqliteCheckpointStore(db_path)
    await checkpoints.initialize()
    for tag, sha, status in (("v1.0.0", "a" * 40, "ready"), ("v1.1.0", "b" * 40, "partial")):
        await revision_store.save_release(Release(
            project_id=ProjectId("p"), release_id=ReleaseId(tag), tag=tag, commit_sha=sha,
            effective_at=datetime(2026, 9, 1 if tag == "v1.0.0" else 2, tzinfo=UTC),
            predecessor=ReleaseId("v1.0.0") if tag == "v1.1.0" else None,
        ))
        await revision_store.set_release_status(ProjectId("p"), ReleaseId(tag), status)

    client = AsyncMock()
    client.get_commit.return_value = {"committer": {"date": "2026-09-02T00:00:00Z"}}
    client.changed_files.return_value = []
    pipeline = AsyncMock()
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=revision_store
    )

    await svc.sync_ref("p", "r", "refs/tags/v1.1.0", None, "b" * 40)

    release = pipeline.persist.await_args.kwargs["release"]
    assert release.predecessor == "v1.0.0"
    client.changed_files.assert_awaited_once_with("r", "a" * 40, "b" * 40)
    stored = await revision_store.get_release(
        ProjectId("p"), ReleaseId("v1.1.0"), any_status=True
    )
    assert stored is not None and stored.predecessor == "v1.0.0"


async def test_sync_current_ref_syncs_the_resolved_commit_not_the_tag_object() -> None:
    client = AsyncMock()
    client.get_ref.return_value = GitRef(name="refs/tags/v1", object_id="c" * 40)
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "a" * 40
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=AsyncMock()
    )
    svc.sync_ref = AsyncMock()  # type: ignore[method-assign]

    await svc.sync_current_ref("p", "r", "refs/tags/v1")

    client.get_ref.assert_awaited_once_with("r", "refs/tags/v1")
    svc.sync_ref.assert_awaited_once_with("p", "r", "refs/tags/v1", "a" * 40, "c" * 40)


async def test_sync_current_ref_is_a_no_op_when_ref_no_longer_exists() -> None:
    """A tag-deletion push resolves to no ref; there is nothing to index."""
    client = AsyncMock()
    client.get_ref.return_value = None
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(), revision_store=AsyncMock()
    )
    svc.sync_ref = AsyncMock()  # type: ignore[method-assign]

    await svc.sync_current_ref("p", "r", "refs/tags/v1")

    svc.sync_ref.assert_not_awaited()



async def test_up_to_date_ref_with_recorded_failures_retries_only_those_files() -> None:
    """A finished ref is skipped by its checkpoint, so without this its
    failed files would never be attempted again."""
    client = AsyncMock()
    client.list_files.return_value = [
        GitFile(path="/src/Failed.cs", object_id="1" * 40),
        GitFile(path="/src/Fine.cs", object_id="2" * 40),
    ]
    client.file_text.return_value = "class Failed {}"
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "b" * 40
    checkpoints.retryable_failures.return_value = frozenset({
        "git:r:/src/Failed.cs", "git:r:/src/Gone.cs",
    })
    pipeline = AsyncMock()
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    await svc.sync_ref("p", "r", "refs/heads/main", None, "b" * 40)

    pending = pipeline.persist.await_args.kwargs["artifacts"]
    assert [p.artifact_id for p in pending] == ["git:r:/src/Failed.cs"]
    client.changed_files.assert_not_awaited()
    # A failed file that no longer exists at this commit has nothing to retry.
    checkpoints.set_failed.assert_awaited_once_with(
        "p", "r", "refs/heads/main", "git:r:/src/Gone.cs", False
    )


async def test_retry_pass_on_a_tag_marks_the_release_ready_when_it_succeeds() -> None:
    client = AsyncMock()
    client.list_files.return_value = [GitFile(path="/src/Failed.cs", object_id="1" * 40)]
    client.get_commit.return_value = {"committer": {"date": "2026-09-01T00:00:00Z"}}
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "b" * 40
    checkpoints.retryable_failures.return_value = frozenset({"git:r:/src/Failed.cs"})
    store = AsyncMock()
    store.get_release.return_value = Release(
        project_id="p", release_id="1.00", tag="1.00", commit_sha="b" * 40,
        effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=store
    )

    await svc.sync_ref("p", "r", "refs/tags/1.00", None, "b" * 40)

    store.set_release_status.assert_any_await("p", "1.00", "ready")


async def test_reconcile_refs_continues_past_a_partially_failed_release() -> None:
    """One release with a bad file must not stop every later tag, branch
    and the work items from syncing."""
    from know_your_project.ingestion.pipeline import PartialReleaseSyncError

    client = _dated_client({"1.00": "2023-09-13", "1.01": "2023-09-21"})
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(),
        revision_store=_store_with_releases(),
    )
    calls: list[str] = []

    async def sync_ref(project, repository, ref, old_sha, new_sha):
        calls.append(ref)
        if ref == "refs/tags/1.00":
            raise PartialReleaseSyncError("1 artifact failed")

    svc.sync_ref = sync_ref  # type: ignore[method-assign]
    await svc.reconcile_refs("p", "r", set())

    assert calls == ["refs/tags/1.00", "refs/tags/1.01"]


def _store_with_releases() -> AsyncMock:
    """A revision store that already holds a release and no newest-first
    anchors: releases are indexed oldest first, each on top of the last."""
    store = AsyncMock()
    store.get_release_anchors.return_value = {}
    store.get_latest_release.return_value = Release(
        project_id="p", release_id="0.1", tag="0.1", commit_sha="a" * 40,
        effective_at=datetime(2020, 1, 1, tzinfo=UTC),
    )
    return store


def _dated_client(tags: dict[str, str], branches: tuple[str, ...] = ()) -> AsyncMock:
    """A client whose tags point at commits dated by the given ISO date."""
    client = AsyncMock()
    client.list_refs.return_value = [
        GitRef(name=f"refs/tags/{tag}", object_id=tag) for tag in tags
    ] + [GitRef(name=branch, object_id="h" * 40) for branch in branches]
    client.get_commit.side_effect = lambda repository, sha: {
        "committer": {"date": f"{tags[sha]}T00:00:00Z"}
    }
    return client


async def test_reconcile_refs_syncs_only_the_newest_releases_oldest_first() -> None:
    import re

    client = _dated_client({
        "1.00": "2023-09-13",
        "3.244.0": "2026-08-19",
        "3.24.0": "2026-01-10",  # alphabetically after 3.238.0, but older
        "3.238.0": "2026-06-19",
        "3.243.0-alpha.704": "2026-06-23",
        "Sprint169": "2023-08-25",
    }, branches=("refs/heads/master",))
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(),
        revision_store=_store_with_releases(),
        release_tag_pattern=re.compile(r"refs/tags/v?\d+(\.\d+){1,2}"), release_limit=2,
    )
    synced: list[str] = []

    async def sync_ref(project, repository, ref, old_sha, new_sha):
        synced.append(ref)

    svc.sync_ref = sync_ref  # type: ignore[method-assign]
    await svc.reconcile_refs("p", "r", {"refs/heads/master"})

    assert synced == ["refs/heads/master", "refs/tags/3.238.0", "refs/tags/3.244.0"]


async def test_webhook_push_of_a_non_release_tag_is_ignored() -> None:
    import re

    client = AsyncMock()
    svc = ReconciliationService(
        client=client, checkpoints=AsyncMock(), pipeline=AsyncMock(), revision_store=AsyncMock(),
        release_tag_pattern=re.compile(r"refs/tags/v?\d+(\.\d+){1,2}"),
    )
    svc.sync_ref = AsyncMock()  # type: ignore[method-assign]

    await svc.sync_current_ref("p", "r", "refs/tags/3.243.0-alpha.9")

    client.get_ref.assert_not_awaited()
    svc.sync_ref.assert_not_awaited()


async def test_release_finishing_with_failed_files_is_marked_partial() -> None:
    from know_your_project.ingestion.pipeline import PartialReleaseSyncError

    client = AsyncMock()
    client.get_commit.return_value = {"committer": {"date": "2026-09-01T00:00:00Z"}}
    client.list_files.return_value = []
    store = AsyncMock()
    store.get_release.return_value = None
    store.get_latest_release.return_value = None
    pipeline = AsyncMock()
    pipeline.persist.side_effect = PartialReleaseSyncError("2 failed")
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=store
    )

    with pytest.raises(PartialReleaseSyncError):
        await svc.sync_ref("p", "r", "refs/tags/1.0", None, "b" * 40)

    store.set_release_status.assert_any_await("p", "1.0", "partial")
    assert ("p", "1.0", "failed") not in [c.args for c in store.set_release_status.await_args_list]


async def test_new_release_diffs_against_a_partial_predecessor() -> None:
    client = AsyncMock()
    client.get_commit.return_value = {"committer": {"date": "2026-09-01T00:00:00Z"}}
    client.changed_files.return_value = []
    store = AsyncMock()
    store.get_release.return_value = None
    store.get_latest_release.return_value = Release(
        project_id="p", release_id="1.0", tag="1.0", commit_sha="a" * 40,
        effective_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    svc = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=store
    )

    await svc.sync_ref("p", "r", "refs/tags/1.1", None, "b" * 40)

    store.get_latest_release.assert_awaited_once_with("p", include_partial=True)
    client.changed_files.assert_awaited_once_with("r", "a" * 40, "b" * 40)
