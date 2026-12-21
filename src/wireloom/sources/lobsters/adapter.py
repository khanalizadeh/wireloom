"""Read stories from the public Lobsters JSON listings."""

import json
import re
from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import Field

from ...interfaces import FetchContext, FetchResult, PermanentAdapterError
from ...models import NewsItem
from ...registry import AdapterOptions
from ..http import download, open_client
from ..normalize import plain_text, web_url

_BASE_URL = "https://lobste.rs"
_PAGE_SIZE = 25
_STORY_ID = re.compile(r"[a-z0-9]+")


class LobstersOptions(AdapterOptions):
    listing: Literal["hottest", "newest", "active"] = "hottest"
    limit: int = Field(default=_PAGE_SIZE, ge=1, le=_PAGE_SIZE)


def _publication_time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


def _normalize_story(story: object, source_id: str, retrieved_at: datetime) -> NewsItem | None:
    if not isinstance(story, dict):
        return None
    story_id = story.get("short_id")
    title = plain_text(story.get("title"))
    if not isinstance(story_id, str) or not _STORY_ID.fullmatch(story_id) or title is None:
        return None

    discussion_url = web_url(story.get("comments_url")) or f"{_BASE_URL}/s/{story_id}"
    tags = story.get("tags")
    metrics = {}
    if type(story.get("score")) is int:
        metrics["score"] = story["score"]
    if type(story.get("comment_count")) is int and story["comment_count"] >= 0:
        metrics["comment_count"] = story["comment_count"]

    return NewsItem(
        source_id=source_id,
        provider="lobsters",
        provider_item_id=story_id,
        title=title,
        url=web_url(story.get("url")) or discussion_url,
        item_type="story",
        published_at=_publication_time(story.get("created_at")),
        retrieved_at=retrieved_at,
        summary=plain_text(story.get("description"), html=True),
        metrics=metrics,
        metadata={
            "discussion_url": discussion_url,
            "tags": [tag for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else [],
        },
    )


class LobstersSource:
    def __init__(
        self, options: LobstersOptions, *, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.options = options
        self.transport = transport

    async def fetch(self, context: FetchContext, /) -> FetchResult:
        listing = self.options.listing
        label = f"Lobsters {listing} listing"
        async with open_client(self.transport) as client:
            document = await download(
                client, f"{_BASE_URL}/{listing}.json", label=label, accept="application/json",
            )
            retrieved_at = datetime.now(timezone.utc)

        try:
            stories = json.loads(document.body)
        except (ValueError, RecursionError):
            raise PermanentAdapterError(f"{label} returned invalid JSON") from None
        if not isinstance(stories, list):
            raise PermanentAdapterError(f"{label} did not contain an array of stories")

        items = []
        seen_ids = set()
        for story in stories:
            item = _normalize_story(story, context.source_id, retrieved_at)
            if item is None or item.provider_item_id in seen_ids:
                continue
            items.append(item)
            seen_ids.add(item.provider_item_id)
            if len(items) == self.options.limit:
                break
        return FetchResult(items=tuple(items))
