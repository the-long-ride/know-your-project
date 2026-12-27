import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal

import httpx

from know_your_project.domain.artifacts import SourceArtifact
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.extraction.llm import ModelServerUnavailableError
from know_your_project.extraction.service import ExtractionService, UnsupportedArtifactError
from know_your_project.infrastructure.logging import audit
from know_your_project.infrastructure.usage import TokenUsage, token_usage
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.models import PendingArtifact
from know_your_project.knowledge.interfaces import KnowledgeRepository
from know_your_project.revisions.engine import RevisionEngine
from know_your_project.revisions.models import HISTORY_FLOOR, Release, RevisionPlan
from know_your_project.revisions.store import SqliteRevisionStore


@dataclass(frozen=True)
class HistoryPass:
    """A release indexed newest-first rather than on top of its predecessor.

    The "baseline" is the first one, built as a full snapshot. A "backfill" is
    an older release, filled in behind `successor`, the next newer release.
    """

    kind: Literal["baseline", "backfill"]
    successor: Release | None = None


class PartialReleaseSyncError(Exception):
    """One or more artifacts failed while persisting a release.

    Raised only after the checkpoint has already been advanced and every
    successfully processed artifact has already been durably applied: the
    caller should not mark the release "ready", since spec section 13.3
    requires every artifact in a release to reach a terminal successful
    state first, but nothing here needs to be rolled back.
    """


def content_fingerprint(artifact: SourceArtifact) -> str:
    marker = "deleted" if artifact.deleted else "present"
    return hashlib.sha256(f"{marker}\0{artifact.content}".encode()).hexdigest()


# A resume skips thousands of finished files in a row; without a report every
# so often the progress display would sit still until the first new file.
_SKIP_PROGRESS_EVERY = 25


def _duration(seconds: float) -> str:
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d{hours:02d}h{minutes:02d}m"
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


