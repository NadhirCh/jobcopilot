"""Your candidate profile (config/profile.yaml), and the part of it the LLM is allowed to see."""

from pathlib import Path
from typing import Any

import yaml

from app.user_config import config_file, read_yaml

# Contact details are not needed to judge a posting: they are never sent to the LLM.
PRIVATE_IDENTITY_FIELDS = ("name", "email", "phone", "linkedin", "github")


def load_profile(path: Path | None = None) -> dict[str, Any]:
    profile = read_yaml(path or config_file("profile"))
    if not isinstance(profile, dict) or not profile.get("tracks"):
        raise ValueError("config/profile.yaml must define at least one entry under `tracks`")
    return profile


def profile_for_llm(profile: dict[str, Any]) -> str:
    """The profile as YAML, without contact details."""
    shared = dict(profile)
    identity = {
        k: v for k, v in (profile.get("identity") or {}).items() if k not in PRIVATE_IDENTITY_FIELDS
    }
    if identity:
        shared["identity"] = identity
    else:
        shared.pop("identity", None)
    return yaml.safe_dump(shared, allow_unicode=True, sort_keys=False)
