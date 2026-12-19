"""Schedule independent polls and drain the durable queues in one process."""

import asyncio
import json
import logging
import math
import sqlite3
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from random import uniform
from typing import TypeVar

from .config.schemas import WireloomConfig
from .engine import Delivery, _configured_routes, _process, _publish_attempt, _queued, _ready_jobs, _route
from .interfaces import (
    AdapterError, AdapterFailureReason, FetchContext, FetchResult, ProcessContext, Publisher,
    RetryableAdapterError, Source,
)
from .models import NewsItem
from .registry import Registry
from .storage import StorageError, open_storage
from .storage.sqlite import Storage

_LOG = logging.getLogger(__name__)
T = TypeVar("T")
_FAILURE_HINTS = {
    AdapterFailureReason.ACCESS_DENIED: "Check that the configured account can access and post to the destination.",
    AdapterFailureReason.CHAT_NOT_FOUND: "Check chat_id and confirm the bot is an administrator in that channel.",
    AdapterFailureReason.DESTINATION_MOVED: "Update chat_id to the destination's new numeric chat ID.",
    AdapterFailureReason.INVALID_CREDENTIALS: "Check the credentials in the environment variable referenced by this adapter.",
    AdapterFailureReason.INVALID_RESPONSE: "The provider response could not confirm the result. Check provider status.",
    AdapterFailureReason.NETWORK_ERROR: "Check network connectivity to the provider.",
    AdapterFailureReason.PROVIDER_UNAVAILABLE: "Check provider status. Temporary failures may succeed on a later attempt.",
    AdapterFailureReason.RATE_LIMITED: "The provider is limiting requests. Check wait_seconds before a manual retry.",
    AdapterFailureReason.REQUEST_REJECTED: "Check the configured destination, access permissions, and message settings.",
    AdapterFailureReason.TIMEOUT: "The request timed out. Check connectivity and engine.request_timeout_seconds.",
}


def _event(level: int, name: str, **fields: object) -> None:
    # Adapter error messages and item payloads can contain URLs or secrets.
    _LOG.log(level, "%s", json.dumps({"event": name, **fields}))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _provider_wait(hint: float | None) -> float:
    return hint if hint is not None and math.isfinite(hint) and hint > 0 else 0


def _failure_details(error: Exception) -> dict[str, str]:
    reason = error.reason if isinstance(error, AdapterError) else None
    if isinstance(error, TimeoutError):
        reason = AdapterFailureReason.TIMEOUT
    if isinstance(reason, AdapterFailureReason):
        return {"reason": reason.value, "hint": _FAILURE_HINTS[reason]}
    return {}


