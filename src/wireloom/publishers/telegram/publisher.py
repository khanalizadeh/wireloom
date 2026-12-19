"""Send normalized items through Telegram's outbound Bot API."""

import json
import logging
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from time import monotonic

import httpx
from pydantic import Field, field_validator

from ...interfaces import AdapterFailureReason, DeliveryReceipt, PermanentAdapterError, PublishContext, RetryableAdapterError
from ...models import NewsItem
from ...registry import AdapterOptions
from ...sources.http import Document, RequestPaused, open_client, retry_after_seconds, send_document
from .format import TelegramFormat, format_digest, format_message

_API = "https://api.telegram.org"
_TOKEN = re.compile(r"[0-9]+:[A-Za-z0-9_-]+")
_TOKEN_IN_URL = re.compile(r"(?<=https://api\.telegram\.org/bot)[^/\s]+(?=/)")
_CHAT_HANDLE = re.compile(r"@[A-Za-z0-9_]+")
_NUMERIC_CHAT_ID = re.compile(r"-?[0-9]{1,16}")
_MAX_CHAT_ID = (1 << 52) - 1


class TelegramOptions(AdapterOptions):
    token_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    chat_id: int | str
    format: TelegramFormat = Field(default_factory=TelegramFormat)

    @field_validator("chat_id", mode="before")
    @classmethod
    def destination(cls, value: object) -> int | str:
        if isinstance(value, str):
            if _CHAT_HANDLE.fullmatch(value):
                return value
            if not _NUMERIC_CHAT_ID.fullmatch(value):
                raise ValueError("Expected a numeric chat ID or an @username")
            value = int(value)
        if type(value) is not int or value == 0 or abs(value) > _MAX_CHAT_ID:
            raise ValueError("Expected a nonzero Telegram chat ID within the 52-bit range")
        return value


@contextmanager
def _redact_request_logs() -> Iterator[None]:
    # HTTPX logs request URLs at INFO. Bot API paths contain the credential.
    logger = logging.getLogger("httpx")

    def redact(record: logging.LogRecord) -> bool:
        message = record.getMessage()
        sanitized = _TOKEN_IN_URL.sub("[redacted]", message)
        if sanitized != message:
            record.msg = sanitized
            record.args = ()
        return True

    logger.addFilter(redact)
    try:
        yield
    finally:
        logger.removeFilter(redact)


