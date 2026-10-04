import aiosqlite


class SqliteCheckpointStore:
    def __init__(self, path: str) -> None:
        self._path = path

    async def initialize(self) -> None:
        async with aiosqlite.connect(self._path) as db:
            # See SqliteRevisionStore.initialize: same database file, same
            # one-time WAL setting.
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("""
              CREATE TABLE IF NOT EXISTS checkpoints (
                project TEXT NOT NULL, repository TEXT NOT NULL, ref TEXT NOT NULL,
                sha TEXT NOT NULL, PRIMARY KEY(project, repository, ref)
              )
            """)
            # Which content each artifact was last fully applied with, per
            # ref. A ref's checkpoint only advances once every artifact in it
            # is done, so without this a stopped backfill restarts from zero.
            await db.execute("""
              CREATE TABLE IF NOT EXISTS artifact_fingerprints (
                project TEXT NOT NULL, repository TEXT NOT NULL, ref TEXT NOT NULL,
                artifact_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                PRIMARY KEY(project, repository, ref, artifact_id)
              )
            """)
            # Artifacts whose last attempt on a ref failed, and how many times
            # in a row, so they can be retried (after unfinished work, and
            # only up to a limit) instead of silently left behind.
            await db.execute("""
              CREATE TABLE IF NOT EXISTS artifact_failures (
                project TEXT NOT NULL, repository TEXT NOT NULL, ref TEXT NOT NULL,
                artifact_id TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(project, repository, ref, artifact_id)
              )
            """)
            # The table's first version had no attempts column; its rows each
            # stand for one failed attempt, which the default records.
            cur = await db.execute("PRAGMA table_info(artifact_failures)")
            if "attempts" not in {str(row[1]) for row in await cur.fetchall()}:
                await db.execute(
                    "ALTER TABLE artifact_failures "
                    "ADD COLUMN attempts INTEGER NOT NULL DEFAULT 1"
                )
            # Redacted converter output per work-item attachment. Attachments are
            # immutable and conversion (a vision model, a PDF parse) is slow, so a
            # new work-item revision must not convert them all again. Failed
            # conversions are never stored: they are retried.
            await db.execute("""
              CREATE TABLE IF NOT EXISTS converted_attachments (
                project TEXT NOT NULL, attachment_id TEXT NOT NULL, content TEXT NOT NULL,
                PRIMARY KEY(project, attachment_id)
              )
            """)
            await db.commit()

    async def get(self, project: str, repository: str, ref: str) -> str | None:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT sha FROM checkpoints WHERE project=? AND repository=? AND ref=?",
                (project, repository, ref),
            )
            row = await cur.fetchone()
            return row[0] if row else None

    async def list_for_repository(self, project: str, repository: str) -> dict[str, str]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT ref, sha FROM checkpoints WHERE project=? AND repository=?",
                (project, repository),
            )
            rows = await cur.fetchall()
        return {str(ref): str(sha) for ref, sha in rows}

    async def set(self, project: str, repository: str, ref: str, sha: str) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT INTO checkpoints VALUES(?,?,?,?) "
                "ON CONFLICT(project,repository,ref) DO UPDATE SET sha=excluded.sha",
                (project, repository, ref, sha),
            )
            await db.commit()

    async def delete(self, project: str, repository: str, ref: str) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "DELETE FROM checkpoints WHERE project=? AND repository=? AND ref=?",
                (project, repository, ref),
            )
            await db.commit()

    async def get_fingerprint(
        self, project: str, repository: str, ref: str, artifact_id: str
    ) -> str | None:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT fingerprint FROM artifact_fingerprints "
                "WHERE project=? AND repository=? AND ref=? AND artifact_id=?",
                (project, repository, ref, artifact_id),
            )
            row = await cur.fetchone()
            return row[0] if row else None

    async def set_fingerprint(
        self, project: str, repository: str, ref: str, artifact_id: str, fingerprint: str
    ) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT INTO artifact_fingerprints VALUES(?,?,?,?,?) "
                "ON CONFLICT(project,repository,ref,artifact_id) "
                "DO UPDATE SET fingerprint=excluded.fingerprint",
                (project, repository, ref, artifact_id, fingerprint),
            )
            await db.commit()

    async def list_failed(self, project: str, repository: str, ref: str) -> frozenset[str]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT artifact_id FROM artifact_failures "
                "WHERE project=? AND repository=? AND ref=?",
                (project, repository, ref),
            )
            rows = await cur.fetchall()
        return frozenset(str(row[0]) for row in rows)

    async def retryable_failures(
        self, project: str, repository: str, ref: str, *, max_attempts: int
    ) -> frozenset[str]:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT artifact_id FROM artifact_failures "
                "WHERE project=? AND repository=? AND ref=? AND attempts < ?",
                (project, repository, ref, max_attempts),
            )
            rows = await cur.fetchall()
        return frozenset(str(row[0]) for row in rows)

    async def set_failed(
        self, project: str, repository: str, ref: str, artifact_id: str, failed: bool
    ) -> int:
        """Record a failed attempt, or clear the record after a success.

        Returns how many attempts in a row have now failed (0 once cleared).
        """
        async with aiosqlite.connect(self._path) as db:
            if not failed:
                await db.execute(
                    "DELETE FROM artifact_failures "
                    "WHERE project=? AND repository=? AND ref=? AND artifact_id=?",
                    (project, repository, ref, artifact_id),
                )
                await db.commit()
                return 0
            cur = await db.execute(
                "INSERT INTO artifact_failures(project, repository, ref, artifact_id, attempts) "
                "VALUES(?,?,?,?,1) "
                "ON CONFLICT(project,repository,ref,artifact_id) "
                "DO UPDATE SET attempts=attempts+1 RETURNING attempts",
                (project, repository, ref, artifact_id),
            )
            row = await cur.fetchone()
            await db.commit()
            return int(row[0]) if row else 1

    async def get_converted_attachment(self, project: str, attachment_id: str) -> str | None:
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT content FROM converted_attachments WHERE project=? AND attachment_id=?",
                (project, attachment_id),
            )
            row = await cur.fetchone()
            return str(row[0]) if row else None

    async def set_converted_attachment(
        self, project: str, attachment_id: str, content: str
    ) -> None:
        async with aiosqlite.connect(self._path) as db:
            await db.execute(
                "INSERT INTO converted_attachments VALUES(?,?,?) "
                "ON CONFLICT(project,attachment_id) DO UPDATE SET content=excluded.content",
                (project, attachment_id, content),
            )
            await db.commit()

    async def list_checkpoints(self, project: str) -> list[tuple[str, str, str]]:
        """(repository, ref, sha) for every synced ref of the project."""
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT repository, ref, sha FROM checkpoints WHERE project=? "
                "ORDER BY repository, ref",
                (project,),
            )
            rows = await cur.fetchall()
        return [(str(repository), str(ref), str(sha)) for repository, ref, sha in rows]

    async def list_failures(self, project: str) -> list[tuple[str, str, str, int]]:
        """(repository, ref, artifact_id, attempts) for every failed artifact."""
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "SELECT repository, ref, artifact_id, attempts FROM artifact_failures "
                "WHERE project=? ORDER BY repository, ref, artifact_id",
                (project,),
            )
            rows = await cur.fetchall()
        return [(str(a), str(b), str(c), int(d)) for a, b, c, d in rows]

    async def reset_failure_attempts(self, project: str) -> int:
        """Make every failed artifact retryable again, e.g. after fixing the
        model server. Returns how many there were."""
        async with aiosqlite.connect(self._path) as db:
            cur = await db.execute(
                "UPDATE artifact_failures SET attempts=1 WHERE project=?", (project,)
            )
            await db.commit()
            return cur.rowcount
