"""Run one aggregation pass over the configured feeds."""

import asyncio
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import cast

from .config.schemas import FeedConfig, ProcessorConfig, PublisherConfig, WireloomConfig
from .interfaces import DigestPublisher, FetchContext, FetchResult, ProcessContext, PublishContext, Publisher
from .models import MetadataValue, NewsItem
from .registry import Registry
from .storage import StorageError, open_storage
from .storage.identity import ItemIdentity, item_identity
from .storage.sqlite import QueuedDelivery, Storage


@dataclass(frozen=True, slots=True, kw_only=True)
class Delivery:
    item: NewsItem
    context: PublishContext


def _process(
    items: tuple[NewsItem, ...],
    rules: Sequence[ProcessorConfig],
    context: ProcessContext,
    registry: Registry,
) -> tuple[NewsItem, ...]:
    for rule in rules:
        processor = registry.processors.build(rule.type, rule.options)
        items = tuple(processor.process(items, context))
    return items


def _route(
    feed: FeedConfig, items: tuple[NewsItem, ...], context: ProcessContext, registry: Registry,
) -> list[Delivery]:
    eligible = _process(items, feed.processors, context, registry)
    deliveries = []
    for publisher_id in feed.publishers:
        destination = PublishContext(feed_id=context.feed_id, publisher_id=publisher_id)
        deliveries.extend(Delivery(item=item, context=destination) for item in eligible)
    return deliveries


async def _plan(
    config: WireloomConfig,
    registry: Registry,
    run_time: datetime,
    storage: Storage | None,
    states: Mapping[str, Mapping[str, MetadataValue]],
) -> tuple[list[Delivery], dict[str, FetchResult]]:
    batches: dict[str, FetchResult] = {}
    deliveries: list[Delivery] = []
    for feed_id, feed in config.feeds.items():
        context = ProcessContext(feed_id=feed_id, now=run_time)
        feed_items: list[NewsItem] = []
        for reference in feed.sources:
            source_id = reference.source
            if source_id not in batches:
                settings = config.sources[source_id]
                source = registry.sources.build(settings.type, settings.options)
                fetch_context = FetchContext(source_id=source_id, now=run_time, state=states.get(source_id, {}))
                async with asyncio.timeout(config.engine.request_timeout_seconds):
                    fetched = await source.fetch(fetch_context)
                batches[source_id] = fetched
                if storage is not None:
                    storage.upsert_items(fetched.items)
            feed_items.extend(_process(batches[source_id].items, reference.processors, context, registry))

        deliveries.extend(_route(feed, tuple(feed_items), context, registry))

    return deliveries, batches


def _source_states(config: WireloomConfig, storage: Storage | None) -> dict[str, dict[str, MetadataValue]]:
    if storage is None:
        return {}
    referenced = {ref.source for feed in config.feeds.values() for ref in feed.sources}
    return {source: storage.load_source_state(source, config.sources[source].type) for source in referenced}


def _pending(
    deliveries: Sequence[Delivery], storage: Storage | None,
) -> dict[tuple[ItemIdentity, str], Delivery]:
    pending = {}
    for delivery in deliveries:
        identity = item_identity(delivery.item)
        destination = delivery.context.publisher_id
        if storage is None or not storage.was_delivered(identity, destination):
            pending.setdefault((identity, destination), delivery)
    return pending


def _queued(deliveries: Sequence[Delivery]) -> Iterator[tuple[NewsItem, str, str]]:
    return ((delivery.item, delivery.context.publisher_id, delivery.context.feed_id) for delivery in deliveries)


def _configured_routes(config: WireloomConfig) -> set[tuple[str, str]]:
    return {(feed_id, destination) for feed_id, feed in config.feeds.items() for destination in feed.publishers}


