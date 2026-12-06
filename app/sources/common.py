"""Helpers shared by every source: HTTP client, HTML to text, building a Posting."""

import hashlib
import html
import re
import uuid
from datetime import UTC, datetime
from html.parser import HTMLParser

import httpx

from app.models import Posting, Source

USER_AGENT = "jobcopilot/0.1"
TIMEOUT = httpx.Timeout(30.0)

# Fixed namespace: the same (source, source_id) always gives the same id.
_POSTING_NS = uuid.UUID("6f1d3c52-8a0e-4b8e-9b1f-2c7d5e4a9f10")


def make_client() -> httpx.Client:
    """Shared HTTP client: timeout, User-Agent, connection retries."""
    return httpx.Client(
        timeout=TIMEOUT,
        headers={"User-Agent": USER_AGENT},
        transport=httpx.HTTPTransport(retries=3),
        follow_redirects=True,
    )


class _TextExtractor(HTMLParser):
    BLOCK = frozenset({"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "tr"})

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(raw: str | None) -> str:
    """Convert HTML (possibly escaped, as Greenhouse sends it) to readable text."""
    if not raw:
        return ""
    parser = _TextExtractor()
    parser.feed(html.unescape(raw) if "&lt;" in raw else raw)
    text = "".join(parser.parts).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def join_sections(*sections: str | None) -> str:
    return "\n\n".join(s.strip() for s in sections if s and s.strip())


def make_posting(
    *,
    source: Source,
    source_id: str,
    title: str,
    company: str,
    description: str,
    url: str | None = None,
    location: str = "",
    remote: bool | None = None,
    published_at: datetime | None = None,
    fetched_at: datetime | None = None,
) -> Posting:
    """Build a Posting with a stable id and a fingerprint of its content."""
    content = "\n".join([title, company, location, description])
    return Posting(
        id=str(uuid.uuid5(_POSTING_NS, f"{source}:{source_id}")),
        source=source,
        source_id=source_id,
        url=url or None,
        title=title.strip(),
        company=company.strip(),
        location=location.strip(),
        remote=remote,
        description=description,
        published_at=published_at,
        fetched_at=fetched_at or datetime.now(UTC),
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
    )


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
