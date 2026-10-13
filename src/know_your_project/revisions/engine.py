from datetime import datetime
from uuid import NAMESPACE_URL, uuid5

from know_your_project.domain.artifacts import FactCandidate
from know_your_project.domain.ids import ArtifactId, ProjectId

from .models import (
    HISTORY_FLOOR,
    FactVersion,
    GraphMutation,
    InvalidateFact,
    RebaseFact,
    RevisionPlan,
    UpsertFact,
)


def _slot(subject: str, predicate: str) -> tuple[str, str]:
    return subject.strip().casefold(), predicate.strip().casefold()


def _version_uuid(
    project_id: ProjectId,
    artifact_id: ArtifactId,
    candidate: FactCandidate,
    effective_at: datetime,
    scope: str,
) -> str:
    raw = "|".join([
        str(project_id),
        scope,
        str(artifact_id),
        candidate.subject.strip().casefold(),
        candidate.predicate.strip().casefold(),
        candidate.value.strip(),
        candidate.object_ref or "",
        effective_at.isoformat(),
    ])
    return str(uuid5(NAMESPACE_URL, raw))


class RevisionEngine:
    def plan(
        self,
        *,
        project_id: ProjectId,
        artifact_id: ArtifactId,
        previous: list[FactVersion],
        current: list[FactCandidate],
        effective_at: datetime,
        scope: str = "release",
    ) -> RevisionPlan:
        old = {_slot(f.subject, f.predicate): f for f in previous if f.valid_to is None}
        new = {_slot(f.subject, f.predicate): f for f in current}
        mutations: list[GraphMutation] = []
        active: list[FactVersion] = []

        for key, old_fact in old.items():
            candidate = new.get(key)
            same = candidate is not None and (
                candidate.value == old_fact.value and candidate.object_ref == old_fact.object_ref
            )
            if same:
                active.append(old_fact)
            else:
                mutations.append(InvalidateFact(edge_uuid=old_fact.edge_uuid, invalid_at=effective_at))

        for key, candidate in new.items():
            existing_fact = old.get(key)
            same = existing_fact is not None and (
                existing_fact.value == candidate.value
                and existing_fact.object_ref == candidate.object_ref
            )
            if same:
                continue
            version = FactVersion(
                edge_uuid=_version_uuid(project_id, artifact_id, candidate, effective_at, scope),
                artifact_id=artifact_id,
                scope=scope,
                subject=candidate.subject,
                predicate=candidate.predicate,
                value=candidate.value,
                object_ref=candidate.object_ref,
                confidence=candidate.confidence,
                valid_from=effective_at,
                provenance=candidate.provenance,
            )
            active.append(version)
            mutations.append(UpsertFact(fact=version))

        return RevisionPlan(mutations=mutations, active_versions=active)

    def plan_backfill(
        self,
        *,
        project_id: ProjectId,
        artifact_id: ArtifactId,
        active: list[FactVersion],
        history: list[FactVersion],
        current: list[FactCandidate],
        observed_at: datetime,
        boundary: datetime,
        scope: str = "release",
    ) -> RevisionPlan:
        """Fill in an older release behind ones that are already indexed.

        `current` is what the artifact says at the older release (observed at
        `observed_at`); `boundary` is when its successor, the next newer release,
        took effect. Per fact slot, the earliest known version is "anchored" when
        it is valid since HISTORY_FLOOR: it was only ever seen at newer releases,
        so nothing says it held before them. If the older release disagrees, the
        anchored version now starts at `boundary` and the older one covers
        everything before it. If it agrees, nothing changes.

        Applying the same release twice changes nothing the second time, which
        is what makes an interrupted back-fill safe to resume.
        """
        versions = {v.edge_uuid: v for v in [*active, *history]}
        floors: dict[tuple[str, str], FactVersion] = {}
        for version in versions.values():
            key = _slot(version.subject, version.predicate)
            if key not in floors or version.valid_from < floors[key].valid_from:
                floors[key] = version
        new = {_slot(c.subject, c.predicate): c for c in current}
        mutations: list[GraphMutation] = []

        for key in [*floors, *(key for key in new if key not in floors)]:
            floor = floors.get(key)
            candidate = new.get(key)
            anchored = floor is not None and floor.valid_from == HISTORY_FLOOR
            if (
                floor is not None
                and anchored
                and candidate is not None
                and candidate.value == floor.value
                and candidate.object_ref == floor.object_ref
            ):
                continue
            if floor is not None and anchored:
                versions[floor.edge_uuid] = floor.model_copy(update={"valid_from": boundary})
                mutations.append(RebaseFact(edge_uuid=floor.edge_uuid, valid_from=boundary))
            if candidate is None:
                continue
            older = FactVersion(
                edge_uuid=_version_uuid(project_id, artifact_id, candidate, observed_at, scope),
                artifact_id=artifact_id,
                scope=scope,
                subject=candidate.subject,
                predicate=candidate.predicate,
                value=candidate.value,
                object_ref=candidate.object_ref,
                confidence=candidate.confidence,
                valid_from=HISTORY_FLOOR,
                valid_to=boundary,
                provenance=candidate.provenance,
            )
            versions[older.edge_uuid] = older
            mutations.append(UpsertFact(fact=older))

        return RevisionPlan(
            mutations=mutations,
            active_versions=[v for v in versions.values() if v.valid_to is None],
            history_versions=[v for v in versions.values() if v.valid_to is not None],
        )
