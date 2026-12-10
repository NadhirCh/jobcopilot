"""call_llm: every call is logged with tokens, latency and cost, including failures."""

import json
from decimal import Decimal

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import LLMCall
from app.llm import (
    GroqBackend,
    GroqError,
    LLMResponse,
    call_llm,
    cost_usd,
    default_backend,
    letter_backend,
)
from app.scoring import is_quota_error


class FakeBackend:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict[str, object]] = []

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        self.calls.append({"model": model, "system": system, "schema": response_schema})
        if self.error:
            raise self.error
        return LLMResponse(
            text="Hello",
            model="gemini-3.5-flash-lite-001",
            stop_reason="STOP",
            input_tokens=1000,
            output_tokens=500,
        )


def test_cost_usd_uses_known_prices_and_prefixes() -> None:
    settings = Settings(_env_file=None)
    assert cost_usd("gemini-3.5-flash-lite", 1_000_000, 1_000_000, settings) == Decimal("2.80")
    assert cost_usd("gemini-3.5-flash-lite-001", 1_000_000, 0, settings) == Decimal("0.30")
    assert cost_usd("unknown-model", 10, 10, settings) is None


def test_cost_usd_override() -> None:
    settings = Settings(
        _env_file=None,
        llm_input_price_per_mtok=Decimal("1"),
        llm_output_price_per_mtok=Decimal("2"),
    )
    assert cost_usd("unknown-model", 1_000_000, 1_000_000, settings) == Decimal("3")


def test_call_llm_logs_success(session: Session) -> None:
    backend = FakeBackend()
    row = call_llm(session, "Hi", system="sys", purpose="test", backend=backend)

    assert row.response == "Hello"
    assert backend.calls[0]["system"] == "sys"
    stored = session.scalars(select(LLMCall)).one()
    assert (stored.model, stored.prompt, stored.purpose) == (
        "gemini-3.5-flash-lite-001",
        "Hi",
        "test",
    )
    assert (stored.input_tokens, stored.output_tokens) == (1000, 500)
    assert stored.cost_usd == Decimal("0.00155")  # 1000 x 0.30 + 500 x 2.50, per million
    assert stored.latency_ms >= 0
    assert stored.error is None


def test_call_llm_logs_failure(session: Session) -> None:
    with pytest.raises(RuntimeError):
        call_llm(session, "Hi", backend=FakeBackend(error=RuntimeError("boom")))

    row = session.scalars(select(LLMCall)).one()
    assert row.error == "RuntimeError: boom"
    assert row.response is None


# ---------- Groq ----------


class Answer(BaseModel):
    ok: bool


def groq_reply(content: str = '{"ok": true}') -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "model": "openai/gpt-oss-120b",
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 300},
        },
    )


def groq(replies: list[httpx.Response]) -> tuple[GroqBackend, list[httpx.Request], list[float]]:
    requests: list[httpx.Request] = []
    waits: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return replies.pop(0)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return GroqBackend("test-key", client=client, sleep=waits.append), requests, waits


def generate(backend: GroqBackend) -> LLMResponse:
    return backend.generate(
        model="openai/gpt-oss-120b",
        prompt="Score this",
        system="You score postings",
        max_tokens=8000,
        response_schema=Answer,
    )


def test_groq_request_and_answer() -> None:
    backend, requests, _ = groq([groq_reply()])
    result = generate(backend)

    assert (result.text, result.model, result.stop_reason) == (
        '{"ok": true}',
        "openai/gpt-oss-120b",
        "stop",
    )
    assert (result.input_tokens, result.output_tokens) == (1200, 300)
    request = requests[0]
    assert request.headers["authorization"] == "Bearer test-key"
    body = json.loads(request.content)
    assert body["messages"] == [
        {"role": "system", "content": "You score postings"},
        {"role": "user", "content": "Score this"},
    ]
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    assert body["max_completion_tokens"] == GroqBackend.MAX_COMPLETION_TOKENS


def test_groq_waits_out_a_short_rate_limit() -> None:
    limited = httpx.Response(429, headers={"retry-after": "7"}, text="rate limit")
    backend, requests, waits = groq([limited, groq_reply()])
    assert generate(backend).text == '{"ok": true}'
    assert (len(requests), waits) == (2, [7.0])


def test_groq_daily_quota_stops_with_a_quota_error() -> None:
    exhausted = httpx.Response(429, headers={"retry-after": "3600"}, text="tokens per day")
    backend, requests, waits = groq([exhausted])
    with pytest.raises(GroqError) as caught:
        generate(backend)
    assert (len(requests), waits) == (1, [])
    assert is_quota_error(caught.value)  # the scoring run stops cleanly


def test_groq_bad_request_is_not_retried() -> None:
    backend, requests, _ = groq([httpx.Response(400, text="json_validate_failed")])
    with pytest.raises(GroqError, match="400"):
        generate(backend)
    assert len(requests) == 1


def test_groq_needs_a_key() -> None:
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        default_backend(Settings(llm_provider="groq", groq_api_key=""))
    assert cost_usd("openai/gpt-oss-120b", 1_000_000, 0) == Decimal("0.33")


def test_model_defaults_to_the_provider() -> None:
    groq_settings = Settings(_env_file=None, llm_provider="groq", llm_model="")
    assert groq_settings.llm_model == "openai/gpt-oss-120b"
    chosen = Settings(_env_file=None, llm_provider="groq", llm_model="qwen/qwen3-32b")
    assert chosen.llm_model == "qwen/qwen3-32b"


def settings(**values: str) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_letters_use_the_scoring_llm_by_default() -> None:
    assert settings(llm_provider="gemini").letter_llm == ("gemini", "gemini-3.5-flash-lite")
    same = settings(llm_provider="groq", llm_model="qwen/qwen3-32b", letter_provider="")
    assert same.letter_llm == ("groq", "qwen/qwen3-32b")


def test_letters_can_use_another_provider() -> None:
    split = settings(llm_provider="gemini", letter_provider="groq", groq_api_key="k")
    assert split.letter_llm == ("groq", "openai/gpt-oss-120b")
    assert split.llm_model == "gemini-3.5-flash-lite"  # scoring unchanged
    assert isinstance(letter_backend(split), GroqBackend)
    chosen = settings(
        llm_provider="gemini", letter_provider="groq", letter_model="openai/gpt-oss-20b"
    )
    assert chosen.letter_llm == ("groq", "openai/gpt-oss-20b")
