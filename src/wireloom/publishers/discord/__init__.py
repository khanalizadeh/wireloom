"""Discord incoming webhook publisher."""

from ...registry import AdapterExample, PluginManifest, Registry
from .publisher import DiscordOptions, DiscordPublisher, DiscordRateLimits

__all__ = ["DiscordOptions", "DiscordPublisher", "DiscordRateLimits"]


def register(registry: Registry) -> None:
    rate_limits = DiscordRateLimits()
    registry.publishers.register(
        "discord", DiscordOptions, lambda options: DiscordPublisher(options, rate_limits=rate_limits),
        example=AdapterExample.from_package(__name__, "WIRELOOM_DISCORD_WEBHOOK_URL"),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
