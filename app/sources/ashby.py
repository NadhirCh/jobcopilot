"""Ashby public API: https://api.ashbyhq.com/posting-api/job-board/{token}"""

from typing import Any

import httpx

from app.models import Posting, Source
from app.sources.common import html_to_text, join_sections, make_posting, parse_iso

URL = "https://api.ashbyhq.com/posting-api/job-board/{token}"


def parse(job: dict[str, Any], token: str, company: str) -> Posting:
    locations = [job.get("location") or ""] + [
        s.get("location") or "" for s in job.get("secondaryLocations") or []
    ]
    details = " | ".join(
        x for x in [job.get("employmentType"), job.get("workplaceType")] if isinstance(x, str)
    )
    salary = (job.get("compensation") or {}).get("compensationTierSummary")
    return make_posting(
        source=Source.ASHBY,
        source_id=f"{token}/{job['id']}",
        url=job.get("jobUrl"),
        title=job["title"],
        company=company,
        location=", ".join(x for x in locations if x),
        remote=job.get("isRemote"),
        description=join_sections(
            f"Contract / workplace: {details}" if details else None,
            f"Salary: {salary}" if salary else None,
            job.get("descriptionPlain") or html_to_text(job.get("descriptionHtml")),
        ),
        published_at=parse_iso(job.get("publishedAt")),
    )


def fetch(client: httpx.Client, token: str, company: str) -> list[Posting]:
    response = client.get(URL.format(token=token), params={"includeCompensation": "true"})
    response.raise_for_status()
    jobs = response.json().get("jobs", [])
    return [parse(job, token, company) for job in jobs if job.get("isListed", True)]
