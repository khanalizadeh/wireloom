"""Retain discovered Hacker News IDs for a bounded score refresh window."""

from pydantic import BaseModel, Field

from ...models import NewsItem
from ...registry import AdapterOptions


class TrackingOptions(AdapterOptions):
    window_hours: int = Field(default=24, gt=0)
    recheck_interval_seconds: int = Field(default=300, gt=0)
    recheck_limit: int = Field(default=10, ge=1, le=500)


class WatchedItem(BaseModel):
    discovered_at: int
    checked_at: int | None = None
    published_at: int | None = None

    def active(self, now: int, window_seconds: int) -> bool:
        start = self.published_at if self.published_at is not None else self.discovered_at
        return now < start + window_seconds


class TrackingState(BaseModel):
    after_id: int
    watch: dict[int, WatchedItem] = Field(default_factory=dict)

    def candidates(self, listing: list[int], now: int, options: TrackingOptions, limit: int) -> list[int]:
        window = options.window_hours * 3600
        listed_ids = set(listing)
        # Remember expired IDs while listed so they are not discovered on every poll.
        self.watch = {
            item_id: item
            for item_id, item in self.watch.items()
            if item_id in listed_ids or item.active(now, window)
        }
        for item_id in listing:
            if item_id > self.after_id and item_id not in self.watch:
                self.watch[item_id] = WatchedItem(discovered_at=now)

        fresh = []
        due = []
        recheck_before = now - options.recheck_interval_seconds
        for item_id, item in self.watch.items():
            if not item.active(now, window):
                continue
            if item.checked_at is None:
                fresh.append(item_id)
            elif item.checked_at <= recheck_before:
                due.append((item.checked_at, item_id))
        # Finish older discoveries and the longest-waiting rechecks first.
        return sorted(fresh)[:limit] + [item_id for _, item_id in sorted(due)[:options.recheck_limit]]

    def record(
        self, observations: dict[int, NewsItem | None], now: int, options: TrackingOptions,
    ) -> tuple[NewsItem, ...]:
        items = []
        for item_id, item in observations.items():
            watched = self.watch[item_id]
            watched.checked_at = now
            if item is not None:
                if item.published_at is not None:
                    watched.published_at = int(item.published_at.timestamp())
                if watched.active(now, options.window_hours * 3600):
                    items.append(item)
        return tuple(items)
