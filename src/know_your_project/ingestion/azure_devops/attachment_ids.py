import re
import uuid
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlsplit

_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
# An attachment URL is exactly <anything>/_apis/wit/attachments/<guid>; matched with
# fullmatch, since "$" would also accept a trailing newline.
_ATTACHMENT_PATH = re.compile(rf"/(?:[^/]+/)*_apis/wit/attachments/({_GUID})/?")
# A client that normalises paths (httpx does) turns these into a different resource,
# and a proxy may do so for the encoded forms.
_UNSAFE_SEGMENT = re.compile(r"%2e|%2f|%5c|\\", re.IGNORECASE)


@dataclass(frozen=True)
class AttachmentUrl:
    guid: str  # lowercase
    segments: list[str]  # the decoded path segments, for judging which organisation it is in
    file_name: str  # the fileName query parameter, "" if absent


def raw_path(url: str) -> str | None:
    """The path of a URL exactly as written, or None if it does not parse."""
    try:
        return urlsplit(url).path
    except ValueError:  # e.g. an unterminated "[" in the host
        return None


def path_segments(path: str) -> list[str] | None:
    """The segments of a raw URL path, or None if any could redirect it elsewhere.

    Takes the path as written in the work item, before any URL parser has
    normalised it: after normalisation "/a/../b" is indistinguishable from "/b".
    """
    segments = path.split("/")[1:]
    if any(s in (".", "..") or _UNSAFE_SEGMENT.search(s) for s in segments):
        return None
    return [unquote(s) for s in segments]


def parse_attachment_url(url: str) -> AttachmentUrl | None:
    """What a work-item attachment URL names, else None.

    Attachment ids are GUIDs. Requiring one, and nothing after it, is what keeps a
    URL taken from work-item HTML from naming some other API endpoint.
    """
    path = raw_path(url)
    segments = path_segments(path) if path is not None else None
    match = _ATTACHMENT_PATH.fullmatch(path) if path is not None else None
    if segments is None or match is None:
        return None
    file_name = parse_qs(urlsplit(url).query).get("fileName", [""])[0]
    return AttachmentUrl(str(uuid.UUID(match.group(1))), segments, file_name)
