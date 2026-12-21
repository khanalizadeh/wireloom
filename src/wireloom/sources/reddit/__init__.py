"""Reddit source adapter."""

from ...registry import AdapterExample, PluginManifest, Registry
from .adapter import RedditOptions, RedditRateLimits, RedditSource

__all__ = ["RedditOptions", "RedditRateLimits", "RedditSource", "register"]


def register(registry: Registry) -> None:
    rate_limits = RedditRateLimits()
    registry.sources.register(
        "reddit", RedditOptions, lambda options: RedditSource(options, rate_limits=rate_limits),
        example=AdapterExample.from_package(__name__, "WIRELOOM_REDDIT_CLIENT_ID", "WIRELOOM_REDDIT_CLIENT_SECRET"),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
