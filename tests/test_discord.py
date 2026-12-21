import asyncio
import json
import logging

import httpx
import pytest

from wireloom.interfaces import AdapterFailureReason, PermanentAdapterError, PublishContext, RetryableAdapterError
from wireloom.models import NewsItem
from wireloom.publishers.discord import DiscordOptions, DiscordPublisher, DiscordRateLimits

_ENV = "WIRELOOM_DISCORD_WEBHOOK_URL"
_URL = "https://discord.com/api/webhooks/123456789012345678/fixture-only_secret"
_CONTEXT = PublishContext(feed_id="news", publisher_id="discord")


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setenv(_ENV, _URL)
    return DiscordOptions(webhook_url_env=_ENV, thread_id="234567890123456789")


@pytest.fixture
def item(now):
    return NewsItem(
        source_id="fixture", provider="fixture", title="@everyone " + "🚀" * 256,
        summary="a" * 4097, url="https://example.test/article", item_type="story", retrieved_at=now,
    )


def test_sends_confirmed_embed_without_mentions_or_secret_logging(options, item, caplog):
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == _URL.replace("/api/", "/api/v10/") + "?wait=true&thread_id=" + options.thread_id
        assert "authorization" not in request.headers
        payload = json.loads(request.content)
        assert payload["allowed_mentions"] == {"parse": []}
        (embed,) = payload["embeds"]
        assert embed["url"] == item.url
        assert embed["title"].startswith("@everyone")
        assert embed["title"].endswith("…")
        assert len(embed["title"].encode("utf-16-le")) <= 512
        assert len(embed["description"]) == 4096
        return httpx.Response(200, json={"id": "345678901234567890"})

    publisher = DiscordPublisher(options, transport=httpx.MockTransport(handle))
    with caplog.at_level(logging.INFO, logger="httpx"):
        receipt = asyncio.run(publisher.publish(item, _CONTEXT))
    assert receipt.remote_id == "345678901234567890"
    assert "[redacted]" in caplog.text
    assert "fixture-only_secret" not in caplog.text


def test_fractional_global_limit_blocks_other_webhooks_before_request(options, item, monkeypatch):
    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "9.25"}, json={"retry_after": 9.5, "global": True})

    def unexpected(request):
        pytest.fail("A global limit must block other webhooks")

    limits = DiscordRateLimits()
    first = DiscordPublisher(options, transport=httpx.MockTransport(limited), rate_limits=limits)
    monkeypatch.setenv("SECOND_WEBHOOK", "https://discord.com/api/webhooks/456789012345678901/another_secret")
    second = DiscordPublisher(DiscordOptions(webhook_url_env="SECOND_WEBHOOK"),
                              transport=httpx.MockTransport(unexpected), rate_limits=limits)

    async def publish():
        with pytest.raises(RetryableAdapterError) as first_error:
            await first.publish(item, _CONTEXT)
        assert first_error.value.reason == AdapterFailureReason.RATE_LIMITED
        assert first_error.value.retry_after_seconds == 9.5
        with pytest.raises(RetryableAdapterError, match="still active") as second_error:
            await second.publish(item, _CONTEXT)
        assert 5 < second_error.value.retry_after_seconds <= 9.5

    asyncio.run(publish())


@pytest.mark.parametrize(("status", "reason"), [
    (204, AdapterFailureReason.INVALID_RESPONSE),
    (503, AdapterFailureReason.PROVIDER_UNAVAILABLE),
    (403, AdapterFailureReason.ACCESS_DENIED),
    (302, AdapterFailureReason.REQUEST_REJECTED),
])
def test_unconfirmed_responses_fail_without_following_redirects(options, item, status, reason):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers={"Location": "https://example.test/redirect"})

    publisher = DiscordPublisher(options, transport=httpx.MockTransport(handle))
    error_type = RetryableAdapterError if status in {204, 503} else PermanentAdapterError
    with pytest.raises(error_type) as error:
        asyncio.run(publisher.publish(item, _CONTEXT))
    assert error.value.reason == reason
    assert len(requests) == 1


def test_rejects_non_discord_url_before_sending(options, item, monkeypatch):
    monkeypatch.setenv(_ENV, _URL.replace("discord.com", "discord.com.example.test"))

    def unexpected(request):
        pytest.fail("Only a Discord webhook URL may be used")

    publisher = DiscordPublisher(options, transport=httpx.MockTransport(unexpected))
    with pytest.raises(PermanentAdapterError) as error:
        asyncio.run(publisher.publish(item, _CONTEXT))
    assert error.value.reason == AdapterFailureReason.INVALID_CREDENTIALS
    assert "fixture-only_secret" not in str(error.value)
