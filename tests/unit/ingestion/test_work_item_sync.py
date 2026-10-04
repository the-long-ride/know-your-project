from unittest.mock import AsyncMock

from know_your_project.domain.ids import ProjectId
from know_your_project.ingestion.reconciliation import ReconciliationService
from know_your_project.ingestion.webhooks import (
    AzureDevOpsWebhookHandler,
    parse_work_item_event,
)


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
