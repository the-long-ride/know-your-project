from datetime import datetime

from pydantic import BaseModel, Field

from .ids import ProjectId, ReleaseId, WorkItemId


class KnowledgeQuery(BaseModel):
    project_id: ProjectId
    text: str = Field(min_length=1)
    as_of: datetime | None = None
    scope: str = "release"
    limit: int = Field(default=10, ge=1, le=50)


class ReleaseKnowledgeQuery(BaseModel):
    project_id: ProjectId
    text: str = Field(min_length=1)
    # Which deployment environment the answer is about. None means the
    # configured default (the first environment, conventionally production),
    # so an unqualified question is answered about production rather than
    # about whatever branch happened to move last.
    environment: str | None = None
    # Anchors a release-mode environment to a specific release instead of its
    # current one. Meaningless for a head-mode environment, which tracks a
    # branch tip and has no releases; the query service rejects that pairing.
    release_id: ReleaseId | None = None
    limit: int = Field(default=10, ge=1, le=50)


class ReleaseComparisonQuery(BaseModel):
    project_id: ProjectId
    from_release: ReleaseId
    to_release: ReleaseId
    component: str | None = None


class WorkItemTraceQuery(BaseModel):
    project_id: ProjectId
    work_item_id: WorkItemId
    release_id: ReleaseId | None = None