def _ready_jobs(
    storage: Storage, destination: str, settings: PublisherConfig, now: datetime,
) -> tuple[list[QueuedDelivery], float]:
    jobs = storage.next_deliveries(destination, settings.delivery.batch_size or 1)
    interval = settings.delivery.interval_seconds
    if jobs and interval is not None:
        window_start = storage.last_attempt_started(destination)
        if settings.delivery.mode == "digest" and (window_start is None or jobs[0].queued_at > window_start):
            window_start = jobs[0].queued_at
        if window_start is not None:
            wait = interval - (now - window_start).total_seconds()
            if wait > 0:
                return [], wait
            if settings.delivery.mode == "digest" and settings.delivery.batch_size is None:
                window_end = window_start + timedelta(seconds=interval)
                jobs = storage.next_deliveries(destination, -1, before=window_end)
    return jobs, 0


async def _publish_attempt(
    storage: Storage,
    publisher: Publisher,
    destination: str,
    jobs: Sequence[QueuedDelivery],
    *,
    digest: bool,
    timeout_seconds: float,
    now: datetime,
) -> list[Delivery]:
    deliveries = [
        Delivery(item=job.item, context=PublishContext(feed_id=job.feed_id, publisher_id=destination))
        for job in jobs
    ]
    attempts = storage.start_attempts(
        ((item_identity(delivery.item), delivery.context.feed_id) for delivery in deliveries), destination, now,
    )
    entries = [(delivery.item, delivery.context) for delivery in deliveries]
    try:
        async with asyncio.timeout(timeout_seconds):
            if digest:
                receipt = await cast(DigestPublisher, publisher).publish_digest(entries)
            else:
                receipt = await publisher.publish(*entries[0])
        remote_id = receipt.remote_id
    except Exception as error:
        storage.finish_attempts(attempts, "failed", error_type=type(error).__name__)
        raise
    storage.finish_attempts(attempts, "succeeded", remote_id=remote_id, completed_jobs=[job.id for job in jobs])
    return deliveries


async def run_once(
    config: WireloomConfig,
    registry: Registry,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> tuple[Delivery, ...]:
    """Preview or publish eligible items that have no successful delivery yet."""
    def clock() -> datetime:
        return now if now is not None else datetime.now(timezone.utc)

    run_time = clock()
    if run_time.utcoffset() is None:
        raise ValueError("Run time must be timezone-aware")
    run_time = run_time.astimezone(timezone.utc)

    if dry_run:
        with open_storage(config.storage.path, read_only=True) as storage:
            states = _source_states(config, storage)
        deliveries, _ = await _plan(config, registry, run_time, None, states)
        with open_storage(config.storage.path, read_only=True) as storage:
            return tuple(_pending(deliveries, storage).values())

    with open_storage(config.storage.path) as storage:
        assert storage is not None  # Writable storage always initializes the schema.
        storage.reconcile_queue(_configured_routes(config))
        deliveries, batches = await _plan(config, registry, run_time, storage, _source_states(config, storage))
        storage.enqueue(_queued(deliveries), now=clock())
        for source_id, result in batches.items():
            if result.state is not None:
                storage.save_source_state(source_id, config.sources[source_id].type, result.state)

        # Resolve all destinations before the first send so publisher setup
        # failures cannot leave the run partially published.
        ready = {}
        destinations = dict.fromkeys(
            [delivery.context.publisher_id for delivery in deliveries]
            + [destination for feed in config.feeds.values() for destination in feed.publishers],
        )
        for destination in destinations:
            settings = config.publishers[destination]
            jobs, _ = _ready_jobs(storage, destination, settings, clock())
            if jobs:
                ready[destination] = (registry.publishers.build(settings.type, settings.options), jobs)
        published = []
        for destination, (publisher, jobs) in ready.items():
            settings = config.publishers[destination]
            while jobs:
                try:
                    group = await _publish_attempt(
                        storage, publisher, destination, jobs, digest=settings.delivery.mode == "digest",
                        timeout_seconds=config.engine.request_timeout_seconds, now=clock(),
                    )
                except (sqlite3.Error, StorageError):
                    raise
                except Exception:
                    storage.remove_deliveries(job.id for job in jobs)
                    raise
                published.extend(group)
                if settings.delivery.interval_seconds is not None:
                    break
                jobs = storage.next_deliveries(destination, 1)

    return tuple(published)
