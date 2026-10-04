from typing import Any

from mcp.server import MCPServer
from mcp.server.auth.provider import TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import JSONResponse

from know_your_project.infrastructure.logging import audit
from know_your_project.ingestion.pipeline import PartialReleaseSyncError
from know_your_project.ingestion.webhooks import (
    AzureDevOpsWebhookHandler,
    PushEvent,
    UnknownRepositoryError,
    WorkItemEvent,
    parse_push_event,
    parse_work_item_event,
    verify_webhook_secret,
)
from know_your_project.mcp.auth import JwksJwtVerifier
from know_your_project.mcp.tools import KnowledgeTools


def create_mcp(
    *,
    tools: KnowledgeTools,
    jwks_uri: str,
    issuer: str,
    audience: str,
    resource_server_url: str,
    required_scopes: tuple[str, ...] = (),
    token_verifier: TokenVerifier | None = None,
    webhook_secret: str | None = None,
    webhook_handler: AzureDevOpsWebhookHandler | None = None,
) -> MCPServer[Any]:
    verifier = token_verifier or JwksJwtVerifier(
        jwks_uri=jwks_uri,
        issuer=issuer,
        audience=audience,
    )
    mcp: MCPServer[Any] = MCPServer(
        name="Know Your Project",
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(issuer),
            resource_server_url=AnyHttpUrl(resource_server_url),
            required_scopes=list(required_scopes),
            # The verifier validates the JWT `aud` claim itself. Do not fabricate
            # RFC 8707 resource binding when the authorization server did not issue one.
            validate_token_resource=False,
        ),
    )
    ro = ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        open_world_hint=False,
    )
    mcp.tool(annotations=ro)(tools.search_project_knowledge)
    mcp.tool(annotations=ro)(tools.get_feature)
    mcp.tool(annotations=ro)(tools.get_component)
    mcp.tool(annotations=ro)(tools.get_release_changes)
    mcp.tool(annotations=ro)(tools.compare_releases)
    mcp.tool(annotations=ro)(tools.trace_work_item)
    mcp.tool(annotations=ro)(tools.get_screen_spec)

    @mcp.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "healthy", "service": "know-your-project"})

    # `webhook_secret` must be non-empty, not merely non-None: an empty string
    # would make hmac.compare_digest("", "") succeed for any caller who omits
    # the header entirely, opening the route with no authentication at all.
    if webhook_secret and webhook_handler is not None:

        @mcp.custom_route(  # type: ignore[untyped-decorator]
            "/hooks/azure-devops", methods=["POST"]
        )
        async def azure_devops_hook(request: Request) -> JSONResponse:
            try:
                verify_webhook_secret(
                    request.headers.get("x-kyp-webhook-secret"), webhook_secret
                )
            except PermissionError:
                return JSONResponse({"accepted": False, "error": "unauthorized"}, status_code=401)

            push_event: PushEvent | None = None
            work_item_event: WorkItemEvent | None = None
            try:
                payload = await request.json()
                if not isinstance(payload, dict):
                    raise TypeError("payload must be an object")
                event_type = str(payload.get("eventType", "")).casefold()
                if event_type == "git.push":
                    push_event = parse_push_event(payload)
                elif event_type.startswith("workitem."):
                    work_item_event = parse_work_item_event(payload)
                else:
                    return JSONResponse(
                        {"accepted": False, "error": "unsupported Azure DevOps event"},
                        status_code=400,
                    )
            except (KeyError, TypeError, ValueError):
                # Only payload parsing is expected to fail on caller input.
                # A 400 tells Azure DevOps not to retry, so nothing past this
                # point may be folded into this except block.
                return JSONResponse(
                    {"accepted": False, "error": "malformed Azure DevOps event"},
                    status_code=400,
                )

            try:
                if push_event is not None:
                    await webhook_handler.handle_push(push_event)
                elif work_item_event is not None:
                    await webhook_handler.handle_work_item(work_item_event)
            except UnknownRepositoryError:
                return JSONResponse(
                    {"accepted": False, "error": "unknown repository"}, status_code=400
                )
            except PartialReleaseSyncError as exc:
                # The checkpoint was already advanced and every artifact that
                # could be processed already was; retrying this exact
                # delivery would be a no-op against that checkpoint, so this
                # is not a "please retry" signal like the generic case below.
                audit("webhook_release_partially_failed", error_type=type(exc).__name__)
                return JSONResponse(
                    {"accepted": True, "warning": "release partially failed"},
                    status_code=202,
                )
            except Exception as exc:  # noqa: BLE001 - ingestion boundary, must not crash the route
                # An internal ingestion failure (Azure DevOps outage, malformed
                # LLM reply, transient graph write error) is not a permanent
                # rejection of this event. Returning 400 here would tell Azure
                # DevOps to drop the delivery for good; 500 lets it retry.
                audit("webhook_ingestion_failed", error_type=type(exc).__name__)
                return JSONResponse(
                    {"accepted": False, "error": "internal error"}, status_code=500
                )
            return JSONResponse({"accepted": True}, status_code=202)

    return mcp
