import asyncio
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.environments import Environment
from know_your_project.domain.ids import ArtifactId, ProjectId, ReleaseId
from know_your_project.extraction.converters import (
    DocumentConversionError,
    DocumentConverters,
    Redactor,
)
from know_your_project.extraction.parsers.csproj import is_project_path
from know_your_project.extraction.parsers.i18n_json import is_translation_json_path
from know_your_project.extraction.parsers.razor import is_razor_path
from know_your_project.extraction.parsers.resx import is_resx_path
from know_your_project.extraction.parsers.source import SOURCE_SUFFIXES
from know_your_project.infrastructure.logging import audit
from know_your_project.ingestion.azure_devops.client import (
    AzureDevOpsClient,
    DocumentTooLargeError,
    ForeignAttachmentError,
)
from know_your_project.ingestion.azure_devops.mapper import (
    AttachmentRef,
    ConvertedAttachment,
    attached_files,
    embedded_attachments,
    work_item_artifact,
)
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.exclusions import DEFAULT_EXCLUDED_PATTERNS, is_excluded
from know_your_project.ingestion.models import GitRef, PendingArtifact, blob_fingerprint
from know_your_project.ingestion.pipeline import (
    HistoryPass,
    IngestionPipeline,
    PartialReleaseSyncError,
)
from know_your_project.revisions.models import Release
from know_your_project.revisions.store import SqliteRevisionStore

_DOC_SUFFIXES = (".md", ".txt", ".rst")
_HTML_SUFFIXES = (".html", ".htm")
# Imported from the parser module itself so the two can never drift out of
# sync (see SOURCE_SUFFIXES's docstring comment in extraction/parsers/source.py).
_SOURCE_SUFFIXES = SOURCE_SUFFIXES
_ZERO_SHA = "0" * 40
_WORK_ITEM_REPOSITORY = "__work_items__"
# Attempts per file, counting the first, before automatic retries stop. A
# file that keeps failing (e.g. an answer the model always gets wrong) would
# otherwise cost minutes of extraction on every reconciliation tick.
_MAX_ATTEMPTS = 3
# Attachments converted per work item. A work item can carry hundreds of files, and
# each costs a download and possibly a model call, so the rest are left out (and
# reported) rather than stalling the sync on one item.
_MAX_ATTACHMENTS_PER_WORK_ITEM = 20
ArtifactKind = Literal["source", "document", "html"]
# Where failed attachment downloads are counted, in the same table as failed files.
_ATTACHMENT_FAILURES = "attachments"


def _parse_commit_date(raw: object) -> datetime:
    return datetime.fromisoformat(str(raw)) if raw else datetime.now(UTC)


class TransientAttachmentError(Exception):
    """An attachment could not be fetched or converted this time, but may next time."""


def _is_transient(error: Exception) -> bool:
    """Whether trying the same attachment again could succeed."""
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in (408, 429) or status >= 500
    return isinstance(error, httpx.TransportError)



# Structured files with a deterministic (no-LLM) parser, recognised by the
# parser modules' own path checks so collection and parsing cannot drift.
# JSON is only ever collected when it is a translation file: other JSON is
# configuration, never worth sending to the LLM.
_STRUCTURED_PATHS = (is_resx_path, is_translation_json_path, is_razor_path, is_project_path)


def _kind_for_path(
    path: str,
    excluded_patterns: Iterable[str] = DEFAULT_EXCLUDED_PATTERNS,
    converted_suffixes: tuple[str, ...] = (),
) -> ArtifactKind | None:
    if is_excluded(path, excluded_patterns):
        return None
    lower = path.casefold()
    # A converter's suffixes are lowercase, and files like Diagram.PNG are common.
    if lower.endswith(_DOC_SUFFIXES) or lower.endswith(converted_suffixes):
        return "document"
    if lower.endswith(_HTML_SUFFIXES):
        return "html"
    if lower.endswith(_SOURCE_SUFFIXES) or any(check(path) for check in _STRUCTURED_PATHS):
        return "source"
    return None


