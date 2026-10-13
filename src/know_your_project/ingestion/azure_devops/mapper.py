from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

from bs4 import BeautifulSoup

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.converters import Redactor
from know_your_project.ingestion.azure_devops.attachment_ids import parse_attachment_url

_BLOCK_TAGS = (
    "p", "div", "li", "ul", "ol", "tr", "table", "blockquote", "pre",
    "h1", "h2", "h3", "h4", "h5", "h6",
)
_FAILED_PLACEHOLDER = "(attachment could not be converted)"


@dataclass(frozen=True)
class ConvertedAttachment:
    name: str
    text: str | None  # None = conversion failed, rendered as a placeholder


@dataclass(frozen=True)
class AttachmentRef:
    attachment_id: str
    url: str
    name: str


def _changed_at(fields: dict[str, Any]) -> datetime:
    raw = fields.get("System.ChangedDate")
    if raw:
        text = str(raw)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            pass
    return datetime.now(UTC)


def html_to_text(html: str, *, mask_mentions: bool = True) -> str:
    """Strip Azure DevOps rich-text HTML to plain text, keeping block and <br> breaks."""
    soup = BeautifulSoup(html, "lxml")
    if mask_mentions:
        # An @mention renders the person's display name, which is personal data.
        for mention in soup.find_all("a", attrs={"data-vss-mention": True}):
            mention.replace_with("[mention]")
    # get_text("\n") would split inline markup such as <b>Retry</b> failed across
    # lines, so line breaks are inserted explicitly only where HTML implies them.
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before("\n")
        tag.insert_after("\n")
    for cell in soup.find_all(("td", "th")):
        cell.insert_after(" ")
    lines = [" ".join(line.split()) for line in soup.get_text().splitlines()]
    kept: list[str] = []
    for line in lines:
        if line or (kept and kept[-1]):
            kept.append(line)
    return "\n".join(kept).strip()


def _single_line(name: str) -> str:
    # The name becomes a heading in the artifact; a newline in it could forge sections.
    return " ".join(name.split())


def embedded_attachments(html: str) -> list[AttachmentRef]:
    """Work-item attachments embedded as <img>, in document order.

    Only the attachment path is matched, not the host: whether a URL may be
    fetched is the client's decision, made where the request is sent.
    """
    refs: list[AttachmentRef] = []
    for img in BeautifulSoup(html, "lxml").find_all("img"):
        src = str(img.get("src") or "")
        attachment = parse_attachment_url(src)
        if attachment is None:
            continue
        # A pasted screenshot has no name; the id keeps two of them from sharing a heading.
        name = _single_line(attachment.file_name) or f"image-{attachment.guid[:8]}.png"
        refs.append(AttachmentRef(attachment.guid, src, name))
    return refs


def attached_files(payload: dict[str, Any]) -> list[AttachmentRef]:
    """Files attached to a work item (relations of type AttachedFile)."""
    refs: list[AttachmentRef] = []
    for relation in payload.get("relations") or []:
        if relation.get("rel") != "AttachedFile":
            continue
        url = str(relation.get("url") or "")
        attachment = parse_attachment_url(url)
        if attachment is None:
            continue
        name = _single_line(str((relation.get("attributes") or {}).get("name") or ""))
        refs.append(AttachmentRef(attachment.guid, url, name or attachment.guid))
    return refs


def _section(title: str, body: str) -> str | None:
    return f"## {title}\n{body}" if body else None


def _comment_bullet(text: str) -> str:
    # One bullet per comment: paragraph breaks are dropped and continuation lines
    # indented so a multi-paragraph comment can't be mistaken for several entries.
    first, *rest = (line for line in text.splitlines() if line)
    return "\n".join([f"- {first}", *(f"  {line}" for line in rest)])


def _attachments_body(items: Sequence[ConvertedAttachment]) -> str:
    return "\n".join(
        f"### {item.name}\n{item.text if item.text is not None else _FAILED_PLACEHOLDER}"
        for item in items
    )


def work_item_artifact(
    project_id: ProjectId,
    payload: dict[str, Any],
    *,
    comments: Sequence[str] = (),
    images: Sequence[ConvertedAttachment] = (),
    attachments: Sequence[ConvertedAttachment] = (),
    redactor: Redactor | None = None,
) -> SourceArtifact:
    redactor = redactor or Redactor()

    def text(html: str) -> str:
        return html_to_text(html, mask_mentions=redactor.mask_user_info)

    f = cast(dict[str, Any], payload["fields"])
    header = "\n".join([
        f"type: {f.get('System.WorkItemType') or ''}",
        f"title: {f.get('System.Title') or ''}",
        f"state: {f.get('System.State') or ''}",
    ])
    comment_bullets = [_comment_bullet(t) for t in (text(c) for c in comments) if t]
    sections = [
        _section("Description", text(f.get("System.Description") or "")),
        _section(
            "Acceptance criteria", text(f.get("Microsoft.VSTS.Common.AcceptanceCriteria") or "")
        ),
        _section("Comments", "\n".join(comment_bullets)),
        _section("Images", _attachments_body(images)),
        _section("Attachments", _attachments_body(attachments)),
    ]
    content = redactor("\n\n".join([header, *(s for s in sections if s)]))
    return SourceArtifact(
        project_id=project_id,
        artifact_id=ArtifactId(f"work-item:{payload['id']}"),
        kind="work_item",
        revision=str(payload["rev"]),
        content=content,
        observed_at=_changed_at(f),
    )
