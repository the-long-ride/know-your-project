import pytest

from know_your_project.domain.ids import ProjectId
from know_your_project.extraction.converters import Redactor
from know_your_project.ingestion.azure_devops.mapper import (
    AttachmentRef,
    ConvertedAttachment,
    attached_files,
    embedded_attachments,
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


_MENTION = (
    '<a href="#" data-vss-mention="version:2.0,00000000-0000-0000-0000-000000000000">'
    "@Test Person</a>"
)


def test_mentions_and_contact_details_are_kept_when_user_info_is_allowed() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1,
        "fields": {
            "System.Title": "T",
            "System.Description": f"<p>Ask {_MENTION} at ola@example.no</p>",
        },
    }, redactor=Redactor(mask_user_info=False))
    assert "Ask @Test Person at ola@example.no" in artifact.content


def test_secrets_in_work_items_are_masked_unless_allowed() -> None:
    payload = {
        "id": 1, "rev": 1,
        "fields": {"System.Title": "T", "System.Description": "<p>password=Hunter2xyz</p>"},
    }
    assert "Hunter2xyz" not in work_item_artifact(ProjectId("p"), payload).content
    allowed = work_item_artifact(ProjectId("p"), payload, redactor=Redactor(mask_secrets=False))
    assert "password=Hunter2xyz" in allowed.content


def test_mentions_are_masked_in_description_and_comments() -> None:
    artifact = work_item_artifact(ProjectId("p"), {
        "id": 1, "rev": 1,
        "fields": {
            "System.Title": "T",
            "System.Description": (
                f'<p>Ask {_MENTION} or <a href="https://x.test/doc">the doc</a></p>'
            ),
        },
    }, comments=[f"<p>{_MENTION} please review</p><p>second paragraph</p>", "<p>plain</p>"])
    assert "Test Person" not in artifact.content
    assert "## Description\nAsk [mention] or the doc" in artifact.content
    expected = "## Comments\n- [mention] please review\n  second paragraph\n- plain"
    assert expected in artifact.content


_GUID = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
_ORG_ATTACHMENT = f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID}"


def test_embedded_attachments_reads_org_image_urls() -> None:
    url = f"{_ORG_ATTACHMENT}?fileName=flow.png"
    html = f'<div><img src="{url}" alt="x"> <img src="https://cdn.example/x.png"></div>'
    assert embedded_attachments(html) == [AttachmentRef(_GUID, url, "flow.png")]


def test_embedded_attachments_defaults_the_name_and_unescapes_the_url() -> None:
    plain = embedded_attachments(f'<img src="{_ORG_ATTACHMENT}">')
    # The id is in the name so two pasted screenshots do not share one heading.
    assert plain == [AttachmentRef(_GUID, _ORG_ATTACHMENT, f"image-{_GUID[:8]}.png")]
    escaped = embedded_attachments(
        f'<img src="{_ORG_ATTACHMENT}?fileName=a.png&amp;download=true">'
    )
    assert escaped[0].url == f"{_ORG_ATTACHMENT}?fileName=a.png&download=true"
    assert escaped[0].name == "a.png"


def test_embedded_attachments_keeps_a_file_name_to_a_single_line() -> None:
    # The name becomes a heading in the artifact, so it must not carry a newline.
    refs = embedded_attachments(f'<img src="{_ORG_ATTACHMENT}?fileName=a%0A%23%23%20Fake.png">')
    assert refs[0].name == "a ## Fake.png"


def test_embedded_attachments_ignores_images_without_a_source_or_attachment_id() -> None:
    html = (
        '<img alt="no src"><img src="">'
        '<img src="https://dev.azure.com/acme/P/_apis/wit/attachments/">'
    )
    assert embedded_attachments(html) == []


def test_attached_files_reads_relations() -> None:
    payload = {"relations": [
        {"rel": "ArtifactLink", "url": "vstfs:///Git/Commit/1"},
        {
            "rel": "AttachedFile",
            "url": _ORG_ATTACHMENT,
            "attributes": {"name": "budget.xlsx"},
        },
    ]}
    assert attached_files(payload) == [AttachmentRef(_GUID, _ORG_ATTACHMENT, "budget.xlsx")]


def test_attached_files_tolerates_missing_relations() -> None:
    assert attached_files({"id": 1}) == []
    assert attached_files({"relations": None}) == []


def test_attachment_ids_are_lowercased_so_dedup_and_cache_keys_agree() -> None:
    upper = _ORG_ATTACHMENT.replace(_GUID, _GUID.upper())
    assert embedded_attachments(f'<img src="{upper}">')[0].attachment_id == _GUID
    payload = {"relations": [{"rel": "AttachedFile", "url": upper, "attributes": {"name": "a.xlsx"}}]}
    assert attached_files(payload)[0].attachment_id == _GUID


@pytest.mark.parametrize(
    "url",
    [
        # "..": httpx would normalise these into a request to another endpoint.
        ("https://dev.azure.com/acme/_apis/wit/attachments/../../../P2/_apis/git/"
        "repositories/R/items?path=/docs/secret.pdf&fileName=secret.pdf"),
        "https://dev.azure.com/acme/_apis/wit/attachments/%2e%2E/%2e%2e/P2/_apis/git/items",
        f"{_ORG_ATTACHMENT}/../x",
        f"https://dev.azure.com/acme/P/%2e/_apis/wit/attachments/{_GUID}",
        f"https://dev.azure.com/acme/P%2FQ/_apis/wit/attachments/{_GUID}",
        # Not a canonical GUID.
        "https://dev.azure.com/acme/P/_apis/wit/attachments/items",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{_GUID.replace('-', '')}",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/{{{_GUID}}}",
        f"https://dev.azure.com/acme/P/_apis/wit/attachments/urn:uuid:{_GUID}",
        f"{_ORG_ATTACHMENT}/extra",
        f"{_ORG_ATTACHMENT}%2Fextra",
    ],
)
def test_urls_that_do_not_end_in_an_attachment_guid_are_skipped(url: str) -> None:
    assert embedded_attachments(f'<img src="{url}">') == []
    payload = {"relations": [{"rel": "AttachedFile", "url": url, "attributes": {"name": "a.xlsx"}}]}
    assert attached_files(payload) == []
