import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
import yaml

from wireloom.config import default_registry, parse_config
from wireloom.engine import run_once
from wireloom.interfaces import DeliveryReceipt, FetchResult, RetryableAdapterError
from wireloom.models import NewsItem
from wireloom.registry import AdapterOptions
from wireloom.storage import StorageError


def _setup(path, observe_score, publish):
    class ScoredSource:
        async def fetch(self, context):
            return FetchResult(items=(NewsItem(
                source_id=context.source_id, provider="fixture", provider_item_id="story",
                title="Scored story", url="https://example.test/story", item_type="story",
                retrieved_at=context.now, metrics={"score": observe_score()},
            ),))

    class RecordingPublisher:
        async def publish(self, item, context):
            return await publish(item, context)

    registry = default_registry()
    registry.sources.register("scored", AdapterOptions, lambda _: ScoredSource())
    registry.publishers.register("recording", AdapterOptions, lambda _: RecordingPublisher())
    document = yaml.safe_load("""
version: 1
sources:
  stories: {type: scored, interval_seconds: 300}
publishers:
  first: {type: recording}
  second: {type: recording}
feeds:
  selected:
    sources:
      - source: stories
        processors:
          - {type: min_score, options: {threshold: 150}}
    publishers: [first, second]
""")
    document["storage"] = {"path": str(path)}
    return parse_config(yaml.safe_dump(document), registry=registry), registry


def _rows(path, sql):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(sql).fetchall()


def test_failed_attempt_can_retry_but_prior_success_is_skipped(tmp_path, now):
    database = tmp_path / "wireloom.sqlite3"

    async def fail_second(item, context):
        if context.publisher_id == "second":
            raise RetryableAdapterError("temporarily unavailable")
        return DeliveryReceipt(remote_id="first-message")

    config, registry = _setup(database, lambda: 160, fail_second)
    with pytest.raises(RetryableAdapterError):
        asyncio.run(run_once(config, registry, now=now))

    history = "SELECT destination_id, status, remote_id, error_type FROM delivery_attempts ORDER BY id"
    first_two = [
        ("first", "succeeded", "first-message", None),
        ("second", "failed", None, "RetryableAdapterError"),
    ]
    assert _rows(database, history) == first_two

    async def recover(item, context):
        assert context.publisher_id == "second"
        return DeliveryReceipt(remote_id="second-message")

    config, registry = _setup(database, lambda: 160, recover)
    original = database.read_bytes()
    preview = asyncio.run(run_once(config, registry, dry_run=True, now=now))
    assert [delivery.context.publisher_id for delivery in preview] == ["second"]
    assert database.read_bytes() == original

    published = asyncio.run(run_once(config, registry, now=now))
    assert published == preview
    assert asyncio.run(run_once(config, registry, now=now)) == ()
    assert _rows(database, history) == first_two + [("second", "succeeded", "second-message", None)]


def test_previously_filtered_item_can_be_delivered_after_a_new_observation(tmp_path, now):
    database = tmp_path / "wireloom.sqlite3"
    score = 100

    async def publish(item, context):
        assert item.metrics["score"] == 160
        return DeliveryReceipt()

    config, registry = _setup(database, lambda: score, publish)
    assert asyncio.run(run_once(config, registry, now=now)) == ()
    assert _rows(database, "SELECT COUNT(*) FROM items") == [(1,)]
    assert _rows(database, "SELECT COUNT(*) FROM delivery_attempts") == [(0,)]

    score = 160
    later = now + timedelta(hours=1)
    assert len(asyncio.run(run_once(config, registry, now=later))) == 2
    score = 200
    assert asyncio.run(run_once(config, registry, now=later + timedelta(hours=1))) == ()
    (metrics, retrieved_at, published_at), = _rows(
        database, "SELECT metrics_json, retrieved_at, published_at FROM items",
    )
    assert json.loads(metrics) == {"score": 200}
    assert retrieved_at == (later + timedelta(hours=1)).isoformat(timespec="microseconds")
    assert published_at is None


def test_interrupted_attempt_remains_retryable_and_writer_lock_is_released(tmp_path, now):
    database = tmp_path / "wireloom.sqlite3"
    attempts = "SELECT destination_id, status, finished_at IS NOT NULL FROM delivery_attempts ORDER BY id"

    async def interrupt(item, context):
        assert _rows(database, attempts) == [("first", "started", 0)]
        with pytest.raises(StorageError, match="Another Wireloom run"):
            await run_once(config, registry, now=now)
        raise asyncio.CancelledError

    config, registry = _setup(database, lambda: 160, interrupt)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_once(config, registry, now=now))

    async def recover(item, context):
        return DeliveryReceipt()

    config, registry = _setup(database, lambda: 160, recover)
    assert len(asyncio.run(run_once(config, registry, now=now))) == 2
    assert _rows(database, attempts) == [
        ("first", "started", 0), ("first", "succeeded", 1), ("second", "succeeded", 1),
    ]
