"""Job posting sources. Each module exposes fetch(client, ...) -> list[Posting]."""

from collections.abc import Callable

import httpx

from app.models import Posting
from app.sources import ashby, greenhouse, lever

BoardFetcher = Callable[[httpx.Client, str, str], list[Posting]]

# Sources read company by company, from config/companies.yaml (the `ats` field).
ATS_FETCHERS: dict[str, BoardFetcher] = {
    "greenhouse": greenhouse.fetch,
    "lever": lever.fetch,
    "ashby": ashby.fetch,
}