class ReconciliationService:
    def __init__(
        self,
        *,
        client: AzureDevOpsClient,
        checkpoints: SqliteCheckpointStore,
        pipeline: IngestionPipeline,
        revision_store: SqliteRevisionStore | None = None,
        environments: tuple[Environment, ...] = (),
        release_tag_pattern: re.Pattern[str] | None = None,
        release_limit: int | None = None,
        excluded_patterns: Iterable[str] = DEFAULT_EXCLUDED_PATTERNS,
        converters: DocumentConverters | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self._client = client
        self._redactor = redactor or Redactor()
        # None: binary documents stay ignored, as before conversion existed.
        self._converters = converters
        # Vendored/generated paths never collected (ingestion/exclusions.py);
        # pass (*DEFAULT_EXCLUDED_PATTERNS, *extra) to extend the defaults.
        self._excluded_patterns = tuple(excluded_patterns)
        self._checkpoints = checkpoints
        self._pipeline = pipeline
        self._revision_store = revision_store
        self._environments = environments
        # None: every tag is a release, and all of them are indexed.
        self._release_tag_pattern = release_tag_pattern
        self._release_limit = release_limit

    def _pending(
        self,
        project: str,
        repository: str,
        path: str,
        revision: str,
        *,
        object_id: str | None,
        deleted: bool = False,
    ) -> PendingArtifact | None:
        converters = self._converters
        kind = _kind_for_path(
            path,
            self._excluded_patterns,
            converters.suffixes if converters is not None else (),
        )
        if kind is None:
            return None
        artifact_kind: ArtifactKind = kind
        convert = converters is not None and converters.supports(path)

        async def load() -> SourceArtifact:
            if deleted:
                content = ""
            elif convert and converters is not None:
                data = await self._client.file_bytes(repository, path, revision)
                content = await converters.convert(data, path)
            else:
                content = await self._client.file_text(repository, path, revision)
            return SourceArtifact(
                project_id=ProjectId(project),
                artifact_id=ArtifactId(f"git:{repository}:{path}"),
                kind=artifact_kind,
                revision=revision,
                content=content,
                observed_at=datetime.now(UTC),
                path=path,
                repository=repository,
                commit_sha=revision,
                deleted=deleted,
            )

        return PendingArtifact(
            artifact_id=ArtifactId(f"git:{repository}:{path}"),
            # A deleted file has no blob to identify it by, but loading it
            # fetches nothing, so the pipeline fingerprints it for free.
            fingerprint=(
                blob_fingerprint(object_id) if object_id and not deleted else None
            ),
            load=load,
        )

    async def collect_git_artifacts(
        self,
        project: str,
        repository: str,
        old_sha: str,
        new_sha: str,
    ) -> list[PendingArtifact]:
        items = await self._client.changed_files(repository, old_sha, new_sha)
        output: list[PendingArtifact] = []
        for item in items:
            # Azure DevOps reports composite change types such as
            # "delete, sourceRename" or "edit, rename", not just a bare
            # "delete"; an exact-match check misses those, then tries to
            # fetch content for a path that no longer exists at new_sha.
            change_types = {t.strip() for t in item.change_type.casefold().split(",")}
            pending = self._pending(
                project,
                repository,
                item.path,
                new_sha,
                object_id=item.object_id,
                deleted="delete" in change_types,
            )
            if pending is not None:
                output.append(pending)
        return output

    async def collect_full_artifacts(
        self, project: str, repository: str, new_sha: str
    ) -> list[PendingArtifact]:
        output: list[PendingArtifact] = []
        for file in await self._client.list_files(repository, new_sha):
            pending = self._pending(
                project, repository, file.path, new_sha, object_id=file.object_id
            )
            if pending is not None:
                output.append(pending)
        return output

    async def collect_retry_artifacts(
        self,
        project: str,
        repository: str,
        ref: str,
        new_sha: str,
        artifact_ids: frozenset[str],
    ) -> list[PendingArtifact]:
        """Pending artifacts for just the given previously failed files."""
        blobs = {f.path: f.object_id for f in await self._client.list_files(repository, new_sha)}
        prefix = f"git:{repository}:"
        output: list[PendingArtifact] = []
        for artifact_id in sorted(artifact_ids):
            path = artifact_id.removeprefix(prefix)
            pending = (
                self._pending(project, repository, path, new_sha, object_id=blobs[path])
                if artifact_id.startswith(prefix) and path in blobs
                else None
            )
            if pending is None:
                # Gone from this commit (or no longer a supported file):
                # nothing left to retry.
                await self._checkpoints.set_failed(project, repository, ref, artifact_id, False)
                continue
            output.append(pending)
        return output

    async def sync_work_item(
        self, project: str, work_item_id: int
    ) -> SourceArtifact | None:
        payload = await self._client.get_work_item(work_item_id)
        revision = str(payload["rev"])
        key = str(work_item_id)
        known = await self._checkpoints.get(project, _WORK_ITEM_REPOSITORY, key)
        if known == revision:
            return None
        # Fetched only after the revision check: unchanged work items must not
        # cost an extra request on every reconciliation pass.
        try:
            comments = await self._client.work_item_comments(work_item_id)
        except httpx.HTTPStatusError as exc:
            # The comments endpoint is a preview API and may be refused or absent
            # (403/404/5xx); a work item without comments is better than none. A
            # network error is not caught: it says nothing about the endpoint, and
            # the sync is retried.
            audit(
                "work_item_comments_unavailable",
                work_item_id=work_item_id,
                status=exc.response.status_code,
            )
            comments = []
        images, attachments = await self._convert_work_item_attachments(
            project, work_item_id, payload
        )
        artifact = work_item_artifact(
            ProjectId(project),
            payload,
            comments=comments,
            images=images,
            attachments=attachments,
            redactor=self._redactor,
        )
        await self._pipeline.persist_project_artifact(ProjectId(project), artifact)
        await self._checkpoints.set(project, _WORK_ITEM_REPOSITORY, key, revision)
        return artifact

    async def _convert_work_item_attachments(
        self, project: str, work_item_id: int, payload: dict[str, Any]
    ) -> tuple[list[ConvertedAttachment], list[ConvertedAttachment]]:
        """(images, attachments) of a work item as text, for the formats we can convert.

        A file that cannot be converted never fails the work item: it is listed with
        a placeholder and retried on the next revision. Only a model-server outage
        propagates, so the sync stops and a rerun resumes.
        """
        converters = self._converters
        if converters is None:
            return [], []
        fields = payload["fields"]
        embedded = [
            *embedded_attachments(fields.get("System.Description") or ""),
            *embedded_attachments(fields.get("Microsoft.VSTS.Common.AcceptanceCriteria") or ""),
        ]
        # The same attachment is often both pasted into the text and attached. It is
        # converted once and listed once, as an image when it was embedded.
        wanted: dict[str, tuple[AttachmentRef, bool]] = {}
        for refs, is_image in ((embedded, True), (attached_files(payload), False)):
            for ref in refs:
                if converters.supports(ref.name) and ref.attachment_id not in wanted:
                    wanted[ref.attachment_id] = (ref, is_image)
        selected = list(wanted.values())
        if len(selected) > _MAX_ATTACHMENTS_PER_WORK_ITEM:
            audit(
                "attachments_truncated",
                work_item_id=work_item_id,
                skipped=len(selected) - _MAX_ATTACHMENTS_PER_WORK_ITEM,
            )
            selected = selected[:_MAX_ATTACHMENTS_PER_WORK_ITEM]
        images: list[ConvertedAttachment] = []
        attachments: list[ConvertedAttachment] = []
        for ref, is_image in selected:
            converted = await self._convert_attachment(project, work_item_id, ref)
            if converted is not None:
                (images if is_image else attachments).append(converted)
        return images, attachments

    async def _convert_attachment(
        self, project: str, work_item_id: int, ref: AttachmentRef
    ) -> ConvertedAttachment | None:
        converters = self._converters
        assert converters is not None  # only reached with conversion enabled
        cached = await self._checkpoints.get_converted_attachment(project, ref.attachment_id)
        if cached is not None:
            return ConvertedAttachment(ref.name, cached)
        failure_key = f"{work_item_id}:{ref.attachment_id}"
        try:
            data = await self._client.attachment_bytes(ref.url)
            text = await converters.convert(data, ref.name)
        except ForeignAttachmentError:
            audit("attachment_skipped_foreign_host", attachment_id=ref.attachment_id)
            return None
        except (DocumentTooLargeError, DocumentConversionError, httpx.HTTPError) as exc:
            audit(
                "attachment_conversion_failed",
                attachment_id=ref.attachment_id,
                error_type=type(exc).__name__,
                status=exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None,
            )
            if _is_transient(exc):
                attempts = await self._checkpoints.set_failed(
                    project, _WORK_ITEM_REPOSITORY, _ATTACHMENT_FAILURES, failure_key, True
                )
                # The work item is left unsynced so a later pass tries again, but not
                # forever: a file that keeps failing is listed with a placeholder.
                if attempts < _MAX_ATTEMPTS:
                    raise TransientAttachmentError(work_item_id) from exc
            return ConvertedAttachment(ref.name, None)
        # The text is already redacted by the converters, and only successes are
        # cached, so a failed attachment is tried again.
        await self._checkpoints.set_converted_attachment(project, ref.attachment_id, text)
        await self._checkpoints.set_failed(
            project, _WORK_ITEM_REPOSITORY, _ATTACHMENT_FAILURES, failure_key, False
        )
        return ConvertedAttachment(ref.name, text)

    async def delete_work_item(
        self, project: str, work_item_id: int, *, revision: str
    ) -> None:
        artifact = SourceArtifact(
            project_id=ProjectId(project),
            artifact_id=ArtifactId(f"work-item:{work_item_id}"),
            kind="work_item",
            revision=revision,
            content="",
            observed_at=datetime.now(UTC),
            deleted=True,
        )
        await self._pipeline.persist_project_artifact(ProjectId(project), artifact)
        await self._checkpoints.delete(
            project, _WORK_ITEM_REPOSITORY, str(work_item_id)
        )

    async def reconcile_work_items(
        self, project: str, work_item_types: tuple[str, ...]
    ) -> None:
        current_ids = set(await self._client.list_work_item_ids(work_item_types))
        known = await self._checkpoints.list_for_repository(project, _WORK_ITEM_REPOSITORY)
        for work_item_id in sorted(current_ids):
            try:
                await self.sync_work_item(project, work_item_id)
            except TransientAttachmentError:
                # Its checkpoint did not advance, so the next pass retries it; the
                # other work items must not wait for that.
                audit("work_item_sync_deferred", work_item_id=work_item_id)
        for key, revision in known.items():
            if key.isdigit() and int(key) not in current_ids:
                await self.delete_work_item(
                    project,
                    int(key),
                    revision=f"reconciled-delete:{revision}",
                )

    async def _release_for_tag(
        self, project: str, repository: str, ref: str, new_sha: str
    ) -> tuple[Release, str | None]:
        if self._revision_store is None:
            raise RuntimeError("revision store required for release tags")
        project_id = ProjectId(project)
        tag = ref.removeprefix("refs/tags/")
        release_id = ReleaseId(tag)

        # A release's predecessor is decided once, at first creation, and
        # must never be recomputed on a later re-sync (force-moved tag,
        # redelivered webhook): recomputing from "current latest ready
        # release" can resolve to this exact release once it is itself
        # ready and latest, making it its own predecessor and permanently
        # emptying its release-changes diff.
        # Any status: a release that finished "partial" has a record too, and
        # looking only at ready ones made a retry of it pick "the latest
        # release", which by then was the release itself.
        existing = await self._revision_store.get_release(
            project_id, release_id, any_status=True
        )
        if existing is not None:
            predecessor = existing.predecessor
            base_commit = (
                await self._revision_store.get_release(
                    project_id, predecessor, any_status=True
                )
                if predecessor is not None
                else None
            )
            base_sha = base_commit.commit_sha if base_commit is not None else None
        else:
            # A release whose pass finished with a few failed files still
            # has the rest applied; diffing against it beats a full backfill
            # of the whole repository because of one bad file.
            previous = await self._revision_store.get_latest_release(
                project_id, include_partial=True
            )
            predecessor = previous.release_id if previous else None
            base_sha = previous.commit_sha if previous else None

        commit = await self._client.get_commit(repository, new_sha)
        raw_date = (commit.get("committer") or {}).get("date")
        effective_at = (
            datetime.fromisoformat(str(raw_date))
            if raw_date
            else datetime.now(UTC)
        )
        release = Release(
            project_id=project_id,
            release_id=release_id,
            tag=tag,
            commit_sha=new_sha,
            effective_at=effective_at,
            predecessor=predecessor,
        )
        await self._revision_store.save_release(release)
        await self._revision_store.set_release_status(
            project_id, release.release_id, "indexing"
        )
        return release, base_sha

    async def _record_release_environments(
        self, project: str, repository: str, release: Release
    ) -> None:
        """Record which release-tracking environments this release has reached.

        Membership is derived rather than configured: a tag's commit being an
        ancestor of an environment's branch head is exactly what "this release
        is on that branch" means. A commit can be contained in several
        branches, so a release can legitimately reach more than one.
        """
        if self._revision_store is None or not self._environments:
            return
        targets = [e for e in self._environments if e.mode == "release"]
        if not targets:
            return
        heads = {ref.name: ref.object_id for ref in await self._client.list_refs(repository)}
        for environment in targets:
            head = heads.get(environment.ref)
            if head is None:
                continue
            if await self._client.is_ancestor(repository, release.commit_sha, head):
                await self._revision_store.mark_release_environment(
                    ProjectId(project), release.release_id, environment.name
                )

    async def sync_ref(
        self,
        project: str,
        repository: str,
        ref: str,
        old_sha: str | None,
        new_sha: str,
    ) -> None:
        # The checkpoint store, not the caller-supplied old_sha, is authoritative
        # for the diff base. A webhook delivery carries an old_sha claimed by the
        # payload, which is untrusted and may be stale (redelivery/replay); using
        # our own last-applied sha instead both prevents that value from steering
        # which commit range gets diffed and makes an exact-replay of an
        # already-applied update a no-op.
        known = await self._checkpoints.get(project, repository, ref)
        retry: frozenset[str] = frozenset()
        if known is not None and known == new_sha:
            # Already synced to this commit. Its checkpoint advanced past any
            # files that failed, so without this they'd never run again.
            retry = await self._checkpoints.retryable_failures(
                project, repository, ref, max_attempts=_MAX_ATTEMPTS
            )
            if not retry:
                return
        release = None
        base_sha = known if known is not None else old_sha
        try:
            if ref.startswith("refs/tags/"):
                release, base_sha = await self._release_for_tag(
                    project, repository, ref, new_sha
                )

            if retry:
                artifacts = await self.collect_retry_artifacts(
                    project, repository, ref, new_sha, retry
                )
            elif base_sha is None or base_sha == _ZERO_SHA:
                artifacts = await self.collect_full_artifacts(project, repository, new_sha)
            else:
                artifacts = await self.collect_git_artifacts(
                    project, repository, base_sha, new_sha
                )

            await self._pipeline.persist(
                project_id=project,
                repository_name=repository,
                ref=ref,
                sha=new_sha,
                artifacts=artifacts,
                release=release,
            )
        except PartialReleaseSyncError:
            # The pass completed and its failed files are queued for retry:
            # "partial", which a later release can still diff against.
            if release is not None and self._revision_store is not None:
                await self._revision_store.set_release_status(
                    ProjectId(project), release.release_id, "partial"
                )
                await self._record_release_environments(project, repository, release)
            raise
        except Exception:
            # This must wrap release creation and artifact collection, not
            # just persist(): a failure fetching the tagged commit or diffing
            # changed files happens before persist() is even reached, and
            # without this the release would be left stuck in "indexing"
            # forever instead of recoverably "failed".
            if release is not None and self._revision_store is not None:
                await self._revision_store.set_release_status(
                    ProjectId(project), release.release_id, "failed"
                )
            raise
        if release is not None and self._revision_store is not None:
            await self._revision_store.set_release_status(
                ProjectId(project), release.release_id, "ready"
            )
            await self._record_release_environments(project, repository, release)

    async def sync_current_ref(self, project: str, repository: str, ref: str) -> None:
        """Sync a ref to the commit Azure DevOps currently resolves it to.

        Used for tag pushes, whose webhook newObjectId is the tag object for
        annotated tags rather than a commit. A ref that no longer exists (tag
        deletion) has nothing to index, and neither does a tag that isn't a
        release (a pre-release or feature tag).
        """
        if ref.startswith("refs/tags/") and not self._is_release(ref):
            return
        current = await self._client.get_ref(repository, ref)
        if current is None:
            return
        known = await self._checkpoints.get(project, repository, ref)
        await self.sync_ref(project, repository, ref, known, current.object_id)

    def _is_release(self, ref: str) -> bool:
        if not ref.startswith("refs/tags/"):
            return False
        pattern = self._release_tag_pattern
        return pattern is None or pattern.fullmatch(ref) is not None

    async def _release_window(
        self, repository: str, tags: list[GitRef]
    ) -> list[tuple[str, GitRef]]:
        """The newest release tags as (commit date, tag), oldest first.

        Commit date, not name: names sort 3.24.0 after 3.238.0. Releases that
        build on a predecessor go in this order; a first sync instead builds
        the newest and fills the older ones in behind it (_reconcile_releases).
        """
        semaphore = asyncio.Semaphore(8)

        async def dated(tag: GitRef) -> tuple[str, str, GitRef]:
            async with semaphore:
                commit = await self._client.get_commit(repository, tag.object_id)
            return str((commit.get("committer") or {}).get("date", "")), tag.name, tag

        ordered = sorted(
            await asyncio.gather(*(dated(tag) for tag in tags)),
            key=lambda item: (item[0], item[1]),
        )
        if self._release_limit is not None:
            ordered = ordered[-self._release_limit:]
        return [(date, tag) for date, _, tag in ordered]

    async def reconcile_refs(
        self,
        project: str,
        repository: str,
        tracked_refs: set[str],
    ) -> None:
        refs = await self._client.list_refs(repository)
        branches = [ref for ref in refs if ref.name in tracked_refs]
        releases = await self._release_window(
            repository,
            [ref for ref in refs if ref.name not in tracked_refs and self._is_release(ref.name)],
        )
        for ref in branches:
            await self._reconcile_one(project, repository, ref)
        await self._reconcile_releases(project, repository, releases)

    async def _reconcile_one(self, project: str, repository: str, ref: GitRef) -> None:
        known = await self._checkpoints.get(project, repository, ref.name)
        try:
            # Called even when the checkpoint matches: sync_ref returns at
            # once unless the ref has failed files left to retry.
            await self.sync_ref(project, repository, ref.name, known, ref.object_id)
        except PartialReleaseSyncError as exc:
            self._audit_incomplete(project, repository, ref, exc)

    @staticmethod
    def _audit_incomplete(
        project: str, repository: str, ref: GitRef, error: PartialReleaseSyncError
    ) -> None:
        # Its good files are applied and its failures are recorded for retry;
        # one bad file must not block every later ref.
        audit(
            "release_sync_incomplete",
            project_id=project,
            repository=repository,
            ref=ref.name,
            error=str(error),
        )

    async def _reconcile_releases(
        self, project: str, repository: str, window: list[tuple[str, GitRef]]
    ) -> None:
        """Index the release window.

        A first sync builds the newest release as a full snapshot, so the
        latest knowledge is queryable as soon as that finishes, then fills in
        the older ones behind it, newest to oldest. Once any release exists,
        new ones build on their predecessor as usual (older ones already in
        place are never rebuilt), and an interrupted fill-in resumes.
        """
        store = self._revision_store
        baseline = (
            await self._baseline_index(project, repository, window) if store is not None else None
        )
        if baseline is None:
            for _, ref in window:
                await self._reconcile_one(project, repository, ref)
            return

        def release_id(index: int) -> ReleaseId:
            return ReleaseId(window[index][1].name.removeprefix("refs/tags/"))

        def successor(index: int) -> Release:
            raw, ref = window[index]
            return Release(
                project_id=ProjectId(project),
                release_id=release_id(index),
                tag=release_id(index),
                commit_sha=ref.object_id,
                effective_at=_parse_commit_date(raw),
            )

        await self._sync_history_ref(
            project, repository, window[baseline][1], kind="baseline",
            predecessor=release_id(baseline - 1) if baseline > 0 else None, successor=None,
        )
        for _, ref in window[baseline + 1:]:
            await self._reconcile_one(project, repository, ref)
        for index in range(baseline - 1, -1, -1):
            await self._sync_history_ref(
                project, repository, window[index][1], kind="backfill",
                predecessor=release_id(index - 1) if index > 0 else None,
                successor=successor(index + 1),
            )

    async def _baseline_index(
        self, project: str, repository: str, window: list[tuple[str, GitRef]]
    ) -> int | None:
        """Where the release indexed first sits in the window, or None to index
        in order, oldest first."""
        store = self._revision_store
        assert store is not None
        project_id = ProjectId(project)
        anchors = await store.get_release_anchors(project_id)
        for index, (_, ref) in enumerate(window):
            if anchors.get(ref.name.removeprefix("refs/tags/")) == "baseline":
                return index
        if any(kind == "baseline" for kind in anchors.values()):
            # Its tag has left the window: only newer releases remain.
            return None
        # One release has nothing to fill in behind it.
        if len(window) > 1 and await store.get_latest_release(
            project_id, include_partial=True
        ) is None:
            return len(window) - 1
        return None

    async def _sync_history_ref(
        self,
        project: str,
        repository: str,
        ref: GitRef,
        *,
        kind: Literal["baseline", "backfill"],
        predecessor: ReleaseId | None,
        successor: Release | None,
    ) -> None:
        """Index a release newest-first: the baseline in full, an older one as
        the difference to its (already indexed) successor.

        The predecessor is fixed by the window rather than by what is indexed
        so far, so release comparisons work once the older release is in.
        """
        store = self._revision_store
        assert store is not None
        known = await self._checkpoints.get(project, repository, ref.name)
        retry: frozenset[str] = frozenset()
        if known == ref.object_id:
            retry = await self._checkpoints.retryable_failures(
                project, repository, ref.name, max_attempts=_MAX_ATTEMPTS
            )
            if not retry:
                return
        project_id = ProjectId(project)
        tag = ref.name.removeprefix("refs/tags/")
        commit = await self._client.get_commit(repository, ref.object_id)
        release = Release(
            project_id=project_id,
            release_id=ReleaseId(tag),
            tag=tag,
            commit_sha=ref.object_id,
            effective_at=_parse_commit_date((commit.get("committer") or {}).get("date")),
            predecessor=predecessor,
        )
        await store.save_release(release)
        await store.add_release_anchor(project_id, release.release_id, kind)
        await store.set_release_status(project_id, release.release_id, "indexing")
        try:
            if retry:
                artifacts = await self.collect_retry_artifacts(
                    project, repository, ref.name, ref.object_id, retry
                )
            elif successor is None:
                artifacts = await self.collect_full_artifacts(project, repository, ref.object_id)
            else:
                # Base is the newer release, so the diff says what the older one
                # looked like for every file that differs.
                artifacts = await self.collect_git_artifacts(
                    project, repository, successor.commit_sha, ref.object_id
                )
            await self._pipeline.persist(
                project_id=project,
                repository_name=repository,
                ref=ref.name,
                sha=ref.object_id,
                artifacts=artifacts,
                release=release,
                history=HistoryPass(kind, successor),
            )
        except PartialReleaseSyncError as exc:
            await store.set_release_status(project_id, release.release_id, "partial")
            await self._record_release_environments(project, repository, release)
            self._audit_incomplete(project, repository, ref, exc)
            return
        except Exception:
            await store.set_release_status(project_id, release.release_id, "failed")
            raise
        await store.set_release_status(project_id, release.release_id, "ready")
        await self._record_release_environments(project, repository, release)
