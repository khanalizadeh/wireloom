import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from datetime import timedelta

import httpx
import pytest
import yaml

from wireloom.config import ConfigError, default_registry, parse_config
from wireloom.engine import run_once
from wireloom.interfaces import DeliveryReceipt, FetchResult, RetryableAdapterError
from wireloom.models import NewsItem
from wireloom.publishers.telegram import publisher as telegram
from wireloom.registry import AdapterOptions, Registry
from wireloom.service import serve
from wireloom.sources.hackernews import adapter as hackernews
from wireloom.sources.http import open_client


class Clock:
    def __init__(self, base):
        self.base = base
        self.seconds = 0
        self.waiters = {}

    def now(self):
        return self.base + timedelta(seconds=self.seconds)

    async def sleep(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.waiters[future] = self.seconds + seconds
        try:
            await future
        finally:
            self.waiters.pop(future)

    def advance(self, seconds):
        self.seconds += seconds
        for future, deadline in self.waiters.items():
            if not future.done() and deadline <= self.seconds:
                future.set_result(None)


async def _until(predicate):
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0)
    pytest.fail("Expected service state was not reached")


def _read(path, sql):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql).fetchall()


def _item(context, key, score=1):
    return NewsItem(
        provider="fixture", provider_item_id=key, source_id=context.source_id, title=key,
        url=f"https://example.test/{key}", item_type="story", retrieved_at=context.now,
        metrics={"score": score},
    )


def _setup(path, intervals, feeds, fetch, publish, *, engine=None):
    class FixtureSource:
        async def fetch(self, context):
            return await fetch(context)

    class FixturePublisher:
        async def publish(self, item, context):
            return await publish(item, context)

    document = {
        "version": 1,
        "storage": {"path": str(path)},
        "engine": engine or {},
        "sources": {source: {"type": "fixture", "interval_seconds": interval}
                    for source, interval in intervals.items()},
        "publishers": {dest: {"type": "fixture"} for feed in feeds.values() for dest in feed["publishers"]},
        "feeds": feeds,
    }
    registry = default_registry()
    registry.sources.register("fixture", AdapterOptions, lambda _: FixtureSource())
    registry.publishers.register("fixture", AdapterOptions, lambda _: FixturePublisher())
    return document, registry


def _feed(source, destination, *, threshold=None):
    reference = {"source": source}
    if threshold is not None:
        reference["processors"] = [{"type": "min_score", "options": {"threshold": threshold}}]
    return {"sources": [reference], "publishers": [destination]}


def test_independent_schedules_share_a_single_nonoverlapping_poll(tmp_path, now):
    async def scenario():
        clock = Clock(now)
        stop, release = asyncio.Event(), asyncio.Event()
        fetches = []
        published = []

        async def fetch(context):
            fetches.append((context.source_id, clock.seconds, dict(context.state)))
            if context.source_id == "shared":
                await release.wait()
                return FetchResult(items=(_item(context, "low", 10), _item(context, "high", 30)), state={"seen": True})
            return FetchResult(items=(_item(context, "independent"),))

        async def publish(item, context):
            published.append((context.publisher_id, item.provider_item_id))
            return DeliveryReceipt()

        path = tmp_path / "schedules.sqlite3"
        document, registry = _setup(path, {"shared": 5, "other": 2}, {
            "open": _feed("shared", "open", threshold=10),
            "strict": _feed("shared", "strict", threshold=20),
            "other": _feed("other", "other"),
        }, fetch, publish, engine={"max_concurrent_sources": 2})
        config = parse_config(yaml.safe_dump(document, sort_keys=False), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: len(fetches) == 2 and 2 in clock.waiters.values())
            clock.advance(2)
            await _until(lambda: len(fetches) == 3 and 4 in clock.waiters.values())
            clock.advance(10)
            await _until(lambda: len(fetches) == 4 and 14 in clock.waiters.values())
            assert fetches == [("shared", 0, {}), ("other", 0, {}), ("other", 2, {}), ("other", 12, {})]

            release.set()
            await _until(lambda: len(published) == 4 and 17 in clock.waiters.values())
            assert set(published) == {("other", "independent"), ("open", "low"), ("open", "high"), ("strict", "high")}
            clock.advance(5)
            await _until(lambda: ("shared", 17, {"seen": True}) in fetches)
        finally:
            release.set()
            stop.set()
            await task

    asyncio.run(scenario())


