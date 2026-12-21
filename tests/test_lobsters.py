import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from wireloom.interfaces import FetchContext, PermanentAdapterError, RetryableAdapterError
from wireloom.sources.lobsters import LobstersOptions, LobstersSource


def test_normalizes_stories_in_listing_order(now):
    article = {
        "short_id": "abc123",
        "title": "Using <vector> & C++",
        "url": "https://example.test/vector",
        "comments_url": "https://lobste.rs/s/abc123/using_vector",
        "created_at": "2025-03-01T10:00:00-06:00",
        "score": 12,
        "comment_count": 0,
        "tags": ["c++", "programming"],
        "description": "<p>Example &amp; discussion</p>",
    }

    def handle(request):
        assert str(request.url) == "https://lobste.rs/newest.json"
        assert request.headers["accept"] == "application/json"
        return httpx.Response(200, json=[
            None, article, article,
            {"short_id": "def456", "title": "Ask Lobsters", "url": "", "score": True},
            {"short_id": "ghi789", "title": "Beyond limit"},
        ])

    source = LobstersSource(LobstersOptions(listing="newest", limit=2), transport=httpx.MockTransport(handle))
    first, second = asyncio.run(source.fetch(FetchContext(source_id="lobsters_new", now=now))).items

    assert (first.source_id, first.provider, first.provider_item_id) == ("lobsters_new", "lobsters", "abc123")
    assert first.title == article["title"]
    assert first.url == article["url"]
    assert first.summary == "Example & discussion"
    assert first.published_at == datetime(2025, 3, 1, 16, tzinfo=timezone.utc)
    assert first.metrics == {"score": 12, "comment_count": 0}
    assert first.metadata == {"discussion_url": article["comments_url"], "tags": ("c++", "programming")}
    assert second.url == "https://lobste.rs/s/def456"
    assert second.metrics == {}


def test_rejects_malformed_listing(now):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"stories": []}))
    source = LobstersSource(LobstersOptions(), transport=transport)
    with pytest.raises(PermanentAdapterError, match="array of stories"):
        asyncio.run(source.fetch(FetchContext(source_id="lobsters", now=now)))


def test_preserves_rate_limit_wait(now):
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "30"}))
    source = LobstersSource(LobstersOptions(), transport=transport)
    with pytest.raises(RetryableAdapterError, match="HTTP 429") as error:
        asyncio.run(source.fetch(FetchContext(source_id="lobsters", now=now)))
    assert error.value.retry_after_seconds == 30
