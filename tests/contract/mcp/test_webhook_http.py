from unittest.mock import AsyncMock, Mock

from starlette.testclient import TestClient

from know_your_project.ingestion.webhooks import UnknownRepositoryError
from know_your_project.mcp.server import create_mcp
from know_your_project.mcp.tools import KnowledgeTools

_PUSH_PAYLOAD = {
    "eventType": "git.push",
    "resource": {
        "repository": {"id": "repo-a"},
        "refUpdates": [{
            "name": "refs/heads/main",
            "oldObjectId": "a" * 40,
            "newObjectId": "b" * 40,
        }],
    },
}


def _app(*, webhook_secret: str | None = "expected-secret-value-32chars!!", webhook_handler=None):
    server = create_mcp(
        tools=KnowledgeTools(revisions=Mock(), authorization=Mock()),
        jwks_uri="https://login.example/jwks",
        issuer="https://login.example/",
        audience="know-your-project",
        resource_server_url="https://knowledge.example/mcp",
        webhook_secret=webhook_secret,
        webhook_handler=webhook_handler if webhook_handler is not None else AsyncMock(),
    )
    return server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
    )


def test_invalid_webhook_secret_returns_401() -> None:
    with TestClient(_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": "wrong"},
            json={"eventType": "git.push"},
        )
    assert response.status_code == 401


def test_malformed_webhook_returns_400() -> None:
    with TestClient(_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": "expected-secret-value-32chars!!"},
            json={"eventType": "git.push", "resource": {}},
        )
    assert response.status_code == 400


def test_non_ascii_secret_header_returns_401_not_500() -> None:
    # Emulate a raw HTTP header carrying a byte outside ASCII, which Starlette
    # decodes latin-1 rather than rejecting outright.
    with TestClient(_app(), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": "wr\xf8ng".encode("latin-1")},  # type: ignore[dict-item]
            json={"eventType": "git.push"},
        )
    assert response.status_code == 401


def test_empty_webhook_secret_does_not_open_the_route() -> None:
    with TestClient(_app(webhook_secret=""), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": ""},
            json=_PUSH_PAYLOAD,
        )
    assert response.status_code == 404


def test_unknown_repository_returns_400_and_never_reaches_azure_devops() -> None:
    handler = AsyncMock()
    handler.handle_push.side_effect = UnknownRepositoryError("not allowed")
    with TestClient(_app(webhook_handler=handler), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": "expected-secret-value-32chars!!"},
            json=_PUSH_PAYLOAD,
        )
    assert response.status_code == 400


def test_internal_ingestion_failure_returns_500_so_azure_devops_retries() -> None:
    handler = AsyncMock()
    handler.handle_push.side_effect = RuntimeError("transient Neo4j write failure")
    with TestClient(_app(webhook_handler=handler), raise_server_exceptions=False) as client:
        response = client.post(
            "/hooks/azure-devops",
            headers={"x-kyp-webhook-secret": "expected-secret-value-32chars!!"},
            json=_PUSH_PAYLOAD,
        )
    assert response.status_code == 500