def test_failures_are_isolated_and_provider_waits_outlast_the_retry_cap(tmp_path, now, caplog):
    class BadProcessor:
        def process(self, items, context):
            raise ValueError("private-payload")

    async def scenario():
        clock = Clock(now)
        stop = asyncio.Event()
        source_attempts = []
        bad_attempts = []
        good_attempts = []

        async def fetch(context):
            if context.source_id == "unavailable":
                source_attempts.append(clock.seconds)
                raise RetryableAdapterError("private-payload", retry_after_seconds=9)
            return FetchResult(items=(_item(context, "one"), _item(context, "two")))

        async def publish(item, context):
            if context.publisher_id == "broken":
                bad_attempts.append((clock.seconds, item.title))
                raise RetryableAdapterError("private-payload", retry_after_seconds=7)
            good_attempts.append(item.title)
            return DeliveryReceipt()

        path = tmp_path / "isolation.sqlite3"
        document, registry = _setup(path, {"unavailable": 3, "healthy": 100}, {
            "unavailable": _feed("unavailable", "working"),
            "bad_sink": _feed("healthy", "broken"),
            "bad_feed": _feed("healthy", "working") | {"processors": [{"type": "broken"}]},
            "good_feed": {"sources": [{"source": "unavailable"}, {"source": "healthy"}],
                          "publishers": ["working"]},
        }, fetch, publish, engine={"max_concurrent_sources": 1, "retry": {
            "max_attempts": 2, "initial_delay_seconds": 1, "max_delay_seconds": 2,
        }})
        registry.processors.register("broken", AdapterOptions, lambda _: BadProcessor())
        config = parse_config(yaml.safe_dump(document, sort_keys=False), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: good_attempts == ["one", "two"] and {7, 9} <= set(clock.waiters.values()))
            assert source_attempts == [0] and bad_attempts == [(0, "one")]
            clock.advance(7)
            await _until(lambda: bad_attempts == [(0, "one"), (7, "one")] and 14 in clock.waiters.values())
            clock.advance(2)
            await _until(lambda: source_attempts == [0, 9] and 18 in clock.waiters.values())
            clock.advance(5)
            await _until(lambda: bad_attempts[-1] == (14, "two"))
            assert source_attempts == [0, 9]
        finally:
            stop.set()
            await task

    with caplog.at_level(logging.INFO, logger="wireloom.service"):
        asyncio.run(scenario())
    events = [json.loads(record.getMessage()) for record in caplog.records if record.name == "wireloom.service"]
    assert any(event.get("feed_id") == "bad_feed" and event["event"] == "feed_processing_failed" for event in events)
    assert any(event.get("destination_id") == "broken" and event.get("attempt") == 2
               and event.get("will_retry") is False for event in events)
    assert "private-payload" not in caplog.text