class IngestionPipeline:
    def __init__(
        self,
        *,
        extraction: ExtractionService,
        revision_engine: RevisionEngine,
        revision_store: SqliteRevisionStore,
        repository: KnowledgeRepository,
        checkpoints: SqliteCheckpointStore,
    ) -> None:
        self._extraction = extraction
        self._engine = revision_engine
        self._revision_store = revision_store
        self._repository = repository
        self._checkpoints = checkpoints

    async def _plan_artifact(
        self,
        *,
        project: ProjectId,
        artifact: SourceArtifact,
        scope: str,
        effective_at: datetime,
        release: Release | None = None,
        successor: Release | None = None,
    ) -> RevisionPlan:
        candidates = await self._extraction.extract(artifact)
        if release is not None:
            candidates = [
                candidate.model_copy(update={
                    "provenance": candidate.provenance.model_copy(
                        update={"release_id": release.release_id}
                    )
                })
                for candidate in candidates
            ]
        previous = await self._revision_store.get_active_facts(
            project, artifact.artifact_id, scope
        )
        if successor is not None and release is not None:
            return self._engine.plan_backfill(
                project_id=project,
                artifact_id=artifact.artifact_id,
                active=previous,
                history=await self._revision_store.get_history_facts(
                    project, artifact.artifact_id
                ),
                current=candidates,
                observed_at=effective_at,
                boundary=successor.effective_at,
                scope=scope,
            )
        return self._engine.plan(
            project_id=project,
            artifact_id=artifact.artifact_id,
            previous=previous,
            current=candidates,
            effective_at=effective_at,
            scope=scope,
        )

    async def _persist_one(
        self,
        *,
        project: ProjectId,
        project_id: str,
        artifact: SourceArtifact,
        scope: str,
        effective_at: datetime,
        release: Release | None,
        successor: Release | None = None,
    ) -> bool:
        """Plan, apply, and record one artifact's facts as a single unit.

        Returns False (and never raises) if this artifact failed, so the
        caller can keep processing the rest of the batch: one bad file must
        not make the whole repository unsynchronizable. Applying the graph
        mutations and updating active_facts back-to-back for just this one
        artifact — rather than batching both phases across the whole ref —
        means a failure on a later artifact can never orphan an earlier
        artifact's edges in a state SQLite doesn't know about.
        """
        try:
            plan = await self._plan_artifact(
                project=project,
                artifact=artifact,
                scope=scope,
                effective_at=effective_at,
                release=release,
                successor=successor,
            )
        except UnsupportedArtifactError:
            # No parser for this artifact: leave its previously known facts
            # untouched rather than treating "we can't parse it" as if the
            # artifact had genuinely become fact-less.
            return True
        except ModelServerUnavailableError:
            # Not this artifact's fault: every remaining one would fail the
            # same way. Stop the whole sync before the checkpoint advances,
            # so a rerun resumes here once the model server is back.
            raise
        except Exception as exc:  # noqa: BLE001 - per-artifact isolation boundary
            self._audit_artifact_failure("artifact_extraction_failed", project_id, artifact, exc)
            return False

        try:
            await self._repository.apply(project_id, plan.mutations)
            await self._revision_store.replace_active_facts(
                project, artifact.artifact_id, plan.active_versions, scope
            )
            if plan.history_versions is not None:
                await self._revision_store.replace_history_facts(
                    project, artifact.artifact_id, plan.history_versions
                )
        except Exception as exc:  # noqa: BLE001 - per-artifact isolation boundary
            self._audit_artifact_failure("artifact_persist_failed", project_id, artifact, exc)
            return False
        return True

    @staticmethod
    def _audit_artifact_failure(
        event: str, project_id: str, artifact: SourceArtifact, exc: Exception
    ) -> None:
        audit(
            event,
            project_id=project_id,
            artifact_id=str(artifact.artifact_id),
            error_type=type(exc).__name__,
        )

    async def _record_failure(
        self,
        project_id: str,
        repository_name: str,
        ref: str,
        artifact_id: ArtifactId,
        failures: list[ArtifactId],
    ) -> None:
        failures.append(artifact_id)
        attempts = await self._checkpoints.set_failed(
            project_id, repository_name, ref, str(artifact_id), True
        )
        audit(
            "artifact_failure_recorded",
            ref=ref,
            artifact_id=str(artifact_id),
            attempts=attempts,
        )

    @staticmethod
    def _audit_progress(
        ref: str,
        artifact_id: ArtifactId,
        index: int,
        total: int,
        skipped: int,
        failed: int,
        started: float,
        processed: int,
        tokens0: TokenUsage,
    ) -> None:
        # Skipped artifacts take no time, so the ETA is the average time of
        # the artifacts actually extracted this run, times what's left.
        elapsed = monotonic() - started
        tokens = token_usage().since(tokens0)
        audit(
            "sync_progress",
            ref=ref,
            artifact_id=str(artifact_id),
            done=index,
            total=total,
            percent=round(100 * index / total, 1),
            skipped=skipped,
            failed=failed,
            llm_calls=tokens.calls,
            tokens_in=tokens.prompt_tokens,
            tokens_out=tokens.completion_tokens,
            elapsed=_duration(elapsed),
            # Nothing extracted yet (a resume still skipping): no average to go on.
            eta=_duration(elapsed / processed * (total - index)) if processed else "–",
        )

    async def persist(
        self,
        *,
        project_id: str,
        repository_name: str,
        ref: str,
        sha: str,
        artifacts: Sequence[SourceArtifact | PendingArtifact],
        release: Release | None,
        history: HistoryPass | None = None,
    ) -> None:
        project = ProjectId(project_id)
        effective_at = release.effective_at if release else datetime.now(UTC)
        # The first release of a newest-first pass starts at the floor, not at
        # its own date: nothing says when its facts began.
        fact_start = HISTORY_FLOOR if history and history.kind == "baseline" else effective_at
        successor = history.successor if history else None
        scope = "release" if release else f"branch:{ref}"
        failures: list[ArtifactId] = []
        resumed = 0
        processed = 0
        total = len(artifacts)
        started = monotonic()
        tokens0 = token_usage()
        audit(
            "sync_started",
            project_id=project_id,
            repository=repository_name,
            ref=ref,
            total=total,
        )
        # Files that failed on an earlier run go last: they tend to fail again
        # (and a timeout burns minutes each), so a resume reaches unfinished
        # work first. The sort is stable, so the order is otherwise unchanged.
        failed_before = await self._checkpoints.list_failed(project_id, repository_name, ref)
        ordered = sorted(artifacts, key=lambda a: str(a.artifact_id) in failed_before)
        for index, item in enumerate(ordered, start=1):
            # Skip artifacts already fully applied for this ref with this
            # exact content: that is what makes a stopped backfill resumable
            # instead of re-extracting everything. Failures are never
            # recorded as done, so they are attempted again on the next run.
            done = await self._checkpoints.get_fingerprint(
                project_id, repository_name, ref, str(item.artifact_id)
            )
            if isinstance(item, PendingArtifact):
                # Checked against the blob id before downloading anything.
                if done is not None and done == item.fingerprint:
                    resumed += 1
                    if resumed % _SKIP_PROGRESS_EVERY == 0:
                        self._audit_progress(
                            ref, item.artifact_id, index, total, resumed, len(failures),
                            started, processed, tokens0,
                        )
                    continue
                try:
                    artifact = await item.load()
                except ModelServerUnavailableError:
                    raise
                except Exception as exc:  # noqa: BLE001 - per-artifact isolation boundary
                    # Downloading or converting can fail for this file alone;
                    # it must not abort the rest of the sync.
                    audit(
                        "artifact_load_failed",
                        project_id=project_id,
                        artifact_id=str(item.artifact_id),
                        error_type=type(exc).__name__,
                        # The one detail that tells a missing file from an outage; the
                        # message itself may carry file names or URLs.
                        status=(
                            exc.response.status_code
                            if isinstance(exc, httpx.HTTPStatusError)
                            else None
                        ),
                    )
                    processed += 1
                    await self._record_failure(
                        project_id, repository_name, ref, item.artifact_id, failures
                    )
                    self._audit_progress(
                        ref, item.artifact_id, index, total, resumed, len(failures),
                        started, processed, tokens0,
                    )
                    continue
                fingerprint = item.fingerprint or content_fingerprint(artifact)
            else:
                artifact = item
                fingerprint = content_fingerprint(artifact)
            if done is not None and done == content_fingerprint(artifact):
                # Finished under a content hash (recorded before blob ids
                # were used): unchanged, so re-record it by blob id, letting
                # later resumes skip it without the download.
                if fingerprint != done:
                    await self._checkpoints.set_fingerprint(
                        project_id, repository_name, ref, str(item.artifact_id), fingerprint
                    )
                resumed += 1
                if resumed % _SKIP_PROGRESS_EVERY == 0:
                    self._audit_progress(
                        ref, item.artifact_id, index, total, resumed, len(failures),
                        started, processed, tokens0,
                    )
                continue
            ok = await self._persist_one(
                project=project,
                project_id=project_id,
                artifact=artifact,
                scope=scope,
                effective_at=fact_start if successor is None else effective_at,
                release=release,
                successor=successor,
            )
            processed += 1
            artifact_id = str(artifact.artifact_id)
            if ok:
                await self._checkpoints.set_fingerprint(
                    project_id, repository_name, ref, artifact_id, fingerprint
                )
                if artifact_id in failed_before:
                    await self._checkpoints.set_failed(
                        project_id, repository_name, ref, artifact_id, False
                    )
            else:
                await self._record_failure(
                    project_id, repository_name, ref, artifact.artifact_id, failures
                )
            self._audit_progress(
                ref, artifact.artifact_id, index, total, resumed, len(failures),
                started, processed, tokens0,
            )

        audit(
            "sync_finished",
            project_id=project_id,
            repository=repository_name,
            ref=ref,
            total=total,
            skipped=resumed,
            extracted=processed - len(failures),
            failed=len(failures),
            llm_calls=(tokens := token_usage().since(tokens0)).calls,
            tokens_in=tokens.prompt_tokens,
            tokens_out=tokens.completion_tokens,
            elapsed=_duration(monotonic() - started),
        )
        if release is not None and successor is not None:
            await self._revision_store.snapshot_release_at(
                project, release.release_id, release.effective_at
            )
        elif release is not None:
            await self._revision_store.snapshot_release(project, release.release_id)
        # The checkpoint advances regardless of per-artifact failures above:
        # refusing to advance it here would mean one bad file blocks every
        # later commit on this ref forever, which spec section 13.3
        # explicitly rules out. Failures are recorded via audit() instead;
        # they do not yet feed an automatic retry queue.
        await self._checkpoints.set(project_id, repository_name, ref, sha)

        if failures:
            audit(
                "ref_persisted_with_failures",
                project_id=project_id,
                repository=repository_name,
                ref=ref,
                sha=sha,
                failed_artifact_count=len(failures),
            )
            if release is not None:
                raise PartialReleaseSyncError(
                    f"{len(failures)} artifact(s) failed while persisting "
                    f"release {release.release_id!r}"
                )

    async def persist_project_artifact(
        self, project_id: ProjectId, artifact: SourceArtifact
    ) -> None:
        scope = "project"
        ok = await self._persist_one(
            project=project_id,
            project_id=str(project_id),
            artifact=artifact,
            scope=scope,
            effective_at=artifact.observed_at,
            release=None,
        )
        if not ok:
            raise RuntimeError(
                f"failed to persist project artifact {artifact.artifact_id!r}"
            )
