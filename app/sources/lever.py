"""Lever public API: https://api.lever.co/v0/postings/{token}?mode=json"""

from datetime import UTC, datetime
from typing import Any

import httpx

from app.models import Posting, Source
from app.sources.common import html_to_text, join_sections, make_posting

URL = "https://api.lever.co/v0/postings/{token}"


def parse(job: dict[str, Any], token: str, company: str) -> Posting:
    categories = job.get("categories") or {}
    locations = categories.get("allLocations") or [categories.get("location") or ""]
    lists = [
        join_sections(item.get("text"), html_to_text(item.get("content")))
        for item in job.get("lists") or []
    ]
    details = " | ".join(x for x in [categories.get("commitment"), job.get("workplaceType")] if x)
    created = job.get("createdAt")
    return make_posting(
        source=Source.LEVER,
        source_id=f"{token}/{job['id']}",
        url=job.get("hostedUrl"),
        title=job["text"],
        company=company,
        location=", ".join(x for x in locations if x),
        remote=job.get("workplaceType") == "remote" if job.get("workplaceType") else None,
        description=join_sections(
            f"Contract / workplace: {details}" if details else None,
            job.get("descriptionPlain"),
            *lists,
            job.get("additionalPlain"),
        ),
        published_at=datetime.fromtimestamp(created / 1000, UTC) if created else None,
    )


def fetch(client: httpx.Client, token: str, company: str) -> list[Posting]:
    response = client.get(URL.format(token=token), params={"mode": "json"})
    response.raise_for_status()
    return [parse(job, token, company) for job in response.json()]
