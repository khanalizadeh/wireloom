import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError

from wireloom.interfaces import FetchContext, PermanentAdapterError, RetryableAdapterError
from wireloom.sources.hackernews import HackerNewsOptions, HackerNewsSource


def test_listing_order_limit_and_normalization_with_bad_items(now):
    responses = {
        1: httpx.Response(200, json={
            "id": 1, "type": "story", "title": "Hacker News &amp; Python", "score": 120,
            "descendants": 0, "time": 1175714200, "url": "https://example.test/hn?a=1",
        }),
        2: httpx.Response(200, json={"id": 2, "deleted": True}),
        3: httpx.Response(200, content=b"null"),
        4: httpx.Response(200, content=b"broken JSON"),
        5: httpx.Response(404),
        6: httpx.Response(200, json={"id": 6, "type": "story", "title": ["not a title"]}),
        7: httpx.Response(200, json={
            "id": 7, "type": "story", "title": "Ask HN", "text": "<p>No outbound link</p>",
            "time": 10**30, "score": True, "descendants": "5",
        }),
        8: httpx.Response(200, json={"id": 8, "type": "story", "title": "dead", "dead": True}),
    }
    requested = []

    def handle(request):
        assert request.url.host == "hacker-news.firebaseio.com"
        assert request.headers["user-agent"] == "Wireloom"
        if request.url.path == "/v0/newstories.json":
            return httpx.Response(200, json=[1, 2, 1, None, True, 3, 4, 5, 6, 7, 8, 9])
        item_id = int(request.url.path.removeprefix("/v0/item/").removesuffix(".json"))
        requested.append(item_id)
        return responses[item_id]

    source = HackerNewsSource(HackerNewsOptions(listing="new", limit=8), transport=httpx.MockTransport(handle))
    first, second = asyncio.run(source.fetch(FetchContext(source_id="hn_new", now=now))).items

    assert sorted(requested) == list(range(1, 9))
    assert (first.source_id, first.provider, first.provider_item_id) == ("hn_new", "hackernews", "1")
    assert first.title == "Hacker News & Python"
    assert first.url == "https://example.test/hn?a=1"
    assert first.metrics == {"score": 120, "comment_count": 0}
    assert first.published_at == datetime.fromtimestamp(1175714200, timezone.utc)
    assert first.retrieved_at.tzinfo is timezone.utc
    assert second.provider_item_id == "7"
    assert second.url == "https://news.ycombinator.com/item?id=7"
    assert second.summary == "No outbound link"
    assert second.published_at is None
    assert second.metrics == {}


@pytest.mark.parametrize("listing", ["top", "new", "best", "ask", "show", "job"])
def test_listings_use_the_documented_endpoint(listing, now):
    def handle(request):
        assert request.url.path == f"/v0/{listing}stories.json"
        return httpx.Response(200, json=[])

    source = HackerNewsSource(HackerNewsOptions(listing=listing), transport=httpx.MockTransport(handle))
    assert asyncio.run(source.fetch(FetchContext(source_id="hn", now=now))).items == ()


def test_invalid_listing_yields_a_source_error(now):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"unexpected": []}))
    source = HackerNewsSource(HackerNewsOptions(), transport=transport)
    with pytest.raises(PermanentAdapterError, match="array of item IDs"):
        asyncio.run(source.fetch(FetchContext(source_id="hn", now=now)))


def test_hackernews_stops_starting_requests_after_throttling(now):
    requested = []

    def handle(request):
        if request.url.path.endswith("topstories.json"):
            return httpx.Response(200, json=list(range(1, 10)))
        requested.append(request.url.path)
        return httpx.Response(429, headers={"Retry-After": "30"})

    source = HackerNewsSource(HackerNewsOptions(), transport=httpx.MockTransport(handle))
    with pytest.raises(RetryableAdapterError, match="HTTP 429") as error:
        asyncio.run(source.fetch(FetchContext(source_id="hn", now=now)))

    assert error.value.retry_after_seconds == 30
    assert sorted(requested) == [f"/v0/item/{n}.json" for n in range(1, 5)]


def test_hackernews_partial_batch_keeps_the_longest_throttle_hint(now):
    def handle(request):
        path = request.url.path
        if path.endswith("topstories.json"):
            return httpx.Response(200, json=[1, 2, 3, 4, 5])
        if path.endswith("/1.json"):
            return httpx.Response(200, json={"id": 1, "title": "Available", "type": "story"})
        assert not path.endswith("/5.json")
        return httpx.Response(429, headers={"Retry-After": "70"} if path.endswith("/3.json") else {})

    source = HackerNewsSource(HackerNewsOptions(), transport=httpx.MockTransport(handle))
    result = asyncio.run(source.fetch(FetchContext(source_id="hn", now=now)))
    assert [item.provider_item_id for item in result.items] == ["1"]
    assert result.retry_after_seconds == 70


@pytest.mark.parametrize("options", [
    {"listing": "top", "tracking": {}},
    {"listing": "new", "tracking": {"window_hours": 0}},
    {"listing": "new", "tracking": {"recheck_interval_seconds": 0}},
    {"listing": "new", "tracking": {"recheck_limit": 0}},
])
def test_tracking_options_are_validated(options):
    with pytest.raises(ValidationError, match="tracking"):
        HackerNewsOptions.model_validate(options)


def test_tracking_keeps_discoveries_beyond_the_fetch_limit_and_expires_them(now):
    listing = [103, 102, 101, 100]
    looked_up = []

    def handle(request):
        path = request.url.path
        if path.endswith("maxitem.json"):
            return httpx.Response(200, json=100)
        if path.endswith("newstories.json"):
            return httpx.Response(200, json=listing)
        item_id = int(path.rsplit("/", 1)[-1].removesuffix(".json"))
        looked_up.append(item_id)
        return httpx.Response(200, json={
            "id": item_id, "type": "story", "title": f"Story {item_id}",
            "time": int(now.timestamp()) + 1, "score": 16,
        })

    adapter = HackerNewsSource(HackerNewsOptions(
        listing="new", limit=1, tracking={"window_hours": 1, "recheck_interval_seconds": 60, "recheck_limit": 1},
    ), transport=httpx.MockTransport(handle))

    def poll(seconds, prior=None):
        return asyncio.run(adapter.fetch(FetchContext(
            source_id="hn", now=now + timedelta(seconds=seconds), state=prior.state if prior else {},
        )))

    bootstrap = poll(0)
    assert bootstrap.items == ()
    first = poll(10, bootstrap)
    assert [item.provider_item_id for item in first.items] == ["101"]
    listing[:] = [100]
    second = poll(30, first)
    assert [item.provider_item_id for item in second.items] == ["102"]
    third = poll(50, second)
    assert [item.provider_item_id for item in third.items] == ["103"]
    early = poll(60, third)
    assert early.items == ()
    delayed = poll(70, early)
    assert [item.provider_item_id for item in delayed.items] == ["101"]
    expired = poll(3601, delayed)
    assert expired.items == ()
    assert expired.state == {"after_id": 100, "watch": {}}
    assert looked_up == [101, 102, 103, 101]
