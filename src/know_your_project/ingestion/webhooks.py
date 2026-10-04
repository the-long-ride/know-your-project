import hmac
import re
from typing import Any

from pydantic import BaseModel, field_validator

from know_your_project.ingestion.reconciliation import ReconciliationService

_SHA_PATTERN = re.compile(r"[0-9a-fA-F]{40}")


def _validate_sha(value: str) -> str:
    if not _SHA_PATTERN.fullmatch(value):
        raise ValueError(f"not a 40-character hex commit sha: {value!r}")
    return value


class PushEvent(BaseModel):
    repository: str
    ref: str
    old_sha: str
    new_sha: str

    _validate_old_sha = field_validator("old_sha")(_validate_sha)
    _validate_new_sha = field_validator("new_sha")(_validate_sha)


class WorkItemEvent(BaseModel):
    work_item_id: int
    revision: str
    deleted: bool = False


class UnknownRepositoryError(ValueError):
    """Raised when a webhook references a repository outside the configured allowlist."""


def verify_webhook_secret(actual: str | None, expected: str) -> None:
    if actual is None:
        raise PermissionError("invalid webhook secret")
    try:
        valid = hmac.compare_digest(actual, expected)
    except TypeError as exc:
        # Starlette decodes headers as latin-1, so a header containing bytes that
        # are not valid in the comparison encoding raises TypeError rather than
        # simply comparing unequal. Treat that the same as a wrong secret instead
        # of letting it escape as an unhandled 500.
        raise PermissionError("invalid webhook secret") from exc
    if not valid:
        raise PermissionError("invalid webhook secret")


def parse_push_event(payload: dict[str, Any]) -> PushEvent:
    resource = payload["resource"]
    update = resource["refUpdates"][0]
    return PushEvent(
        repository=resource["repository"]["id"],
        ref=update["name"],
        old_sha=update["oldObjectId"],
        new_sha=update["newObjectId"],
    )


def parse_work_item_event(payload: dict[str, Any]) -> WorkItemEvent:
    event_type = str(payload.get("eventType", "")).casefold()
    if not event_type.startswith("workitem."):
        raise ValueError(f"unsupported work item event: {event_type}")
    resource = payload["resource"]
    return WorkItemEvent(
        work_item_id=int(resource["id"]),
        revision=str(resource.get("rev", "")),
        deleted=event_type == "workitem.deleted",
    )


class AzureDevOpsWebhookHandler:
    def __init__(
        self,
        *,
        project: str,
        reconciliation: ReconciliationService,
        allowed_repositories: frozenset[str],
    ) -> None:
        self._project = project
        self._reconciliation = reconciliation
        self._allowed_repositories = allowed_repositories

    async def handle_push(self, event: PushEvent) -> None:
        if event.repository not in self._allowed_repositories:
            # Never let a webhook-supplied repository id reach the Azure DevOps
            # client unvalidated: it is interpolated into a REST URL, and an
            # unchecked value can redirect requests to another project's repo.
            raise UnknownRepositoryError(
                f"repository not in configured allowlist: {event.repository!r}"
            )
        if event.ref.startswith("refs/tags/"):
            # For annotated tags the payload's newObjectId is the tag object,
            # not a commit; resolve the tag through the refs API instead.
            await self._reconciliation.sync_current_ref(
                self._project, event.repository, event.ref
            )
            return
        await self._reconciliation.sync_ref(
            self._project,
            event.repository,
            event.ref,
            event.old_sha,
            event.new_sha,
        )

    async def handle_work_item(self, event: WorkItemEvent) -> None:
        if event.deleted:
            await self._reconciliation.delete_work_item(
                self._project, event.work_item_id, revision=event.revision
            )
            return
        await self._reconciliation.sync_work_item(self._project, event.work_item_id)
