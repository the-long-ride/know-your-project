from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from pydantic import BaseModel

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId


class GitRef(BaseModel):
    name: str
    object_id: str


class GitFile(BaseModel):
    path: str
    # The Git blob id: a hash of the file's content, known without fetching it.
    object_id: str | None = None


class ChangedFile(BaseModel):
    path: str
    change_type: str
    object_id: str | None = None


def blob_fingerprint(object_id: str) -> str:
    return f"blob:{object_id}"


@dataclass(frozen=True)
class PendingArtifact:
    """A Git artifact whose content hasn't been downloaded yet.

    `fingerprint` identifies the content without fetching it (from the Git
    blob id), so a resumed sync skips finished files without downloading
    them, and content is fetched one file at a time rather than the whole
    repository held in memory up front. None when no blob id is known; the
    pipeline then loads the content and fingerprints that instead.
    """

    artifact_id: ArtifactId
    fingerprint: str | None
    load: Callable[[], Awaitable[SourceArtifact]]


class WorkItemRevision(BaseModel):
    id: int
    revision: int
    type: str
    title: str
    description: str = ""
    acceptance_criteria: str = ""
    state: str
    changed_at: datetime | None = None
