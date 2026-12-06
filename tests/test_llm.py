"""call_llm: every call is logged with tokens, latency and cost, including failures."""

from decimal import Decimal

import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import LLMCall
from app.llm import LLMResponse, call_llm, cost_usd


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