@pytest.mark.parametrize(("description", "reason"), [
    ("Bad Request: chat not found", "chat_not_found"),
    ("Unexpected response echoed 123:fixture-secret", "request_rejected"),
])
def test_telegram_delivery_logs_a_reason_and_hint_without_provider_text(
    tmp_path, now, monkeypatch, caplog, description, reason,
):
    async def scenario():
        path = tmp_path / "telegram-errors.sqlite3"
        stop = asyncio.Event()
        clock = Clock(now)

        async def fetch(context):
            return FetchResult(items=(_item(context, "one"),))

        async def publish(item, context):
            pytest.fail("The fixture publisher should not be used")

        monkeypatch.setenv("WIRELOOM_TELEGRAM_TOKEN", "123:fixture-secret")
        transport = httpx.MockTransport(lambda _: httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": description},
        ))
        monkeypatch.setattr(telegram, "open_client", lambda _, **kw: open_client(transport, **kw))
        document, registry = _setup(
            path, {"source": 30}, {"news": _feed("source", "telegram")}, fetch, publish,
        )
        document["publishers"]["telegram"] = {
            "type": "telegram", "options": {"token_env": "WIRELOOM_TELEGRAM_TOKEN", "chat_id": "@preview"},
        }
        config = parse_config(yaml.safe_dump(document), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(path.is_file)
            await _until(lambda: _read(path, "SELECT status FROM delivery_attempts") == [("failed",)])
        finally:
            stop.set()
            await task

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    events = [json.loads(record.getMessage()) for record in caplog.records if record.name == "wireloom.service"]
    failure, = [event for event in events if event["event"] == "delivery_failed"]
    assert failure["reason"] == reason
    assert failure["destination_id"] == "telegram"
    assert failure["hint"]
    assert failure["will_retry"] is False
    assert description not in caplog.text
    assert "123:fixture-secret" not in caplog.text


def test_source_slots_are_released_during_bounded_jittered_backoff(tmp_path, now, monkeypatch):
    jitter_ranges = []

    def upper_jitter_bound(low, high):
        jitter_ranges.append((low, high))
        return high

    monkeypatch.setattr("wireloom.service.uniform", upper_jitter_bound)

    async def scenario():
        clock = Clock(now)
        stop, release = asyncio.Event(), asyncio.Event()
        fetches = []

        async def fetch(context):
            fetches.append((context.source_id, clock.seconds))
            if context.source_id == "first":
                await release.wait()
                raise RetryableAdapterError("temporary error")
            return FetchResult(items=())

        async def publish(item, context):
            pytest.fail("No item is eligible for publication")

        document, registry = _setup(tmp_path / "backoff.sqlite3", {"first": 20, "second": 40}, {
            "first": _feed("first", "destination"), "second": _feed("second", "destination"),
        }, fetch, publish, engine={"max_concurrent_sources": 1, "retry": {
            "max_attempts": 3, "initial_delay_seconds": 2, "max_delay_seconds": 3,
        }})
        config = parse_config(yaml.safe_dump(document, sort_keys=False), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: fetches == [("first", 0)])
            await asyncio.sleep(0)
            assert fetches == [("first", 0)]
            release.set()
            await _until(lambda: ("second", 0) in fetches and 2 in clock.waiters.values())
            clock.advance(2)
            await _until(lambda: ("first", 2) in fetches and 5 in clock.waiters.values())
            clock.advance(3)
            await _until(lambda: ("first", 5) in fetches and 25 in clock.waiters.values())
            assert fetches == [("first", 0), ("second", 0), ("first", 2), ("first", 5)]
            assert jitter_ranges == [(1, 2), (1.5, 3)]
        finally:
            release.set()
            stop.set()
            await task

    asyncio.run(scenario())


def test_shutdown_drains_active_send_and_restart_resumes_queue_without_duplicates(tmp_path, now):
    path = tmp_path / "restart.sqlite3"
    attempts = []

    async def scenario():
        clock = Clock(now)
        stop, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        polls = []

        async def fetch(context):
            polls.append(clock.seconds)
            return FetchResult(items=(_item(context, "one"), _item(context, "two")))

        async def publish(item, context):
            attempts.append(item.title)
            entered.set()
            await release.wait()
            return DeliveryReceipt(remote_id=item.title)

        document, registry = _setup(path, {"source": 3}, {"feed": _feed("source", "destination")}, fetch, publish)
        config = parse_config(yaml.safe_dump(document), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: entered.is_set() and 3 in clock.waiters.values())
            first_job = _read(path, """SELECT id, item_id, destination_id, feed_id, payload_json, queued_at
                                       FROM pending_deliveries ORDER BY id LIMIT 1""")[0]
            clock.advance(3)
            await _until(lambda: polls == [0, 3])
            assert attempts == ["one"]
            stop.set()
            await _until(lambda: not clock.waiters)
            assert not task.done()
            assert _read(path, "SELECT status FROM delivery_attempts") == [("started",)]
        finally:
            stop.set()
            release.set()
            await task
        assert _read(path, "SELECT status, remote_id FROM delivery_attempts") == [("succeeded", "one")]

        # Simulate the crash window after success was recorded but before the
        # completed job was removed. Its receipt must prevent a second send.
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute("INSERT INTO pending_deliveries VALUES (?, ?, ?, ?, ?, ?)", first_job)

        async def no_new_items(context):
            return FetchResult(items=())

        document, registry = _setup(path, {"source": 3}, {"feed": _feed("source", "destination")}, no_new_items, publish)
        config = parse_config(yaml.safe_dump(document), registry=registry)
        stop = asyncio.Event()
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: attempts == ["one", "two"])
        finally:
            stop.set()
            await task
        assert _read(path, "SELECT status, remote_id FROM delivery_attempts ORDER BY id") == [
            ("succeeded", "one"), ("succeeded", "two"),
        ]
        assert _read(path, "SELECT COUNT(*) FROM pending_deliveries") == [(0,)]

    asyncio.run(scenario())


