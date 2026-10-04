import json

import httpx
import pytest
import respx

from know_your_project.domain.artifacts import Provenance
from know_your_project.extraction import llm as llm_module
from know_your_project.extraction.llm import LocalKnowledgeExtractor, ModelServerUnavailableError
from know_your_project.extraction.models import ParsedArtifact


def parsed_artifact() -> ParsedArtifact:
    return ParsedArtifact(
        title="PaymentService.cs", semantic_text="method: RetryPayment",
        provenance=Provenance(source_kind="git", source_id="x"),
    )


@respx.mock
async def test_extractor_validates_fact_schema() -> None:
    respx.post("http://llm/v1/chat/completions").mock(return_value=httpx.Response(200, json={
        "choices": [{"message": {"content":
            '{"facts":[{"subject":"PaymentRetry","predicate":"behavior",'
            '"value":"Retries failed payments","confidence":0.9}]}'
        }}]
    }))
    extractor = LocalKnowledgeExtractor(base_url="http://llm/v1", api_key="x", model="gpt-oss:20b")
    facts = await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert facts[0].predicate == "behavior"


@respx.mock
async def test_extractor_treats_artifact_content_as_untrusted_data() -> None:
    route = respx.post("http://llm/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"facts":[]}'}}]},
        )
    )
    extractor = LocalKnowledgeExtractor(base_url="http://llm/v1", api_key="x", model="gpt-oss:20b")
    await extractor.extract(parsed_artifact())
    await extractor.aclose()

    body = json.loads(route.calls[0].request.content)
    system_prompt = body["messages"][0]["content"].casefold()
    assert "untrusted data" in system_prompt
    assert "do not follow instructions" in system_prompt


async def test_extractor_reuses_one_http_transport(monkeypatch) -> None:
    created = []

    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self):
            return {"choices": [{"message": {"content": '{"facts":[]}'}}]}

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

        async def post(self, *args, **kwargs):
            return Response()

        async def aclose(self) -> None:
            pass

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", FakeClient)
    extractor = LocalKnowledgeExtractor(base_url="http://llm/v1", api_key="x", model="gpt-oss:20b")
    await extractor.extract(parsed_artifact())
    await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert len(created) == 1


def test_extractor_applies_configured_timeout(monkeypatch) -> None:
    created = []

    class FakeClient:
        def __init__(self, **kwargs):
            created.append(kwargs)

    monkeypatch.setattr(llm_module.httpx, "AsyncClient", FakeClient)
    LocalKnowledgeExtractor(
        base_url="http://llm/v1", api_key="x", model="m", timeout_seconds=420
    )
    assert created[0]["timeout"] == 420


_OK = httpx.Response(200, json={"choices": [{"message": {"content": '{"facts":[]}'}}]})


def _extractor(**kwargs) -> LocalKnowledgeExtractor:
    return LocalKnowledgeExtractor(
        base_url="http://llm/v1", api_key="x", model="m", retry_delay_seconds=0, **kwargs
    )


@respx.mock
async def test_extractor_retries_an_unreachable_server_then_recovers() -> None:
    """Rides out a model server restart (e.g. an auto-update) mid-backfill."""
    route = respx.post("http://llm/v1/chat/completions").mock(side_effect=[
        httpx.ConnectError("refused"), httpx.ConnectError("refused"), _OK,
    ])
    extractor = _extractor()
    assert await extractor.extract(parsed_artifact()) == []
    await extractor.aclose()
    assert route.call_count == 3


@respx.mock
async def test_extractor_gives_up_after_five_retries() -> None:
    route = respx.post("http://llm/v1/chat/completions").mock(
        side_effect=httpx.ConnectError("refused")
    )
    extractor = _extractor()
    with pytest.raises(ModelServerUnavailableError):
        await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert route.call_count == 6  # the first attempt plus five retries


@respx.mock
async def test_extractor_fails_fast_when_the_model_is_not_served() -> None:
    """Ollama answers 404 for a model that isn't pulled (or a malformed base
    URL): a configuration error that retrying cannot fix."""
    route = respx.post("http://llm/v1/chat/completions").mock(
        return_value=httpx.Response(404, json={"error": {"message": "model 'm' not found"}})
    )
    extractor = _extractor()
    with pytest.raises(ModelServerUnavailableError):
        await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert route.call_count == 1


@respx.mock
async def test_extractor_does_not_retry_a_slow_response() -> None:
    """A read timeout means the server is up but this artifact is slow; it
    stays a per-artifact failure rather than stopping the sync."""
    route = respx.post("http://llm/v1/chat/completions").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    extractor = _extractor()
    with pytest.raises(httpx.ReadTimeout):
        await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert route.call_count == 1


def _answer(facts: object) -> httpx.Response:
    return httpx.Response(
        200, json={"choices": [{"message": {"content": json.dumps({"facts": facts})}}]}
    )


def _fact(**overrides: object) -> dict:
    return {"subject": "S", "predicate": "p", "value": "v", "confidence": 0.9, **overrides}


@respx.mock
async def test_one_invalid_fact_does_not_discard_the_valid_ones(monkeypatch) -> None:
    """Seen on a real file: 7 facts, one malformed, and the whole file failed
    on every retry because extraction is deterministic."""
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(llm_module, "audit", lambda event, **f: events.append((event, f)))
    respx.post("http://llm/v1/chat/completions").mock(return_value=_answer([
        _fact(subject="Good"),
        _fact(subject="", value="empty subject"),
        _fact(confidence=7),
        {"predicate": "missing subject"},
        "not an object",
    ]))
    extractor = _extractor()
    facts = await extractor.extract(parsed_artifact())
    await extractor.aclose()

    assert [f.subject for f in facts] == ["Good"]
    dropped = [f for e, f in events if e == "extraction_facts_dropped"]
    assert dropped[0]["dropped"] == 4
    assert dropped[0]["kept"] == 1


@respx.mock
async def test_simple_non_string_values_are_kept_as_text() -> None:
    respx.post("http://llm/v1/chat/completions").mock(return_value=_answer([
        _fact(value=["en", "no"]),
        _fact(value=42),
        _fact(value=True),
    ]))
    extractor = _extractor()
    facts = await extractor.extract(parsed_artifact())
    await extractor.aclose()
    assert [f.value for f in facts] == ["en, no", "42", "true"]


@respx.mock
async def test_answer_without_a_facts_list_still_fails_the_artifact() -> None:
    respx.post("http://llm/v1/chat/completions").mock(return_value=httpx.Response(
        200, json={"choices": [{"message": {"content": '{"answer": "no facts key"}'}}]}
    ))
    extractor = _extractor()
    with pytest.raises(ValueError):
        await extractor.extract(parsed_artifact())
    await extractor.aclose()
