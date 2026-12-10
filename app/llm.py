"""Single entry point for every LLM call: each call is logged to the llm_calls table.

Three providers are supported, chosen with LLM_PROVIDER in .env:
- gemini    (default): Google Gemini API, key in GOOGLE_API_KEY
- anthropic: Anthropic Claude API, key in ANTHROPIC_API_KEY (or `ant auth login`)
- groq:      Groq API (free tier available), key in GROQ_API_KEY
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import LLMCall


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


class GroqError(RuntimeError):
    """An error answer from Groq. `status_code` 429 means a rate limit or the daily quota."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Groq answered {status_code}: {message}")
        self.status_code = status_code


class GroqBackend:
    """Groq through its OpenAI-compatible chat completions API, called with httpx (no extra SDK).

    The free tier has small per-minute token limits: a short rate-limit wait is done here, so a
    scoring run slows down instead of stopping. A long wait (the daily quota) raises a 429 error.
    """

    URL = "https://api.groq.com/openai/v1/chat/completions"
    MAX_WAIT_SECONDS = 90.0
    ATTEMPTS = 4
    # Requested output tokens count against the free tier's per-minute token limit: keep it modest.
    MAX_COMPLETION_TOKENS = 4000

    def __init__(
        self,
        api_key: str,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not api_key:
            raise RuntimeError("GROQ_API_KEY is missing from .env")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client = client or httpx.Client(timeout=120)
        self._sleep = sleep

    def _wait_before_retry(self, response: httpx.Response, attempt: int) -> float | None:
        """Seconds to wait before retrying, or None if this answer must not be retried."""
        if attempt >= self.ATTEMPTS - 1:
            return None
        if response.status_code == 429:
            try:
                wait = float(response.headers.get("retry-after", ""))
            except ValueError:
                wait = 10.0
            return wait if wait <= self.MAX_WAIT_SECONDS else None
        if response.status_code >= 500:
            return 2.0 * 2.0**attempt
        return None

    def generate(
        self,
        *,
        model: str,
        prompt: str,
        system: str | None,
        max_tokens: int,
        response_schema: type[BaseModel] | None,
    ) -> LLMResponse:
        messages = [{"role": "system", "content": system}] if system else []
        messages.append({"role": "user", "content": prompt})
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            # Same input, same answer: needed to compare prompt versions fairly.
            "temperature": 0,
            "max_completion_tokens": min(max_tokens, self.MAX_COMPLETION_TOKENS),
        }
        if response_schema is not None:
            # JSON mode: the fields are described in the prompt and validated by the caller.
            body["response_format"] = {"type": "json_object"}
        for attempt in range(self.ATTEMPTS):
            response = self._client.post(self.URL, json=body, headers=self._headers)
            wait = self._wait_before_retry(response, attempt) if response.is_error else None
            if wait is None:
                break
            self._sleep(wait)
        if response.is_error:
            message = response.text[:500]
            if response.status_code == 413:
                message += " (the prompt and answer exceed the free tier's tokens per minute)"
            raise GroqError(response.status_code, message)
        data = response.json()
        choice = data["choices"][0]
        usage = data.get("usage") or {}
        return LLMResponse(
            text=choice["message"].get("content") or "",
            model=data.get("model") or model,
            stop_reason=choice.get("finish_reason"),
            input_tokens=usage.get("prompt_tokens", 0),
            # Reasoning tokens are included in completion_tokens.
            output_tokens=usage.get("completion_tokens", 0),
        )


# Model names of providers with a fixed prefix (Groq hosts models of several makers).
MODEL_PREFIXES: dict[str, str] = {"gemini": "gemini", "anthropic": "claude"}


def default_backend(settings: Settings | None = None, provider: str | None = None) -> LLMBackend:
    """The backend of `provider`, by default LLM_PROVIDER (the one used for scoring)."""
    settings = settings or get_settings()
    provider = provider or settings.llm_provider
    model = settings.llm_model if provider == settings.llm_provider else settings.letter_llm[1]
    expected = MODEL_PREFIXES.get(provider)
    if expected and not model.startswith(expected):
        raise RuntimeError(
            f"{model!r} is not a {provider} model. Leave LLM_MODEL empty for the provider's "
            "default, or put the letters' model in LETTER_MODEL."
        )
    if provider == "anthropic":
        return AnthropicBackend()
    if provider == "groq":
        return GroqBackend(settings.groq_api_key.get_secret_value())
    return GeminiBackend(settings.google_api_key.get_secret_value())


def letter_backend(settings: Settings | None = None) -> LLMBackend:
    """The backend for cover letters: LETTER_PROVIDER if set, else LLM_PROVIDER."""
    settings = settings or get_settings()
    return default_backend(settings, settings.letter_llm[0])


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

    With `response_schema`, Gemini is constrained to JSON matching that Pydantic model, Groq to
    valid JSON (JSON mode); Claude relies on the prompt. The caller validates `row.response` itself.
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
        return row
    except Exception as exc:
        row.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        row.latency_ms = round((time.perf_counter() - start) * 1000)
        session.add(row)
        session.commit()
