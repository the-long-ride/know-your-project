from unittest.mock import AsyncMock, call

import httpx
import pytest
import respx

from know_your_project.domain.ids import ProjectId
from know_your_project.extraction.converters import DocumentConversionError
from know_your_project.extraction.llm import ModelServerUnavailableError
from know_your_project.infrastructure.logging import add_audit_listener, remove_audit_listener
from know_your_project.ingestion.azure_devops.client import (
    AzureDevOpsClient,
    DocumentTooLargeError,
    ForeignAttachmentError,
)
from know_your_project.ingestion.reconciliation import (
    _MAX_ATTEMPTS,
    ReconciliationService,
    TransientAttachmentError,
)
from know_your_project.ingestion.webhooks import (
    AzureDevOpsWebhookHandler,
    parse_work_item_event,
)


@pytest.fixture
def audit_events():
    events: list[tuple[str, dict[str, object]]] = []

    def listener(event: str, fields: dict[str, object]) -> None:
        events.append((event, fields))

    add_audit_listener(listener)
    yield events
    remove_audit_listener(listener)


def work_item_payload(revision: int = 7) -> dict:
    return {
        "id": 42,
        "rev": revision,
        "fields": {
            "System.WorkItemType": "Product Backlog Item",
            "System.Title": "Payment retry",
            "System.State": "Active",
            "System.ChangedDate": "2026-09-12T07:00:00Z",
        },
    }


async def test_sync_work_item_persists_new_revision_and_skips_duplicate() -> None:
    client = AsyncMock()
    client.get_work_item.return_value = work_item_payload()
    client.work_item_comments.return_value = []
    checkpoints = AsyncMock()
    checkpoints.get.side_effect = [None, "7"]
    pipeline = AsyncMock()
    service = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    artifact = await service.sync_work_item("payments", 42)
    assert artifact is not None
    pipeline.persist_project_artifact.assert_awaited_once_with(
        ProjectId("payments"), artifact
    )
    checkpoints.set.assert_awaited_once_with("payments", "__work_items__", "42", "7")

    pipeline.reset_mock()
    assert await service.sync_work_item("payments", 42) is None
    pipeline.persist_project_artifact.assert_not_awaited()


async def test_sync_work_item_includes_comments() -> None:
    client = AsyncMock()
    client.get_work_item.return_value = work_item_payload()
    client.work_item_comments.return_value = ["<p>Ship it</p>"]
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    service = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=AsyncMock()
    )

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "- Ship it" in artifact.content


async def test_sync_work_item_skips_comment_fetch_when_revision_unchanged() -> None:
    client = AsyncMock()
    client.get_work_item.return_value = work_item_payload()
    checkpoints = AsyncMock()
    checkpoints.get.return_value = "7"
    service = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=AsyncMock()
    )

    assert await service.sync_work_item("payments", 42) is None
    client.work_item_comments.assert_not_awaited()


async def test_work_item_delete_retires_project_facts_and_removes_checkpoint() -> None:
    checkpoints = AsyncMock()
    service = ReconciliationService(
        client=AsyncMock(), checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=AsyncMock()
    )
    await service.delete_work_item("payments", 42, revision="8")
    artifact = service._pipeline.persist_project_artifact.await_args.args[1]
    assert artifact.deleted is True
    assert str(artifact.artifact_id) == "work-item:42"
    checkpoints.delete.assert_awaited_once_with("payments", "__work_items__", "42")


async def test_reconciliation_retires_work_items_missing_from_azure_devops() -> None:
    client = AsyncMock()
    client.list_work_item_ids.return_value = [42]
    client.get_work_item.return_value = work_item_payload()
    client.work_item_comments.return_value = []
    checkpoints = AsyncMock()
    checkpoints.list_for_repository.return_value = {"42": "7", "43": "9"}
    checkpoints.get.return_value = "7"
    pipeline = AsyncMock()
    service = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=pipeline, revision_store=AsyncMock()
    )

    await service.reconcile_work_items("payments", ("Product Backlog Item",))

    deleted = [
        call.args[1]
        for call in pipeline.persist_project_artifact.await_args_list
        if call.args[1].deleted
    ]
    assert len(deleted) == 1
    assert str(deleted[0].artifact_id) == "work-item:43"
    checkpoints.delete.assert_awaited_once_with("payments", "__work_items__", "43")


def test_work_item_event_uses_resource_id() -> None:
    event = parse_work_item_event({"eventType": "workitem.updated", "resource": {"id": 42, "rev": 7}})
    assert event.work_item_id == 42
    assert event.revision == "7"
    assert event.deleted is False


