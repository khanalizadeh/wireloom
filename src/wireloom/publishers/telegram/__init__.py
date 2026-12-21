"""Telegram publisher."""

from ...registry import AdapterExample, PluginManifest, Registry
from .format import DIGEST_MAX_ITEMS
from .publisher import (
    TelegramArticleOptions, TelegramArticlePublisher, TelegramOptions, TelegramPublisher, TelegramRateLimits,
)
from .publisher import _redact_request_logs as _redact_request_logs

__all__ = ["TelegramOptions", "TelegramPublisher", "TelegramRateLimits"]


def register(registry: Registry) -> None:
    rate_limits = TelegramRateLimits()
    registry.publishers.register_digest(
        "telegram", TelegramOptions,
        lambda options: TelegramPublisher(options, rate_limits=rate_limits), max_items=DIGEST_MAX_ITEMS,
        example=AdapterExample.from_package(__name__, "WIRELOOM_TELEGRAM_TOKEN"),
    )
    registry.publishers.register(
        "telegram-article", TelegramArticleOptions,
        lambda options: TelegramArticlePublisher(options, rate_limits=rate_limits),
        example=AdapterExample(
            "type: telegram-article\noptions:\n  token_env: WIRELOOM_TELEGRAM_TOKEN\n  chat_id: '@your_channel'\n",
            ("WIRELOOM_TELEGRAM_TOKEN",),
        ),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
