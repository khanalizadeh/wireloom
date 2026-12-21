"""Publish feed items with Discord's Execute Webhook endpoint."""

import asyncio
import json
import logging
import math
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from time import monotonic

import httpx
from pydantic import Field

from ...interfaces import (
    AdapterFailureReason, DeliveryReceipt, PermanentAdapterError, PublishContext, RetryableAdapterError,
)
from ...models import NewsItem
from ...registry import AdapterOptions
from ...sources.http import RequestPaused, open_client, retry_after_seconds, send_document
from ...sources.normalize import plain_text, web_url

_SNOWFLAKE = r"[1-9][0-9]{0,19}"
_WEBHOOK_URL = re.compile(
    rf"https://discord\.com/api(?:/v[0-9]+)?/webhooks/(?P<id>{_SNOWFLAKE})/(?P<token>[A-Za-z0-9_-]+)"
)
_USER_AGENT = "DiscordBot (https://github.com/khanalizadeh/wireloom, 0.1.0)"
_INLINE_WAIT_SECONDS = 5


class DiscordOptions(AdapterOptions):
    webhook_url_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    thread_id: str | None = Field(default=None, pattern=rf"^{_SNOWFLAKE}$")


@contextmanager
def _redact_request_logs() -> Iterator[None]:
    # HTTPX request logs contain the credential in the URL path.
    logger = logging.getLogger("httpx")

    def redact(record: logging.LogRecord) -> bool:
        message = record.getMessage()
        sanitized = _WEBHOOK_URL.sub("https://discord.com/api/webhooks/[redacted]", message)
        if sanitized != message:
            record.msg = sanitized
            record.args = ()
        return True

    logger.addFilter(redact)
    try:
        yield
    finally:
        logger.removeFilter(redact)


def _embed_text(value: str, limit: int) -> str:
    # Count UTF-16 code units conservatively and keep whole code points.
    encoded = value.encode("utf-16-le")
    if len(encoded) <= 2 * limit:
        return value
    return encoded[:2 * (limit - 1)].decode("utf-16-le", errors="ignore").rstrip() + "…"


def _embed(item: NewsItem) -> dict[str, object]:
    embed: dict[str, object] = {"title": _embed_text(plain_text(item.title) or "Untitled item", 256)}
    if (url := web_url(item.url)) and len(url.encode("utf-16-le")) <= 4096:
        embed["url"] = url
    if summary := plain_text(item.summary):
        embed["description"] = _embed_text(summary, 4096)
    return embed


