import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from starlette.testclient import TestClient

from know_your_project.mcp import code_mode
from know_your_project.mcp.server import create_mcp
from know_your_project.mcp.tools import KnowledgeTools
from know_your_project.security.authorization import AuthorizationService

SECRET = "distinct-test-operator-credential-012345"
PLAN = """const changes = await tools.get_release_changes({"project":"payments","release":"v1"});
return changes;"""


def _server(*, enabled=False, secret=None, revisions=None, verifier=None, required_scopes=()):
    return create_mcp(
        tools=KnowledgeTools(revisions=revisions or Mock(), authorization=AuthorizationService()),
        jwks_uri="https://login.example/jwks",
        issuer="https://login.example/",
        audience="know-your-project",
        resource_server_url="https://knowledge.example/mcp",
        token_verifier=verifier,
        required_scopes=required_scopes,
        code_mode_enabled=enabled,
        code_mode_admin_token=secret,
    )


async def test_default_is_off_and_keeps_direct_tools() -> None:
    assert {tool.name for tool in await _server().list_tools()} == {
        "search_project_knowledge",
        "get_feature",
        "get_component",
        "get_release_changes",
        "compare_releases",
        "trace_work_item",
        "get_screen_spec",
    }


async def test_code_mode_preserves_claims_for_every_call_and_composes_results() -> None:
    revisions = Mock()
    revisions.release_changes = AsyncMock(return_value={"release": "v1", "title": "one"})
    server = _server(enabled=True, revisions=revisions)
    token = auth_context_var.set(
        AuthenticatedUser(
            AccessToken(
                token="test",
                client_id="test",
                scopes=["knowledge.read"],
                claims={"sub": "test", "projects": ["payments"]},
            )
        )
    )
    try:
        next_call = """const again = await tools.get_release_changes({"project":"payments","release":changes.release});"""
        result = await server.call_tool(
            "code_mode", {"script": PLAN.replace("return changes;", next_call + "\nreturn again;")}
        )
        assert isinstance(result, CallToolResult)
        assert result.structured_content == {"result": {"release": "v1", "title": "one"}}
        assert revisions.release_changes.await_count == 2

        forbidden = next_call.replace('"payments"', '"other-project"')
        with pytest.raises(ToolError, match="Code Mode query failed"):
            await server.call_tool(
                "code_mode",
                {"script": PLAN.replace("return changes;", forbidden + "\nreturn again;")},
            )
        assert revisions.release_changes.await_count == 3
    finally:
        auth_context_var.reset(token)

    with pytest.raises(ToolError, match="Code Mode query failed"):
        await server.call_tool("code_mode", {"script": PLAN})
    assert revisions.release_changes.await_count == 3


async def test_invalid_plan_is_rejected_before_dispatch() -> None:
    revisions = Mock()
    revisions.release_changes = AsyncMock()
    server = _server(enabled=True, revisions=revisions)
    for invalid in [
        PLAN.replace("return changes;", "const x = await tools.unapproved({});\nreturn x;"),
        PLAN.replace("return changes;", "return changes.notDefined();"),
        PLAN.replace("return changes;", "return unbound;"),
        " " * 5000 + PLAN,
        "\n".join(
            PLAN.splitlines()[0].replace("const changes =", f"const a{i} =") for i in range(9)
        )
        + "\nreturn a8;",
    ]:
        with pytest.raises(ToolError, match="Invalid Code Mode script"):
            await server.call_tool("code_mode", {"script": invalid})
    revisions.release_changes.assert_not_awaited()


async def test_loopback_operator_toggles_tool_not_direct_tools() -> None:
    server = _server(secret=SECRET)
    app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    with TestClient(app, base_url="http://127.0.0.1:8000", client=("127.0.0.1", 3456)) as client:
        assert client.get("/admin/code-mode").status_code == 401
        assert (
            client.get("/admin/code-mode", headers={"Authorization": "Bearer read"}).status_code
            == 401
        )
        response = client.get("/admin/code-mode", auth=("operator", SECRET))
        assert response.status_code == 200
        assert SECRET not in response.text
        assert response.headers["cache-control"] == "no-store"
        assert (
            client.post(
                "/admin/code-mode",
                auth=("operator", SECRET),
                data={"enabled": "on"},
                headers={"Origin": "https://foreign.example"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/admin/code-mode",
                auth=("operator", SECRET),
                data={"enabled": "on"},
                headers={"Origin": "http://127.0.0.1:8000"},
            ).status_code
            == 200
        )
        assert "code_mode" in {tool.name for tool in await server.list_tools()}
        assert (
            client.post(
                "/admin/code-mode",
                auth=("operator", SECRET),
                data={"enabled": "off"},
                headers={"Origin": "http://127.0.0.1:8000"},
            ).status_code
            == 200
        )
        assert "code_mode" not in {tool.name for tool in await server.list_tools()}

    remote = _server(secret=SECRET).streamable_http_app(
        stateless_http=True, json_response=True, host="0.0.0.0"
    )
    with TestClient(
        remote, base_url="http://127.0.0.1:8000", client=("203.0.113.1", 3456)
    ) as client:
        assert client.get("/admin/code-mode", auth=("operator", SECRET)).status_code == 404


async def test_linked_queries_respect_cumulative_output_and_time_limits(monkeypatch) -> None:
    plan = PLAN.replace(
        "return changes;",
        PLAN.splitlines()[0].replace("const changes =", "const again =") + "\nreturn again;",
    )
    query = AsyncMock(return_value="x" * 36_000)
    with pytest.raises(ToolError, match="exceeded the size limit"):
        await code_mode.run_plan(plan, query)
    assert query.await_count == 2

    async def slow_query(*_):
        await asyncio.sleep(1)

    monkeypatch.setattr(code_mode, "PLAN_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(ToolError, match="timed out"):
        await code_mode.run_plan(PLAN, slow_query)


def test_http_code_mode_requires_the_existing_transport_scope() -> None:
    class Verifier:
        async def verify_token(self, token: str) -> AccessToken | None:
            if token not in {"narrow", "reader"}:
                return None
            return AccessToken(
                token=token,
                client_id=token,
                scopes=["knowledge.read"] if token == "reader" else [],
                claims={"sub": token, "projects": ["payments"]},
            )

    revisions = Mock()
    revisions.release_changes = AsyncMock(return_value={"release": "v1"})
    server = _server(
        enabled=True, revisions=revisions, verifier=Verifier(), required_scopes=("knowledge.read",)
    )
    app = server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0")
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "code_mode", "arguments": {"script": PLAN}},
    }
    with TestClient(app) as client:
        headers = {"Accept": "application/json, text/event-stream"}
        assert client.post("/mcp", headers=headers, json=call).status_code == 401
        assert (
            client.post(
                "/mcp", headers={**headers, "Authorization": "Bearer narrow"}, json=call
            ).status_code
            == 403
        )
        good = client.post("/mcp", headers={**headers, "Authorization": "Bearer reader"}, json=call)
        assert good.status_code == 200
        assert good.json()["result"]["structuredContent"] == {"result": {"release": "v1"}}
    revisions.release_changes.assert_awaited_once()
