from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from know_your_project.domain.ids import ProjectId
from know_your_project.domain.queries import KnowledgeQuery
from know_your_project.knowledge.graphiti.repository import GraphitiKnowledgeRepository


async def test_search_scopes_the_graphiti_query_to_project_and_scope() -> None:
    """Scope must be folded into the group id passed to graphiti so the
    database narrows results *before* applying its own result-count limit,
    rather than us discarding wrong-scope edges after a limited fetch."""
    graphiti = AsyncMock()
    graphiti.search.return_value = []
    repo = GraphitiKnowledgeRepository(graphiti)

    await repo.search(KnowledgeQuery(project_id=ProjectId("p"), text="fact", scope="release"))

    assert graphiti.search.await_args.kwargs["group_ids"] == ["p::release"]


async def test_search_scopes_branch_queries_separately_from_release_queries() -> None:
    graphiti = AsyncMock()
    graphiti.search.return_value = []
    repo = GraphitiKnowledgeRepository(graphiti)

    await repo.search(KnowledgeQuery(
        project_id=ProjectId("p"), text="fact", scope="branch:refs/heads/main"
    ))

    assert graphiti.search.await_args.kwargs["group_ids"] == ["p::branch:refs/heads/main"]


async def test_search_returns_every_edge_graphiti_scoped_for_us_up_to_limit() -> None:
    graphiti = AsyncMock()
    graphiti.search.return_value = [
        SimpleNamespace(
            uuid=f"edge-{i}", fact=f"fact {i}", score=1.0 - i / 10,
            valid_at=datetime(2026, 9, 1, tzinfo=UTC), invalid_at=None,
            attributes={"source_kind": "git", "source_id": "a"},
        )
        for i in range(3)
    ]
    repo = GraphitiKnowledgeRepository(graphiti)

    results = await repo.search(
        KnowledgeQuery(project_id=ProjectId("p"), text="fact", limit=2)
    )

    assert [r.id for r in results] == ["edge-0", "edge-1"]
