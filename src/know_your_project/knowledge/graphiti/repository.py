from typing import Any, cast

from graphiti_core.edges import EntityEdge
from graphiti_core.errors import EdgeNotFoundError
from graphiti_core.nodes import EntityNode
from graphiti_core.utils.datetime_utils import utc_now

from know_your_project.domain.queries import KnowledgeQuery
from know_your_project.infrastructure.logging import audit
from know_your_project.knowledge.dto import KnowledgeResult, SafeProvenance
from know_your_project.revisions.models import (
    GraphMutation,
    InvalidateFact,
    RebaseFact,
    UpsertFact,
)

from .ids import entity_uuid
from .temporal import temporal_filters


def _scoped_group_id(project_id: str, scope: str) -> str:
    # graphiti's edge search filters strictly on this property (`e.group_id IN
    # $group_ids`), evaluated *before* the result-count limit is applied.
    # Folding scope into the group id lets the database itself narrow to the
    # requested scope, instead of fetching a limited, scope-mixed result set
    # and discarding non-matching rows in Python afterwards — which silently
    # starves the response whenever enough higher-ranked edges from other
    # scopes fill the database-side limit first.
    return f"{project_id}::{scope}"


class GraphitiKnowledgeRepository:
    def __init__(self, graphiti: Any) -> None:
        self._graphiti = graphiti

    async def _get_edge(self, uuid: str) -> EntityEdge:
        return cast(EntityEdge, await EntityEdge.get_by_uuid(self._graphiti.driver, uuid))

    async def apply(self, project_id: str, mutations: list[GraphMutation]) -> None:
        for mutation in mutations:
            if isinstance(mutation, InvalidateFact):
                edge = await self._get_edge(mutation.edge_uuid)
                # get_by_uuid leaves fact_embedding unloaded, and save()
                # writes it back as a vector property, which Neo4j rejects
                # when null: without this every invalidation fails.
                await edge.load_fact_embedding(self._graphiti.driver)
                edge.invalid_at = mutation.invalid_at
                edge.expired_at = utc_now()
                await edge.save(self._graphiti.driver)
                continue

            if isinstance(mutation, RebaseFact):
                edge = await self._get_edge(mutation.edge_uuid)
                await edge.load_fact_embedding(self._graphiti.driver)
                edge.valid_at = mutation.valid_from
                await edge.save(self._graphiti.driver)
                continue

            if not isinstance(mutation, UpsertFact):
                raise TypeError(type(mutation))

            fact = mutation.fact

            # `edge_uuid` is a deterministic uuid5 over the fact's content plus
            # its effective time (revisions/engine.py), so the exact same
            # fact-version reprocessed later (e.g. a force-moved or re-synced
            # release tag) reproduces the same uuid as a version that was
            # already superseded. `edge.save` is `SET e = $edge_data`, a full
            # property overwrite, so blindly upserting would silently clear
            # invalid_at/expired_at and resurrect a fact history says was
            # retired. Refuse the overwrite instead.
            try:
                existing = await self._get_edge(fact.edge_uuid)
            except EdgeNotFoundError:
                existing = None
            if existing is not None and existing.invalid_at is not None:
                audit(
                    "upsert_skipped_superseded_edge",
                    project_id=project_id,
                    edge_uuid=fact.edge_uuid,
                )
                continue

            target_name = fact.object_ref or fact.value
            source = EntityNode(
                uuid=entity_uuid(project_id, fact.subject),
                name=fact.subject,
                group_id=project_id,
                created_at=fact.valid_from,
            )
            target = EntityNode(
                uuid=entity_uuid(project_id, target_name),
                name=target_name,
                group_id=project_id,
                created_at=fact.valid_from,
            )
            await source.generate_name_embedding(self._graphiti.embedder)
            await target.generate_name_embedding(self._graphiti.embedder)
            await source.save(self._graphiti.driver)
            await target.save(self._graphiti.driver)

            edge = EntityEdge(
                uuid=fact.edge_uuid,
                source_node_uuid=source.uuid,
                target_node_uuid=target.uuid,
                name=fact.predicate.upper().replace(" ", "_"),
                group_id=_scoped_group_id(project_id, fact.scope),
                fact=f"{fact.subject} {fact.predicate}: {fact.value}",
                created_at=fact.valid_from,
                valid_at=fact.valid_from,
                invalid_at=fact.valid_to,
                reference_time=fact.valid_from,
                attributes={
                    "artifact_id": str(fact.artifact_id),
                    "source_kind": fact.provenance.source_kind,
                    "source_id": fact.provenance.source_id,
                    "release_id": str(fact.provenance.release_id)
                    if fact.provenance.release_id
                    else "",
                    "confidence": fact.confidence,
                    "scope": fact.scope,
                },
            )
            await edge.generate_embedding(self._graphiti.embedder)
            await edge.save(self._graphiti.driver)

    async def search(self, query: KnowledgeQuery) -> list[KnowledgeResult]:
        # Scope is folded into the group id (see _scoped_group_id) so the
        # database itself narrows to the requested scope before applying the
        # result-count limit. Do not also post-filter scope here: doing so
        # over a DB-truncated result set silently drops matches instead of
        # ever seeing them.
        edges = await self._graphiti.search(
            query.text,
            group_ids=[_scoped_group_id(str(query.project_id), query.scope)],
            # graphiti applies the as-of temporal filter after the fulltext
            # index's own result limit, so some overfetch is still needed to
            # keep older-release recall from degrading as history grows
            # (this part of the ranking pipeline lives in graphiti-core and
            # is not something this adapter controls).
            num_results=min(query.limit * 5, 100),
            search_filter=temporal_filters(query.as_of),
        )
        results: list[KnowledgeResult] = []
        for edge in edges:
            attrs = edge.attributes or {}
            results.append(KnowledgeResult(
                id=edge.uuid,
                summary=edge.fact,
                score=getattr(edge, "score", None),
                valid_from=edge.valid_at,
                valid_to=edge.invalid_at,
                provenance=[SafeProvenance(
                    source_kind=str(attrs.get("source_kind", "unknown")),
                    source_id=str(attrs.get("source_id", "unknown")),
                    release_id=str(attrs["release_id"]) if attrs.get("release_id") else None,
                )],
            ))
            if len(results) >= query.limit:
                break
        return results