async def test_work_item_hook_routes_update_and_delete() -> None:
    reconciliation = AsyncMock()
    handler = AzureDevOpsWebhookHandler(
        project="payments", reconciliation=reconciliation, allowed_repositories=frozenset()
    )
    await handler.handle_work_item(parse_work_item_event(
        {"eventType": "workitem.updated", "resource": {"id": 42, "rev": 7}}
    ))
    reconciliation.sync_work_item.assert_awaited_once_with("payments", 42)

    await handler.handle_work_item(parse_work_item_event(
        {"eventType": "workitem.deleted", "resource": {"id": 42, "rev": 8}}
    ))
    reconciliation.delete_work_item.assert_awaited_once_with("payments", 42, revision="8")


_ATTACHMENTS = "https://dev.azure.com/acme/P/_apis/wit/attachments"


def _guid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


_IMG1, _FILE1, _FILE2, _SAME = _guid(1), _guid(2), _guid(3), _guid(4)


def _attachment_payload() -> dict:
    payload = work_item_payload()
    payload["fields"]["System.Description"] = (
        f'<p>Flow</p><img src="{_ATTACHMENTS}/{_IMG1}?fileName=flow.png">'
    )
    payload["relations"] = [
        {"rel": "AttachedFile", "url": f"{_ATTACHMENTS}/{_FILE1}", "attributes": {"name": "budget.xlsx"}},
        {"rel": "AttachedFile", "url": f"{_ATTACHMENTS}/{_FILE2}", "attributes": {"name": "notes.docx"}},
    ]
    return payload


class _FakeConverters:
    """Stands in for DocumentConverters: supports the three formats, echoes the name."""

    def __init__(self) -> None:
        self.convert = AsyncMock(side_effect=lambda data, name: f"text of {name}")

    def supports(self, name: str) -> bool:
        return name.lower().endswith((".png", ".xlsx", ".pdf"))


def _attachment_service(
    payload: dict, *, cached: dict[str, str] | None = None, converters: object | None = None
) -> tuple[ReconciliationService, AsyncMock, AsyncMock, AsyncMock]:
    client = AsyncMock()
    client.get_work_item.return_value = payload
    client.work_item_comments.return_value = []
    client.attachment_bytes.return_value = b"bytes"
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    checkpoints.get_converted_attachment.side_effect = lambda project, attachment_id: (
        (cached or {}).get(attachment_id)
    )
    # A first failed attempt, which is below the limit where a retry is given up.
    checkpoints.set_failed.return_value = 1
    pipeline = AsyncMock()
    service = ReconciliationService(
        client=client,
        checkpoints=checkpoints,
        pipeline=pipeline,
        revision_store=AsyncMock(),
        converters=_FakeConverters() if converters is None else converters,  # type: ignore[arg-type]
    )
    return service, client, checkpoints, pipeline


async def test_attachments_and_images_are_converted_into_sections() -> None:
    service, client, checkpoints, _ = _attachment_service(_attachment_payload())

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "## Images\n### flow.png\ntext of flow.png" in artifact.content
    assert "## Attachments\n### budget.xlsx\ntext of budget.xlsx" in artifact.content
    # notes.docx has no converter, so it is neither downloaded nor listed.
    assert "notes.docx" not in artifact.content
    assert [c.args[0] for c in client.attachment_bytes.await_args_list] == [
        f"{_ATTACHMENTS}/{_IMG1}?fileName=flow.png",
        f"{_ATTACHMENTS}/{_FILE1}",
    ]
    cached = {c.args[1]: c.args[2] for c in checkpoints.set_converted_attachment.await_args_list}
    assert cached == {_IMG1: "text of flow.png", _FILE1: "text of budget.xlsx"}


async def test_cached_attachment_is_not_downloaded_again() -> None:
    service, client, checkpoints, _ = _attachment_service(
        _attachment_payload(), cached={_IMG1: "cached image", _FILE1: "cached sheet"}
    )

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "### flow.png\ncached image" in artifact.content
    assert "### budget.xlsx\ncached sheet" in artifact.content
    client.attachment_bytes.assert_not_awaited()
    checkpoints.set_converted_attachment.assert_not_awaited()


