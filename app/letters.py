"""Draft cover letters for the postings you marked interested, using only facts from your profile.

How "only facts from your profile" is enforced:
- The model must list the facts it used, each with an exact quote from your profile.
- After writing, every quote is looked up in your profile, and every number in the letter is looked
  up in your profile and the posting. Anything not found is reported as an issue on the letter.
- Contact details are never sent to the model: your name, email and phone are added locally, after
  the call, as the signature.

Usage:
    uv run python -m app.letters --posting <posting id>       # draft one letter and print it
    uv run python -m app.letters --all-interested --dry-run   # how many letters, estimated cost
    uv run python -m app.letters --all-interested             # interested postings without one
    uv run python -m app.letters --posting <id> --language en # in English (default: French)
"""

import argparse
import re
import sys
import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import exists, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings, safe_console
from app.db import LetterRow, PostingRow, ScoreRow, get_engine
from app.llm import LLMBackend, call_llm, cost_usd, letter_backend
from app.profile import PRIVATE_IDENTITY_FIELDS, load_profile, profile_for_llm
from app.scoring import MAX_DESCRIPTION_CHARS, is_quota_error
from app.user_config import MissingConfigError

# Bump this whenever SYSTEM_PROMPT or build_prompt changes.
PROMPT_VERSION = "l2"
ESTIMATED_OUTPUT_TOKENS = 1200

Language = Literal["fr", "en"]
LANGUAGES: tuple[Language, ...] = ("fr", "en")
DEFAULT_LANGUAGE: Language = "fr"
LANGUAGE_NAMES: dict[str, str] = {"fr": "French", "en": "English"}


class Claim(BaseModel):
    statement: str = Field(description="A fact about the candidate used in the letter")
    profile_quote: str = Field(
        description="Exact words copied from ONE value of the profile that support the fact"
    )


class LetterOutput(BaseModel):
    """What the model must return (also sent to Gemini as the response schema)."""

    language: str = Field(description="ISO 639-1 code of the letter's language, e.g. fr or en")
    greeting: str
    paragraphs: list[str] = Field(description="3 or 4 paragraphs, without greeting or signature")
    closing: str = Field(description="Closing formula, without any name or signature")
    claims: list[Claim] = Field(description="Every fact about the candidate used in the letter")


SYSTEM_PROMPT = """\
You write cover letter drafts for one candidate, described by their profile, for one job posting. \
The candidate will read and edit the draft before sending it themselves.

Rules:
- Use ONLY facts written in the candidate profile: experience, projects, skills, education, \
languages, availability. Never invent a fact, a number, a technology, a motivation or a link with \
the company. If the posting asks for something the profile does not show, do not claim it: \
leave it out.
- About the company and the role, use only what the posting says.
- For every fact about the candidate that you use, add a claim with an exact quote copied \
character for character from ONE value of the profile (one field or one list item), short.
- Write in the language named in the request, whatever the language of the posting. \
Put its ISO 639-1 code in `language`.
- Structure: 3 or 4 short paragraphs, 220 to 350 words in total. Why this role (one or two \
concrete points from the posting), what the candidate brings (the 2 or 3 most relevant \
experiences or projects, with their real results), a short conclusion proposing an interview.
- Use the track named in the request: its headline and pitch frame the letter.
- Plain, specific and confident tone. No clichés ("passionate", "dynamic", "I am writing to \
apply"), no flattery, no apologies for missing skills, no salary.
- greeting: "Madame, Monsieur," in French or "Dear Hiring Team," in English, unless the posting \
names a contact person. closing: a closing formula only. Never write a name, signature, email, \
phone, address, date or placeholder such as [Name]: they are added afterwards.

Answer with a single JSON object and nothing else:
{"language": str, "greeting": str, "paragraphs": [str], "closing": str, \
"claims": [{"statement": str, "profile_quote": str}]}"""


class LetterError(RuntimeError):
    pass


class NotInterestedError(LetterError):
    pass


def latest_score(session: Session, posting_id: str) -> ScoreRow | None:
    return session.scalars(
        select(ScoreRow)
        .where(ScoreRow.posting_id == posting_id)
        .order_by(ScoreRow.created_at.desc())
        .limit(1)
    ).first()


def latest_letter(session: Session, posting_id: str) -> LetterRow | None:
    return session.scalars(
        select(LetterRow)
        .where(LetterRow.posting_id == posting_id)
        .order_by(LetterRow.created_at.desc())
        .limit(1)
    ).first()


