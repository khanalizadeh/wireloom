"""Registration for supported built-in plugins."""

from ..processors.filters import (
    KeywordFilter, KeywordOptions, MaxAgeFilter, MaxAgeOptions, MinScoreFilter, MinScoreOptions,
    MinimumMetricFilter, MinimumMetricOptions,
)
from ..publishers.console import ConsolePublisher
from ..publishers.discord import DiscordOptions, DiscordPublisher, DiscordRateLimits
from ..publishers.mail import MailOptions, MailPublisher
from ..publishers.mail_digest import MailDigestPublisher
from ..publishers.telegram import TelegramOptions, TelegramPublisher, TelegramRateLimits
from ..publishers.telegram.format import DIGEST_MAX_ITEMS
from ..publishers.telegram.publisher import TelegramArticleOptions, TelegramArticlePublisher
from ..registry import AdapterExample, AdapterOptions, Registry
from ..sources.hackernews import HackerNewsOptions, HackerNewsSource
from ..sources.lobsters import LobstersOptions, LobstersSource


def default_registry() -> Registry:
    """Return a fresh registry of built-in adapter types."""
    registry = Registry()
    discord_rate_limits = DiscordRateLimits()
    telegram_rate_limits = TelegramRateLimits()
    registry.sources.register("hackernews", HackerNewsOptions, HackerNewsSource,
                              example=AdapterExample.from_package("wireloom.sources.hackernews"))
    registry.sources.register("lobsters", LobstersOptions, LobstersSource,
                              example=AdapterExample.from_package("wireloom.sources.lobsters"))
    registry.publishers.register_digest(
        "telegram", TelegramOptions,
        lambda options: TelegramPublisher(options, rate_limits=telegram_rate_limits), max_items=DIGEST_MAX_ITEMS,
        example=AdapterExample.from_package("wireloom.publishers.telegram", "WIRELOOM_TELEGRAM_TOKEN"),
    )
    registry.publishers.register(
        "telegram-article", TelegramArticleOptions,
        lambda options: TelegramArticlePublisher(options, rate_limits=telegram_rate_limits),
        example=AdapterExample(
            "type: telegram-article\noptions:\n  token_env: WIRELOOM_TELEGRAM_TOKEN\n  chat_id: '@your_channel'\n",
            "WIRELOOM_TELEGRAM_TOKEN",
        ),
    )
    registry.publishers.register_digest("console", AdapterOptions, lambda _: ConsolePublisher(), max_items=100,
                                        example=AdapterExample.from_package("wireloom.publishers.console"))
    registry.publishers.register(
        "discord", DiscordOptions, lambda options: DiscordPublisher(options, rate_limits=discord_rate_limits),
        example=AdapterExample.from_package("wireloom.publishers.discord", "WIRELOOM_DISCORD_WEBHOOK_URL"),
    )
    registry.publishers.register(
        "mail", MailOptions, MailPublisher,
        example=AdapterExample.from_package("wireloom.publishers.mail", "WIRELOOM_SMTP_PASSWORD"),
    )
    registry.publishers.register_digest(
        "mail-digest", MailOptions, MailDigestPublisher, max_items=None,
        example=AdapterExample.from_package("wireloom.publishers.mail_digest", "WIRELOOM_SMTP_PASSWORD"),
    )
    registry.processors.register("min_score", MinScoreOptions, MinScoreFilter, example=AdapterExample(
        "type: min_score\noptions: {threshold: 50, on_missing: drop}\n",
    ))
    registry.processors.register(
        "min_comments", MinimumMetricOptions, lambda options: MinimumMetricFilter(options, "comment_count"),
        example=AdapterExample("type: min_comments\noptions: {threshold: 5, on_missing: drop}\n"),
    )
    registry.processors.register("max_age", MaxAgeOptions, MaxAgeFilter, example=AdapterExample(
        "type: max_age\noptions: {hours: 48, on_missing: drop}\n",
    ))
    registry.processors.register("keyword", KeywordOptions, KeywordFilter, example=AdapterExample(
        "type: keyword\noptions: {keywords: [python, linux], mode: include}\n",
    ))
    return registry
