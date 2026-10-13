from datetime import UTC, datetime

from know_your_project.domain.artifacts import FactCandidate, Provenance
from know_your_project.domain.ids import ArtifactId, ProjectId
from know_your_project.revisions.engine import RevisionEngine
from know_your_project.revisions.models import (
    HISTORY_FLOOR,
    FactVersion,
    RebaseFact,
    RevisionPlan,
    UpsertFact,
)

_ARTIFACT = ArtifactId("git:r:/a.md")
_FEB = datetime(2026, 2, 1, tzinfo=UTC)
_MAR = datetime(2026, 3, 1, tzinfo=UTC)
_PROVENANCE = Provenance(source_kind="git", source_id="x")


def _candidate(predicate: str, value: str) -> FactCandidate:
    return FactCandidate(
        subject="A", predicate=predicate, value=value, confidence=1.0, provenance=_PROVENANCE
    )


def _anchored(predicate: str, value: str, *, valid_to: datetime | None = None) -> FactVersion:
    return FactVersion(
        edge_uuid=f"{predicate}-{value}", artifact_id=_ARTIFACT, subject="A",
        predicate=predicate, value=value, confidence=1.0, valid_from=HISTORY_FLOOR,
        valid_to=valid_to, provenance=_PROVENANCE,
    )


def _backfill(
    active: list[FactVersion], history: list[FactVersion], current: list[FactCandidate],
    *, observed_at: datetime = _FEB, boundary: datetime = _MAR,
) -> RevisionPlan:
    return RevisionEngine().plan_backfill(
        project_id=ProjectId("p"), artifact_id=_ARTIFACT, active=active, history=history,
        current=current, observed_at=observed_at, boundary=boundary,
    )


def _valid_at(plan: RevisionPlan, at: datetime) -> set[tuple[str, str]]:
    return {
        (f.predicate, f.value)
        for f in [*plan.active_versions, *(plan.history_versions or [])]
        if f.valid_from <= at and (f.valid_to is None or f.valid_to > at)
    }


def test_a_fact_the_older_release_agrees_with_is_left_alone() -> None:
    plan = _backfill([_anchored("color", "red")], [], [_candidate("color", "red")])

    assert plan.mutations == []
    assert _valid_at(plan, _FEB) == {("color", "red")}


def test_a_changed_fact_starts_at_the_successor_and_the_older_value_covers_before_it() -> None:
    plan = _backfill([_anchored("color", "blue")], [], [_candidate("color", "red")])

    assert _valid_at(plan, _FEB) == {("color", "red")}
    assert _valid_at(plan, _MAR) == {("color", "blue")}
    assert [type(m) for m in plan.mutations] == [RebaseFact, UpsertFact]


def test_a_fact_the_older_release_lacks_starts_at_the_successor() -> None:
    plan = _backfill([_anchored("color", "blue")], [], [])

    assert _valid_at(plan, _FEB) == set()
    assert _valid_at(plan, _MAR) == {("color", "blue")}


def test_a_fact_only_the_older_release_has_ends_at_the_successor() -> None:
    plan = _backfill([], [], [_candidate("color", "red")])

    assert _valid_at(plan, _FEB) == {("color", "red")}
    assert _valid_at(plan, _MAR) == set()


def test_applying_the_same_release_again_changes_nothing() -> None:
    first = _backfill([_anchored("color", "blue")], [], [_candidate("color", "red")])
    second = _backfill(
        first.active_versions, first.history_versions or [], [_candidate("color", "red")]
    )

    assert second.mutations == []
    assert _valid_at(second, _FEB) == {("color", "red")}


def test_a_second_older_release_extends_the_chain_without_touching_later_versions() -> None:
    jan = datetime(2026, 1, 1, tzinfo=UTC)
    first = _backfill([_anchored("color", "blue")], [], [_candidate("color", "red")])

    second = _backfill(
        first.active_versions, first.history_versions or [], [_candidate("color", "green")],
        observed_at=jan, boundary=_FEB,
    )

    assert _valid_at(second, jan) == {("color", "green")}
    assert _valid_at(second, _FEB) == {("color", "red")}
    assert _valid_at(second, _MAR) == {("color", "blue")}


def test_a_fact_unchanged_across_several_releases_is_never_touched() -> None:
    jan = datetime(2026, 1, 1, tzinfo=UTC)
    first = _backfill([_anchored("mode", "x")], [], [_candidate("mode", "x")])
    second = _backfill(
        first.active_versions, first.history_versions or [], [_candidate("mode", "x")],
        observed_at=jan, boundary=_FEB,
    )

    assert first.mutations == second.mutations == []
    assert _valid_at(second, jan) == {("mode", "x")}
