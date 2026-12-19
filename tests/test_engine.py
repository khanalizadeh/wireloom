import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import yaml

from wireloom.config import default_registry, parse_config
from wireloom.engine import run_once
from wireloom.interfaces import DeliveryReceipt
from wireloom.publishers.console import ConsolePublisher
from wireloom.registry import AdapterOptions
from wireloom.sources.mock import MockSource


def test_run_fetches_once_and_routes_each_feed_to_its_own_destinations(monkeypatch, now, tmp_path):
    example = Path(__file__).parents[1] / "examples" / "single-run.yaml"
    document = yaml.safe_load(example.read_text(encoding="utf-8"))
    document["storage"] = {"path": str(tmp_path / "wireloom.sqlite3")}
    document["feeds"]["technology"]["publishers"].append("general_preview")
    registry = default_registry()
    config = parse_config(yaml.safe_dump(document, sort_keys=False), registry=registry)
    fetches = []
    published = []
    original_fetch = MockSource.fetch

    async def count_fetch(source, context):
        fetches.append(context.source_id)
        return await original_fetch(source, context)

    async def capture_delivery(publisher, item, context):
        published.append((publisher, context.publisher_id, context.feed_id, item.title))
        return DeliveryReceipt()

    monkeypatch.setattr(MockSource, "fetch", count_fetch)
    monkeypatch.setattr(ConsolePublisher, "publish", capture_delivery)

    deliveries = asyncio.run(run_once(config, registry, now=now))

    assert fetches == ["fixture_news"]
    assert [entry[1:] for entry in published] == [
        ("tech_preview", "technology", "Python on Linux"),
        ("general_preview", "technology", "Python on Linux"),
        ("general_preview", "general", "A practical Linux backup guide"),
        ("general_preview", "general", "Sponsored Python tooling"),
    ]
    assert all(entry[0] is published[1][0] for entry in published[1:])
    assert published[0][0] is not published[1][0]
    assert len(deliveries) == len(published)


def test_processor_order_and_transformations_are_independent_across_feeds(now, tmp_path):
    batches_seen = []

    class TagOptions(AdapterOptions):
        tag: str

    class Tagger:
        def __init__(self, options):
            self.tag = options.tag

        def process(self, items, context):
            if self.tag == "feed_one":
                batches_seen.append(tuple(item.source_id for item in items))
            return [replace(item, title=f"{item.title} {self.tag}") for item in items]

    registry = default_registry()
    registry.processors.register("tag", TagOptions, Tagger)
    config = parse_config("""
version: 1
plugins: [wireloom.sources.mock]
sources:
  first: {type: mock, interval_seconds: 300}
  second: {type: mock, interval_seconds: 300}
publishers:
  preview: {type: console}
  sibling_preview: {type: console}
feeds:
  transform:
    sources:
      - source: first
        processors:
          - {type: tag, options: {tag: ref_one}}
          - {type: tag, options: {tag: ref_two}}
      - source: second
    processors:
      - {type: tag, options: {tag: feed_one}}
      - {type: tag, options: {tag: feed_two}}
    publishers: [preview]
  original:
    sources: [{source: first}]
    publishers: [sibling_preview]
""", registry=registry)
    config.storage.path = str(tmp_path / "preview.sqlite3")

    deliveries = asyncio.run(run_once(config, registry, dry_run=True, now=now))

    assert batches_seen == [("first",) * 4 + ("second",) * 4]
    assert [delivery.item.source_id for delivery in deliveries] == ["first"] * 8
    assert deliveries[0].item.title == "Python on Linux ref_one ref_two feed_one feed_two"
    assert deliveries[4].context.feed_id == "original"
    assert deliveries[4].item.title == "Python on Linux"


def test_dry_run_never_constructs_publishers_or_touches_storage(now, tmp_path):
    registry = default_registry()
    factory = Mock(side_effect=AssertionError("dry run constructed a publisher"))
    registry.publishers.register("external", AdapterOptions, factory)
    data_file = tmp_path / "wireloom.sqlite3"
    config = parse_config(f"""
version: 1
plugins: [wireloom.sources.mock]
storage:
  path: {data_file.as_posix()}
sources:
  mock_news: {{type: mock, interval_seconds: 300}}
publishers:
  external_destination: {{type: external}}
  telegram_destination:
    type: telegram
    options: {{token_env: WIRELOOM_TELEGRAM_TOKEN, chat_id: "@preview"}}
feeds:
  preview:
    sources: [{{source: mock_news}}]
    publishers: [external_destination, telegram_destination]
""", registry=registry)

    deliveries = asyncio.run(run_once(config, registry, dry_run=True, now=now))

    factory.assert_not_called()
    assert not data_file.exists()
    assert not list(tmp_path.iterdir())
    assert [delivery.context.publisher_id for delivery in deliveries] == (
        ["external_destination"] * 4 + ["telegram_destination"] * 4
    )
