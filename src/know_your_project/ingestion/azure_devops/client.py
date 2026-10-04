import base64
from typing import Any, cast

import httpx

from know_your_project.ingestion.models import ChangedFile, GitFile, GitRef

_DIFF_PAGE_SIZE = 1000
_COMMENT_PAGE_SIZE = 200


class DocumentTooLargeError(ValueError):
    """A file is larger than the download cap, so it is not fetched in full."""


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
        self._root = f"{base_url.rstrip('/')}/{project}/_apis"
        encoded = base64.b64encode(f":{token}".encode()).decode()
        self._client = httpx.AsyncClient(
            headers={"Authorization": f"Basic {encoded}"},
            timeout=60,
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
        async with self._client.stream(
            "GET",
            f"{self._root}/git/repositories/{repository}/items",
            params={
                "path": path,
                "versionDescriptor.version": version,
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                # The raw body, not the GitItem JSON envelope (see file_text).
                "$format": "octetStream",
                "api-version": "7.1",
            },
        ) as response:
            response.raise_for_status()
            # Checked before reading anything, so an oversized file costs no
            # download; the running total below covers a missing or wrong header.
            declared = response.headers.get("Content-Length", "")
            if declared.isdigit() and int(declared) > self._max_download_bytes:
                raise DocumentTooLargeError(
                    f"{path} is {declared} bytes, over the {self._max_download_bytes} byte limit"
                )
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > self._max_download_bytes:
                    raise DocumentTooLargeError(
                        f"{path} is over the {self._max_download_bytes} byte limit"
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
            comments.extend(
                str(item["text"])
                for item in body.get("comments", [])
                if not item.get("isDeleted", False)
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