class _Service:
    def __init__(
        self,
        config: WireloomConfig,
        registry: Registry,
        storage: Storage,
        stop: asyncio.Event,
        sleep: Callable[[float], Awaitable[None]],
        now: Callable[[], datetime],
    ) -> None:
        self.config = config
        self.registry = registry
        self.storage = storage
        self.stop = stop
        self.sleep = sleep
        self.now = now
        self.batches: dict[str, tuple[NewsItem, ...]] = {}
        self.source_slots = asyncio.Semaphore(config.engine.max_concurrent_sources)
        self.feeds_by_source: dict[str, list[str]] = {}
        self.destinations: dict[str, asyncio.Event] = {}
        for feed_id, feed in config.feeds.items():
            for source_id in dict.fromkeys(reference.source for reference in feed.sources):
                self.feeds_by_source.setdefault(source_id, []).append(feed_id)
            for destination_id in feed.publishers:
                if destination_id not in self.destinations:
                    self.destinations[destination_id] = asyncio.Event()

    async def _wait(self, operation: Callable[[], Awaitable[object]]) -> None:
        if self.stop.is_set():
            return
        waiter = asyncio.ensure_future(operation())
        stopped = asyncio.create_task(self.stop.wait())
        try:
            await asyncio.wait((waiter, stopped), return_when=asyncio.FIRST_COMPLETED)
            if waiter.done():
                waiter.result()
        finally:
            waiter.cancel()
            stopped.cancel()
            await asyncio.gather(waiter, stopped, return_exceptions=True)

    async def _pause(self, seconds: float) -> None:
        await self._wait(lambda: self.sleep(seconds))

    async def _retry(
        self, operation: Callable[[], Awaitable[T | None]], event: str, fields: dict[str, object],
    ) -> tuple[T | None, float]:
        policy = self.config.engine.retry
        delay = policy.initial_delay_seconds
        for attempt in range(1, policy.max_attempts + 1):
            if self.stop.is_set():
                return None, 0
            try:
                return await operation(), 0
            except (sqlite3.Error, StorageError):
                raise
            except Exception as error:
                hint = error.retry_after_seconds if isinstance(error, RetryableAdapterError) else None
                provider_wait = _provider_wait(hint)
                retry = (
                    isinstance(error, (RetryableAdapterError, TimeoutError))
                    and attempt < policy.max_attempts and not self.stop.is_set()
                )
                wait = max(provider_wait, uniform(delay / 2, delay)) if retry else provider_wait
                _event(logging.WARNING, event, **fields, attempt=attempt, error_type=type(error).__name__,
                       will_retry=retry, wait_seconds=wait, **_failure_details(error))
                if not retry:
                    return None, wait
                await self._pause(wait)
                delay = min(delay * 2, policy.max_delay_seconds)
        raise AssertionError("retry policy requires at least one attempt")

    def _queue_feeds(self, source_id: str) -> None:
        now = self.now()
        for feed_id in self.feeds_by_source[source_id]:
            feed = self.config.feeds[feed_id]
            context = ProcessContext(feed_id=feed_id, now=now)
            try:
                selected: list[NewsItem] = []
                for reference in feed.sources:
                    batch = self.batches.get(reference.source)
                    if batch is not None:
                        selected.extend(_process(batch, reference.processors, context, self.registry))
                deliveries = _route(feed, tuple(selected), context, self.registry)
                queued = self.storage.enqueue(_queued(deliveries), now=now)
            except (sqlite3.Error, StorageError):
                raise
            except Exception as error:
                _event(logging.WARNING, "feed_processing_failed", source_id=source_id, feed_id=feed_id,
                       error_type=type(error).__name__)
                continue
            for destination_id in queued:
                self.destinations[destination_id].set()

    async def poll(self, source_id: str) -> None:
        settings = self.config.sources[source_id]
        adapter: Source | None = None
        state = self.storage.load_source_state(source_id, settings.type)

        async def fetch() -> FetchResult | None:
            nonlocal adapter
            async with self.source_slots:
                if self.stop.is_set():
                    return None
                if adapter is None:
                    adapter = self.registry.sources.build(settings.type, settings.options)
                context = FetchContext(source_id=source_id, now=self.now(), state=dict(state))
                async with asyncio.timeout(self.config.engine.request_timeout_seconds):
                    return await adapter.fetch(context)

        while not self.stop.is_set():
            result, cooldown = await self._retry(fetch, "source_fetch_failed", {
                "source_id": source_id, "adapter_type": settings.type,
            })
            if result is not None:
                cooldown = _provider_wait(result.retry_after_seconds)
                try:
                    self.storage.upsert_items(result.items)
                except (sqlite3.Error, StorageError):
                    raise
                except Exception as error:
                    _event(logging.WARNING, "source_items_invalid", source_id=source_id,
                           adapter_type=settings.type, error_type=type(error).__name__)
                else:
                    self.batches[source_id] = tuple(result.items)
                    _event(logging.INFO, "source_polled", source_id=source_id, item_count=len(result.items),
                           next_poll_seconds=max(settings.interval_seconds, cooldown))
                    self._queue_feeds(source_id)
                    if result.state is not None:
                        try:
                            self.storage.save_source_state(source_id, settings.type, result.state)
                        except AdapterError as error:
                            _event(logging.WARNING, "source_state_invalid", source_id=source_id,
                                   adapter_type=settings.type, error_type=type(error).__name__)
                        else:
                            state = dict(result.state)
            await self._pause(max(settings.interval_seconds, cooldown))

    async def publish(self, destination_id: str) -> None:
        settings = self.config.publishers[destination_id]
        wake = self.destinations[destination_id]
        publisher: Publisher | None = None
        while not self.stop.is_set():
            jobs, wait = _ready_jobs(self.storage, destination_id, settings, self.now())
            if wait:
                await self._pause(wait)
                continue
            if not jobs:
                wake.clear()
                await self._wait(wake.wait)
                continue

            async def send() -> list[Delivery]:
                nonlocal publisher
                if publisher is None:
                    publisher = self.registry.publishers.build(settings.type, settings.options)
                return await _publish_attempt(
                    self.storage, publisher, destination_id, jobs, digest=settings.delivery.mode == "digest",
                    timeout_seconds=self.config.engine.request_timeout_seconds, now=self.now(),
                )

            fields: dict[str, object] = {"destination_id": destination_id, "adapter_type": settings.type}
            if len(jobs) == 1:
                fields.update(feed_id=jobs[0].feed_id, source_id=jobs[0].item.source_id)
            else:
                fields.update(feed_ids=sorted({job.feed_id for job in jobs}),
                              source_ids=sorted({job.item.source_id for job in jobs}))
            result, cooldown = await self._retry(send, "delivery_failed", fields)
            if result is not None:
                _event(logging.INFO, "delivery_succeeded", **fields, item_count=len(jobs))
            elif not self.stop.is_set():
                self.storage.remove_deliveries(job.id for job in jobs)
            if cooldown:
                await self._pause(cooldown)
            await asyncio.sleep(0)


async def serve(
    config: WireloomConfig,
    registry: Registry,
    stop: asyncio.Event,
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    now: Callable[[], datetime] = _utc_now,
) -> None:
    """Poll and publish until stopped, letting active timed operations finish."""
    with open_storage(config.storage.path) as storage:
        assert storage is not None
        storage.reconcile_queue(_configured_routes(config))
        service = _Service(config, registry, storage, stop, sleep, now)
        _event(logging.INFO, "service_started", sources=len(service.feeds_by_source),
               destinations=len(service.destinations))
        tasks = [asyncio.create_task(service.publish(destination_id)) for destination_id in service.destinations]
        tasks.extend(asyncio.create_task(service.poll(source_id)) for source_id in service.feeds_by_source)
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            _event(logging.INFO, "service_stopped")
