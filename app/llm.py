"""Single entry point for every LLM call: each call is logged to the llm_calls table.

Two providers are supported, chosen with LLM_PROVIDER in .env:
- gemini    (default): Google Gemini API, key in GOOGLE_API_KEY
- anthropic: Anthropic Claude API, key in ANTHROPIC_API_KEY (or `ant auth login`)
"""

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import LLMCall

# Price in $ per million tokens (input, output; output includes thinking tokens).
# Sources: Google Gemini API and Anthropic public pricing pages, read 2026-12-06.
# Override with LLM_INPUT_PRICE_PER_MTOK / LLM_OUTPUT_PRICE_PER_MTOK for other models.
PRICES_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    # Gemini (paid tier; gemini-3.6/3.8-flash prices double on 2027-01-01)
    "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50")),
    "gemini-3.1-flash-lite": (Decimal("0.25"), Decimal("1.50")),
    "gemini-3.6-flash": (Decimal("0.75"), Decimal("3.75")),
    "gemini-3.8-flash": (Decimal("0.75"), Decimal("3.75")),
    "gemini-4-hydrogen": (Decimal("1.50"), Decimal("7.50")),
    # Claude
    "claude-opus-5-5": (Decimal("4"), Decimal("20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
}


def cost_usd(
    model: str, input_tokens: int, output_tokens: int, settings: Settings | None = None
) -> Decimal | None:
    settings = settings or get_settings()
    if (
        settings.llm_input_price_per_mtok is not None
        and settings.llm_output_price_per_mtok is not None
    ):
        prices: tuple[Decimal, Decimal] | None = (
            settings.llm_input_price_per_mtok,
            settings.llm_output_price_per_mtok,
        )
    else:
        # Longest matching prefix: "gemini-3.5-flash-lite-001" gets the gemini-3.5-flash-lite price.
        matches = [name for name in PRICES_PER_MTOK if model.startswith(name)]
        prices = PRICES_PER_MTOK[max(matches, key=len)] if matches else None
    if prices is None:
        return None
    return (input_tokens * prices[0] + output_tokens * prices[1]) / Decimal(1_000_000)


@dataclass
class LLMResponse:
    text: str
    model: str  # the model that actually answered
    stop_reason: str | None
    input_tokens: int
    output_tokens: int


class LLMBackend(Protocol):
    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse: ...


class GeminiBackend:
    """Google Gemini through the official google-genai SDK."""

    def __init__(self, api_key: str) -> None:
        from google import genai
        from google.genai import types

        if not api_key:
            raise RuntimeError("GOOGLE_API_KEY is missing from .env")
        self._types = types
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=120_000,  # milliseconds
                # Retries rate limits and temporary server errors with exponential backoff.
                retry_options=types.HttpRetryOptions(
                    attempts=5, initial_delay=2.0, http_status_codes=[429, 500, 503]
                ),
            ),
        )

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        config = self._types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=max_tokens,
            # Same input, same answer: needed to compare prompt versions fairly.
            temperature=0.0,
            response_mime_type="application/json" if response_schema else None,
            response_schema=response_schema,
        )
        response = self._client.models.generate_content(model=model, contents=prompt, config=config)
        usage = response.usage_metadata
        candidate = response.candidates[0] if response.candidates else None
        finish = candidate.finish_reason if candidate else None
        return LLMResponse(
            text=response.text or "",
            model=response.model_version or model,
            stop_reason=finish.name if finish is not None else None,
            input_tokens=(usage.prompt_token_count or 0) if usage else 0,
            # Thinking tokens are billed as output.
            output_tokens=(
                (usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0)
                if usage
                else 0
            ),
        )


class AnthropicBackend:
    """Anthropic Claude through the official anthropic SDK."""

    def __init__(self) -> None:
        import anthropic

        self._anthropic = anthropic
        self._client = anthropic.Anthropic()

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        # No native schema here: callers describe the expected JSON in the prompt.
        response = self._client.beta.messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
            system=system if system is not None else self._anthropic.omit,
            # If the model refuses, the API retries on a fallback model chosen for that category.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        return LLMResponse(
            text="".join(b.text for b in response.content if b.type == "text"),
            model=response.model,
            stop_reason=response.stop_reason,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


def default_backend(settings: Settings | None = None) -> LLMBackend:
    settings = settings or get_settings()
    if settings.llm_provider == "anthropic":
        return AnthropicBackend()
    return GeminiBackend(settings.google_api_key.get_secret_value())


def call_llm(
    session: Session,
    prompt: str,
    *,
    system: str | None = None,
    model: str | None = None,
    max_tokens: int = 8000,
    purpose: str | None = None,
    response_schema: type[BaseModel] | None = None,
    backend: LLMBackend | None = None,
) -> LLMCall:
    """Send `prompt` to the model, log the call (success or failure) and return the logged row.

    With `response_schema`, Gemini is constrained to JSON matching that Pydantic model (other
    providers rely on the prompt). The caller validates `row.response` itself.
    """
    model = model or get_settings().llm_model
    row = LLMCall(model=model, purpose=purpose, system=system, prompt=prompt)
    start = time.perf_counter()
    try:
        backend = backend or default_backend()
        result = backend.generate(
            model=model,
            prompt=prompt,
            system=system,
            max_tokens=max_tokens,
            response_schema=response_schema,
        )
        row.model = result.model
        row.stop_reason = result.stop_reason
        row.response = result.text
        row.input_tokens = result.input_tokens
        row.output_tokens = result.output_tokens
        row.cost_usd = cost_usd(row.model, result.input_tokens, result.output_tokens)
        return row
    except Exception as exc:
        row.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        row.latency_ms = round((time.perf_counter() - start) * 1000)
        session.add(row)
        session.commit()