def test_service_timeouts_are_bounded_and_delivery_timeout_is_recorded(tmp_path, now, caplog):
    async def scenario():
        path = tmp_path / "timeouts.sqlite3"
        stop, never = asyncio.Event(), asyncio.Event()
        clock = Clock(now)

        async def fetch(context):
            if context.source_id == "timed_out":
                await never.wait()
            return FetchResult(items=(_item(context, "one"),))

        async def publish(item, context):
            await never.wait()

        document, registry = _setup(path, {"timed_out": 30, "healthy": 30}, {
            "unavailable": _feed("timed_out", "destination"),
            "available": _feed("healthy", "destination"),
        }, fetch, publish, engine={"request_timeout_seconds": 0.000001, "retry": {"max_attempts": 1}})
        config = parse_config(yaml.safe_dump(document, sort_keys=False), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: list(clock.waiters.values()).count(30) == 2
                         and _read(path, "SELECT status FROM delivery_attempts") == [("failed",)])
        finally:
            stop.set()
            await task
        assert _read(path, "SELECT status, error_type FROM delivery_attempts") == [("failed", "TimeoutError")]

    asyncio.run(scenario())
    assert any('"event": "source_fetch_failed"' in record.message and '"error_type": "TimeoutError"' in record.message
               for record in caplog.records)


def test_successful_partial_poll_can_defer_the_next_poll(tmp_path, now):
    async def scenario():
        clock = Clock(now)
        stop = asyncio.Event()
        poll_times = []
        sent = []

        async def fetch(context):
            poll_times.append(clock.seconds)
            return FetchResult(items=(_item(context, "partial"),), retry_after_seconds=70)

        async def publish(item, context):
            sent.append(item.title)
            return DeliveryReceipt()

        document, registry = _setup(tmp_path / "partial.sqlite3", {"source": 3}, {
            "feed": _feed("source", "destination"),
        }, fetch, publish)
        config = parse_config(yaml.safe_dump(document), registry=registry)
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: sent == ["partial"] and 70 in clock.waiters.values())
            clock.advance(3)
            await asyncio.sleep(0)
            assert poll_times == [0]
            clock.advance(67)
            await _until(lambda: poll_times == [0, 70])
        finally:
            stop.set()
            await task

    asyncio.run(scenario())


def test_digest_window_survives_restart_and_retries_the_same_group(tmp_path, now):
    async def scenario():
        path = tmp_path / "digest.sqlite3"
        clock = Clock(now)
        polls = []
        digests = []
        individuals = []

        async def fetch(context):
            polls.append(clock.seconds)
            return FetchResult(items=(_item(context, f"story-{clock.seconds}"),))

        async def publish(item, context):
            individuals.append(item.title)
            return DeliveryReceipt()

        class Digest:
            async def publish_digest(self, entries):
                group = [item.title for item, _ in entries]
                digests.append((clock.seconds, group))
                if len(digests) == 1:
                    raise RetryableAdapterError("try again", retry_after_seconds=6)
                return DeliveryReceipt(remote_id=f"digest-{clock.seconds}")

        document, registry = _setup(
            path, {"source": 2}, {"news": {"sources": [{"source": "source"}], "publishers": ["digest", "live"]}},
            fetch, publish,
        )
        registry.publishers.register_digest("summary", AdapterOptions, lambda _: Digest(), max_items=3)
        document["publishers"]["digest"] = {
            "type": "summary", "delivery": {"mode": "digest", "interval_seconds": 10, "batch_size": 2},
        }
        config = parse_config(yaml.safe_dump(document), registry=registry)
        stop = asyncio.Event()
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: individuals == ["story-0"] and {2, 10} <= set(clock.waiters.values()))
            clock.advance(2)
            await _until(lambda: individuals == ["story-0", "story-2"])
        finally:
            stop.set()
            await task

        clock.advance(3)
        stop = asyncio.Event()
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: polls == [0, 2, 5] and 10 in clock.waiters.values())
            assert not digests
            clock.advance(5)
            await _until(lambda: len(digests) == 1 and 16 in clock.waiters.values() and "story-10" in individuals)
            assert digests == [(10, ["story-0", "story-2"])]
            assert _read(path, """SELECT status FROM delivery_attempts WHERE destination_id = 'digest'
                                  ORDER BY id""") == [("failed",), ("failed",)]
            clock.advance(6)
            await _until(lambda: len(digests) == 2 and 26 in clock.waiters.values())
            assert digests[1] == (16, ["story-0", "story-2"])
            clock.advance(10)
            await _until(lambda: len(digests) == 3)
            assert digests[2] == (26, ["story-5", "story-10"])
        finally:
            stop.set()
            await task
        assert _read(path, """SELECT status, remote_id FROM delivery_attempts WHERE destination_id = 'digest'
                              ORDER BY id""") == [
            ("failed", None), ("failed", None), ("succeeded", "digest-16"), ("succeeded", "digest-16"),
            ("succeeded", "digest-26"), ("succeeded", "digest-26"),
        ]

    asyncio.run(scenario())


