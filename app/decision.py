"""Scoring v5, step 2: the decision is made by code from the posting's facts and your profile.

The LLM only extracts facts from the posting (PostingFacts). The rules below turn them into a
decision, a fit score and readable reasons, the same way every time:

Hard skips (each one rules the posting out):
    S1  the role is not your kind of job (role_match "other")
    S2  the contract type is not one of your contract_types
    S3  the title states a level above yours: senior, lead or manager (for a junior);
        "confirmed" / "experienced" (mid) is accepted
    S4  the stated maximum salary is below min_salary_eur
    S5  the location is not compatible with yours
    S6  a required language you do not speak
    Y2  more years of experience asked than yours + max_years_above (profile, default 2)

Downgrades (at most "maybe", never "skip"):
    Y1  a few more years asked than yours (up to max_years_above)
    M2  an adjacent role (role_match "adjacent")
    M3  must-have skills of the posting that you do not have
    M4  the location is unclear

Otherwise: "apply".

Fit (0-100, for ranking): role 40 (exact) or 20 (adjacent), skills 40 minus 10 per missing
must-have, then 10 if the years asked are fine, 5 if the location is clearly fine and 5 if the
contract is stated and accepted. A "skip" is capped at 40 and a "maybe" at 74.
"""

from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

RoleMatch = Literal["exact", "adjacent", "other"]
TitleLevel = Literal["intern", "junior", "mid", "unspecified", "senior", "lead", "manager"]
Contract = Literal[
    "permanent", "fixed_term", "internship", "apprenticeship", "freelance", "unspecified"
]
LocationOk = Literal["yes", "no", "unclear"]

LEVEL_RANK = {"intern": 0, "junior": 1, "mid": 2, "senior": 3, "lead": 4, "manager": 5}
SENIOR_TITLES = ("senior", "lead", "manager")
# contract_types in the profile may use French names.
CONTRACT_ALIASES = {
    "permanent": "permanent",
    "cdi": "permanent",
    "fixed_term": "fixed_term",
    "fixed-term": "fixed_term",
    "cdd": "fixed_term",
    "internship": "internship",
    "stage": "internship",
    "apprenticeship": "apprenticeship",
    "alternance": "apprenticeship",
    "freelance": "freelance",
}
DEFAULT_MAX_YEARS_ABOVE = 2
SKIP_CAP, MAYBE_CAP = 40, 74


class PostingFacts(BaseModel):
    """What the model must extract (also sent to Gemini as the response schema)."""

    best_track: str = Field(description="Key of the profile track closest to this posting")
    role_match: RoleMatch = Field(
        description="exact: one of the track's target roles; adjacent: a neighbouring "
        "engineering role; other: a different job (sales, consulting, support, QA, design...)"
    )
    title_level: TitleLevel = Field(
        description="Level stated in the job title only: mid for confirmed/experienced, "
        "lead for staff/lead/principal, manager for head of/manager, unspecified if none"
    )
    years_required: int = Field(
        ge=0, description="Minimum years of experience required by the text, 0 if not stated"
    )
    contract: Contract
    location_ok: LocationOk = Field(
        description="Is the job location compatible with the candidate's accepted locations "
        "and remote preference?"
    )
    salary_max_eur: int = Field(
        ge=0, description="Top of the stated yearly gross salary in EUR, 0 if not stated"
    )
    missing_languages: list[str] = Field(
        description="Languages the posting requires that the candidate does not speak at the "
        "required level; empty if none"
    )
    missing_must_haves: list[str] = Field(
        description="Skills the posting requires that are not in the candidate's profile; "
        "empty if none"
    )
    summary: list[str] = Field(description="2 or 3 short factual points about the role")


@dataclass
class Assessment:
    decision: Literal["apply", "maybe", "skip"]
    fit: int
    rules: list[str] = field(default_factory=list)  # e.g. ["S3", "Y1"]
    reasons: list[str] = field(default_factory=list)
    red_flags: list[str] = field(default_factory=list)


def accepted_contracts(profile: dict[str, Any]) -> set[str]:
    """The profile's contract types, in the facts' vocabulary (unknown names are ignored)."""
    names = (str(c).strip().lower() for c in profile.get("contract_types") or [])
    return {CONTRACT_ALIASES[n] for n in names if n in CONTRACT_ALIASES}


def candidate_rank(profile: dict[str, Any]) -> int | None:
    return LEVEL_RANK.get(str(profile.get("seniority", "")).strip().lower())


def decide(facts: PostingFacts, profile: dict[str, Any]) -> Assessment:
    skips: list[tuple[str, str]] = []
    downgrades: list[tuple[str, str]] = []

    if facts.role_match == "other":
        skips.append(("S1", "Not your kind of role"))
    accepted = accepted_contracts(profile)
    if accepted and facts.contract != "unspecified" and facts.contract not in accepted:
        skips.append(("S2", f"Contract {facts.contract} is not one you accept"))
    rank = candidate_rank(profile)
    title_above = rank is not None and LEVEL_RANK.get(facts.title_level, -1) > rank
    if facts.title_level in SENIOR_TITLES and title_above:
        skips.append(("S3", f"Title says {facts.title_level}, above your level"))
    min_salary = int(profile.get("min_salary_eur") or 0)
    if facts.salary_max_eur and min_salary and facts.salary_max_eur < min_salary:
        skips.append(("S4", f"Salary up to {facts.salary_max_eur} EUR, below your minimum"))
    if facts.location_ok == "no":
        skips.append(("S5", "Location not compatible with yours"))
    if facts.missing_languages:
        skips.append(("S6", f"Requires {', '.join(facts.missing_languages)}"))

    years = profile.get("experience_years")
    gap = facts.years_required - int(years) if isinstance(years, int | float) else 0
    tolerance = int(profile.get("max_years_above", DEFAULT_MAX_YEARS_ABOVE))
    if gap > tolerance:
        skips.append(("Y2", f"{facts.years_required} years asked, too far above yours"))
    elif gap > 0:
        downgrades.append(("Y1", f"{facts.years_required} years asked, a stretch"))

    if facts.role_match == "adjacent":
        downgrades.append(("M2", "Adjacent role, not one of your target roles"))
    if facts.missing_must_haves:
        downgrades.append(("M3", f"Missing: {', '.join(facts.missing_must_haves)}"))
    if facts.location_ok == "unclear":
        downgrades.append(("M4", "Location or remote policy unclear"))

    fit = {"exact": 40, "adjacent": 20, "other": 0}[facts.role_match]
    fit += max(0, 40 - 10 * len(facts.missing_must_haves))
    fit += 10 if gap <= 0 else 0
    fit += 5 if facts.location_ok == "yes" else 0
    fit += 5 if facts.contract != "unspecified" and not any(c == "S2" for c, _ in skips) else 0

    if skips:
        decision: Literal["apply", "maybe", "skip"] = "skip"
        fit = min(fit, SKIP_CAP)
    elif downgrades:
        decision = "maybe"
        fit = min(fit, MAYBE_CAP)
    else:
        decision = "apply"

    fired = skips + downgrades
    reasons = list(facts.summary)
    if facts.role_match == "exact":
        reasons.insert(0, f"Matches your {facts.best_track} track")
    return Assessment(
        decision=decision,
        fit=fit,
        rules=[code for code, _ in fired],
        reasons=reasons,
        red_flags=[f"{code}: {text}" for code, text in fired],
    )