def build_prompt(
    profile_yaml: str,
    posting: PostingRow,
    track: str | None,
    language: Language = DEFAULT_LANGUAGE,
) -> str:
    description = posting.description
    if len(description) > MAX_DESCRIPTION_CHARS:
        description = description[:MAX_DESCRIPTION_CHARS] + "\n[... truncated]"
    track_line = (
        f"Write for the profile track: {track}"
        if track
        else "Pick the profile track that matches this posting best."
    )
    return (
        "<candidate_profile>\n"
        f"{profile_yaml}"
        "</candidate_profile>\n\n"
        "<job_posting>\n"
        f"Title: {posting.title}\n"
        f"Company: {posting.company}\n"
        f"Location: {posting.location or 'not stated'}\n\n"
        f"{description}\n"
        "</job_posting>\n\n"
        f"{track_line}\n"
        f"Write the letter in {LANGUAGE_NAMES[language]}."
    )


def parse_output(text: str) -> LetterOutput:
    """Validate the model's JSON. Tolerates a ```json fence around it."""
    cleaned = text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    try:
        output = LetterOutput.model_validate_json(cleaned)
    except ValidationError as exc:
        raise LetterError(f"invalid model output: {exc.errors()[0]['msg']}") from exc
    if not output.paragraphs:
        raise LetterError("invalid model output: the letter has no paragraph")
    return output


# ---------- Grounding check ----------


TYPOGRAPHY = str.maketrans(
    {
        "\u2019": "'",
        "\u2018": "'",
        "\u2013": "-",
        "\u2014": "-",
        "\u201c": '"',
        "\u201d": '"',
    }
)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    # Typographic quotes and dashes, as the model may write them.
    text = text.translate(TYPOGRAPHY)
    return re.sub(r"\s+", " ", text).strip(" .,;:!?\"'()[]")


def profile_values(profile: Any, *, skip_private: bool = True) -> Iterator[str]:
    """Every value of the profile (not the keys), without contact details."""
    if isinstance(profile, dict):
        for key, value in profile.items():
            if skip_private and key in PRIVATE_IDENTITY_FIELDS:
                continue
            yield from profile_values(value, skip_private=skip_private)
    elif isinstance(profile, list):
        for item in profile:
            yield from profile_values(item, skip_private=skip_private)
    elif profile is not None:
        yield str(profile)


def quote_in_profile(quote: str, values: list[str]) -> bool:
    """The quote is in one profile value; a list ("Python, FastAPI") may span several values."""
    wanted = normalize(quote)
    if not wanted:
        return False
    if any(wanted in value for value in values):
        return True
    parts = [normalize(p) for p in re.split(r",|;| and | et ", quote)]
    parts = [p for p in parts if p]
    return len(parts) > 1 and all(any(p in value for value in values) for p in parts)


NUMBER = re.compile(r"\d+(?:[.,]\d+)?")


def check_grounding(
    output: LetterOutput, profile: dict[str, Any], posting: PostingRow
) -> list[str]:
    """Problems that a reader must check before sending: quotes or numbers not found."""
    values = [normalize(v) for v in profile_values(profile)]
    issues = [
        f'Not found in your profile: "{claim.profile_quote}" (used for: {claim.statement})'
        for claim in output.claims
        if not quote_in_profile(claim.profile_quote, values)
    ]
    if not output.claims:
        issues.append("The model listed no profile facts: check every claim by hand.")
    known_numbers = set(NUMBER.findall(" ".join(values)))
    known_numbers |= set(NUMBER.findall(f"{posting.title} {posting.description}"))
    text = " ".join([output.greeting, *output.paragraphs, output.closing])
    for number in sorted(set(NUMBER.findall(text)) - known_numbers):
        issues.append(f"Number not in your profile or the posting: {number}")
    return issues


def signature(profile: dict[str, Any]) -> str:
    """Added locally: contact details never go to the model."""
    identity = profile.get("identity") or {}
    contact = " · ".join(str(identity[k]) for k in ("email", "phone") if identity.get(k))
    return "\n".join(str(line) for line in (identity.get("name"), contact) if line)


def assemble(output: LetterOutput, profile: dict[str, Any]) -> str:
    parts = [output.greeting.strip(), *(p.strip() for p in output.paragraphs)]
    parts.append(output.closing.strip())
    sign = signature(profile)
    return "\n\n".join(parts) + (f"\n\n{sign}" if sign else "")


# ---------- Writing ----------


