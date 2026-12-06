from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import anthropic
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import LLMCall
from app.llm import call_llm, cost_usd


class FakeMessages:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.kwargs: dict[str, Any] = {}

    def create(self, **kwargs: Any) -> SimpleNamespace:
        self.kwargs = kwargs
        if self.error:
            raise self.error
        return SimpleNamespace(
            model="claude-opus-5-5",
            stop_reason="end_turn",
            content=[SimpleNamespace(type="text", text="Hello")],
            usage=SimpleNamespace(input_tokens=1000, output_tokens=500),
        )


def fake_client(messages: FakeMessages) -> anthropic.Anthropic:
    return cast(anthropic.Anthropic, SimpleNamespace(beta=SimpleNamespace(messages=messages)))


def test_cost_usd() -> None:
    assert cost_usd("claude-opus-5-5", 1_000_000, 1_000_000) == Decimal("24")
    assert cost_usd("unknown-model", 10, 10) is None


def test_call_llm_logs_success(session: Session) -> None:
    messages = FakeMessages()
    text = call_llm(session, "Hi", system="sys", purpose="test", client=fake_client(messages))

    assert text == "Hello"
    assert messages.kwargs["system"] == "sys"
    row = session.scalars(select(LLMCall)).one()
    assert (row.model, row.prompt, row.response, row.purpose) == (
        "claude-opus-5-5",
        "Hi",
        "Hello",
        "test",
    )
    assert (row.input_tokens, row.output_tokens) == (1000, 500)
    assert row.cost_usd == Decimal("0.014")
    assert row.latency_ms >= 0
    assert row.error is None


def test_call_llm_logs_failure(session: Session) -> None:
    messages = FakeMessages(error=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        call_llm(session, "Hi", client=fake_client(messages))

    row = session.scalars(select(LLMCall)).one()
    assert row.error == "RuntimeError: boom"
    assert row.response is None