def _receipt(document: Document, label: str) -> DeliveryReceipt:
    try:
        body = json.loads(document.body)
    except (ValueError, RecursionError):
        body = None
    body = body if isinstance(body, dict) else {}
    status = document.status_code
    if 200 <= status < 300:
        if body.get("ok") is True and isinstance(result := body.get("result"), dict):
            message_id = result.get("message_id")
            return DeliveryReceipt(remote_id=str(message_id) if type(message_id) is int and message_id > 0 else None)
        code = body.get("error_code")
        if body.get("ok") is not False or type(code) is not int or not 400 <= code < 600:
            raise RetryableAdapterError(
                f"{label} returned an invalid sendMessage response; delivery is unconfirmed",
                reason=AdapterFailureReason.INVALID_RESPONSE,
            )
        status = code

    parameters = body.get("parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    error = f"{label} rejected sendMessage (code {status})"
    if status == 429:
        wait = retry_after_seconds(document.retry_after)
        delay = parameters.get("retry_after")
        if type(delay) is int and delay >= 0:
            body_wait = retry_after_seconds(str(delay))
            if body_wait is not None:
                wait = max(wait or 0.0, body_wait)
        hint = f"; retry after {wait:g} seconds" if wait is not None else ""
        raise RequestPaused(f"{error}: Telegram rate limit reached{hint}", retry_after_seconds=wait,
                            reason=AdapterFailureReason.RATE_LIMITED)
    if status == 408 or 500 <= status < 600:
        reason = AdapterFailureReason.TIMEOUT if status == 408 else AdapterFailureReason.PROVIDER_UNAVAILABLE
        raise RetryableAdapterError(error, retry_after_seconds=retry_after_seconds(document.retry_after), reason=reason)
    if status in (401, 404):
        raise PermanentAdapterError(f"{error}; check the Telegram bot token", reason=AdapterFailureReason.INVALID_CREDENTIALS)
    if status == 403:
        raise PermanentAdapterError(f"{error}; check that the bot can post to the configured chat",
                                    reason=AdapterFailureReason.ACCESS_DENIED)
    if status == 400:
        migration = parameters.get("migrate_to_chat_id")
        if type(migration) is int and 0 < abs(migration) <= _MAX_CHAT_ID:
            raise PermanentAdapterError(f"{error}; the group migrated, update chat_id to {migration}",
                                        reason=AdapterFailureReason.DESTINATION_MOVED)
        # Match the known response and use a local message for both CLI modes.
        description = body.get("description")
        if isinstance(description, str) and description.strip().casefold() in {"bad request: chat not found", "chat not found"}:
            raise PermanentAdapterError(f"{error}; chat not found, check chat_id and bot access",
                                        reason=AdapterFailureReason.CHAT_NOT_FOUND)
        raise PermanentAdapterError(f"{error}; check chat_id, bot access, and message content",
                                    reason=AdapterFailureReason.REQUEST_REJECTED)
    raise PermanentAdapterError(error, reason=AdapterFailureReason.REQUEST_REJECTED)


class TelegramRateLimits:
    """Share Telegram flood-control waits between destinations of the same bot."""

    def __init__(self) -> None:
        self._blocked_until: dict[str, float] = {}

    def check(self, bot_id: str) -> None:
        deadline = self._blocked_until.get(bot_id)
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining > 0:
                raise RequestPaused("Telegram bot flood-control wait is still active", retry_after_seconds=remaining,
                                    reason=AdapterFailureReason.RATE_LIMITED)
            del self._blocked_until[bot_id]

    def defer(self, bot_id: str, delay: float | None) -> None:
        if delay is not None and delay > 0:
            deadline = monotonic() + delay
            previous = self._blocked_until.get(bot_id, deadline)
            self._blocked_until[bot_id] = max(previous, deadline)


class TelegramPublisher:
    def __init__(
        self, options: TelegramOptions, *, transport: httpx.AsyncBaseTransport | None = None,
        rate_limits: TelegramRateLimits | None = None,
    ) -> None:
        self.options = options
        self.transport = transport
        self.rate_limits = rate_limits if rate_limits is not None else TelegramRateLimits()

    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        return await self._send(format_message(item, self.options.format), context.publisher_id)

    async def publish_digest(
        self, entries: Sequence[tuple[NewsItem, PublishContext]], /,
    ) -> DeliveryReceipt:
        message = format_digest([item for item, _ in entries], self.options.format)
        return await self._send(message, entries[0][1].publisher_id)

    async def _send(self, message: dict[str, object], publisher_id: str) -> DeliveryReceipt:
        token = os.environ.get(self.options.token_env, "").strip()
        if not _TOKEN.fullmatch(token):
            raise PermanentAdapterError(f"Set {self.options.token_env} to a valid Telegram bot token from BotFather",
                                        reason=AdapterFailureReason.INVALID_CREDENTIALS)

        bot_id = token.split(":", 1)[0]
        self.rate_limits.check(bot_id)
        label = f"Telegram publisher {publisher_id!r}"
        payload = {"chat_id": self.options.chat_id, **message}
        with _redact_request_logs():
            async with open_client(self.transport, follow_redirects=False) as client:
                request = client.build_request("POST", f"{_API}/bot{token}/sendMessage", json=payload)
                response = await send_document(client, request, label=label, read_error_response=True)
        try:
            return _receipt(response, label)
        except RequestPaused as error:
            self.rate_limits.defer(bot_id, error.retry_after_seconds)
            raise
