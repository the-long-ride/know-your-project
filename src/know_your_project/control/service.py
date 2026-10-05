import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from neo4j import AsyncGraphDatabase

from know_your_project.app import Runtime, build_runtime, close_runtime
from know_your_project.config import SettingsIncompleteError, SettingsStore
from know_your_project.domain.ids import ProjectId, ReleaseId
from know_your_project.domain.queries import ReleaseKnowledgeQuery
from know_your_project.infrastructure.logging import audit
from know_your_project.ingestion.azure_devops.client import AzureDevOpsClient
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.revisions.store import SqliteRevisionStore
from know_your_project.security.projection import project_result
from know_your_project.settings import Settings

from .lock import SyncLock

# Tables `reset` keeps: the settings themselves are not sync state.
_SETTINGS_TABLES = {"app_settings", "app_meta"}
_TIMEOUT = httpx.Timeout(10.0)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


@dataclass
class Status:
    project: str | None
    problems: dict[str, str]
    releases: list[dict[str, object]] = field(default_factory=list)
    checkpoints: list[tuple[str, str, str]] = field(default_factory=list)
    failures: int = 0


class ControlService:
    """Everything the CLI and web UI do, against one data directory."""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.state_db = self.data_dir / "state.db"
        self.settings = SettingsStore(self.state_db)

    def lock(self) -> SyncLock:
        return SyncLock(self.data_dir)

    def load_settings(self) -> Settings:
        return self.settings.load()

    async def _state_stores(self) -> tuple[SqliteRevisionStore, SqliteCheckpointStore]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        revisions = SqliteRevisionStore(str(self.state_db))
        checkpoints = SqliteCheckpointStore(str(self.state_db))
        await revisions.initialize()
        await checkpoints.initialize()
        return revisions, checkpoints

    @asynccontextmanager
    async def runtime(self) -> AsyncIterator[Runtime]:
        runtime = await build_runtime(self.load_settings(), self.state_db)
        try:
            yield runtime
        finally:
            await close_runtime(runtime)

    def _project(self) -> str | None:
        return self.settings.values().get("azdo_project")

    async def status(self) -> Status:
        project = self._project()
        status = Status(project=project, problems=self.settings.problems())
        if project is None:
            return status
        revisions, checkpoints = await self._state_stores()
        status.releases = await revisions.list_releases(ProjectId(project))
        status.checkpoints = await checkpoints.list_checkpoints(project)
        status.failures = len(await checkpoints.list_failures(project))
        return status

    async def failures(self) -> list[tuple[str, str, str, int]]:
        project = self._project()
        if project is None:
            return []
        _, checkpoints = await self._state_stores()
        return await checkpoints.list_failures(project)

    async def retry_failures(self) -> int:
        """Reset attempt counts so the next sync retries every failed file,
        including ones that already used up their automatic retries."""
        project = self._project()
        if project is None:
            return 0
        _, checkpoints = await self._state_stores()
        return await checkpoints.reset_failure_attempts(project)

    async def reset(self, *, state: bool = True, graph: bool = True) -> None:
        """Forget synced knowledge so the next sync starts from scratch.
        Settings survive. Holds the sync lock, so it refuses to run while a
        sync is in progress."""
        with self.lock():
            if graph:
                await self._clear_graph(self.load_settings())
            if state:
                self._clear_state()
        audit("state_reset", state=state, graph=graph)

    def _clear_state(self) -> None:
        if not self.state_db.exists():
            return
        connection = sqlite3.connect(self.state_db)
        try:
            with connection:
                tables = [
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%'"
                    )
                ]
                for table in tables:
                    if table not in _SETTINGS_TABLES:
                        connection.execute(f'DROP TABLE "{table}"')
            connection.execute("VACUUM")
        finally:
            connection.close()

    @staticmethod
    async def _clear_graph(settings: Settings) -> None:
        driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
        )
        try:
            async with driver.session() as session:
                # Batched: one transaction over a large graph runs Neo4j out
                # of heap. CALL ... IN TRANSACTIONS needs an auto-commit query.
                await session.run(
                    "MATCH (n) CALL (n) { DETACH DELETE n } IN TRANSACTIONS OF 5000 ROWS"
                )
        finally:
            await driver.close()

    async def check_connections(self) -> list[Check]:
        try:
            settings = self.load_settings()
        except SettingsIncompleteError as exc:
            return [Check("settings", False, str(exc))]
        checks = [Check("settings", True, "complete")]
        checks += await self._check_azure(settings)
        checks.append(await self._check_neo4j(settings))
        checks.append(await self._check_models(settings))
        checks.append(await self._check_jwks(settings))
        return checks

    @staticmethod
    async def _check_azure(settings: Settings) -> list[Check]:
        if not settings.repositories:
            return [Check("azure devops", False, "no repositories configured")]
        client = AzureDevOpsClient(
            base_url=str(settings.azdo_organization),
            project=settings.azdo_project,
            token=settings.azdo_token,
        )
        checks: list[Check] = []
        try:
            for repository in settings.repositories:
                name = f"azure devops: {repository}"
                try:
                    refs = {ref.name for ref in await client.list_refs(repository)}
                except Exception as exc:  # noqa: BLE001 - reported, not raised
                    checks.append(Check(name, False, f"{type(exc).__name__}: {exc}"))
                    continue
                missing = [ref for ref in settings.tracked_refs if ref not in refs]
                releases = [ref for ref in refs if settings.release_tag_pattern.fullmatch(ref)]
                if missing:
                    detail = "environment refs not found: " + ", ".join(missing)
                else:
                    detail = f"{len(refs)} refs, {len(releases)} release tags"
                checks.append(Check(name, not missing, detail))
        finally:
            await client.aclose()
        return checks

    @staticmethod
    async def _check_neo4j(settings: Settings) -> Check:
        driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri, auth=(settings.neo4j_user, settings.neo4j_password)
        )
        try:
            await driver.verify_connectivity()
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return Check("neo4j", False, f"{type(exc).__name__}: {exc}")
        finally:
            await driver.close()
        return Check("neo4j", True, settings.neo4j_uri)

    @staticmethod
    async def _check_models(settings: Settings) -> Check:
        url = str(settings.local_llm_base_url).rstrip("/") + "/models"
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.get(
                    url, headers={"Authorization": f"Bearer {settings.local_llm_api_key}"}
                )
                response.raise_for_status()
                available = {str(item.get("id")) for item in response.json().get("data", [])}
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return Check("model server", False, f"{type(exc).__name__}: {exc}")
        wanted = [settings.local_llm_model, settings.local_embedding_model]
        # Only needed (and so only checked) when images are converted: without it the
        # first image in any repository would stop the sync.
        if settings.document_conversion_enabled and settings.document_convert_images:
            wanted.append(settings.local_vision_model)
        # Ollama lists "name:latest" for a model pulled without a tag.
        missing = [
            model for model in wanted
            if model not in available and f"{model}:latest" not in available
        ]
        if missing:
            return Check("model server", False, "models not pulled: " + ", ".join(missing))
        return Check("model server", True, ", ".join(wanted))

    @staticmethod
    async def _check_jwks(settings: Settings) -> Check:
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.get(str(settings.mcp_jwt_jwks_uri))
                response.raise_for_status()
                keys = response.json().get("keys", [])
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            return Check("mcp jwks", False, f"{type(exc).__name__}: {exc}")
        return Check("mcp jwks", bool(keys), f"{len(keys)} signing keys")

    async def query(
        self,
        text: str,
        *,
        environment: str | None = None,
        release: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, object]]:
        async with self.runtime() as runtime:
            settings = self.load_settings()
            results = await runtime.revisions.search(ReleaseKnowledgeQuery(
                project_id=ProjectId(settings.azdo_project),
                text=text,
                release_id=ReleaseId(release) if release else None,
                environment=environment,
                limit=limit,
            ))
        return [project_result(result) for result in results]