def test_hackernews_tracks_score_after_listing_exit_and_service_restart(tmp_path, now, capsys, monkeypatch):
    async def scenario():
        path = tmp_path / "tracking.sqlite3"
        clock = Clock(now)
        requests = []
        listing = [101, 100]
        score = 19

        def handle(request):
            route = request.url.path
            requests.append(route)
            if route.endswith("maxitem.json"):
                return httpx.Response(200, json=100)
            if route.endswith("newstories.json"):
                return httpx.Response(200, json=listing)
            assert route == "/v0/item/101.json"
            return httpx.Response(200, json={
                "id": 101, "type": "story", "title": "Worth reading",
                "url": "https://example.test/101", "score": score, "time": int(now.timestamp()) + 1,
            })

        def mocked_client(transport):
            return open_client(httpx.MockTransport(handle))

        monkeypatch.setattr(hackernews, "open_client", mocked_client)
        document = {
            "version": 1,
            "storage": {"path": str(path)},
            "sources": {"hn": {
                "type": "hackernews", "interval_seconds": 30,
                "options": {"listing": "new", "limit": 1,
                            "tracking": {"window_hours": 24, "recheck_interval_seconds": 60}},
            }},
            "publishers": {"stdout": {"type": "console"}},
            "feeds": {"news": _feed("hn", "stdout", threshold=20)},
        }
        registry = default_registry()
        config = parse_config(yaml.safe_dump(document), registry=registry)
        # A one-shot run establishes the same durable boundary the service uses.
        assert await run_once(config, registry, now=clock.now()) == ()
        clock.advance(30)
        stop = asyncio.Event()
        task = asyncio.create_task(serve(config, registry, stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: 60 in clock.waiters.values())
            assert requests == ["/v0/maxitem.json", "/v0/newstories.json", "/v0/item/101.json"]
            assert capsys.readouterr().out == ""
        finally:
            stop.set()
            await task

        listing[:] = []
        score = 20
        clock.advance(60)
        before = path.read_bytes()
        preview = await run_once(config, registry, now=clock.now(), dry_run=True)
        assert [delivery.item.title for delivery in preview] == ["Worth reading"]
        assert path.read_bytes() == before
        assert capsys.readouterr().out == ""

        stop = asyncio.Event()
        task = asyncio.create_task(serve(config, default_registry(), stop, sleep=clock.sleep, now=clock.now))
        try:
            await _until(lambda: _read(path, "SELECT status FROM delivery_attempts") == [("succeeded",)])
            assert capsys.readouterr().out == "[stdout] news: Worth reading (https://example.test/101)\n"
            clock.advance(60)
            await _until(lambda: 180 in clock.waiters.values())
            assert capsys.readouterr().out == ""
        finally:
            stop.set()
            await task
        assert requests.count("/v0/maxitem.json") == 1
        assert _read(path, "SELECT status FROM delivery_attempts") == [("succeeded",)]

    asyncio.run(scenario())


@pytest.mark.parametrize("engine", [
    "  max_concurrent_sources: 0", "  request_timeout_seconds: .inf", "  retry: {max_attempts: 0}",
    "  retry: {initial_delay_seconds: 10, max_delay_seconds: 5}",
])
def test_invalid_engine_settings_are_rejected(engine, fixture_path, registry: Registry):
    document = fixture_path.read_text(encoding="utf-8") + f"\nengine:\n{engine}\n"
    with pytest.raises(ConfigError, match="engine"):
        parse_config(document, registry=registry)
