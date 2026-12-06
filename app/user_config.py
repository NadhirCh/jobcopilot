"""Your personal configuration: target companies (companies.yaml) and search settings (search.yaml).

Both live in config/ (see Settings.config_dir), are git-ignored, and have a committed
*.example.yaml template next to them.
"""

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel

from app.config import get_settings
from app.models import Posting, Source


class MissingConfigError(RuntimeError):
    pass


def config_file(name: str, config_dir: Path | None = None) -> Path:
    """Path of config/<name>.yaml, with a helpful error if you have not created it yet."""
    folder = config_dir or get_settings().config_dir
    path = folder / f"{name}.yaml"
    if not path.exists():
        raise MissingConfigError(
            f"{path} not found. Copy {name}.example.yaml to {name}.yaml in {folder} and fill it in."
        )
    return path


def read_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


# ---------- Companies ----------


class Company(BaseModel):
    name: str
    ats: Literal["greenhouse", "lever", "ashby"]
    token: str
    tracks: list[str] = []
    why: str = ""


def load_companies(path: Path | None = None) -> list[Company]:
    data = read_yaml(path or config_file("companies"))
    return [Company.model_validate(c) for c in data.get("companies") or []]


# ---------- Search settings ----------


def compile_terms(terms: list[str]) -> re.Pattern[str] | None:
    """Build one case-insensitive, whole-word regex from a list of terms.

    A trailing * matches any ending: "develop*" matches "developer".
    """
    if not terms:
        return None
    parts = [
        re.escape(t[:-1]) + r"\w*" if t.endswith("*") else re.escape(t) for t in terms if t.strip()
    ]
    return re.compile(r"(?<!\w)(?:" + "|".join(parts) + r")(?!\w)", re.IGNORECASE)


class LocationFilter(BaseModel):
    include: list[str] = []
    remote_include: list[str] = []


class TitleFilter(BaseModel):
    include: list[str] = []
    exclude: list[str] = []


class FranceTravailSearch(BaseModel):
    enabled: bool = False
    keywords: list[str] = []
    region: str | None = None


class SearchConfig(BaseModel):
    locations: LocationFilter = LocationFilter()
    titles: TitleFilter = TitleFilter()
    france_travail: FranceTravailSearch = FranceTravailSearch()

    def location_ok(self, posting: Posting) -> bool:
        # France Travail is already filtered by region at search time.
        if posting.source is Source.FRANCE_TRAVAIL:
            return True
        include = compile_terms(self.locations.include)
        if include is None or include.search(posting.location):
            return True
        is_remote = bool(posting.remote) or "remote" in posting.location.lower()
        remote = compile_terms(self.locations.remote_include)
        return is_remote and remote is not None and bool(remote.search(posting.location))

    def title_ok(self, posting: Posting) -> bool:
        exclude = compile_terms(self.titles.exclude)
        if exclude is not None and exclude.search(posting.title):
            return False
        include = compile_terms(self.titles.include)
        return include is None or bool(include.search(posting.title))

    def keeps(self, posting: Posting) -> bool:
        return self.location_ok(posting) and self.title_ok(posting)


def load_search(path: Path | None = None) -> SearchConfig:
    return SearchConfig.model_validate(read_yaml(path or config_file("search")))
