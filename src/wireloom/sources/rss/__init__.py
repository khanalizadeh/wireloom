"""RSS and Atom source adapter."""

from ...registry import AdapterExample, Registry
from .adapter import RssOptions, RssSource

__all__ = ["RssOptions", "RssSource", "register"]


def register(registry: Registry) -> None:
    registry.sources.register("rss", RssOptions, RssSource, example=AdapterExample.from_package(__name__))
