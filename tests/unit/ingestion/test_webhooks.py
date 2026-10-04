from unittest.mock import AsyncMock

import pytest

from know_your_project.ingestion.webhooks import (
    AzureDevOpsWebhookHandler,
    PushEvent,
    UnknownRepositoryError,
    parse_push_event,
    verify_webhook_secret,
)


def test_bad_secret_is_rejected() -> None:
    with pytest.raises(PermissionError):
        verify_webhook_secret("wrong", "expected")


def test_missing_secret_is_rejected() -> None:
    with pytest.raises(PermissionError):
        verify_webhook_secret(None, "expected")


def test_non_ascii_secret_header_is_rejected_not_raised_as_type_error() -> None:
    # Starlette decodes headers latin-1; a header carrying bytes invalid for
    # comparison must be treated as a wrong secret, not surfaced as TypeError.
    with pytest.raises(PermissionError):
        verify_webhook_secret("wr\xf8ng", "expected")


def test_push_event_extracts_ref() -> None:
    event = parse_push_event({"resource": {
        "repository": {"id": "repo"},
        "refUpdates": [{
            "name": "refs/heads/main",
            "oldObjectId": "a" * 40,
            "newObjectId": "b" * 40,
        }],
    }})
    assert event.new_sha == "b" * 40


def test_push_event_rejects_non_hex_sha() -> None:
    with pytest.raises(ValueError, match="not a 40-character hex commit sha"):
        PushEvent(repository="repo", ref="refs/heads/main", old_sha="../../etc", new_sha="b" * 40)


async def test_handle_push_rejects_repository_outside_allowlist() -> None:
    reconciliation = AsyncMock()
    handler = AzureDevOpsWebhookHandler(
        project="Project",
        reconciliation=reconciliation,
        allowed_repositories=frozenset({"repo-a"}),
    )
    event = PushEvent(
        repository="../../OtherProject/_apis/git/repositories/victim-repo",
        ref="refs/heads/main",
        old_sha="a" * 40,
        new_sha="b" * 40,
    )

    with pytest.raises(UnknownRepositoryError):
        await handler.handle_push(event)

    reconciliation.sync_ref.assert_not_awaited()


async def test_handle_push_accepts_repository_in_allowlist() -> None:
    reconciliation = AsyncMock()
    handler = AzureDevOpsWebhookHandler(
        project="Project",
        reconciliation=reconciliation,
        allowed_repositories=frozenset({"repo-a"}),
    )
    event = PushEvent(repository="repo-a", ref="refs/heads/main", old_sha="a" * 40, new_sha="b" * 40)

    await handler.handle_push(event)

    reconciliation.sync_ref.assert_awaited_once_with(
        "Project", "repo-a", "refs/heads/main", "a" * 40, "b" * 40
    )


async def test_handle_push_resolves_tag_pushes_from_current_ref_state() -> None:
    """A tag push's newObjectId is the tag object for annotated tags, not a
    commit, so tag pushes must be resolved through the refs API instead."""
    reconciliation = AsyncMock()
    handler = AzureDevOpsWebhookHandler(
        project="Project",
        reconciliation=reconciliation,
        allowed_repositories=frozenset({"repo-a"}),
    )
    event = PushEvent(repository="repo-a", ref="refs/tags/v1", old_sha="0" * 40, new_sha="f" * 40)

    await handler.handle_push(event)

    reconciliation.sync_current_ref.assert_awaited_once_with("Project", "repo-a", "refs/tags/v1")
    reconciliation.sync_ref.assert_not_awaited()