async def test_attachment_shared_by_description_and_relation_is_converted_once() -> None:
    payload = work_item_payload()
    payload["fields"]["System.Description"] = f'<img src="{_ATTACHMENTS}/{_SAME}?fileName=flow.png">'
    payload["fields"]["Microsoft.VSTS.Common.AcceptanceCriteria"] = (
        f'<img src="{_ATTACHMENTS}/{_SAME}?fileName=flow.png">'
    )
    payload["relations"] = [
        {"rel": "AttachedFile", "url": f"{_ATTACHMENTS}/{_SAME}", "attributes": {"name": "flow.png"}},
    ]
    service, client, checkpoints, _ = _attachment_service(payload)

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert artifact.content.count("### flow.png") == 1
    assert "## Images\n### flow.png" in artifact.content
    assert "## Attachments" not in artifact.content
    assert client.attachment_bytes.await_count == 1
    assert checkpoints.set_converted_attachment.await_count == 1


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", f"{_ATTACHMENTS}/{_FILE1}")
    return httpx.HTTPStatusError(
        "failed", request=request, response=httpx.Response(status, request=request)
    )


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (DocumentTooLargeError("too big"), None),
        (DocumentConversionError("corrupt"), None),
        (_status_error(404), 404),
        (_status_error(403), 403),
    ],
)
async def test_failed_attachment_does_not_fail_work_item(
    error: Exception, status: int | None, audit_events: list
) -> None:
    service, client, checkpoints, pipeline = _attachment_service(_attachment_payload())
    client.attachment_bytes.side_effect = [b"bytes", error]

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "### flow.png\ntext of flow.png" in artifact.content
    assert "### budget.xlsx\n(attachment could not be converted)" in artifact.content
    pipeline.persist_project_artifact.assert_awaited_once()
    checkpoints.set.assert_awaited_once_with("payments", "__work_items__", "42", "7")
    # Only the success is cached, so the failure is retried on the next revision.
    assert [c.args[1] for c in checkpoints.set_converted_attachment.await_args_list] == [_IMG1]
    assert (
        "attachment_conversion_failed",
        {"attachment_id": _FILE1, "error_type": type(error).__name__, "status": status},
    ) in audit_events
    # Nothing here can improve by waiting, so no retry is queued.
    assert call("payments", "__work_items__", "attachments", f"42:{_FILE1}", True) not in (
        checkpoints.set_failed.await_args_list
    )


@pytest.mark.parametrize(
    "error", [httpx.ConnectError("down"), httpx.ReadTimeout("slow"), _status_error(502)]
)
async def test_transient_attachment_failure_leaves_the_work_item_unsynced(
    error: Exception,
) -> None:
    service, client, checkpoints, pipeline = _attachment_service(_attachment_payload())
    client.attachment_bytes.side_effect = [b"bytes", error]

    with pytest.raises(TransientAttachmentError):
        await service.sync_work_item("payments", 42)

    # Not persisted and not checkpointed: the next pass fetches it again.
    pipeline.persist_project_artifact.assert_not_awaited()
    checkpoints.set.assert_not_awaited()
    checkpoints.set_failed.assert_awaited_with(
        "payments", "__work_items__", "attachments", f"42:{_FILE1}", True
    )


async def test_attachment_that_keeps_failing_transiently_is_given_up_on() -> None:
    service, client, checkpoints, _ = _attachment_service(_attachment_payload())
    client.attachment_bytes.side_effect = [b"bytes", httpx.ConnectError("down")]
    checkpoints.set_failed.return_value = _MAX_ATTEMPTS

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "### budget.xlsx\n(attachment could not be converted)" in artifact.content
    checkpoints.set.assert_awaited_once()


async def test_successful_conversion_clears_the_failure_record() -> None:
    service, _, checkpoints, _ = _attachment_service(_attachment_payload())

    await service.sync_work_item("payments", 42)

    checkpoints.set_failed.assert_any_await(
        "payments", "__work_items__", "attachments", f"42:{_FILE1}", False
    )


async def test_reconciliation_moves_on_from_a_deferred_work_item() -> None:
    first = _attachment_payload()
    second = {**work_item_payload(), "id": 43}
    service, client, checkpoints, pipeline = _attachment_service(first)
    client.list_work_item_ids.return_value = [42, 43]
    client.get_work_item.side_effect = [first, second]
    client.attachment_bytes.side_effect = httpx.ConnectError("down")
    checkpoints.list_for_repository.return_value = {}

    await service.reconcile_work_items("payments", ("Product Backlog Item",))

    persisted = [c.args[1] for c in pipeline.persist_project_artifact.await_args_list]
    assert [str(a.artifact_id) for a in persisted] == ["work-item:43"]


async def test_conversion_failure_is_not_cached() -> None:
    service, _, checkpoints, _ = _attachment_service(_attachment_payload())
    service._converters.convert.side_effect = DocumentConversionError("corrupt")  # type: ignore[union-attr]

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert artifact.content.count("(attachment could not be converted)") == 2
    checkpoints.set_converted_attachment.assert_not_awaited()


async def test_foreign_embedded_image_is_skipped(audit_events: list) -> None:
    service, client, checkpoints, pipeline = _attachment_service(_attachment_payload())
    client.attachment_bytes.side_effect = [ForeignAttachmentError("elsewhere"), b"bytes"]

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "flow.png" not in artifact.content
    assert "## Images" not in artifact.content
    assert "### budget.xlsx\ntext of budget.xlsx" in artifact.content
    pipeline.persist_project_artifact.assert_awaited_once()
    checkpoints.set.assert_awaited_once()
    assert ("attachment_skipped_foreign_host", {"attachment_id": _IMG1}) in audit_events


