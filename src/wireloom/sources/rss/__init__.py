"""RSS and Atom source adapter."""

from ...registry import AdapterExample, PluginManifest, Registry
from .adapter import RssOptions, RssSource

__all__ = ["RssOptions", "RssSource", "register"]


def register(registry: Registry) -> None:
    registry.sources.register("rss", RssOptions, RssSource, example=AdapterExample.from_package(__name__))


MANIFEST = PluginManifest(register=register, dependencies=())
