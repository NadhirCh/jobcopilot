"""Settings read from environment variables (and from .env locally)."""

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://jobcopilot:jobcopilot@localhost:5433/jobcopilot"

    # Folder holding your personal files: profile.yaml, companies.yaml, search.yaml.
    config_dir: Path = PROJECT_ROOT / "config"

    # Default model for call_llm. The Anthropic key is not read here: the SDK reads
    # ANTHROPIC_API_KEY (or an `ant auth login` profile) itself.
    llm_model: str = "claude-opus-5-5"

    france_travail_client_id: str = ""
    france_travail_client_secret: SecretStr = SecretStr("")


@lru_cache
def get_settings() -> Settings:
    return Settings()
