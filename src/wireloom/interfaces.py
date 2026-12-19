"""Structural contracts for adapters and processors."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from .models import MetadataValue, NewsItem


class AdapterFailureReason(StrEnum):
    """Known failure categories that can be shared in structured logs."""

    ACCESS_DENIED = "access_denied"
    CHAT_NOT_FOUND = "chat_not_found"
    DESTINATION_MOVED = "destination_moved"
    INVALID_CREDENTIALS = "invalid_credentials"
    INVALID_RESPONSE = "invalid_response"
    NETWORK_ERROR = "network_error"
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    RATE_LIMITED = "rate_limited"
    REQUEST_REJECTED = "request_rejected"
    TIMEOUT = "timeout"


class AdapterError(Exception):
    """An adapter operation failed. Messages must be safe to log."""

    reason: AdapterFailureReason | None = None

    def __init__(self, message: str = "", *, reason: AdapterFailureReason | None = None) -> None:
        super().__init__(message)
        self.reason = reason


class RetryableAdapterError(AdapterError):
    def __init__(
        self, message: str, *, retry_after_seconds: float | None = None,
        reason: AdapterFailureReason | None = None,
    ) -> None:
        super().__init__(message, reason=reason)
        self.retry_after_seconds = retry_after_seconds


class PermanentAdapterError(AdapterError):
    """Retrying the same operation will not resolve this failure."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FetchContext:
    """Source identity, poll time, and the last saved replacement state."""
    source_id: str
    now: datetime
    state: Mapping[str, MetadataValue] = field(default_factory=dict)


@dataclass(frozen=True, slots=True, kw_only=True)
class FetchResult:
    """Items, optional JSON-compatible replacement state, and an optional poll delay.

    State survives restarts for the same source ID and adapter type. Use it for
    resumable retrieval, without credentials or other sensitive values.
    """

    items: tuple[NewsItem, ...]
    state: Mapping[str, MetadataValue] | None = None
    retry_after_seconds: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProcessContext:
    feed_id: str
    now: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class PublishContext:
    feed_id: str
    publisher_id: str


@dataclass(frozen=True, slots=True, kw_only=True)
class DeliveryReceipt:
    remote_id: str | None = None


class Source(Protocol):
    async def fetch(self, context: FetchContext, /) -> FetchResult:
        """Retrieve and normalize a batch for one source instance."""
        ...


class Processor(Protocol):
    def process(self, items: Sequence[NewsItem], context: ProcessContext, /) -> Sequence[NewsItem]:
        """Return the filtered, ordered, or transformed items for one feed."""
        ...


class Publisher(Protocol):
    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        """Format and deliver one item to the configured destination."""
        ...


class DigestPublisher(Publisher, Protocol):
    async def publish_digest(
        self, entries: Sequence[tuple[NewsItem, PublishContext]], /,
    ) -> DeliveryReceipt:
        """Deliver all entries in one operation with a shared receipt."""
        ...