def write_letter(
    session: Session,
    posting: PostingRow,
    profile: dict[str, Any],
    backend: LLMBackend | None = None,
    track: str | None = None,
    language: Language = DEFAULT_LANGUAGE,
) -> LetterRow:
    """Draft a letter for a posting you marked interested. The LLM call is always logged."""
    if posting.status != "interested":
        raise NotInterestedError("Mark the posting as interested before drafting a letter.")
    if track is None:
        score = latest_score(session, posting.id)
        track = score.track if score else None
    call = call_llm(
        session,
        build_prompt(profile_for_llm(profile), posting, track, language),
        system=SYSTEM_PROMPT,
        purpose=f"letter:{PROMPT_VERSION}",
        response_schema=LetterOutput,
        model=get_settings().letter_llm[1],
        backend=backend or letter_backend(),
    )
    output = parse_output(call.response or "")
    issues = check_grounding(output, profile, posting)
    if output.language.lower() != language:
        issues.insert(
            0, f"Asked for {LANGUAGE_NAMES[language]}, the model answered in another language."
        )
    row = LetterRow(
        posting_id=posting.id,
        content_hash=posting.content_hash,
        prompt_version=PROMPT_VERSION,
        model=call.model,
        track=track,
        language=output.language.lower()[:10],
        body=assemble(output, profile),
        claims=[claim.model_dump() for claim in output.claims],
        issues=issues,
        llm_call_id=call.id,
    )
    session.add(row)
    session.commit()
    return row


def save_edits(session: Session, letter: LetterRow, body: str) -> LetterRow:
    letter.edited_body = body
    letter.updated_at = datetime.now(UTC)
    session.commit()
    return letter


def postings_without_letter(session: Session) -> list[PostingRow]:
    """Interested postings with no letter for their current content and the current prompt."""
    has_letter = exists().where(
        LetterRow.posting_id == PostingRow.id,
        LetterRow.prompt_version == PROMPT_VERSION,
        LetterRow.content_hash == PostingRow.content_hash,
    )
    return list(
        session.scalars(
            select(PostingRow)
            .where(PostingRow.status == "interested", ~has_letter)
            .order_by(PostingRow.status_updated_at.desc())
        )
    )


def estimate_cost(postings: list[PostingRow], profile: dict[str, Any]) -> Decimal | None:
    profile_yaml = profile_for_llm(profile)
    input_tokens = (
        sum(len(SYSTEM_PROMPT) + len(build_prompt(profile_yaml, p, None)) for p in postings) // 4
    )
    model = get_settings().letter_llm[1]
    return cost_usd(model, input_tokens, ESTIMATED_OUTPUT_TOKENS * len(postings))


def print_letter(posting: PostingRow, letter: LetterRow) -> None:
    print(f"\n=== {posting.company} | {posting.title}  (letter {letter.id})\n")
    print(letter.body)
    if letter.issues:
        print("\nCheck before sending:")
        for issue in letter.issues:
            print(f"  - {issue}")


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Draft cover letters for interested postings.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--posting", help="Id of one posting (marked interested).")
    target.add_argument(
        "--all-interested", action="store_true", help="Every interested posting without a letter."
    )
    parser.add_argument(
        "--language",
        choices=LANGUAGES,
        default=DEFAULT_LANGUAGE,
        help="Language of the letters (default: fr).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Show count and estimated cost.")
    args = parser.parse_args()

    try:
        profile = load_profile()
    except (MissingConfigError, ValueError) as exc:
        print(f"Profile problem: {exc}")
        return 1

    with sessionmaker(get_engine())() as session:
        try:
            if args.posting:
                posting = session.get(PostingRow, args.posting)
                if posting is None:
                    print("No posting with that id.")
                    return 1
                postings = [posting]
            else:
                postings = postings_without_letter(session)
        except OperationalError:
            print("Cannot reach the database: start it with `docker compose up -d db`.")
            return 1

        estimate = estimate_cost(postings, profile)
        estimate_text = f"~${estimate:.4f}" if estimate is not None else "unknown (no price)"
        provider, model = get_settings().letter_llm
        print(
            f"{len(postings)} letter(s) to draft with {provider}/{model}, "
            f"estimated cost {estimate_text}"
        )
        if args.dry_run or not postings:
            return 0

        try:
            backend = letter_backend()
        except RuntimeError as exc:
            print(f"LLM setup problem: {exc}")
            return 1

        failures = 0
        for posting in postings:
            try:
                letter = write_letter(session, posting, profile, backend, language=args.language)
            except Exception as exc:
                session.rollback()
                failures += 1
                print(f"  FAILED  {posting.company} | {posting.title}: {exc}")
                if is_quota_error(exc) or isinstance(exc, NotInterestedError):
                    break
                continue
            print_letter(posting, letter)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
