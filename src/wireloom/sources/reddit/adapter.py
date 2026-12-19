"""Read Reddit listings using approved application-only Data API access."""

import json
import math
import os
import re
from datetime import datetime, timezone
from time import monotonic
from typing import Annotated

import httpx
from pydantic import Field, StringConstraints

from ...interfaces import FetchContext, FetchResult, PermanentAdapterError
from ...models import MetadataValue, NewsItem
from ...registry import AdapterOptions
from ..http import RequestPaused, open_client, retry_after_seconds, send_document
from ..normalize import plain_text, web_url

_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
_API = "https://oauth.reddit.com"
_WEB = "https://www.reddit.com"
_POST_ID = re.compile(r"[a-z0-9]+")
_BEARER_TOKEN = re.compile(r"[a-zA-Z0-9._~+/-]+=*")
_REMOVED_TEXT = {"[deleted]", "[removed]"}

EnvName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
SubredditName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_]+$")]
UserAgent = Annotated[str, StringConstraints(
    pattern=r"^[A-Za-z0-9_-]+:[A-Za-z0-9._-]+:[A-Za-z0-9._+-]+ \(by /u/[A-Za-z0-9_-]+\)$",
)]


class RedditOptions(AdapterOptions):
    subreddit: SubredditName
    limit: int = Field(default=30, ge=1, le=100)
    client_id_env: EnvName
    client_secret_env: EnvName
    user_agent: UserAgent


def _environment_value(name: str) -> str:
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise PermanentAdapterError(f"Set {name} using credentials for an approved Reddit Data API client")
    return value