async def test_model_server_outage_stops_the_sync_so_a_rerun_resumes() -> None:
    service, _, checkpoints, pipeline = _attachment_service(_attachment_payload())
    service._converters.convert.side_effect = ModelServerUnavailableError("down")  # type: ignore[union-attr]

    with pytest.raises(ModelServerUnavailableError):
        await service.sync_work_item("payments", 42)

    pipeline.persist_project_artifact.assert_not_awaited()
    checkpoints.set.assert_not_awaited()


async def test_attachments_ignored_when_conversion_disabled() -> None:
    client = AsyncMock()
    client.get_work_item.return_value = _attachment_payload()
    client.work_item_comments.return_value = []
    checkpoints = AsyncMock()
    checkpoints.get.return_value = None
    service = ReconciliationService(
        client=client, checkpoints=checkpoints, pipeline=AsyncMock(), revision_store=AsyncMock()
    )

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    client.attachment_bytes.assert_not_awaited()
    checkpoints.get_converted_attachment.assert_not_awaited()
    assert "## Images" not in artifact.content
    assert "## Attachments" not in artifact.content


async def test_attachments_per_work_item_are_capped_with_images_first(audit_events: list) -> None:
    payload = work_item_payload()
    payload["fields"]["System.Description"] = "".join(
        f'<img src="{_ATTACHMENTS}/{_guid(10 + n)}?fileName=i{n}.png">' for n in range(3)
    )
    payload["relations"] = [
        {"rel": "AttachedFile", "url": f"{_ATTACHMENTS}/{_guid(100 + n)}", "attributes": {"name": f"f{n}.pdf"}}
        for n in range(20)
    ]
    service, client, _, _ = _attachment_service(payload)

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert client.attachment_bytes.await_count == 20
    # All three images made the cut, so only the last three files were dropped.
    assert artifact.content.count("### i") == 3
    assert "### f16.pdf" in artifact.content
    assert "### f17.pdf" not in artifact.content
    assert ("attachments_truncated", {"work_item_id": 42, "skipped": 3}) in audit_events


async def test_unavailable_comments_api_degrades_to_no_comments(audit_events: list) -> None:
    service, client, checkpoints, pipeline = _attachment_service(work_item_payload())
    request = httpx.Request("GET", "https://dev.azure.com/acme/P/_apis/wit/workItems/42/comments")
    client.work_item_comments.side_effect = httpx.HTTPStatusError(
        "forbidden", request=request, response=httpx.Response(403, request=request)
    )

    artifact = await service.sync_work_item("payments", 42)

    assert artifact is not None
    assert "## Comments" not in artifact.content
    pipeline.persist_project_artifact.assert_awaited_once()
    checkpoints.set.assert_awaited_once()
    assert ("work_item_comments_unavailable", {"work_item_id": 42, "status": 403}) in audit_events


async def test_comment_network_failure_still_propagates() -> None:
    service, client, checkpoints, _ = _attachment_service(work_item_payload())
    client.work_item_comments.side_effect = httpx.ConnectError("down")

    with pytest.raises(httpx.ConnectError):
        await service.sync_work_item("payments", 42)

    checkpoints.set.assert_not_awaited()



@respx.mock
async def test_sign_in_page_instead_of_an_attachment_is_not_converted_or_cached() -> None:
    # A 203 is what a sign-in page looks like to a client that follows 2xx as success.
    respx.get(f"{_ATTACHMENTS}/{_IMG1}").mock(
        return_value=httpx.Response(203, content=b"<html>Sign in</html>")
    )
    respx.get(f"{_ATTACHMENTS}/{_FILE1}").mock(return_value=httpx.Response(200, content=b"xlsx"))
    service, _, checkpoints, _ = _attachment_service(_attachment_payload())
    real_client = AzureDevOpsClient(
        base_url="https://dev.azure.com/acme", project="P", token="t"
    )
    real_client.get_work_item = AsyncMock(return_value=_attachment_payload())  # type: ignore[method-assign]
    real_client.work_item_comments = AsyncMock(return_value=[])  # type: ignore[method-assign]
    service._client = real_client

    artifact = await service.sync_work_item("payments", 42)
    await real_client.aclose()

    assert artifact is not None
    assert "### flow.png\n(attachment could not be converted)" in artifact.content
    assert "### budget.xlsx\ntext of budget.xlsx" in artifact.content
    assert [c.args[1] for c in checkpoints.set_converted_attachment.await_args_list] == [_FILE1]
