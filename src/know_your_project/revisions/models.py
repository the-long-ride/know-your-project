from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from know_your_project.domain.artifacts import Provenance
from know_your_project.domain.ids import ArtifactId, ProjectId, ReleaseId


def _require_timezone_aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        # A naive datetime compares incorrectly (TypeError) against the
        # timezone-aware datetimes used everywhere else in the temporal
        # model, and would be stored without an offset, breaking the
        # lexicographic ordering the revision store relies on.
        raise ValueError("datetime must be timezone-aware")
    return value


def _require_timezone_aware_or_none(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _require_timezone_aware(value)


class Release(BaseModel):
    project_id: ProjectId
    release_id: ReleaseId
    tag: str = Field(min_length=1)
    commit_sha: str = Field(pattern=r"^[0-9a-fA-F]{40}$")
    effective_at: datetime
    predecessor: ReleaseId | None = None

    _validate_effective_at = field_validator("effective_at")(_require_timezone_aware)


class BranchState(BaseModel):
    project_id: ProjectId
    branch: str
    commit_sha: str = Field(pattern=r"^[0-9a-fA-F]{40}$")
    observed_at: datetime

    _validate_observed_at = field_validator("observed_at")(_require_timezone_aware)


class FactVersion(BaseModel):
    edge_uuid: str
    artifact_id: ArtifactId
    scope: str = "release"
    subject: str
    predicate: str
    value: str
    object_ref: str | None = None
    confidence: float
    valid_from: datetime
    valid_to: datetime | None = None
    provenance: Provenance

    _validate_valid_from = field_validator("valid_from")(_require_timezone_aware)
    _validate_valid_to = field_validator("valid_to")(_require_timezone_aware_or_none)


class UpsertFact(BaseModel):
    kind: Literal["upsert"] = "upsert"
    fact: FactVersion


class InvalidateFact(BaseModel):
    kind: Literal["invalidate"] = "invalidate"
    edge_uuid: str
    invalid_at: datetime

    _validate_invalid_at = field_validator("invalid_at")(_require_timezone_aware)


GraphMutation = UpsertFact | InvalidateFact


class RevisionPlan(BaseModel):
    mutations: list[GraphMutation]
    active_versions: list[FactVersion]
