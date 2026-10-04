from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
import respx
from httpx import Response

from know_your_project.domain.environments import Environment
from know_your_project.domain.ids import ProjectId, ReleaseId
from know_your_project.ingestion.azure_devops.client import AzureDevOpsClient
from know_your_project.ingestion.models import GitRef
from know_your_project.ingestion.reconciliation import ReconciliationService
from know_your_project.revisions.models import Release
from know_your_project.revisions.store import SqliteRevisionStore

_PROD = Environment(name="PROD", ref="refs/heads/main", mode="release")
_STAGING = Environment(name="STAGING", ref="refs/heads/staging", mode="release")
_DEV = Environment(name="DEV", ref="refs/heads/develop", mode="head")

_TAG_SHA = "a" * 40
_MAIN_HEAD = "b" * 40
_STAGING_HEAD = "c" * 40


def _release() -> Release:
    return Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1.0.0"), tag="v1.0.0",
        commit_sha=_TAG_SHA, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )


def _service(client: object, store: object, environments: tuple[Environment, ...]):
    return ReconciliationService(
        client=client,  # type: ignore[arg-type]
        checkpoints=AsyncMock(),
        pipeline=AsyncMock(),
        revision_store=store,  # type: ignore[arg-type]
        environments=environments,
    )


async def test_release_is_recorded_only_for_environments_whose_branch_contains_it() -> None:
    """A tag cut from main is in PROD. STAGING only has it once it is an
    ancestor of the staging head too, so membership is per environment."""
    client = AsyncMock()
    client.list_refs.return_value = [
        GitRef(name="refs/heads/main", object_id=_MAIN_HEAD),
        GitRef(name="refs/heads/staging", object_id=_STAGING_HEAD),
    ]
    client.is_ancestor.side_effect = lambda repo, commit, head: head == _MAIN_HEAD
    store = AsyncMock()
    service = _service(client, store, (_PROD, _STAGING, _DEV))

    await service._record_release_environments("p", "repo", _release())

    store.mark_release_environment.assert_awaited_once_with(
        ProjectId("p"), ReleaseId("v1.0.0"), "PROD"
    )


async def test_head_mode_environments_are_never_asked_about_containment() -> None:
    """DEV tracks a branch tip, not releases, so a release can't belong to it
    and we must not spend an API call asking."""
    client = AsyncMock()
    client.list_refs.return_value = [
        GitRef(name="refs/heads/develop", object_id=_MAIN_HEAD),
    ]
    store = AsyncMock()
    service = _service(client, store, (_DEV,))

    await service._record_release_environments("p", "repo", _release())

    client.is_ancestor.assert_not_awaited()
    store.mark_release_environment.assert_not_awaited()


async def test_a_release_can_reach_several_environments_at_once() -> None:
    """Once main is merged into staging both branches contain the tag, and the
    release is legitimately in both."""
    client = AsyncMock()
    client.list_refs.return_value = [
        GitRef(name="refs/heads/main", object_id=_MAIN_HEAD),
        GitRef(name="refs/heads/staging", object_id=_STAGING_HEAD),
    ]
    client.is_ancestor.return_value = True
    store = AsyncMock()
    service = _service(client, store, (_PROD, _STAGING))

    await service._record_release_environments("p", "repo", _release())

    recorded = {call.args[2] for call in store.mark_release_environment.await_args_list}
    assert recorded == {"PROD", "STAGING"}


async def test_an_environment_whose_branch_does_not_exist_is_skipped() -> None:
    client = AsyncMock()
    client.list_refs.return_value = []
    store = AsyncMock()
    service = _service(client, store, (_PROD,))

    await service._record_release_environments("p", "repo", _release())

    client.is_ancestor.assert_not_awaited()
    store.mark_release_environment.assert_not_awaited()


@respx.mock
async def test_is_ancestor_reads_the_merge_base_endpoint() -> None:
    route = respx.get(
        "https://dev.azure.com/acme/demo/_apis/git/repositories/repo/commits/"
        f"{_TAG_SHA}/mergebases"
    ).mock(return_value=Response(200, json={"value": [{"commitId": _TAG_SHA.upper()}]}))
    client = AzureDevOpsClient(
        base_url="https://dev.azure.com/acme", project="demo", token="token-123"
    )

    # The tag being its own merge base with the branch head means the branch
    # contains it. Case is normalized because Azure DevOps echoes shas back in
    # whatever case the caller used.
    assert await client.is_ancestor("repo", _TAG_SHA, _MAIN_HEAD) is True
    assert route.calls.last.request.url.params["otherCommitId"] == _MAIN_HEAD
    await client.aclose()


@respx.mock
async def test_is_ancestor_is_false_when_the_merge_base_is_an_older_commit() -> None:
    """A tag on a diverged branch shares only an older ancestor with the head,
    so it has not reached that environment."""
    respx.get(
        "https://dev.azure.com/acme/demo/_apis/git/repositories/repo/commits/"
        f"{_TAG_SHA}/mergebases"
    ).mock(return_value=Response(200, json={"value": [{"commitId": "d" * 40}]}))
    client = AzureDevOpsClient(
        base_url="https://dev.azure.com/acme", project="demo", token="token-123"
    )

    assert await client.is_ancestor("repo", _TAG_SHA, _MAIN_HEAD) is False
    await client.aclose()


async def test_latest_release_is_scoped_to_the_environment_it_reached(tmp_path) -> None:
    """The newest release overall is not PROD's release unless it got there.
    This is the bug the environment model exists to prevent."""
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    for tag, day in (("v1.0.0", 1), ("v1.1.0-rc1", 2)):
        release = Release(
            project_id=ProjectId("p"), release_id=ReleaseId(tag), tag=tag,
            commit_sha=f"{day:040x}", effective_at=datetime(2026, 9, day, tzinfo=UTC),
        )
        await store.save_release(release)
        await store.set_release_status(ProjectId("p"), ReleaseId(tag), "ready")
    # Only the older tag ever reached production; the rc stayed on staging.
    await store.mark_release_environment(ProjectId("p"), ReleaseId("v1.0.0"), "PROD")
    await store.mark_release_environment(ProjectId("p"), ReleaseId("v1.1.0-rc1"), "STAGING")

    prod = await store.get_latest_release(ProjectId("p"), "PROD")
    staging = await store.get_latest_release(ProjectId("p"), "STAGING")
    overall = await store.get_latest_release(ProjectId("p"))

    assert prod is not None and prod.release_id == "v1.0.0"
    assert staging is not None and staging.release_id == "v1.1.0-rc1"
    assert overall is not None and overall.release_id == "v1.1.0-rc1"


def test_environment_name_cannot_forge_another_partition_id() -> None:
    """The name is interpolated into the Graphiti group id, which is the
    partition the database filters on."""
    from pydantic import ValidationError

    for forged in ("PROD::release", "a/b", "with space", ""):
        with pytest.raises(ValidationError):
            Environment(name=forged, ref="refs/heads/main", mode="release")


def test_environment_ref_must_be_a_real_ref() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        Environment(name="PROD", ref="main", mode="release")
