"""Greenhouse public API: https://boards-api.greenhouse.io/v1/boards/{token}/jobs?content=true"""

from typing import Any

import httpx

from app.models import Posting, Source
from app.sources.common import html_to_text, make_posting, parse_iso

URL = "https://boards-api.greenhouse.io/v1/boards/{token}/jobs"


def parse(job: dict[str, Any], token: str, company: str) -> Posting:
    return make_posting(
        source=Source.GREENHOUSE,
        source_id=f"{token}/{job['id']}",
        url=job.get("absolute_url"),
        title=job["title"],
        company=company,
        location=(job.get("location") or {}).get("name") or "",
        description=html_to_text(job.get("content")),
        published_at=parse_iso(job.get("first_published") or job.get("updated_at")),
    )


def fetch(client: httpx.Client, token: str, company: str) -> list[Posting]:
    response = client.get(URL.format(token=token), params={"content": "true"})
    response.raise_for_status()
    return [parse(job, token, company) for job in response.json().get("jobs", [])]
