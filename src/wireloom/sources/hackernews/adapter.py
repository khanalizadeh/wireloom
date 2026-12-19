"""Source adapter for the documented Hacker News Firebase v0 API."""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Literal

import httpx
from pydantic import Field, ValidationInfo, field_validator

from ...interfaces import AdapterError, FetchContext, FetchResult, PermanentAdapterError
from ...models import NewsItem
from ...registry import AdapterOptions
from ..http import RequestPaused, download, open_client
from ..normalize import plain_text, web_url
from .tracking import TrackingOptions, TrackingState

_API = "https://hacker-news.firebaseio.com/v0"
_ITEM_CONCURRENCY = 4
_LOG = logging.getLogger(__name__)


class HackerNewsOptions(AdapterOptions):
    listing: Literal["top", "new", "best", "ask", "show", "job"] = "top"
    limit: int = Field(default=30, ge=1, le=500)
    tracking: TrackingOptions | None = None

    @field_validator("tracking")
    @classmethod
    def track_new_stories(cls, value: TrackingOptions | None, info: ValidationInfo) -> TrackingOptions | None:
        if value is not None and info.data.get("listing") != "new":
            raise ValueError("Tracking requires the new story listing")
        return value


def _publication_time(value: object) -> datetime | None:
    if type(value) is int:
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            pass
    return None


async def _get_json(client: httpx.AsyncClient, path: str, label: str) -> object:
    document = await download(client, f"{_API}/{path}.json", label=label, accept="application/json")
    try:
        return json.loads(document.body)
    except (ValueError, RecursionError):
        raise PermanentAdapterError(f"{label} returned invalid JSON") from None


async def _get_item(client: httpx.AsyncClient, item_id: int, source_id: str) -> NewsItem | None:
    item = await _get_json(client, f"item/{item_id}", f"Hacker News item {item_id}")
    if not isinstance(item, dict) or item.get("deleted") or item.get("dead"):
        return None
    if type(item.get("id")) is not int or item["id"] != item_id:
        return None
    item_type = item.get("type")
    title = plain_text(item.get("title"), html=True)
    if item_type not in ("story", "poll", "job") or title is None:
        return None
    discussion_url = f"https://news.ycombinator.com/item?id={item_id}"
    metrics = {
        normalized: item[field]
        for field, normalized in (("score", "score"), ("descendants", "comment_count"))
        if type(item.get(field)) is int
    }
    return NewsItem(
        source_id=source_id,
        provider="hackernews",
        provider_item_id=str(item_id),
        title=title,
        url=web_url(item.get("url")) or discussion_url,
        item_type=item_type,
        published_at=_publication_time(item.get("time")),
        retrieved_at=datetime.now(timezone.utc),
        summary=plain_text(item.get("text"), html=True),
        metrics=metrics,
        metadata={"discussion_url": discussion_url},
    )


async def _fetch_items(
    client: httpx.AsyncClient, ids: list[int], source_id: str,
) -> tuple[dict[int, NewsItem | None], float | None]:
    observations: dict[int, NewsItem | None] = {}
    paused = None
    for start in range(0, len(ids), _ITEM_CONCURRENCY):
        group = ids[start:start + _ITEM_CONCURRENCY]
        results = await asyncio.gather(
            *(_get_item(client, item_id, source_id) for item_id in group), return_exceptions=True,
        )
        for item_id, result in zip(group, results, strict=True):
            if isinstance(result, RequestPaused):
                _LOG.warning("%s", result)
                if paused is None or (result.retry_after_seconds or 0) > (paused.retry_after_seconds or 0):
                    paused = result
            elif isinstance(result, AdapterError):
                _LOG.warning("%s", result)
                observations[item_id] = None
            elif isinstance(result, BaseException):
                raise result
            else:
                observations[item_id] = result
        if paused is not None:
            if not any(item is not None for item in observations.values()):
                raise paused
            break
    return observations, paused.retry_after_seconds if paused else None


class HackerNewsSource:
    def __init__(
        self, options: HackerNewsOptions, *, transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.listing = options.listing
        listing_cap = 200 if self.listing in {"ask", "show", "job"} else 500
        self.limit = min(options.limit, listing_cap)
        self.tracking = options.tracking
        self.transport = transport

    async def fetch(self, context: FetchContext, /) -> FetchResult:
        async with open_client(self.transport) as client:
            if self.tracking is not None and not context.state:
                boundary = await _get_json(client, "maxitem", "Hacker News tracking start")
                if type(boundary) is not int or boundary <= 0:
                    raise PermanentAdapterError("Hacker News tracking start did not return a valid item ID")
                state = TrackingState(after_id=boundary).model_dump(mode="json")
                return FetchResult(items=(), state=state)

            listing = await _get_json(client, f"{self.listing}stories", "Hacker News listing")
            if not isinstance(listing, list):
                raise PermanentAdapterError("Hacker News listing did not return an array of item IDs")
            ids = list(dict.fromkeys(item_id for item_id in listing if type(item_id) is int and item_id > 0))
            if self.tracking is None:
                observations, delay = await _fetch_items(client, ids[:self.limit], context.source_id)
                items = tuple(item for item in observations.values() if item is not None)
                return FetchResult(items=items, retry_after_seconds=delay)

            now = int(context.now.timestamp())
            tracking = TrackingState.model_validate(context.state)
            candidates = tracking.candidates(ids, now, self.tracking, self.limit)
            observations, delay = await _fetch_items(client, candidates, context.source_id)
            items = tracking.record(observations, now, self.tracking)
            return FetchResult(items=items, state=tracking.model_dump(mode="json"), retry_after_seconds=delay)
