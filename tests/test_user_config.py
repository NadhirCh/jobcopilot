"""Personal configuration: the committed templates are valid, and the search filters behave."""

from pathlib import Path

import pytest
import yaml

from app.models import Posting, Source
from app.sources.common import make_posting
from app.user_config import (
    LocationFilter,
    MissingConfigError,
    SearchConfig,
    TitleFilter,
    config_file,
    load_companies,
    load_search,
)

CONFIG = Path(__file__).resolve().parent.parent / "config"


def test_example_companies_are_valid() -> None:
    companies = load_companies(CONFIG / "companies.example.yaml")
    assert companies
    assert len({(c.ats, c.token) for c in companies}) == len(companies)


def test_example_search_is_valid() -> None:
    search = load_search(CONFIG / "search.example.yaml")
    assert search.locations.include
    assert search.titles.include


def test_example_profile_is_valid_yaml() -> None:
    profile = yaml.safe_load((CONFIG / "profile.example.yaml").read_text(encoding="utf-8"))
    assert {"identity", "tracks", "experience"} <= profile.keys()


def test_missing_config_gives_a_helpful_error(tmp_path: Path) -> None:
    with pytest.raises(MissingConfigError, match=r"Copy search\.example\.yaml"):
        config_file("search", tmp_path)


def job(
    title: str = "Software Engineer", location: str = "Paris", remote: bool | None = None
) -> Posting:
    return make_posting(
        source=Source.ASHBY,
        source_id="acme/1",
        title=title,
        company="Acme",
        location=location,
        remote=remote,
        description="",
    )


@pytest.mark.parametrize(
    ("location", "remote", "expected"),
    [
        ("Paris, France", None, True),
        ("Île-de-France", None, True),
        ("Remote - Europe", True, True),
        ("Remote - US", True, False),
        ("New York", None, False),
        ("Europe", False, False),  # Europe-wide but not remote
    ],
)
def test_location_filter(location: str, remote: bool | None, expected: bool) -> None:
    search = SearchConfig(
        locations=LocationFilter(
            include=["France", "Paris", "Île-de-France"], remote_include=["Europe"]
        )
    )
    assert search.keeps(job(location=location, remote=remote)) is expected


def test_empty_filters_keep_everything() -> None:
    assert SearchConfig().keeps(job(title="Anything", location="Mars"))


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Senior Backend Developer", True),  # "develop*" matches "Developer"
        ("Développeuse Python", True),  # accents: "develop*" does not match, "python" does
        ("Data Engineer", True),
        ("Database Administrator", False),  # "data" is a whole word: no match in "Database"
        ("AI Engineer Intern", False),  # excluded
        ("Account Executive", False),
    ],
)
def test_title_filter(title: str, expected: bool) -> None:
    search = SearchConfig(
        titles=TitleFilter(include=["develop*", "python", "data", "engineer"], exclude=["intern*"])
    )
    assert search.keeps(job(title=title)) is expected


def test_france_travail_skips_location_filter() -> None:
    search = SearchConfig(locations=LocationFilter(include=["Paris"]))
    posting = make_posting(
        source=Source.FRANCE_TRAVAIL,
        source_id="1",
        title="Dev",
        company="X",
        location="77 - MEAUX",
        description="",
    )
    assert search.keeps(posting)
