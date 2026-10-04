from datetime import datetime

from know_your_project.domain.environments import Environment, branch_scope
from know_your_project.domain.ids import ProjectId, ReleaseId, WorkItemId
from know_your_project.domain.queries import (
    KnowledgeQuery,
    ReleaseComparisonQuery,
    ReleaseKnowledgeQuery,
)
from know_your_project.knowledge.dto import KnowledgeResult
from know_your_project.knowledge.interfaces import KnowledgeRepository
from know_your_project.revisions.models import FactVersion
from know_your_project.revisions.store import SqliteRevisionStore


def _slot(fact: FactVersion) -> tuple[str, str, str]:
    return (
        str(fact.artifact_id),
        fact.subject.strip().casefold(),
        fact.predicate.strip().casefold(),
    )


def _public_fact(fact: FactVersion) -> dict[str, str | None]:
    return {
        "subject": fact.subject,
        "predicate": fact.predicate,
        "value": fact.value,
        "object_ref": fact.object_ref,
    }


def _matches_component(fact: FactVersion, component: str | None) -> bool:
    if not component:
        return True
    needle = component.casefold()
    haystack = " ".join(
        [fact.subject, fact.predicate, fact.value, fact.object_ref or ""]
    ).casefold()
    return needle in haystack


def _merge_results(
    release_results: list[KnowledgeResult],
    project_results: list[KnowledgeResult],
    limit: int,
) -> list[KnowledgeResult]:
    merged: list[KnowledgeResult] = []
    seen: set[str] = set()
    for result in [*release_results, *project_results]:
        if result.id in seen:
            continue
        seen.add(result.id)
        merged.append(result)
        if len(merged) >= limit:
            break
    return merged


class ReleaseQueryService:
    def __init__(
        self,
        repository: KnowledgeRepository,
        revision_store: SqliteRevisionStore,
        environments: tuple[Environment, ...],
    ) -> None:
        if not environments:
            raise ValueError("at least one environment must be configured")
        self._repository = repository
        self._store = revision_store
        self._environments = environments

    def _environment(self, name: str | None) -> Environment:
        if name is None:
            return self._environments[0]
        for environment in self._environments:
            if environment.name == name:
                return environment
        configured = ", ".join(e.name for e in self._environments)
        raise KeyError(f"unknown environment {name!r}; configured: {configured}")

    async def _resolve_scope(
        self, query: ReleaseKnowledgeQuery
    ) -> tuple[str, datetime | None]:
        environment = self._environment(query.environment)
        if environment.mode == "head":
            if query.release_id is not None:
                raise ValueError(
                    f"environment {environment.name!r} tracks the tip of "
                    f"{environment.ref} and has no releases to anchor to"
                )
            # The branch tip is by definition current, so there is no as_of.
            return branch_scope(environment.ref), None

        if query.release_id is not None:
            release = await self._store.get_release(query.project_id, query.release_id)
            if release is None:
                raise KeyError(f"unknown release: {query.release_id}")
        else:
            release = await self._store.get_latest_release(
                query.project_id, environment.name
            )
        return "release", (release.effective_at if release is not None else None)

    async def search(self, query: ReleaseKnowledgeQuery) -> list[KnowledgeResult]:
        scope, as_of = await self._resolve_scope(query)
        release_results = await self._repository.search(KnowledgeQuery(
            project_id=query.project_id,
            text=query.text,
            as_of=as_of,
            scope=scope,
            limit=query.limit,
        ))
        project_results = await self._repository.search(KnowledgeQuery(
            project_id=query.project_id,
            text=query.text,
            as_of=as_of,
            scope="project",
            limit=query.limit,
        ))
        return _merge_results(release_results, project_results, query.limit)

    async def release_changes(
        self, project: ProjectId, release_id: ReleaseId
    ) -> dict[str, object]:
        release = await self._store.get_release(project, release_id)
        if release is None:
            raise KeyError(f"unknown release: {release_id}")
        if release.predecessor is None:
            current = await self._store.get_release_snapshot(project, release_id)
            return {
                "release": str(release_id),
                "from_release": None,
                "added": [_public_fact(f) for f in current],
                "removed": [],
                "changed": [],
            }
        result = await self.compare(ReleaseComparisonQuery(
            project_id=project,
            from_release=release.predecessor,
            to_release=release_id,
        ))
        return {"release": str(release_id), **result}

    async def compare(self, query: ReleaseComparisonQuery) -> dict[str, object]:
        # A release that doesn't exist (or was never a snapshot target for
        # another reason) must be rejected, not silently treated as an
        # empty-facts release that reports "no changes" against a real one.
        if await self._store.get_release(query.project_id, query.from_release) is None:
            raise KeyError(f"unknown release: {query.from_release}")
        if await self._store.get_release(query.project_id, query.to_release) is None:
            raise KeyError(f"unknown release: {query.to_release}")
        before = await self._store.get_release_snapshot(
            query.project_id, query.from_release
        )
        after = await self._store.get_release_snapshot(
            query.project_id, query.to_release
        )
        before_map = {
            _slot(f): f for f in before if _matches_component(f, query.component)
        }
        after_map = {
            _slot(f): f for f in after if _matches_component(f, query.component)
        }
        added = [
            _public_fact(after_map[key]) for key in sorted(after_map.keys() - before_map.keys())
        ]
        removed = [
            _public_fact(before_map[key]) for key in sorted(before_map.keys() - after_map.keys())
        ]
        changed: list[dict[str, str | None]] = []
        for key in sorted(before_map.keys() & after_map.keys()):
            old = before_map[key]
            new = after_map[key]
            if old.value == new.value and old.object_ref == new.object_ref:
                continue
            changed.append({
                "subject": new.subject,
                "predicate": new.predicate,
                "before": old.value,
                "after": new.value,
            })
        return {
            "from_release": str(query.from_release),
            "to_release": str(query.to_release),
            "added": added,
            "removed": removed,
            "changed": changed,
        }

    async def trace_work_item(
        self,
        project: ProjectId,
        work_item_id: WorkItemId,
        release_id: ReleaseId | None,
        environment: str | None = None,
    ) -> list[KnowledgeResult]:
        return await self.search(ReleaseKnowledgeQuery(
            project_id=project,
            text=f"work-item:{int(work_item_id)} PBI-{int(work_item_id)}",
            release_id=release_id,
            environment=environment,
            limit=50,
        ))
