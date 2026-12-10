"""Settings read from environment variables (and from .env locally)."""

import io
import sys
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

Provider = Literal["gemini", "anthropic", "groq"]
# Model used when LLM_MODEL is not set.
DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-3.5-flash-lite",
    "anthropic": "claude-sonnet-5-5",
    "groq": "openai/gpt-oss-120b",
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://jobcopilot:jobcopilot@localhost:5433/jobcopilot"

    # Folder holding your personal files: profile.yaml, companies.yaml, search.yaml.
    config_dir: Path = PROJECT_ROOT / "config"

    # LLM used for scoring. Provider "gemini" reads GOOGLE_API_KEY; provider "anthropic" lets the
    # anthropic SDK read ANTHROPIC_API_KEY (or an `ant auth login` profile) itself.
    # Provider "groq" reads GROQ_API_KEY (free tier available, e.g. LLM_MODEL=openai/gpt-oss-120b).
    llm_provider: Provider = "gemini"
    llm_model: str = ""  # empty: the provider's default model (DEFAULT_MODELS)
    # Cover letters can use another provider than scoring, e.g. scoring on Gemini (fewer costly
    # mistakes measured) and letters on Groq. Unset: letters use LLM_PROVIDER / LLM_MODEL.
    letter_provider: Provider | None = None
    letter_model: str = ""  # empty: the letter provider's default model
    google_api_key: SecretStr = SecretStr("")
    groq_api_key: SecretStr = SecretStr("")

    # Automatic collection (the worker): how often, and how many postings to score per run. The
    # cap keeps a big first collection from using up a free daily quota; the rest waits for the
    # next run. SCORE_DELAY: seconds between LLM calls.
    collect_every_hours: float = 6.0
    score_limit_per_run: int = 50
    score_delay: float = 0.0

    france_travail_client_id: str = ""
    france_travail_client_secret: SecretStr = SecretStr("")

    @field_validator("letter_provider", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @property
    def letter_llm(self) -> tuple[Provider, str]:
        """Provider and model used for cover letters."""
        provider = self.letter_provider or self.llm_provider
        if self.letter_model.strip():
            return provider, self.letter_model.strip()
        if provider != self.llm_provider:
            return provider, DEFAULT_MODELS[provider]
        return provider, self.llm_model

    @model_validator(mode="after")
    def _default_model(self) -> "Settings":
        if not self.llm_model.strip():
            self.llm_model = DEFAULT_MODELS[self.llm_provider]
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()


def safe_console() -> None:
    """Windows consoles often use cp1252: print characters it lacks (model text such as a
    non-breaking hyphen) as "?" instead of crashing the command after its work is done."""
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="replace")
