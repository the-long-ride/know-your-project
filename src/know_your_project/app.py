import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from graphiti_core import Graphiti
from mcp.server import MCPServer

from know_your_project.extraction.converters import (
    DocumentConverters,
    Redactor,
    default_converters,
)
from know_your_project.extraction.llm import LocalKnowledgeExtractor
from know_your_project.extraction.parsers import default_parsers
from know_your_project.extraction.service import ExtractionService
from know_your_project.infrastructure.logging import audit
from know_your_project.ingestion.azure_devops.client import AzureDevOpsClient
from know_your_project.ingestion.checkpoints import SqliteCheckpointStore
from know_your_project.ingestion.exclusions import DEFAULT_EXCLUDED_PATTERNS
from know_your_project.ingestion.pipeline import IngestionPipeline
from know_your_project.ingestion.reconciliation import ReconciliationService
from know_your_project.ingestion.webhooks import AzureDevOpsWebhookHandler
from know_your_project.knowledge.graphiti.client import create_graphiti
from know_your_project.knowledge.graphiti.repository import GraphitiKnowledgeRepository
from know_your_project.mcp.auth import JwksJwtVerifier
from know_your_project.mcp.server import create_mcp
from know_your_project.mcp.tools import KnowledgeTools
from know_your_project.revisions.engine import RevisionEngine
from know_your_project.revisions.queries import ReleaseQueryService
from know_your_project.revisions.store import SqliteRevisionStore
from know_your_project.security.authorization import AuthorizationService
from know_your_project.settings import Settings


@dataclass
class Runtime:
    mcp: MCPServer[Any]
    graphiti: Graphiti
    revision_store: SqliteRevisionStore
    checkpoint_store: SqliteCheckpointStore
    reconciliation: ReconciliationService
    azure: AzureDevOpsClient
    extractor: LocalKnowledgeExtractor
    converters: DocumentConverters | None
    token_verifier: JwksJwtVerifier
    revisions: ReleaseQueryService


async def build_runtime(settings: Settings, state_path: Path) -> Runtime:
    state_path.parent.mkdir(parents=True, exist_ok=True)

    revision_store = SqliteRevisionStore(str(state_path))
    checkpoint_store = SqliteCheckpointStore(str(state_path))
    await revision_store.initialize()
    await checkpoint_store.initialize()

    graphiti = create_graphiti(
        uri=settings.neo4j_uri,
        user=settings.neo4j_user,
        password=settings.neo4j_password,
        base_url=str(settings.local_llm_base_url),
        api_key=settings.local_llm_api_key,
        llm_model=settings.local_llm_model,
        embedding_model=settings.local_embedding_model,
    )
    await graphiti.build_indices_and_constraints()
    repository = GraphitiKnowledgeRepository(graphiti)

    extractor = LocalKnowledgeExtractor(
        base_url=str(settings.local_llm_base_url),
        api_key=settings.local_llm_api_key,
        model=settings.local_llm_model,
        timeout_seconds=settings.local_llm_timeout_seconds,
    )
    redactor = Redactor(
        mask_secrets=not settings.collect_secrets,
        mask_user_info=not settings.collect_user_info,
    )
    extraction = ExtractionService(
        default_parsers(resource_classes=settings.resource_classes), extractor, redactor
    )
    pipeline = IngestionPipeline(
        extraction=extraction,
        revision_engine=RevisionEngine(),
        revision_store=revision_store,
        repository=repository,
        checkpoints=checkpoint_store,
    )
    azure = AzureDevOpsClient(
        base_url=str(settings.azdo_organization),
        project=settings.azdo_project,
        token=settings.azdo_token,
        max_download_bytes=settings.document_max_bytes,
    )
    converters = (
        default_converters(
            base_url=str(settings.local_llm_base_url),
            api_key=settings.local_llm_api_key,
            vision_model=settings.local_vision_model,
            timeout_seconds=settings.local_llm_timeout_seconds,
            max_rows_per_sheet=settings.spreadsheet_max_rows_per_sheet,
            convert_images=settings.document_convert_images,
            redactor=redactor,
        )
        if settings.document_conversion_enabled
        else None
    )
    environments = settings.environments
    reconciliation = ReconciliationService(
        client=azure,
        checkpoints=checkpoint_store,
        pipeline=pipeline,
        revision_store=revision_store,
        environments=environments,
        release_tag_pattern=settings.release_tag_pattern,
        release_limit=settings.azdo_release_limit,
        excluded_patterns=(*DEFAULT_EXCLUDED_PATTERNS, *settings.exclude_patterns),
        converters=converters,
        redactor=redactor,
    )
    revisions = ReleaseQueryService(repository, revision_store, environments)
    authorization = AuthorizationService()
    tools = KnowledgeTools(revisions=revisions, authorization=authorization)
    webhook_handler = AzureDevOpsWebhookHandler(
        project=settings.azdo_project,
        reconciliation=reconciliation,
        allowed_repositories=frozenset(settings.repositories),
    )
    token_verifier = JwksJwtVerifier(
        jwks_uri=str(settings.mcp_jwt_jwks_uri),
        issuer=settings.mcp_jwt_issuer,
        audience=settings.mcp_jwt_audience,
    )
    mcp = create_mcp(
        tools=tools,
        jwks_uri=str(settings.mcp_jwt_jwks_uri),
        issuer=settings.mcp_jwt_issuer,
        audience=settings.mcp_jwt_audience,
        resource_server_url=str(settings.mcp_resource_server_url),
        required_scopes=settings.required_scopes,
        token_verifier=token_verifier,
        webhook_secret=settings.azdo_webhook_secret,
        webhook_handler=webhook_handler,
    )
    return Runtime(
        mcp=mcp,
        graphiti=graphiti,
        revision_store=revision_store,
        checkpoint_store=checkpoint_store,
        reconciliation=reconciliation,
        azure=azure,
        extractor=extractor,
        converters=converters,
        token_verifier=token_verifier,
        revisions=revisions,
    )


async def reconcile_once(runtime: Runtime, settings: Settings) -> None:
    tracked_refs = set(settings.tracked_refs)
    for repository in settings.repositories:
        await runtime.reconciliation.reconcile_refs(
            settings.azdo_project,
            repository,
            tracked_refs,
        )
    await runtime.reconciliation.reconcile_work_items(
        settings.azdo_project, settings.work_item_types
    )


async def close_runtime(runtime: Runtime) -> None:
    await runtime.extractor.aclose()
    if runtime.converters is not None:
        await runtime.converters.aclose()
    await runtime.azure.aclose()
    await runtime.token_verifier.aclose()
    close_graphiti = cast(Callable[[], Awaitable[None]], runtime.graphiti.close)
    await close_graphiti()


async def reconciliation_loop(runtime: Runtime, settings: Settings) -> None:
    while True:
        try:
            await reconcile_once(runtime, settings)
        except Exception as exc:  # noqa: BLE001 - long-running scheduler boundary
            audit("reconciliation_failed", error_type=type(exc).__name__)
        await asyncio.sleep(settings.reconciliation_interval_seconds)
