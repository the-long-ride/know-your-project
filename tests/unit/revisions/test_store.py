from datetime import UTC, datetime, timedelta, timezone

from know_your_project.domain.ids import ArtifactId, ProjectId, ReleaseId
from know_your_project.revisions.models import Release
from know_your_project.revisions.store import SqliteRevisionStore


async def test_release_round_trip(tmp_path) -> None:
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    release = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    await store.save_release(release)
    await store.set_release_status(ProjectId("p"), ReleaseId("v1"), "ready")
    loaded = await store.get_release(ProjectId("p"), ReleaseId("v1"))
    assert loaded is not None
    assert loaded.commit_sha == "a" * 40
    assert await store.get_active_facts(ProjectId("p"), ArtifactId("x")) == []


async def test_get_release_does_not_serve_a_release_that_is_not_ready(tmp_path) -> None:
    """spec 13.3: a release is authoritative only once it has reached a
    terminal successful state. An explicitly named release that is still
    pending/indexing/failed must not be served as if it were."""
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    release = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("v1"), tag="v1",
        commit_sha="a" * 40, effective_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    await store.save_release(release)  # defaults to status='pending'

    assert await store.get_release(ProjectId("p"), ReleaseId("v1")) is None

    await store.set_release_status(ProjectId("p"), ReleaseId("v1"), "indexing")
    assert await store.get_release(ProjectId("p"), ReleaseId("v1")) is None

    await store.set_release_status(ProjectId("p"), ReleaseId("v1"), "failed")
    assert await store.get_release(ProjectId("p"), ReleaseId("v1")) is None

    await store.set_release_status(ProjectId("p"), ReleaseId("v1"), "ready")
    assert await store.get_release(ProjectId("p"), ReleaseId("v1")) is not None


async def test_get_latest_release_orders_by_effective_at_across_mixed_utc_offsets(tmp_path) -> None:
    """Storing effective_at UTC-normalized keeps TEXT ordering consistent
    with real chronological order even when releases were computed from
    commit timestamps in different offsets."""
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    earlier = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("earlier"), tag="earlier",
        commit_sha="a" * 40,
        # 22:00 UTC
        effective_at=datetime(2026, 9, 1, 22, 0, tzinfo=UTC),
    )
    later = Release(
        project_id=ProjectId("p"), release_id=ReleaseId("later"), tag="later",
        commit_sha="b" * 40,
        # 23:00 at +02:00 == 21:00 UTC, i.e. actually *before* `earlier`
        # despite the larger local hour and despite being saved second.
        effective_at=datetime(2026, 9, 1, 23, 0, tzinfo=timezone(timedelta(hours=2))),
    )
    for release in (earlier, later):
        await store.save_release(release)
        await store.set_release_status(ProjectId("p"), release.release_id, "ready")

    latest = await store.get_latest_release(ProjectId("p"))
    assert latest is not None
    assert latest.release_id == "earlier"


async def test_get_latest_release_is_deterministic_when_effective_at_ties(tmp_path) -> None:
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    same_time = datetime(2026, 9, 1, tzinfo=UTC)
    for tag in ("v1", "v2", "v3"):
        release = Release(
            project_id=ProjectId("p"), release_id=ReleaseId(tag), tag=tag,
            commit_sha="a" * 40, effective_at=same_time,
        )
        await store.save_release(release)
        await store.set_release_status(ProjectId("p"), release.release_id, "ready")

    first = await store.get_latest_release(ProjectId("p"))
    second = await store.get_latest_release(ProjectId("p"))
    assert first is not None
    assert first.release_id == second.release_id == "v3"  # release_id DESC tie-break


async def test_release_snapshot_captures_current_release_scope(tmp_path) -> None:
    from know_your_project.domain.artifacts import Provenance
    from know_your_project.revisions.models import FactVersion

    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    fact = FactVersion(
        edge_uuid="edge-1",
        artifact_id=ArtifactId("a"),
        scope="release",
        subject="PaymentRetry",
        predicate="max_attempts",
        value="3",
        confidence=1.0,
        valid_from=datetime(2026, 9, 1, tzinfo=UTC),
        provenance=Provenance(source_kind="git", source_id="a", release_id=ReleaseId("v1")),
    )
    await store.replace_active_facts(ProjectId("p"), ArtifactId("a"), [fact], "release")
    await store.snapshot_release(ProjectId("p"), ReleaseId("v1"))
    snapshot = await store.get_release_snapshot(ProjectId("p"), ReleaseId("v1"))
    assert [(f.subject, f.predicate, f.value) for f in snapshot] == [
        ("PaymentRetry", "max_attempts", "3")
    ]


async def test_latest_completed_release_includes_partial_ones(tmp_path) -> None:
    """A release whose pass finished with a few failed files is still the
    right diff base for the next one; otherwise one bad file forces the next
    release into a full backfill."""
    from datetime import UTC, datetime

    from know_your_project.domain.ids import ProjectId, ReleaseId
    from know_your_project.revisions.models import Release
    from know_your_project.revisions.store import SqliteRevisionStore

    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    for release_id, day, status in (("1.0", 1, "ready"), ("1.1", 2, "partial"), ("1.2", 3, "failed")):
        await store.save_release(Release(
            project_id=ProjectId("p"), release_id=ReleaseId(release_id), tag=release_id,
            commit_sha=str(day) * 40, effective_at=datetime(2026, 9, day, tzinfo=UTC),
        ))
        await store.set_release_status(ProjectId("p"), ReleaseId(release_id), status)

    completed = await store.get_latest_release(ProjectId("p"), include_partial=True)
    ready = await store.get_latest_release(ProjectId("p"))
    assert completed is not None and completed.release_id == "1.1"
    assert ready is not None and ready.release_id == "1.0"


async def test_snapshot_release_at_keeps_only_the_facts_valid_then(tmp_path) -> None:
    from know_your_project.domain.artifacts import Provenance
    from know_your_project.revisions.models import HISTORY_FLOOR, FactVersion

    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    artifact = ArtifactId("x")
    march = datetime(2026, 3, 1, tzinfo=UTC)

    def fact(value: str, start: datetime, end: datetime | None) -> FactVersion:
        return FactVersion(
            edge_uuid=value, artifact_id=artifact, subject="S", predicate=value, value=value,
            confidence=1.0, valid_from=start, valid_to=end,
            provenance=Provenance(source_kind="git", source_id="x"),
        )

    await store.replace_active_facts(
        ProjectId("p"), artifact, [fact("now", march, None), fact("always", HISTORY_FLOOR, None)]
    )
    await store.replace_history_facts(ProjectId("p"), artifact, [fact("before", HISTORY_FLOOR, march)])

    await store.snapshot_release_at(ProjectId("p"), ReleaseId("v1"), datetime(2026, 2, 1, tzinfo=UTC))

    snapshot = await store.get_release_snapshot(ProjectId("p"), ReleaseId("v1"))
    assert {f.value for f in snapshot} == {"always", "before"}


async def test_release_anchors_round_trip(tmp_path) -> None:
    store = SqliteRevisionStore(str(tmp_path / "state.db"))
    await store.initialize()
    await store.add_release_anchor(ProjectId("p"), ReleaseId("v2"), "baseline")
    await store.add_release_anchor(ProjectId("p"), ReleaseId("v1"), "backfill")
    await store.add_release_anchor(ProjectId("p"), ReleaseId("v2"), "baseline")  # idempotent

    assert await store.get_release_anchors(ProjectId("p")) == {"v2": "baseline", "v1": "backfill"}
    assert await store.get_release_anchors(ProjectId("other")) == {}
