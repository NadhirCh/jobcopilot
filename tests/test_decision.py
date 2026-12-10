"""v5 decision rules: each one tested on hand-made facts, no LLM involved."""

from typing import Any

import pytest

from app.decision import PostingFacts, decide

PROFILE: dict[str, Any] = {
    "seniority": "junior",
    "experience_years": 2,
    "contract_types": ["permanent", "fixed_term"],
    "min_salary_eur": 45000,
}
GOOD: dict[str, Any] = {
    "best_track": "backend",
    "role_match": "exact",
    "title_level": "unspecified",
    "years_required": 0,
    "contract": "permanent",
    "location_ok": "yes",
    "salary_max_eur": 0,
    "missing_languages": [],
    "missing_must_haves": [],
    "summary": ["Python APIs for payments"],
}


def facts(**changes: Any) -> PostingFacts:
    return PostingFacts.model_validate({**GOOD, **changes})


def test_a_good_match_is_apply_with_full_fit() -> None:
    result = decide(facts(), PROFILE)
    assert (result.decision, result.fit, result.rules) == ("apply", 100, [])
    assert result.reasons[0] == "Matches your backend track"
    assert result.red_flags == []


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"role_match": "other"}, "S1"),
        ({"contract": "freelance"}, "S2"),
        ({"contract": "internship"}, "S2"),
        ({"title_level": "senior"}, "S3"),
        ({"title_level": "lead"}, "S3"),
        ({"title_level": "manager"}, "S3"),
        ({"salary_max_eur": 38000}, "S4"),
        ({"location_ok": "no"}, "S5"),
        ({"missing_languages": ["German (fluent)"]}, "S6"),
        ({"years_required": 5}, "Y2"),  # 3 years above yours: too much
        ({"years_required": 8}, "Y2"),
    ],
)
def test_hard_skips(changes: dict[str, Any], rule: str) -> None:
    result = decide(facts(**changes), PROFILE)
    assert result.decision == "skip"
    assert rule in result.rules
    assert result.fit <= 40
    assert any(flag.startswith(f"{rule}: ") for flag in result.red_flags)


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"years_required": 3}, "Y1"),  # 1 or 2 years above yours: a stretch
        ({"years_required": 4}, "Y1"),
        ({"role_match": "adjacent"}, "M2"),
        ({"missing_must_haves": ["Kubernetes"]}, "M3"),
        ({"missing_must_haves": ["Go", "Kubernetes", "Kafka"]}, "M3"),  # never a skip alone
        ({"location_ok": "unclear"}, "M4"),
    ],
)
def test_downgrades_to_maybe(changes: dict[str, Any], rule: str) -> None:
    result = decide(facts(**changes), PROFILE)
    assert (result.decision, result.rules) == ("maybe", [rule])
    assert result.fit <= 74


@pytest.mark.parametrize("level", ["mid", "junior", "unspecified"])
def test_confirmed_or_experienced_titles_are_fine(level: str) -> None:
    assert decide(facts(title_level=level), PROFILE).decision == "apply"


def test_years_tolerance_comes_from_the_profile() -> None:
    strict = {**PROFILE, "max_years_above": 0}
    assert decide(facts(years_required=3), strict).rules == ["Y2"]
    relaxed = {**PROFILE, "max_years_above": 4}
    assert decide(facts(years_required=6), relaxed).decision == "maybe"


def test_unstated_values_never_rule_out() -> None:
    result = decide(facts(contract="unspecified", salary_max_eur=0, years_required=0), PROFILE)
    assert result.decision == "apply"
    assert result.fit == 95  # no points for an unstated contract


def test_fit_ranks_better_matches_higher() -> None:
    one_gap = decide(facts(missing_must_haves=["Go"]), PROFILE).fit
    three_gaps = decide(facts(missing_must_haves=["Go", "Kafka", "Rust"]), PROFILE).fit
    adjacent = decide(facts(role_match="adjacent", missing_must_haves=["Go"]), PROFILE).fit
    assert one_gap > three_gaps
    assert one_gap > adjacent


def test_french_contract_names_in_the_profile() -> None:
    french = {**PROFILE, "contract_types": ["CDI", "CDD"]}
    assert decide(facts(contract="permanent"), french).decision == "apply"
    assert decide(facts(contract="fixed_term"), french).decision == "apply"
    assert decide(facts(contract="freelance"), french).rules == ["S2"]


def test_an_empty_profile_applies_no_profile_rule() -> None:
    result = decide(facts(title_level="senior", years_required=10, salary_max_eur=1), {})
    assert result.decision == "apply"


def test_several_rules_are_all_reported() -> None:
    result = decide(facts(title_level="senior", missing_must_haves=["Go"]), PROFILE)
    assert result.decision == "skip"
    assert result.rules == ["S3", "M3"]
