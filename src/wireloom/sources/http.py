"""Bounded HTTP retrieval for source adapters."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

from ..interfaces import AdapterFailureReason, PermanentAdapterError, RetryableAdapterError

_TIMEOUT_SECONDS = 10.0
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class RequestPaused(RetryableAdapterError):
    """The server asked the client to stop making requests for now."""


@dataclass(frozen=True, slots=True)
class Document:
    body: bytes
    url: str
    content_type: str | None
    status_code: int = 200
    retry_after: str | None = None


def open_client(
    transport: httpx.AsyncBaseTransport | None, *, user_agent: str = "Wireloom", follow_redirects: bool = True,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=transport,
        headers={"User-Agent": user_agent},
        timeout=_TIMEOUT_SECONDS,
        follow_redirects=follow_redirects,
        max_redirects=5,
    )


def retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            return float(int(value))
        retry_at = parsedate_to_datetime(value)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError):
        return None


async def download(client: httpx.AsyncClient, url: str, *, label: str, accept: str) -> Document:
    try:
        request = client.build_request("GET", url, headers={"Accept": accept})
    except httpx.InvalidURL:
        raise PermanentAdapterError(f"{label} has an invalid URL or redirect") from None
    return await send_document(client, request, label=label)


async def send_document(
    client: httpx.AsyncClient,
    request: httpx.Request,
    *,
    label: str,
    auth: httpx.Auth | None = None,
    on_response: Callable[[httpx.Response], None] | None = None,
    read_error_response: bool = False,
) -> Document:
    try:
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            response = await client.send(request, auth=auth, stream=True)
            try:
                if on_response is not None:
                    on_response(response)
                status = response.status_code
                retry_after = response.headers.get("Retry-After")
                if not response.is_success and not read_error_response:
                    message = f"{label} returned HTTP {status}"
                    if status == 429 or (status == 503 and retry_after is not None):
                        raise RequestPaused(message, retry_after_seconds=retry_after_seconds(retry_after))
                    if status == 408 or 500 <= status < 600:
                        raise RetryableAdapterError(message)
                    raise PermanentAdapterError(message)

                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                        raise PermanentAdapterError(f"{label} response exceeds the size limit")
                    body.extend(chunk)
                return Document(bytes(body), str(response.url), response.headers.get("Content-Type"), status, retry_after)
            finally:
                await response.aclose()
    except (TimeoutError, httpx.TimeoutException):
        raise RetryableAdapterError(f"{label} request timed out", reason=AdapterFailureReason.TIMEOUT) from None
    except (httpx.InvalidURL, httpx.UnsupportedProtocol, httpx.TooManyRedirects):
        raise PermanentAdapterError(f"{label} has an invalid URL or redirect") from None
    except httpx.RequestError:
        raise RetryableAdapterError(f"{label} request failed", reason=AdapterFailureReason.NETWORK_ERROR) from None
