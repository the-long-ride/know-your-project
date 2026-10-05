import json

import httpx
import pytest
import respx

from know_your_project.extraction.converters import DocumentConversionError
from know_your_project.extraction.converters.image import ImageConverter
from know_your_project.extraction.llm import ModelServerUnavailableError

_URL = "http://ollama/v1/chat/completions"


def _converter() -> ImageConverter:
    return ImageConverter(
        base_url="http://ollama/v1",
        api_key="key",
        model="vision-model",
        timeout_seconds=5,
        max_retries=2,
        retry_delay_seconds=0,
    )


def _answer(content: str | None) -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


@respx.mock
async def test_image_is_sent_as_data_url_and_answer_returned() -> None:
    route = respx.post(_URL).mock(return_value=_answer("  # Login\n## Description\nA form.  "))
    converter = _converter()

    text = await converter.convert(b"\x89PNG", "shot.PNG")
    await converter.aclose()

    assert text == "# Login\n## Description\nA form."
    request = route.calls[0].request
    assert request.headers["Authorization"] == "Bearer key"
    body = json.loads(request.content)
    assert body["model"] == "vision-model"
    assert body["temperature"] == 0
    assert "untrusted data" in body["messages"][0]["content"]
    image = body["messages"][1]["content"][1]["image_url"]["url"]
    assert image.startswith("data:image/png;base64,")


@respx.mock
async def test_jpeg_uses_jpeg_mime() -> None:
    route = respx.post(_URL).mock(return_value=_answer("text"))
    converter = _converter()

    await converter.convert(b"\xff\xd8", "a.jpeg")
    await converter.aclose()

    body = json.loads(route.calls[0].request.content)
    assert body["messages"][1]["content"][1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,"
    )


@respx.mock
async def test_missing_model_raises_model_server_unavailable() -> None:
    respx.post(_URL).mock(return_value=httpx.Response(404))
    converter = _converter()

    with pytest.raises(ModelServerUnavailableError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()


@respx.mock
async def test_unreachable_server_raises_model_server_unavailable() -> None:
    respx.post(_URL).mock(side_effect=httpx.ConnectError("down"))
    converter = _converter()

    with pytest.raises(ModelServerUnavailableError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()


@respx.mock
async def test_a_brief_outage_is_ridden_out_like_extraction_does() -> None:
    route = respx.post(_URL).mock(
        side_effect=[httpx.ConnectError("restarting"), httpx.ConnectError("restarting"), _answer("ok")]
    )
    converter = _converter()

    assert await converter.convert(b"x", "a.png") == "ok"
    await converter.aclose()

    assert route.call_count == 3


@respx.mock
async def test_other_http_errors_are_not_mapped() -> None:
    respx.post(_URL).mock(return_value=httpx.Response(500))
    converter = _converter()

    with pytest.raises(httpx.HTTPStatusError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()


@respx.mock
@pytest.mark.parametrize("content", ["", "   \n", None])
async def test_empty_answer_raises_instead_of_returning_empty_text(content: str | None) -> None:
    respx.post(_URL).mock(return_value=_answer(content))
    converter = _converter()

    with pytest.raises(DocumentConversionError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()


@respx.mock
@pytest.mark.parametrize("payload", [{}, {"choices": []}, {"choices": [{"message": {}}]}])
async def test_response_without_message_content_raises(payload: dict[str, object]) -> None:
    respx.post(_URL).mock(return_value=httpx.Response(200, json=payload))
    converter = _converter()

    with pytest.raises(DocumentConversionError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()


@respx.mock
async def test_non_json_response_raises() -> None:
    respx.post(_URL).mock(return_value=httpx.Response(200, text="<html>proxy</html>"))
    converter = _converter()

    with pytest.raises(DocumentConversionError):
        await converter.convert(b"x", "a.png")
    await converter.aclose()
