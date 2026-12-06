"""Settings read from environment variables (and from .env locally)."""

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://jobcopilot:jobcopilot@localhost:5433/jobcopilot"

    # Folder holding your personal files: profile.yaml, companies.yaml, search.yaml.
    config_dir: Path = PROJECT_ROOT / "config"

    # LLM used for scoring. Provider "gemini" reads GOOGLE_API_KEY; provider "anthropic" lets the
    # anthropic SDK read ANTHROPIC_API_KEY (or an `ant auth login` profile) itself.
    llm_provider: Literal["gemini", "anthropic"] = "gemini"
    llm_model: str = "gemini-3.5-flash-lite"
    google_api_key: SecretStr = SecretStr("")
    # Optional price override ($ per million tokens) for models missing from app/llm.py.
    llm_input_price_per_mtok: Decimal | None = None
    llm_output_price_per_mtok: Decimal | None = None

    france_travail_client_id: str = ""
    france_travail_client_secret: SecretStr = SecretStr("")


@lru_cache
def get_settings() -> Settings:
    return Settings()
