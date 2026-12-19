from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import Field

from wireloom.config import default_registry
from wireloom.interfaces import (
    DeliveryReceipt, FetchContext, FetchResult, ProcessContext, PublishContext,
)
from wireloom.models import NewsItem
from wireloom.registry import AdapterOptions


class FixtureSource:
    def __init__(self, options: AdapterOptions) -> None:
        self.options = options

    async def fetch(self, context: FetchContext, /) -> FetchResult:
        return FetchResult(items=(NewsItem(
            source_id=context.source_id,
            provider="fixture",
            title="A fixture story",
            url="https://example.test/story",
            item_type="story",
            retrieved_at=context.now,
            metrics={"score": 5},
        ),))


class FixtureProcessorOptions(AdapterOptions):
    threshold: int = Field(ge=0)


class FixtureProcessor:
    def __init__(self, options: FixtureProcessorOptions) -> None:
        self.threshold = options.threshold

    def process(self, items: Sequence[NewsItem], context: ProcessContext, /) -> Sequence[NewsItem]:
        return tuple(item for item in items if item.metrics.get("score", 0) >= self.threshold)


class FixturePublisher:
    def __init__(self, options: AdapterOptions) -> None:
        self.options = options

    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        return DeliveryReceipt(remote_id=f"{context.publisher_id}:{item.source_id}")


@pytest.fixture
def registry():
    fixture_registry = default_registry()
    fixture_registry.sources.register("fixture", AdapterOptions, FixtureSource)
    fixture_registry.processors.register("fixture_processor", FixtureProcessorOptions, FixtureProcessor)
    fixture_registry.publishers.register("fixture_publisher", AdapterOptions, FixturePublisher)
    return fixture_registry


@pytest.fixture
def fixture_path():
    return Path(__file__).parent / "fixtures" / "wireloom.yaml"


@pytest.fixture
def now():
    return datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
