import base64
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import httpx

from know_your_project.ingestion.azure_devops.attachment_ids import (
    attachment_guid,
    path_segments,
    raw_path,
)
from know_your_project.ingestion.models import ChangedFile, GitFile, GitRef

_DIFF_PAGE_SIZE = 1000
_COMMENT_PAGE_SIZE = 200


def _effective_port(url: httpx.URL) -> int:
    # httpx reports no port when the URL uses the scheme's default.
    return url.port or (80 if url.scheme == "http" else 443)


class DocumentTooLargeError(ValueError):
    """A file is larger than the download cap, so it is not fetched in full."""


class ForeignAttachmentError(ValueError):
    """An attachment URL points somewhere other than the organisation, so it is not fetched."""


class AzureDevOpsClient:
    def __init__(
        self,
        *,
        base_url: str,
        project: str,
        token: str,
        max_download_bytes: int = 20 * 1024 * 1024,
    ) -> None:
        self._max_download_bytes = max_download_bytes
        org = httpx.URL(base_url)
        self._org_host = org.host.lower()
        self._org_port = _effective_port(org)
        # The organisation segment(s) of base_url, e.g. ["acme"]; empty for a server
        # root such as https://tfs.corp, where only the host can be compared.
        self._org_path = [s.casefold() for s in (path_segments(org.path) or []) if s]
        self._root = f"{base_url.rstrip('/')}/{project}/_apis"
        encoded = base64.b64encode(f":{token}".encode()).decode()
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Basic {encoded}"},
            timeout=60,
            # Every request carries the PAT, so a redirect must never be followed
            # (it could lead anywhere); a 3xx surfaces as an HTTPStatusError instead.
            follow_redirects=False,
        )

    async def _get_json(
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        query = {"api-version": "7.1", **(params or {})}
        response = await self._client.get(f"{self._root}/{path}", params=query)
        response.raise_for_status()
        return cast(dict[str, Any], response.json())

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        response = await self._client.post(
            f"{self._root}/{path}",
            params={"api-version": "7.1"},
            json=payload,
        )
        response.raise_for_status()
        return cast(dict[str, Any], response.json())

    async def _refs(self, repository: str, params: dict[str, str]) -> list[GitRef]:
        # For an annotated tag, objectId is the tag object itself, not a
        # commit, so passing it to the commits API 404s. With peelTags the
        # commit it points at is returned as peeledObjectId; lightweight tags
        # and branches have no peeledObjectId and objectId is already a commit.
        body = await self._get_json(
            f"git/repositories/{repository}/refs", {"peelTags": "true", **params}
        )
        return [
            GitRef(name=x["name"], object_id=x.get("peeledObjectId") or x["objectId"])
            for x in body["value"]
        ]

    async def list_refs(self, repository: str) -> list[GitRef]:
        return await self._refs(repository, {})

    async def get_ref(self, repository: str, name: str) -> GitRef | None:
        # `filter` is a prefix match ("tags/1.0" also returns "tags/1.00"),
        # so the exact ref still has to be picked out of the result.
        refs = await self._refs(repository, {"filter": name.removeprefix("refs/")})
        return next((ref for ref in refs if ref.name == name), None)

    async def changed_files(self, repository: str, base: str, target: str) -> list[ChangedFile]:
        # The endpoint returns only 100 changes per call unless paged, and
        # says nothing about the cut: a large diff would silently lose files.
        changes: list[ChangedFile] = []
        seen = 0  # raw entries, folders included: the $skip offset
        while True:
            body = await self._get_json(
                f"git/repositories/{repository}/diffs/commits",
                {
                    "baseVersion": base,
                    "targetVersion": target,
                    # Same trap as file_text: without these, Azure DevOps
                    # reads the shas as branch names and 404s.
                    "baseVersionType": "commit",
                    "targetVersionType": "commit",
                    "$top": str(_DIFF_PAGE_SIZE),
                    "$skip": str(seen),
                },
            )
            page = body.get("changes", [])
            seen += len(page)
            changes.extend(
                ChangedFile(
                    path=x["item"]["path"],
                    change_type=x["changeType"],
                    object_id=x["item"].get("objectId"),
                )
                for x in page
                # Diffs list every touched folder too (85 of 159 entries
                # between two Bravo tags); like list_files, keep files only.
                if not x["item"].get("isFolder", False)
            )
            if len(page) < _DIFF_PAGE_SIZE:
                return changes

    async def file_text(self, repository: str, path: str, version: str) -> str:
        response = await self._client.get(
            f"{self._root}/git/repositories/{repository}/items",
            params={
                "path": path,
                "versionDescriptor.version": version,
                # Without an explicit versionType, Azure DevOps interprets
                # `version` as a branch name, so a commit sha here silently
                # resolves against the wrong ref (or 404s).
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                # Without $format=text, this endpoint returns the GitItem
                # JSON envelope (objectId, content, ...), not the raw file
                # body, so callers would persist that envelope as "content".
                "$format": "text",
                "api-version": "7.1",
            },
        )
        response.raise_for_status()
        return response.text

    async def file_bytes(self, repository: str, path: str, version: str) -> bytes:
        """Raw bytes of a file, for binary formats that file_text would mangle."""
        return await self._download(
            f"{self._root}/git/repositories/{repository}/items",
            {
                "path": path,
                "versionDescriptor.version": version,
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                # The raw body, not the GitItem JSON envelope (see file_text).
                "$format": "octetStream",
                "api-version": "7.1",
            },
            label=path,
        )

    async def attachment_bytes(self, url: str) -> bytes:
        """Raw bytes of a work-item attachment, fetched only from the organisation.

        The URL comes from work-item HTML or relations, i.e. from whoever can edit
        the work item, and the client sends the PAT with every request. So it is
        checked before anything is sent, and then it is not used at all: only the
        attachment id (and file name) are taken from it, and the request is built
        from the client's own root. Otherwise a path such as `attachments/../../x`
        would reach any other endpoint the PAT can read.
        """
        guid = self._attachment_guid(url)
        params = {"api-version": "7.1"}
        file_name = parse_qs(urlsplit(url).query).get("fileName", [""])[0]
        if file_name:
            params = {"fileName": file_name, **params}
        return await self._download(f"{self._root}/wit/attachments/{guid}", params, label=guid)

    def _attachment_guid(self, url: str) -> str:
        # Parsed with httpx, the parser requests are made with: a second parser
        # (urllib) can read the same string as a different host, e.g. around
        # backslashes, and that disagreement is the classic way past a host check.
        try:
            parsed = httpx.URL(url)
            port = _effective_port(parsed)
        except (httpx.InvalidURL, ValueError) as exc:
            raise ForeignAttachmentError("attachment URL is not a valid absolute URL") from exc
        if (
            parsed.scheme != "https"
            # `https://dev.azure.com@evil.example/` is really a request to
            # evil.example; any userinfo is a disguise, since Azure DevOps never
            # hands out such URLs.
            or parsed.userinfo
            or parsed.host.lower() != self._org_host
            or port != self._org_port
        ):
            raise ForeignAttachmentError(
                f"attachment is not on the organisation host {self._org_host}:{self._org_port}"
            )
        # The path is judged as written: httpx has already resolved any ".." in
        # `parsed`, so the raw string is the only place a traversal is visible.
        guid = attachment_guid(url)
        segments = path_segments(raw_path(url) or "")
        if guid is None or segments is None:
            raise ForeignAttachmentError("attachment URL does not name a work-item attachment")
        # Another organisation on the same host (dev.azure.com/otherorg/...).
        prefix = self._org_path
        if [s.casefold() for s in segments[: len(prefix)]] != prefix:
            raise ForeignAttachmentError("attachment is not in the configured organisation")
        return guid

    async def _download(
        self, url: str | httpx.URL, params: dict[str, str] | None, *, label: str
    ) -> bytes:
        async with self._client.stream("GET", url, params=params) as response:
            response.raise_for_status()
            # Exactly 200: another 2xx (a 203 sign-in page, say) is not the file, and
            # its body would be converted and cached as if it were.
            if response.status_code != 200:
                raise httpx.HTTPStatusError(
                    f"Unexpected status {response.status_code} for {label}",
                    request=response.request,
                    response=response,
                )
            # Checked before reading anything, so an oversized file costs no
            # download; the running total below covers a missing or wrong header.
            declared = response.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > self._max_download_bytes:
                raise DocumentTooLargeError(
                    f"{label} is {declared} bytes, over the {self._max_download_bytes} byte limit"
                )
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > self._max_download_bytes:
                    raise DocumentTooLargeError(
                        f"{label} is over the {self._max_download_bytes} byte limit"
                    )
            return bytes(body)

    async def list_files(self, repository: str, version: str) -> list[GitFile]:
        body = await self._get_json(
            f"git/repositories/{repository}/items",
            {
                "scopePath": "/",
                "recursionLevel": "Full",
                "includeContentMetadata": "true",
                "versionDescriptor.version": version,
                "versionDescriptor.versionType": "commit",
            },
        )
        return [
            GitFile(path=str(item["path"]), object_id=item.get("objectId"))
            for item in body.get("value", [])
            if not item.get("isFolder", False)
        ]

    async def get_commit(self, repository: str, commit_sha: str) -> dict[str, Any]:
        return await self._get_json(f"git/repositories/{repository}/commits/{commit_sha}")

    async def is_ancestor(self, repository: str, commit_sha: str, of_commit_sha: str) -> bool:
        """Whether commit_sha is contained in of_commit_sha's history.

        Used to decide which environments a release tag has reached: the tag's
        commit being an ancestor of a branch head means that branch contains
        the release. A commit is its own merge base with a descendant, so the
        test is `mergebase(tag, branch_head) == tag`.
        """
        body = await self._get_json(
            f"git/repositories/{repository}/commits/{commit_sha}/mergebases",
            {"otherCommitId": of_commit_sha},
        )
        bases = {str(item["commitId"]).casefold() for item in body.get("value", [])}
        return commit_sha.casefold() in bases

    async def get_work_item(self, work_item_id: int) -> dict[str, Any]:
        return await self._get_json(
            f"wit/workitems/{work_item_id}", {"$expand": "relations"}
        )

    async def work_item_comments(self, work_item_id: int) -> list[str]:
        """Comment HTML of a work item, oldest first, deleted comments excluded."""
        comments: list[str] = []
        token: str | None = None
        while True:
            params = {
                # The comments endpoint only exists as a preview API; 7.1 has
                # no stable version of it.
                "api-version": "7.1-preview.4",
                "order": "asc",
                "$top": str(_COMMENT_PAGE_SIZE),
            }
            if token is not None:
                params["continuationToken"] = token
            body = await self._get_json(f"wit/workItems/{work_item_id}/comments", params)
            # A comment without text (a missing key, or null) is skipped rather
            # than rendered as "None".
            comments.extend(
                str(item["text"])
                for item in body.get("comments", [])
                if not item.get("isDeleted", False) and item.get("text")
            )
            token = body.get("continuationToken")
            if not token:
                return comments

    async def list_work_item_ids(self, work_item_types: tuple[str, ...]) -> list[int]:
        if not work_item_types:
            return []
        quoted = ", ".join(
            f"'{item.replace(chr(39), chr(39) * 2)}'" for item in work_item_types
        )
        body = await self._post_json(
            "wit/wiql",
            {"query": f"SELECT [System.Id] FROM WorkItems WHERE [System.WorkItemType] IN ({quoted})"},
        )
        return [int(item["id"]) for item in body.get("workItems", [])]

    async def aclose(self) -> None:
        await self._client.aclose()
