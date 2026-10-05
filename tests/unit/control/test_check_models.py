import httpx
import respx

from know_your_project.control.service import ControlService
from know_your_project.settings import Settings

_KWARGS: dict[str, object] = {
    "azdo_organization": "https://dev.azure.com/acme",
    "azdo_project": "Project",
    "azdo_token": "a-real-looking-pat-token",
    "azdo_webhook_secret": "a-generated-webhook-secret-value",
    "neo4j_uri": "bolt://neo4j:7687",
    "neo4j_user": "neo4j",
    "neo4j_password": "a-strong-password",
    "local_llm_base_url": "http://llm:11434/v1",
    "local_llm_model": "extractor",
    "local_embedding_model": "embedder",
    "local_vision_model": "vision",
    "mcp_jwt_jwks_uri": "https://login.example/jwks",
    "mcp_jwt_issuer": "https://login.example/",
    "mcp_jwt_audience": "know-your-project",
}


def _settings(**overrides: object) -> Settings:
    return Settings(**{**_KWARGS, **overrides})  # type: ignore[arg-type]


def _serving(*models: str) -> None:
    respx.get("http://llm:11434/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": name} for name in models]})
    )


@respx.mock
async def test_vision_model_is_not_required_while_conversion_is_off() -> None:
    _serving("extractor", "embedder")

    check = await ControlService._check_models(_settings(document_conversion_enabled=False))

    assert check.ok


@respx.mock
async def test_missing_vision_model_is_reported_when_conversion_is_on() -> None:
    _serving("extractor", "embedder")

    check = await ControlService._check_models(_settings(document_conversion_enabled=True))

    assert not check.ok
    assert "vision" in check.detail


@respx.mock
async def test_vision_model_is_not_required_when_images_are_switched_off() -> None:
    _serving("extractor", "embedder")

    check = await ControlService._check_models(
        _settings(document_conversion_enabled=True, document_convert_images=False)
    )

    assert check.ok


@respx.mock
async def test_all_models_present_with_conversion_on() -> None:
    _serving("extractor", "embedder", "vision:latest")

    check = await ControlService._check_models(_settings(document_conversion_enabled=True))

    assert check.ok
    assert "vision" in check.detail
