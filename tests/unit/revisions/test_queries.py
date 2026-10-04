from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from know_your_project.domain.environments import Environment
from know_your_project.domain.ids import ProjectId, ReleaseId
from know_your_project.domain.queries import ReleaseComparisonQuery, ReleaseKnowledgeQuery
from know_your_project.knowledge.dto import KnowledgeResult
from know_your_project.revisions.models import Release
from know_your_project.revisions.queries import ReleaseQueryService

_PROD = Environment(name="PROD", ref="refs/heads/main", mode="release")
_DEV = Environment(name="DEV", ref="refs/heads/develop", mode="head")
_ENVIRONMENTS = (_PROD, _DEV)


def _service(repository: object, store: object) -> ReleaseQueryService:
    return ReleaseQueryService(repository, store, _ENVIRONMENTS)  # type: ignore[arg-type]


async def test_release_query_resolves_release_to_effective_time() -> None:
    repository = AsyncMock()
    repository.search.return_value = []
    store = AsyncMock()
    store.get_release.return_value = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    service = _service(repository, store)
    await service.search(ReleaseKnowledgeQuery(
        project_id=ProjectId("p"), text="retry", release_id=ReleaseId("v1")
    ))
    query = repository.search.await_args_list[0].args[0]
    assert query.as_of == datetime(2026, 9, 1, tzinfo=UTC)


async def test_default_query_targets_latest_ready_release() -> None:
    repository = AsyncMock()
    repository.search.return_value = []
    store = AsyncMock()
    store.get_latest_release.return_value = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v2"), tag="v2",
        commit_sha="b" * 40, effective_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    service = _service(repository, store)
    await service.search(ReleaseKnowledgeQuery(project_id=ProjectId("p"), text="retry"))
    query = repository.search.await_args_list[0].args[0]
    assert query.as_of == datetime(2026, 9, 2, tzinfo=UTC)
    assert query.scope == "release"


async def test_project_work_item_knowledge_is_included_with_release_knowledge() -> None:
    release_result = KnowledgeResult(id="release-fact", summary="Payment retries 3 times")
    project_result = KnowledgeResult(id="pbi-fact", summary="PBI 42 requires payment retry")
    repository = AsyncMock()
    repository.search.side_effect = [[release_result], [project_result]]
    store = AsyncMock()
    store.get_latest_release.return_value = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v2"), tag="v2",
        commit_sha="b" * 40, effective_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    service = _service(repository, store)

    results = await service.search(
        ReleaseKnowledgeQuery(project_id=ProjectId("p"), text="payment retry")
    )

    assert [call.args[0].scope for call in repository.search.await_args_list] == [
        "release",
        "project",
    ]
    assert [result.id for result in results] == ["release-fact", "pbi-fact"]


async def test_head_environment_searches_its_branch_tip_with_no_as_of() -> None:
    """DEV tracks every commit on develop, so it answers from the branch tip
    and must not consult releases at all."""
    repository = AsyncMock()
    repository.search.return_value = []
    store = AsyncMock()
    service = _service(repository, store)

    await service.search(ReleaseKnowledgeQuery(
        project_id=ProjectId("p"), text="retry", environment="DEV"
    ))

    query = repository.search.await_args_list[0].args[0]
    assert query.scope == "branch:refs/heads/develop"
    assert query.as_of is None
    store.get_release.assert_not_awaited()
    store.get_latest_release.assert_not_awaited()


async def test_release_environment_anchors_to_its_own_latest_release() -> None:
    """PROD must ask for the latest release that reached PROD, not the latest
    release overall — a tag that only exists on a development branch is not in
    production."""
    repository = AsyncMock()
    repository.search.return_value = []
    store = AsyncMock()
    store.get_latest_release.return_value = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v2"), tag="v2",
        commit_sha="b" * 40, effective_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    service = _service(repository, store)

    await service.search(ReleaseKnowledgeQuery(
        project_id=ProjectId("p"), text="retry", environment="PROD"
    ))

    store.get_latest_release.assert_awaited_once_with(ProjectId("p"), "PROD")


async def test_pinning_a_release_on_a_head_environment_is_rejected() -> None:
    service = _service(AsyncMock(), AsyncMock())
    with pytest.raises(ValueError, match="has no releases"):
        await service.search(ReleaseKnowledgeQuery(
            project_id=ProjectId("p"), text="retry",
            environment="DEV", release_id=ReleaseId("v1"),
        ))


async def test_unknown_environment_is_rejected_and_names_the_configured_ones() -> None:
    service = _service(AsyncMock(), AsyncMock())
    with pytest.raises(KeyError, match="PROD, DEV"):
        await service.search(ReleaseKnowledgeQuery(
            project_id=ProjectId("p"), text="retry", environment="QA"
        ))


async def test_omitting_the_environment_answers_about_the_first_configured_one() -> None:
    """An unqualified question should be about production, not about whichever
    branch happened to move most recently."""
    repository = AsyncMock()
    repository.search.return_value = []
    store = AsyncMock()
    store.get_latest_release.return_value = None
    service = _service(repository, store)

    await service.search(ReleaseKnowledgeQuery(project_id=ProjectId("p"), text="retry"))

    store.get_latest_release.assert_awaited_once_with(ProjectId("p"), "PROD")


async def test_compare_releases_rejects_an_unknown_release() -> None:
    repository = AsyncMock()
    store = AsyncMock()
    store.get_release.side_effect = [None, Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v2"), tag="v2",
        commit_sha="b" * 40, effective_at=datetime(2026, 9, 2, tzinfo=UTC),
    )]
    service = _service(repository, store)

    with pytest.raises(KeyError):
        await service.compare(ReleaseComparisonQuery(
            project_id=ProjectId("p"), from_release=ReleaseId("missing"), to_release=ReleaseId("v2")
        ))
    repository.search.assert_not_awaited()


async def test_compare_releases_uses_exact_snapshots_not_semantic_search() -> None:
    from know_your_project.domain.artifacts import Provenance
    from know_your_project.domain.ids import ArtifactId
    from know_your_project.domain.queries import ReleaseComparisonQuery
    from know_your_project.revisions.models import FactVersion

    def version(value: str, release: str) -> FactVersion:
        return FactVersion(
            edge_uuid=f"e-{release}", artifact_id=ArtifactId("payment"), scope="release",
            subject="PaymentRetry", predicate="max_attempts", value=value, confidence=1.0,
            valid_from=datetime(2026, 9, 1, tzinfo=UTC),
            provenance=Provenance(source_kind="git", source_id="payment", release_id=ReleaseId(release)),
        )

    repository = AsyncMock()
    store = AsyncMock()
    store.get_release_snapshot.side_effect = [[version("3", "v1")], [version("5", "v2")]]
    service = _service(repository, store)
    result = await service.compare(ReleaseComparisonQuery(
        project_id=ProjectId("p"), from_release=ReleaseId("v1"), to_release=ReleaseId("v2")
    ))
    assert result["changed"] == [{
        "subject": "PaymentRetry", "predicate": "max_attempts", "before": "3", "after": "5"
    }]
    repository.search.assert_not_awaited()
