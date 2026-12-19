import asyncio

import pytest

from wireloom.config import load_config
from wireloom.interfaces import (
    AdapterError, FetchContext, PermanentAdapterError, ProcessContext, PublishContext,
    RetryableAdapterError,
)
from wireloom.registry import AdapterOptions, Registry, UnavailableAdapterError, UnknownAdapterError


def test_fixture_adapters_implement_contracts(fixture_path, registry, now):
    config = load_config(fixture_path, registry=registry)
    source_config = config.sources["fixture_news"]
    publisher_config = config.publishers["preview"]

    source = registry.sources.build(source_config.type, source_config.options)
    permissive = registry.processors.build("fixture_processor", {"threshold": 2})
    restrictive = registry.processors.build("fixture_processor", {"threshold": 10})
    publisher = registry.publishers.build(publisher_config.type, publisher_config.options)

    async def run_fixture():
        fetched = await source.fetch(FetchContext(source_id="fixture_news", now=now))
        passed = permissive.process(fetched.items, ProcessContext(feed_id="example", now=now))
        rejected = restrictive.process(fetched.items, ProcessContext(feed_id="strict", now=now))
        receipt = await publisher.publish(passed[0], PublishContext(feed_id="example", publisher_id="preview"))
        return rejected, receipt

    rejected, receipt = asyncio.run(run_fixture())
    assert not rejected
    assert receipt.remote_id == "preview:fixture_news"


def test_declaration_and_construction_are_distinct():
    registry = Registry()
    registry.publishers.declare("pending")
    registry.publishers.validate_options("pending", {"destination": "preview"})
    with pytest.raises(UnavailableAdapterError, match="no registered implementation"):
        registry.publishers.build("pending", {})
    with pytest.raises(UnknownAdapterError, match="pending"):
        registry.sources.validate_options("pending", {})


def test_declared_type_can_get_a_factory_once(registry):
    catalog = Registry().sources
    catalog.declare("pending", AdapterOptions)
    value = registry.sources.build("fixture", {})

    def factory(options):
        assert isinstance(options, AdapterOptions)
        return value

    class OtherOptions(AdapterOptions):
        pass

    with pytest.raises(ValueError, match="different options schema"):
        catalog.register("pending", OtherOptions, factory)
    with pytest.raises(ValueError, match="already declared"):
        catalog.declare("pending")
    catalog.register("pending", AdapterOptions, factory)
    assert catalog.build("pending", {}) is value
    with pytest.raises(ValueError, match="already has a factory"):
        catalog.register("pending", AdapterOptions, factory)
    with pytest.raises(UnknownAdapterError, match="pending"):
        Registry().sources.build("pending", {})


def test_adapter_errors_expose_retry_information():
    result = RetryableAdapterError("Provider is throttling requests", retry_after_seconds=12)
    assert isinstance(result, AdapterError)
    assert result.retry_after_seconds == 12
    assert isinstance(PermanentAdapterError("Invalid destination"), AdapterError)
