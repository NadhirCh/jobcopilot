"""Single entry point for every LLM call: each call is logged to the llm_calls table."""

import time
from decimal import Decimal
from typing import Any

import anthropic
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import LLMCall

# Price in $ per million tokens (input, output). Source: Anthropic public pricing, 2026-11.
PRICES_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
    "claude-opus-5": (Decimal("5"), Decimal("25")),
    "claude-opus-4-8": (Decimal("5"), Decimal("25")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
    "claude-sonnet-5": (Decimal("2"), Decimal("10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
}


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal | None:
    prices = PRICES_PER_MTOK.get(model)
    if prices is None:
        return None
    return (input_tokens * prices[0] + output_tokens * prices[1]) / Decimal(1_000_000)


def call_llm(
    session: Session,
    prompt: str,
    *,
    system: str | None = None,
    model: str | None = None,
    max_tokens: int = 16000,
    purpose: str | None = None,
    client: anthropic.Anthropic | None = None,
    **kwargs: Any,
) -> str:
    """Send `prompt` to the model, log the call (success or failure) and return the text."""
    client = client or anthropic.Anthropic()
    model = model or get_settings().llm_model
    row = LLMCall(model=model, purpose=purpose, system=system, prompt=prompt)
    start = time.perf_counter()
    try:
        response = client.beta.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            system=system if system is not None else anthropic.omit,
            # If the model refuses, the API retries on a fallback model chosen for that category.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            **kwargs,
        )
        row.model = response.model  # the model that actually answered (possibly the fallback)
        row.stop_reason = response.stop_reason
        row.response = "".join(b.text for b in response.content if b.type == "text")
        row.input_tokens = response.usage.input_tokens
        row.output_tokens = response.usage.output_tokens
        row.cost_usd = cost_usd(row.model, row.input_tokens, row.output_tokens)
        return row.response
    except Exception as exc:
        row.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        row.latency_ms = round((time.perf_counter() - start) * 1000)
        session.add(row)
        session.commit()
