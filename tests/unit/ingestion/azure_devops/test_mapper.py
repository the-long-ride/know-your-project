from know_your_project.domain.ids import ProjectId
from know_your_project.ingestion.azure_devops.mapper import (
    ConvertedAttachment,
    html_to_text,
    work_item_artifact,
)


def test_work_item_mapper_preserves_semantic_fields() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1842,
        "rev": 7,
        "fields": {
            "System.WorkItemType": "Product Backlog Item",
            "System.Title": "Automatic Payment Retry",
            "System.State": "Active",
            "System.Description": "Retry failed payment",
            "Microsoft.VSTS.Common.AcceptanceCriteria": "Maximum 3 attempts",
        },
    })
    assert artifact.artifact_id == "work-item:1842"
    assert artifact.revision == "7"
    assert "Maximum 3 attempts" in artifact.content


def test_html_to_text_strips_tags_and_keeps_line_breaks() -> None:
    text = html_to_text("<div><b>Retry</b> failed<br>payments</div><ul><li>max 3</li></ul>")
    lines = text.splitlines()
    assert "Retry failed" in text
    assert "payments" in lines
    assert "max 3" in lines
    assert "<" not in text


def test_work_item_renders_sections_and_omits_empty_ones() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1,
        "rev": 1,
        "fields": {
            "System.WorkItemType": "Bug",
            "System.Title": "T",
            "System.State": "New",
            "System.Description": "<p>Retry <b>failed</b> payments</p>",
            "Microsoft.VSTS.Common.AcceptanceCriteria": "",
        },
    }, comments=["<p>Looks good</p>"])
    assert "## Description\nRetry failed payments" in artifact.content
    assert "## Comments\n- Looks good" in artifact.content
    assert "## Acceptance criteria" not in artifact.content
    assert "<p>" not in artifact.content


def test_failed_attachment_renders_placeholder() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1, "fields": {"System.Title": "T"},
    }, attachments=[ConvertedAttachment("budget.xlsx", None)])
    assert "## Attachments\n### budget.xlsx\n(attachment could not be converted)" in (
        artifact.content
    )


def test_converted_images_and_attachments_render_text() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1, "fields": {"System.Title": "T"},
    }, images=[ConvertedAttachment("shot.png", "Login button")],
        attachments=[ConvertedAttachment("spec.pdf", "Spec text")])
    assert "## Images\n### shot.png\nLogin button" in artifact.content
    assert "## Attachments\n### spec.pdf\nSpec text" in artifact.content


def test_work_item_content_is_redacted() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1,
        "fields": {"System.Title": "T", "System.Description": "mail ola@example.no"},
    })
    assert "ola@example.no" not in artifact.content
    assert "[email]" in artifact.content


def test_multi_paragraph_comment_stays_in_one_bullet() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1, "fields": {"System.Title": "T"},
    }, comments=["<p>one</p><p>two</p>", "<p> </p>", "<p>c2</p>"])
    assert "## Comments\n- one\n  two\n- c2" in artifact.content
