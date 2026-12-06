"""Domain models (Pydantic): a job posting and its score."""

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field, HttpUrl


class Source(StrEnum):
    FRANCE_TRAVAIL = "france_travail"
    GREENHOUSE = "greenhouse"
    LEVER = "lever"
    ASHBY = "ashby"
    MANUAL = "manual"


class Decision(StrEnum):
    APPLY = "apply"
    MAYBE = "maybe"
    SKIP = "skip"


class Posting(BaseModel):
    id: str
    source: Source
    source_id: str
    url: HttpUrl | None = None
    title: str
    company: str
    location: str = ""
    remote: bool | None = None
    description: str
    published_at: datetime | None = None
    fetched_at: datetime
    content_hash: str


class Score(BaseModel):
    posting_id: str
    score: int = Field(ge=0, le=100)
    decision: Decision
    track: str | None = None
    reasons: list[str]
    red_flags: list[str] = []
    model: str
    prompt_version: str
    llm_call_id: str | None = None
    created_at: datetime
