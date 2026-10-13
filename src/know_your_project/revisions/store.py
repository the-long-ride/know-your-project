import json
from datetime import UTC, datetime

import aiosqlite

from know_your_project.domain.ids import ArtifactId, ProjectId, ReleaseId

from .models import FactVersion, Release


class SqliteRevisionStore:
    def __init__(self, path: str) -> None:
        self._path = path

    async def initialize(self) -> None:
        async with aiosqlite.connect(self._path) as db:
            # WAL lets the reconciliation loop's writes and MCP query reads
            # proceed concurrently instead of blocking each other under the
            # default rollback journal; this is a one-time, persistent,
            # file-level setting.
            await db.execute("PRAGMA journal_mode=WAL")
            await db.executescript("""
            CREATE TABLE IF NOT EXISTS releases (
              project TEXT NOT NULL, release_id TEXT NOT NULL, tag TEXT NOT NULL,
              commit_sha TEXT NOT NULL, effective_at TEXT NOT NULL, predecessor TEXT,
              status TEXT NOT NULL DEFAULT 'pending', PRIMARY KEY(project, release_id));
            CREATE TABLE IF NOT EXISTS active_facts (
              project TEXT NOT NULL, scope TEXT NOT NULL, artifact_id TEXT NOT NULL,
              edge_uuid TEXT NOT NULL, fact_json TEXT NOT NULL,
              PRIMARY KEY(project, scope, artifact_id, edge_uuid));
            CREATE TABLE IF NOT EXISTS release_snapshots (
              project TEXT NOT NULL, release_id TEXT NOT NULL, edge_uuid TEXT NOT NULL,
              fact_json TEXT NOT NULL, PRIMARY KEY(project, release_id, edge_uuid));
            -- Which environments a release has reached. A release tag's commit
            -- can be contained in several branches at once (main and develop
            -- both), so this is deliberately many-to-many rather than a column
            -- on releases.
            CREATE TABLE IF NOT EXISTS release_environments (
              project TEXT NOT NULL, release_id TEXT NOT NULL, environment TEXT NOT NULL,
              PRIMARY KEY(project, release_id, environment));
            -- Closed versions of release-scope facts, written only when older
            -- releases are filled in behind newer ones (see plan_backfill).
            -- Forward indexing never reads or writes this table.
            CREATE TABLE IF NOT EXISTS history_facts (
              project TEXT NOT NULL, artifact_id TEXT NOT NULL,
              edge_uuid TEXT NOT NULL, fact_json TEXT NOT NULL,
              PRIMARY KEY(project, artifact_id, edge_uuid));
            -- Releases indexed newest-first: 'baseline' (the first, a full
            -- snapshot) and 'backfill' (filled in behind it, newest to oldest).
            CREATE TABLE IF NOT EXISTS release_anchors (
              project TEXT NOT NULL, release_id TEXT NOT NULL, kind TEXT NOT NULL,
              PRIMARY KEY(project, release_id));
            CREATE INDEX IF NOT EXISTS idx_releases_latest_ready
              ON releases(project, status, effective_at DESC);
            """)
            await db.commit()

    async def save_release(self, release: Release) -> None:
        # Normalizing to UTC before serializing keeps every stored
        # effective_at in the same fixed-width, same-offset ISO-8601 form,
        # which is what makes plain TEXT lexicographic ordering below agree
        # with actual chronological order. Mixed offsets (e.g. +02:00 vs
        # +00:00) would otherwise sort incorrectly.
        effective_at_utc = release.effective_at.astimezone(UTC)
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT OR REPLACE INTO releases VALUES(?,?,?,?,?,?,COALESCE((SELECT status FROM releases WHERE project=? AND release_id=?),'pending'))",
                (
                    str(release.project_id), str(release.release_id), release.tag,
                    release.commit_sha, effective_at_utc.isoformat(),
                    str(release.predecessor) if release.predecessor else None,
                    str(release.project_id), str(release.release_id),
                ),
            )
            await db.commit()

    async def get_release(
        self, project: ProjectId, release_id: ReleaseId, *, any_status: bool = False
    ) -> Release | None:
        # Status-filtered like get_latest_release: an explicitly named
        # release that is still "indexing"/"pending"/"failed" must not be
        # served as if it were authoritative (spec section 13.3). Indexing
        # itself passes any_status: it needs the record of a release that is
        # not ready yet, or one that finished "partial".
        status_filter = "" if any_status else " AND status='ready'"
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT tag,commit_sha,effective_at,predecessor FROM releases "
                f"WHERE project=? AND release_id=?{status_filter}",
                (str(project), str(release_id)),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return Release(
            project_id=project,
            release_id=release_id,
            tag=row[0],
            commit_sha=row[1],
            effective_at=datetime.fromisoformat(row[2]),
            predecessor=ReleaseId(row[3]) if row[3] else None,
        )

    async def mark_release_environment(
        self, project: ProjectId, release_id: ReleaseId, environment: str
    ) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO release_environments VALUES(?,?,?)",
                (str(project), str(release_id), environment),
            )
            await db.commit()

    async def get_latest_release(
        self,
        project: ProjectId,
        environment: str | None = None,
        *,
        include_partial: bool = False,
    ) -> Release | None:
        # An environment restricts this to releases that have actually reached
        # it. Without that, PROD would answer with a tag that only exists on a
        # development branch, purely because it is the newest one overall.
        # "partial": the release's pass completed but some files failed. It
        # is still the right diff base for the next release (include_partial)
        # even though queries only answer from fully ready ones.
        statuses = "('ready','partial')" if include_partial else "('ready')"
        where = f"project=? AND status IN {statuses}"
        params: list[str] = [str(project)]
        if environment is not None:
            where += (
                " AND release_id IN (SELECT release_id FROM release_environments"
                " WHERE project=? AND environment=?)"
            )
            params += [str(project), environment]
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT release_id,tag,commit_sha,effective_at,predecessor FROM releases "
                f"WHERE {where} "
                # release_id is a deterministic (if semantically arbitrary)
                # tie-breaker: without one, two releases sharing an
                # effective_at (e.g. two tags on the same commit) make
                # "latest" nondeterministic across otherwise-identical calls.
                "ORDER BY effective_at DESC, release_id DESC LIMIT 1",
                tuple(params),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return Release(
            project_id=project,
            release_id=ReleaseId(row[0]),
            tag=row[1],
            commit_sha=row[2],
            effective_at=datetime.fromisoformat(row[3]),
            predecessor=ReleaseId(row[4]) if row[4] else None,
        )

    async def get_active_facts(
        self,
        project: ProjectId,
        artifact_id: ArtifactId,
        scope: str = "release",
    ) -> list[FactVersion]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT fact_json FROM active_facts WHERE project=? AND scope=? AND artifact_id=?",
                (str(project), scope, str(artifact_id)),
            )
            rows = await cur.fetchall()
            return [FactVersion.model_validate(json.loads(row[0])) for row in rows]

    async def replace_active_facts(
        self,
        project: ProjectId,
        artifact_id: ArtifactId,
        facts: list[FactVersion],
        scope: str = "release",
    ) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "DELETE FROM active_facts WHERE project=? AND scope=? AND artifact_id=?",
                (str(project), scope, str(artifact_id)),
            )
            await db.executemany(
                "INSERT INTO active_facts(project,scope,artifact_id,edge_uuid,fact_json) VALUES(?,?,?,?,?)",
                [
                    (str(project), scope, str(artifact_id), f.edge_uuid, f.model_dump_json())
                    for f in facts
                ],
            )
            await db.commit()

    async def snapshot_release(self, project: ProjectId, release_id: ReleaseId) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "DELETE FROM release_snapshots WHERE project=? AND release_id=?",
                (str(project), str(release_id)),
            )
            cur = await db.execute(
                "SELECT edge_uuid,fact_json FROM active_facts WHERE project=? AND scope='release'",
                (str(project),),
            )
            rows = await cur.fetchall()
            await db.executemany(
                "INSERT INTO release_snapshots(project,release_id,edge_uuid,fact_json) VALUES(?,?,?,?)",
                [(str(project), str(release_id), row[0], row[1]) for row in rows],
            )
            await db.commit()

    async def snapshot_release_at(
        self, project: ProjectId, release_id: ReleaseId, at: datetime
    ) -> None:
        """Snapshot the release-scope facts that were valid at `at`.

        For a release filled in behind newer ones: unlike snapshot_release, the
        current facts are not all valid then, and some past ones are.
        """
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT edge_uuid,fact_json FROM active_facts WHERE project=? AND scope='release'",
                (str(project),),
            )
            rows = list(await cur.fetchall())
            cur = await db.execute(
                "SELECT edge_uuid,fact_json FROM history_facts WHERE project=?",
                (str(project),),
            )
            rows += await cur.fetchall()
            valid = []
            for edge_uuid, fact_json in rows:
                fact = FactVersion.model_validate(json.loads(fact_json))
                if fact.valid_from <= at and (fact.valid_to is None or fact.valid_to > at):
                    valid.append((str(project), str(release_id), edge_uuid, fact_json))
            await db.execute(
                "DELETE FROM release_snapshots WHERE project=? AND release_id=?",
                (str(project), str(release_id)),
            )
            await db.executemany(
                "INSERT INTO release_snapshots(project,release_id,edge_uuid,fact_json) VALUES(?,?,?,?)",
                valid,
            )
            await db.commit()

    async def get_history_facts(
        self, project: ProjectId, artifact_id: ArtifactId
    ) -> list[FactVersion]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT fact_json FROM history_facts WHERE project=? AND artifact_id=?",
                (str(project), str(artifact_id)),
            )
            rows = await cur.fetchall()
        return [FactVersion.model_validate(json.loads(row[0])) for row in rows]

    async def replace_history_facts(
        self, project: ProjectId, artifact_id: ArtifactId, facts: list[FactVersion]
    ) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "DELETE FROM history_facts WHERE project=? AND artifact_id=?",
                (str(project), str(artifact_id)),
            )
            await db.executemany(
                "INSERT INTO history_facts(project,artifact_id,edge_uuid,fact_json) VALUES(?,?,?,?)",
                [
                    (str(project), str(artifact_id), f.edge_uuid, f.model_dump_json())
                    for f in facts
                ],
            )
            await db.commit()

    async def add_release_anchor(
        self, project: ProjectId, release_id: ReleaseId, kind: str
    ) -> None:
        if kind not in {"baseline", "backfill"}:
            raise ValueError(kind)
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT OR IGNORE INTO release_anchors VALUES(?,?,?)",
                (str(project), str(release_id), kind),
            )
            await db.commit()

    async def get_release_anchors(self, project: ProjectId) -> dict[str, str]:
        """Release id -> 'baseline' or 'backfill', for the releases indexed newest-first."""
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT release_id,kind FROM release_anchors WHERE project=?", (str(project),)
            )
            rows = await cur.fetchall()
        return {release_id: kind for release_id, kind in rows}

    async def get_release_snapshot(
        self, project: ProjectId, release_id: ReleaseId
    ) -> list[FactVersion]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT fact_json FROM release_snapshots WHERE project=? AND release_id=?",
                (str(project), str(release_id)),
            )
            rows = await cur.fetchall()
        return [FactVersion.model_validate(json.loads(row[0])) for row in rows]

    async def set_release_status(
        self, project: ProjectId, release_id: ReleaseId, status: str
    ) -> None:
        if status not in {"pending", "indexing", "ready", "partial", "failed"}:
            raise ValueError(status)
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "UPDATE releases SET status=? WHERE project=? AND release_id=?",
                (status, str(project), str(release_id)),
            )
            await db.commit()

    async def list_releases(self, project: ProjectId) -> list[dict[str, object]]:
        """Every release with its status and environments, newest first; for
        the status views, not for answering queries."""
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT r.release_id, r.tag, r.commit_sha, r.effective_at, r.predecessor, "
                "r.status, group_concat(e.environment) FROM releases r "
                "LEFT JOIN release_environments e "
                "ON e.project = r.project AND e.release_id = r.release_id "
                "WHERE r.project=? GROUP BY r.release_id ORDER BY r.effective_at DESC",
                (str(project),),
            )
            rows = await cur.fetchall()
        return [
            {
                "release_id": release_id,
                "tag": tag,
                "commit_sha": commit_sha,
                "effective_at": effective_at,
                "predecessor": predecessor,
                "status": status,
                "environments": sorted(environments.split(",")) if environments else [],
            }
            for release_id, tag, commit_sha, effective_at, predecessor, status, environments
            in rows
        ]