def _delay(value: object) -> float:
    try:
        number = float(value) if type(value) in (str, int, float) else 0.0
    except (ValueError, OverflowError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


class DiscordRateLimits:
    """Coordinate publishers using the same webhook and apply global cooldowns."""

    def __init__(self) -> None:
        self.locks: dict[str, asyncio.Lock] = {}
        self.blocked_until: dict[str | None, float] = {}

    async def wait(self, webhook_id: str) -> None:
        stop_waiting_at = monotonic() + _INLINE_WAIT_SECONDS
        while True:
            deadline = max(self.blocked_until.get(webhook_id, 0), self.blocked_until.get(None, 0))
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            if deadline > stop_waiting_at:
                raise RequestPaused("Discord rate limit is still active", retry_after_seconds=remaining,
                                    reason=AdapterFailureReason.RATE_LIMITED)
            await asyncio.sleep(remaining)

    def defer(self, webhook_id: str | None, seconds: float) -> None:
        if seconds > 0:
            self.blocked_until[webhook_id] = max(self.blocked_until.get(webhook_id, 0), monotonic() + seconds)


class DiscordPublisher:
    def __init__(
        self, options: DiscordOptions, *, transport: httpx.AsyncBaseTransport | None = None,
        rate_limits: DiscordRateLimits | None = None,
    ) -> None:
        self.options = options
        self.transport = transport
        self.rate_limits = rate_limits if rate_limits is not None else DiscordRateLimits()
        self._unknown_webhook: str | None = None

    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        env = self.options.webhook_url_env
        credential = os.environ.get(env, "").strip()
        match = _WEBHOOK_URL.fullmatch(credential)
        if match is None or credential == self._unknown_webhook:
            raise PermanentAdapterError(f"Set {env} to an active Discord webhook URL",
                                        reason=AdapterFailureReason.INVALID_CREDENTIALS)

        webhook_id, token = match.group("id", "token")
        endpoint = f"https://discord.com/api/v10/webhooks/{webhook_id}/{token}"
        params = {"wait": "true"}
        if self.options.thread_id:
            params["thread_id"] = self.options.thread_id
        label = f"Discord publisher {context.publisher_id!r}"
        payload = {"embeds": [_embed(item)], "allowed_mentions": {"parse": []}}

        lock = self.rate_limits.locks.setdefault(webhook_id, asyncio.Lock())
        async with lock:
            await self.rate_limits.wait(webhook_id)
            reset_after = 0.0
            globally_limited = False

            def read_limits(response: httpx.Response) -> None:
                nonlocal reset_after, globally_limited
                headers = response.headers
                reset_after = _delay(headers.get("X-RateLimit-Reset-After"))
                if headers.get("X-RateLimit-Remaining") == "0":
                    self.rate_limits.defer(webhook_id, reset_after)
                globally_limited = (
                    headers.get("X-RateLimit-Global") == "true" or headers.get("X-RateLimit-Scope") == "global"
                )

            with _redact_request_logs():
                async with open_client(self.transport, user_agent=_USER_AGENT, follow_redirects=False) as client:
                    request = client.build_request("POST", endpoint, params=params, json=payload)
                    response = await send_document(
                        client, request, label=label, on_response=read_limits, read_error_response=True,
                    )

            try:
                body = json.loads(response.body)
            except (ValueError, RecursionError):
                body = None
            body = body if isinstance(body, dict) else {}
            status = response.status_code
            if 200 <= status < 300:
                message_id = body.get("id")
                if isinstance(message_id, str) and re.fullmatch(_SNOWFLAKE, message_id):
                    return DeliveryReceipt(remote_id=message_id)
                raise RetryableAdapterError(f"{label} returned no valid message ID and delivery is unconfirmed",
                                            reason=AdapterFailureReason.INVALID_RESPONSE)

            error = f"{label} returned HTTP {status}"
            retry_after = _delay(response.retry_after) or retry_after_seconds(response.retry_after)
            if status == 429:
                delay = max(retry_after or 0, _delay(body.get("retry_after"))) or reset_after
                key = None if globally_limited or body.get("global") is True else webhook_id
                self.rate_limits.defer(key, delay)
                raise RequestPaused(f"{error}. Discord rate limit reached", retry_after_seconds=delay or None,
                                    reason=AdapterFailureReason.RATE_LIMITED)
            if status == 408 or 500 <= status < 600:
                reason = AdapterFailureReason.TIMEOUT if status == 408 else AdapterFailureReason.PROVIDER_UNAVAILABLE
                raise RetryableAdapterError(error, retry_after_seconds=retry_after, reason=reason)
            unknown_webhook = status == 404 and body.get("code") == 10015
            if unknown_webhook:
                self._unknown_webhook = credential
            if status == 401 or unknown_webhook:
                raise PermanentAdapterError(f"{error}. Check the webhook URL in {env}",
                                            reason=AdapterFailureReason.INVALID_CREDENTIALS)
            if status == 403:
                raise PermanentAdapterError(f"{error}. Check access to the configured channel or thread",
                                            reason=AdapterFailureReason.ACCESS_DENIED)
            if status == 404:
                raise PermanentAdapterError(f"{error}. Check the webhook and thread configuration",
                                            reason=AdapterFailureReason.CHAT_NOT_FOUND)
            raise PermanentAdapterError(error, reason=AdapterFailureReason.REQUEST_REJECTED)