def _nonnegative_number(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


class RedditRateLimits:
    """Share observed cooldowns across instances using the same OAuth client."""

    def __init__(self) -> None:
        self._blocked_until: dict[str, float] = {}

    def check(self, client_id: str) -> None:
        remaining = self._blocked_until.get(client_id, 0.0) - monotonic()
        if remaining > 0:
            raise RequestPaused("Reddit OAuth client is still rate limited", retry_after_seconds=remaining)
        self._blocked_until.pop(client_id, None)

    def observe(self, client_id: str, response: httpx.Response) -> None:
        reset = _nonnegative_number(response.headers.get("X-Ratelimit-Reset"))
        remaining = _nonnegative_number(response.headers.get("X-Ratelimit-Remaining"))
        retry = retry_after_seconds(response.headers.get("Retry-After"))
        paused = response.status_code == 429 or (response.status_code == 503 and retry is not None)
        wait = retry if paused else None
        if reset is not None and (paused or remaining == 0):
            wait = max(wait or 0.0, reset)
        if wait is not None and wait > 0:
            deadline = monotonic() + wait
            self._blocked_until[client_id] = max(deadline, self._blocked_until.get(client_id, 0.0))
        if paused:
            message = f"Reddit request paused (HTTP {response.status_code})"
            if wait is not None:
                message += f"; retry after {wait:g} seconds"
            raise RequestPaused(message, retry_after_seconds=wait)


def _publication_time(value: object) -> datetime | None:
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_post(
    child: object, *, source_id: str, subreddit: str, retrieved_at: datetime,
) -> NewsItem | None:
    if not isinstance(child, dict) or child.get("kind") != "t3" or not isinstance(child.get("data"), dict):
        return None
    post = child["data"]
    post_id = post.get("id")
    title = plain_text(post.get("title"))
    if not isinstance(post_id, str) or not _POST_ID.fullmatch(post_id) or title is None:
        return None
    if post.get("deleted") or post.get("removed") or post.get("removed_by_category"):
        return None
    if title in _REMOVED_TEXT or plain_text(post.get("selftext")) in _REMOVED_TEXT:
        return None

    permalink = post.get("permalink")
    discussion_url = web_url(f"{_WEB}{permalink}") if isinstance(permalink, str) and permalink.startswith("/r/") else None
    discussion_url = discussion_url or f"{_WEB}/comments/{post_id}/"
    metadata: dict[str, MetadataValue] = {
        "subreddit": plain_text(post.get("subreddit")) or subreddit,
        "fullname": f"t3_{post_id}",
        "permalink": discussion_url,
    }
    if (flair := plain_text(post.get("link_flair_text"))) is not None:
        metadata["flair"] = flair
    for field in ("is_self", "over_18", "spoiler", "stickied"):
        if type(post.get(field)) is bool:
            metadata[field] = post[field]

    metrics = {}
    if type(post.get("score")) is int:
        metrics["score"] = post["score"]
    if type(post.get("num_comments")) is int and post["num_comments"] >= 0:
        metrics["comment_count"] = post["num_comments"]

    return NewsItem(
        source_id=source_id,
        provider="reddit",
        provider_item_id=post_id,
        title=title,
        url=web_url(post.get("url")) or discussion_url,
        item_type="post",
        published_at=_publication_time(post.get("created_utc")),
        retrieved_at=retrieved_at,
        metrics=metrics,
        metadata=metadata,
    )


class RedditSource:
    def __init__(
        self,
        options: RedditOptions,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limits: RedditRateLimits | None = None,
    ) -> None:
        self.options = options
        self.transport = transport
        self.rate_limits = rate_limits if rate_limits is not None else RedditRateLimits()

    async def _request_json(
        self,
        client: httpx.AsyncClient,
        request: httpx.Request,
        *,
        client_id: str,
        label: str,
        auth: httpx.Auth | None = None,
    ) -> object:
        self.rate_limits.check(client_id)

        def check_response(response: httpx.Response) -> None:
            self.rate_limits.observe(client_id, response)
            status = response.status_code
            if auth is not None and status in (400, 401, 403):
                raise PermanentAdapterError(
                    f"Reddit OAuth token request was rejected (HTTP {status}); check the approved client credentials"
                )
            if auth is None and status in (401, 403, 404):
                raise PermanentAdapterError(
                    f"{label} is unavailable (HTTP {status}); check the subreddit and the app's approved read access"
                )

        document = await send_document(client, request, label=label, auth=auth, on_response=check_response)
        try:
            return json.loads(document.body)
        except (ValueError, RecursionError):
            raise PermanentAdapterError(f"{label} returned invalid JSON") from None

    async def fetch(self, context: FetchContext, /) -> FetchResult:
        options = self.options
        client_id = _environment_value(options.client_id_env)
        secret = _environment_value(options.client_secret_env)
        async with open_client(self.transport, user_agent=options.user_agent, follow_redirects=False) as client:
            token_request = client.build_request(
                "POST", _TOKEN_URL, headers={"Accept": "application/json"}, data={"grant_type": "client_credentials"},
            )
            token_response = await self._request_json(
                client, token_request, client_id=client_id, label="Reddit OAuth token request",
                auth=httpx.BasicAuth(client_id, secret),
            )
            if not isinstance(token_response, dict):
                raise PermanentAdapterError("Reddit OAuth token response was invalid")
            if token_response.get("error"):
                raise PermanentAdapterError("Reddit OAuth authentication was rejected; check the approved client credentials")
            token = token_response.get("access_token")
            token_type = token_response.get("token_type")
            if (not isinstance(token, str) or not _BEARER_TOKEN.fullmatch(token)
                    or not isinstance(token_type, str) or token_type.lower() != "bearer"):
                raise PermanentAdapterError("Reddit OAuth token response had no valid Bearer token")

            listing_request = client.build_request(
                "GET", f"{_API}/r/{options.subreddit}/new",
                params={"limit": options.limit, "raw_json": 1},
                headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            )
            label = f"Reddit r/{options.subreddit} listing"
            listing = await self._request_json(client, listing_request, client_id=client_id, label=label)
            retrieved_at = datetime.now(timezone.utc)

        data = listing.get("data") if isinstance(listing, dict) else None
        children = data.get("children") if isinstance(data, dict) else None
        if not isinstance(children, list):
            raise PermanentAdapterError(f"{label} did not contain a post listing")

        items = []
        for child in children[:options.limit]:
            item = _normalize_post(child, source_id=context.source_id, subreddit=options.subreddit,
                                   retrieved_at=retrieved_at)
            if item is not None:
                items.append(item)
        return FetchResult(items=tuple(items))
