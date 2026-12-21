"""Hacker News source adapter."""

from ...registry import AdapterExample, PluginManifest, Registry
from .adapter import HackerNewsOptions, HackerNewsSource

__all__ = ["HackerNewsOptions", "HackerNewsSource"]


def register(registry: Registry) -> None:
    registry.sources.register(
        "hackernews", HackerNewsOptions, HackerNewsSource, example=AdapterExample.from_package(__name__),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
