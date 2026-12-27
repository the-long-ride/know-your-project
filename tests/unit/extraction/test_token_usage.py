import httpx
import respx

from know_your_project.extraction.llm import ChatCompletionsClient
from know_your_project.infrastructure.usage import token_usage


async def _post(payload: dict) -> None:
    client = ChatCompletionsClient(
        base_url="http://model/v1", api_key="k", model="m",
        timeout_seconds=5, max_retries=0, retry_delay_seconds=0,
    )
    with respx.mock:
        respx.post("http://model/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=payload)
        )
        await client.post({"model": "m"})
    await client.aclose()


async def test_reported_tokens_are_counted() -> None:
    before = token_usage()
    await _post({"usage": {"prompt_tokens": 120, "completion_tokens": 30}})
    used = token_usage().since(before)
    assert (used.calls, used.prompt_tokens, used.completion_tokens) == (1, 120, 30)


async def test_a_reply_without_usage_still_counts_as_a_call() -> None:
    before = token_usage()
    await _post({"choices": []})
    used = token_usage().since(before)
    assert (used.calls, used.prompt_tokens, used.completion_tokens) == (1, 0, 0)
