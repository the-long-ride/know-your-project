from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from graphiti_core.edges import EntityEdge
from graphiti_core.errors import EdgeNotFoundError
from graphiti_core.nodes import EntityNode

from know_your_project.domain.artifacts import Provenance
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.domain.queries import KnowledgeQuery
from know_your_project.knowledge.graphiti.repository import GraphitiKnowledgeRepository
from know_your_project.revisions.models import FactVersion, InvalidateFact, RebaseFact, UpsertFact


def _fact(**overrides: object) -> FactVersion:
    defaults: dict[str, object] = {
        "edge_uuid": "edge-1",
        "artifact_id": ArtifactId("git:r:/Payment.cs"),
        "scope": "release",
        "subject": "PaymentRetry",
        "predicate": "max_attempts",
        "value": "3",
        "confidence": 0.9,
        "valid_from": datetime(2026, 9, 1, tzinfo=UTC),
        "provenance": Provenance(source_kind="git", source_id="git:r:/Payment.cs"),
    }
    defaults.update(overrides)
    return FactVersion(**defaults)  # type: ignore[arg-type]


async def test_invalidation_updates_exact_edge_only() -> None:
    graphiti = AsyncMock()
    graphiti.driver = object()
    repo = GraphitiKnowledgeRepository(graphiti)
    edge = AsyncMock()
    edge.invalid_at = None
    edge.expired_at = None
    repo._get_edge = AsyncMock(return_value=edge)  # type: ignore[method-assign]
    at = datetime(2026, 9, 2, tzinfo=UTC)
    await repo.apply("payments", [InvalidateFact(edge_uuid="edge-1", invalid_at=at)])
    assert edge.invalid_at == at
    edge.save.assert_awaited_once()


async def test_invalidation_loads_the_stored_embedding_before_saving() -> None:
    """EntityEdge.get_by_uuid doesn't return fact_embedding, and save() writes
    it back through setRelationshipVectorProperty, which rejects a null vector:
    every invalidation failed with "'vector' must not be null" (seen on the
    first release synced after another one)."""
    graphiti = AsyncMock()
    graphiti.driver = object()
    repo = GraphitiKnowledgeRepository(graphiti)
    order: list[str] = []
    edge = AsyncMock()
    edge.load_fact_embedding.side_effect = lambda driver: order.append("load")
    edge.save.side_effect = lambda driver: order.append("save")
    repo._get_edge = AsyncMock(return_value=edge)  # type: ignore[method-assign]

    await repo.apply(
        "payments",
        [InvalidateFact(edge_uuid="edge-1", invalid_at=datetime(2026, 9, 2, tzinfo=UTC))],
    )

    edge.load_fact_embedding.assert_awaited_once_with(graphiti.driver)
    assert order == ["load", "save"]


async def test_rebase_moves_the_start_of_an_edge_and_loads_its_embedding_first() -> None:
    graphiti = AsyncMock()
    graphiti.driver = object()
    repo = GraphitiKnowledgeRepository(graphiti)
    order: list[str] = []
    edge = AsyncMock()
    edge.valid_at = datetime(1970, 1, 1, tzinfo=UTC)
    edge.load_fact_embedding.side_effect = lambda driver: order.append("load")
    edge.save.side_effect = lambda driver: order.append("save")
    repo._get_edge = AsyncMock(return_value=edge)  # type: ignore[method-assign]
    start = datetime(2026, 3, 1, tzinfo=UTC)

    await repo.apply("payments", [RebaseFact(edge_uuid="edge-1", valid_from=start)])

    assert edge.valid_at == start
    assert order == ["load", "save"]


async def test_search_projects_graph_edge_to_safe_result() -> None:
    graphiti = AsyncMock()
    graphiti.search.return_value = [SimpleNamespace(
        uuid="e1",
        fact="PaymentRetry behavior: retries failed payments",
        score=0.9,
        valid_at=datetime(2026, 9, 1, tzinfo=UTC),
        invalid_at=None,
        attributes={"source_kind": "git", "source_id": "git:r:/Payment.cs", "release_id": "v1"},
    )]
    repo = GraphitiKnowledgeRepository(graphiti)
    results = await repo.search(KnowledgeQuery(project_id=ProjectId("p"), text="retry"))
    assert results[0].summary == "PaymentRetry behavior: retries failed payments"
    assert results[0].provenance[0].source_id == "git:r:/Payment.cs"


async def test_upsert_creates_a_new_edge_when_none_exists() -> None:
    graphiti = AsyncMock()
    repo = GraphitiKnowledgeRepository(graphiti)
    repo._get_edge = AsyncMock(side_effect=EdgeNotFoundError("edge-1"))  # type: ignore[method-assign]

    with (
        patch.object(EntityNode, "generate_name_embedding", AsyncMock()),
        patch.object(EntityNode, "save", AsyncMock()) as node_save,
        patch.object(EntityEdge, "generate_embedding", AsyncMock()),
        patch.object(EntityEdge, "save", AsyncMock()) as edge_save,
    ):
        await repo.apply("payments", [UpsertFact(fact=_fact())])

    assert node_save.await_count == 2  # source + target entity nodes
    edge_save.assert_awaited_once()


async def test_upsert_refuses_to_resurrect_an_already_invalidated_edge() -> None:
    """A deterministic edge_uuid can be reproduced by re-observing the exact
    same fact content at the exact same effective_at (e.g. a force-moved or
    re-synced release tag). Since edge.save is a full property overwrite,
    blindly upserting over an already-invalidated edge would silently clear
    invalid_at/expired_at and bring back a fact history says was retired."""
    graphiti = AsyncMock()
    repo = GraphitiKnowledgeRepository(graphiti)
    existing = SimpleNamespace(invalid_at=datetime(2026, 9, 5, tzinfo=UTC))
    repo._get_edge = AsyncMock(return_value=existing)  # type: ignore[method-assign]

    with (
        patch.object(EntityNode, "save", AsyncMock()) as node_save,
        patch.object(EntityEdge, "save", AsyncMock()) as edge_save,
    ):
        await repo.apply("payments", [UpsertFact(fact=_fact())])

    node_save.assert_not_awaited()
    edge_save.assert_not_awaited()


async def test_upsert_proceeds_when_existing_edge_is_still_valid() -> None:
    graphiti = AsyncMock()
    repo = GraphitiKnowledgeRepository(graphiti)
    existing = SimpleNamespace(invalid_at=None)
    repo._get_edge = AsyncMock(return_value=existing)  # type: ignore[method-assign]

    with (
        patch.object(EntityNode, "generate_name_embedding", AsyncMock()),
        patch.object(EntityNode, "save", AsyncMock()),
        patch.object(EntityEdge, "generate_embedding", AsyncMock()),
        patch.object(EntityEdge, "save", AsyncMock()) as edge_save,
    ):
        await repo.apply("payments", [UpsertFact(fact=_fact())])

    edge_save.assert_awaited_once()
