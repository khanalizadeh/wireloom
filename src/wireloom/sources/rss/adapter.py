"""RSS and Atom adapter with feed-scoped item identifiers."""

import asyncio
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from xml.sax import SAXParseException

import feedparser
import httpx
from pydantic import AnyHttpUrl, field_validator

from ...interfaces import FetchContext, FetchResult, PermanentAdapterError
from ...models import NewsItem
from ...registry import AdapterOptions
from ..http import Document, download, open_client
from ..normalize import plain_text, web_url

_LOG = logging.getLogger(__name__)
_FEED_TYPES = "application/atom+xml, application/rss+xml, application/xml, text/xml, */*;q=0.1"


class RssOptions(AdapterOptions):
    url: AnyHttpUrl

    @field_validator("url")
    @classmethod
    def public_url(cls, value: AnyHttpUrl) -> AnyHttpUrl:
        if value.username is not None or value.password is not None:
            raise ValueError("Feed URLs must not include credentials")
        return value


def _publication_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
    if parsed.utcoffset() is None:
        return None
    try:
        return parsed.astimezone(timezone.utc)
    except OverflowError:
        return None


def _entry_text(entry: dict, field: str) -> str | None:
    detail = entry.get(f"{field}_detail", {})
    return plain_text(entry.get(field), html=detail.get("type") in {"text/html", "application/xhtml+xml"})


def _article_body(entry: dict) -> tuple[str | None, str | None]:
    for content in entry.get("content", ()):
        media_type = content.get("type")
        if content.get("src") or media_type not in {"text/plain", "text/html", "application/xhtml+xml"}:
            continue
        value = content.get("value")
        if not isinstance(value, str) or not value.strip():
            continue
        is_html = media_type != "text/plain"
        text = plain_text(value, html=is_html, preserve_lines=True)
        if is_html or text:
            return text, value if is_html else None
    return None, None


def _parse_feed(document: Document, source_id: str, provider: str, retrieved_at: datetime) -> FetchResult:
    # Bytes keep feedparser on the already-downloaded document. The response URL
    # lets it resolve relative item links after redirects and xml:base processing.
    headers = {"content-location": document.url}
    if document.content_type:
        headers["content-type"] = document.content_type
    try:
        feed = feedparser.parse(document.body, response_headers=headers)
    except (ValueError, RecursionError):
        raise PermanentAdapterError("RSS response could not be parsed") from None

    if not feed.version.startswith(("rss", "atom")):
        raise PermanentAdapterError("RSS response is not a recognizable RSS or Atom feed")

    items = []
    for entry in feed.entries:
        title = _entry_text(entry, "title")
        url = web_url(entry.get("link"))
        if title is None or url is None:
            continue
        provider_id = entry.get("id")
        article_text, article_html = _article_body(entry)
        items.append(NewsItem(
            source_id=source_id,
            provider=provider,
            provider_item_id=(provider_id.strip() or None) if isinstance(provider_id, str) else None,
            title=title,
            url=url,
            item_type="entry",
            published_at=_publication_time(entry.get("published")),
            retrieved_at=retrieved_at,
            summary=_entry_text(entry, "summary"),
            article_text=article_text,
            article_html=article_html,
        ))

    if feed.bozo:
        if not items and isinstance(feed.bozo_exception, SAXParseException):
            raise PermanentAdapterError("RSS response contains malformed XML and no usable entries")
        _LOG.warning("RSS parser reported a feed issue for source %s; using entries it could read", source_id)
    return FetchResult(items=tuple(items))


class RssSource:
    def __init__(self, options: RssOptions, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.url = str(options.url)
        self.transport = transport

    async def fetch(self, context: FetchContext, /) -> FetchResult:
        async with open_client(self.transport) as client:
            document = await download(client, self.url, label="RSS feed", accept=_FEED_TYPES)
            retrieved_at = datetime.now(timezone.utc)
        return await asyncio.to_thread(_parse_feed, document, context.source_id, f"rss:{self.url}", retrieved_at)
