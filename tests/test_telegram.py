import asyncio
import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import yaml

from wireloom.cli import main
from wireloom.config import ConfigError, parse_config
from wireloom.interfaces import AdapterFailureReason, PermanentAdapterError, PublishContext, RetryableAdapterError
from wireloom.models import NewsItem
from wireloom.publishers.telegram import TelegramOptions, TelegramPublisher
from wireloom.publishers.telegram import publisher as telegram
from wireloom.sources.http import open_client

_TOKEN_ENV = "WIRELOOM_TELEGRAM_TOKEN"
_FIXTURE_TOKEN = "123456:fixture-only_token"
_EXAMPLE = Path(__file__).parents[1] / "examples" / "telegram.yaml"


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setenv(_TOKEN_ENV, _FIXTURE_TOKEN)
    return TelegramOptions(token_env=_TOKEN_ENV, chat_id="@technology")


@pytest.fixture
def item(now):
    return NewsItem(
        source_id="fixture_news", provider="fixture", provider_item_id="story-1",
        title="Python < & _ * 🚀", url="https://example.test/article?a=1&b=2",
        item_type="story", retrieved_at=now,
    )


def _send(options, item, handler):
    publisher = TelegramPublisher(options, transport=httpx.MockTransport(handler))
    return asyncio.run(publisher.publish(item, PublishContext(feed_id="preview", publisher_id="technology")))


def _entity_text(message, entity):
    start = entity["offset"] * 2
    stop = start + entity["length"] * 2
    return message.encode("utf-16-le")[start:stop].decode("utf-16-le")


def test_sends_formatted_message_and_returns_provider_receipt(options, item, caplog):
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == f"https://api.telegram.org/bot{_FIXTURE_TOKEN}/sendMessage"
        payload = json.loads(request.content)
        assert payload["chat_id"] == "@technology"
        assert payload["text"] == f"{item.title}\n\nSource: fixture_news\nOriginal link"
        assert "parse_mode" not in payload
        title, link = payload["entities"]
        assert title["type"] == "bold" and _entity_text(payload["text"], title) == item.title
        assert link["type"] == "text_link" and _entity_text(payload["text"], link) == "Original link"
        assert link["url"] == item.url
        assert payload["link_preview_options"] == {"is_disabled": True}
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    with caplog.at_level(logging.INFO, logger="httpx"):
        receipt = _send(options, item, handle)

    assert receipt.remote_id == "42"
    assert _FIXTURE_TOKEN not in caplog.text
    assert "/bot[redacted]/sendMessage" in caplog.text


def test_long_unicode_title_keeps_attribution_and_original_link(options, item):
    long_item = replace(item, title="🚀" * 5000, url=f"https://example.test/{'x' * 2000}?page=1")
    options = TelegramOptions(token_env=_TOKEN_ENV, chat_id="-1001234567890")

    def handle(request):
        payload = json.loads(request.content)
        text = payload["text"]
        assert payload["chat_id"] == -1001234567890
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        assert text.endswith("…\n\nSource: fixture_news\nOriginal link")
        title, link = payload["entities"]
        assert _entity_text(text, title).endswith("…")
        assert _entity_text(text, link) == "Original link"
        assert link["url"] == long_item.url
        return httpx.Response(200, json={"ok": True, "result": {}})

    assert _send(options, long_item, handle).remote_id is None


def test_full_digest_preserves_links_and_fits_one_telegram_message(options, item):
    context = PublishContext(feed_id="news", publisher_id="telegram")
    links = [{"field": f"metadata.link{index}", "label": "🗞️" * 24} for index in range(8)]
    options = TelegramOptions(token_env=options.token_env, chat_id=options.chat_id, format={"links": links})
    entries = [
        (replace(item, title="🚀" * 5000, source_id="🧪" * 500,
                 metadata={f"link{i}": f"https://example.test/{number}/{i}" for i in range(8)}), context)
        for number in range(10)
    ]
    messages = []

    def handle(request):
        payload = json.loads(request.content)
        messages.append(payload)
        text = payload["text"]
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        assert sum(entity["type"] == "bold" for entity in payload["entities"]) == 10
        urls = []
        for entity in payload["entities"]:
            assert _entity_text(text, entity)
            if entity["type"] == "text_link":
                urls.append(entity["url"])
        assert urls == [f"https://example.test/{number}/{i}" for number in range(10) for i in range(8)]
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    publisher = TelegramPublisher(options, transport=httpx.MockTransport(handle))
    assert asyncio.run(publisher.publish_digest(entries)).remote_id == "42"
    assert len(messages) == 1


def test_missing_title_and_link_are_omitted(options, item):
    def handle(request):
        payload = json.loads(request.content)
        assert payload["text"] == "Source: fixture_news"
        assert payload["entities"] == []
        return httpx.Response(200, json={"ok": True, "result": {}})

    _send(options, replace(item, title="  ", url=""), handle)


@pytest.mark.parametrize("value", [None, "invalid/route"])
def test_missing_or_malformed_token_stops_before_http(options, item, monkeypatch, value):
    if value is None:
        monkeypatch.delenv(_TOKEN_ENV)
    else:
        monkeypatch.setenv(_TOKEN_ENV, value)

    def handle(request):
        pytest.fail("A missing or malformed bot token must prevent the request")

    with pytest.raises(PermanentAdapterError, match=_TOKEN_ENV) as error:
        _send(options, item, handle)
    assert "invalid/route" not in str(error.value)


@pytest.mark.parametrize(("field", "value"), [
    ("token_env", "bot-secret:1234"), ("chat_id", "https://t.me/preview"),
    ("chat_id", "@"), ("chat_id", True), ("chat_id", 0), ("chat_id", 1 << 60),
])
def test_config_validation_reports_invalid_publisher_options(field, value):
    content = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    content["publishers"]["technology_telegram"]["options"][field] = value
    with pytest.raises(ConfigError, match=rf"publishers\.technology_telegram\.options\.{field}:"):
        parse_config(yaml.safe_dump(content))


@pytest.mark.parametrize(("status", "code", "parameters", "message", "reason"), [
    (401, 401, {}, "check the Telegram bot token", AdapterFailureReason.INVALID_CREDENTIALS),
    (403, 403, {}, "bot can post to the configured chat", AdapterFailureReason.ACCESS_DENIED),
    (200, 400, {}, "check chat_id", AdapterFailureReason.REQUEST_REJECTED),
    (400, 400, {"migrate_to_chat_id": -1001234567890}, "update chat_id to -1001234567890",
     AdapterFailureReason.DESTINATION_MOVED),
])
def test_rejections_include_actionable_errors_and_hide_raw_response(options, item, status, code, parameters, message, reason):
    def handle(request):
        return httpx.Response(status, json={
            "ok": False, "error_code": code, "description": f"Echoed token {_FIXTURE_TOKEN}",
            "parameters": parameters,
        })

    with pytest.raises(PermanentAdapterError, match=message) as error:
        _send(options, item, handle)
    assert "technology" in str(error.value)
    assert _FIXTURE_TOKEN not in str(error.value)
    assert error.value.reason == reason


@pytest.mark.parametrize(("status", "body", "headers", "wait"), [
    (429, {"ok": False, "error_code": 429, "parameters": {"retry_after": 42}}, {"Retry-After": "2"}, 42),
    (429, {}, {"Retry-After": "15"}, 15),
    (200, {"ok": False, "error_code": 429, "parameters": {"retry_after": 8}}, {}, 8),
    (503, {}, {"Retry-After": "20"}, 20),
])
def test_rate_and_server_errors_preserve_wait_hints_without_resending(options, item, status, body, headers, wait):
    requests = []

    def handle(request):
        requests.append(request.method)
        return httpx.Response(status, headers=headers, json=body)

    with pytest.raises(RetryableAdapterError) as error:
        _send(options, item, handle)
    assert error.value.retry_after_seconds == wait
    assert requests == ["POST"]


def test_timeouts_are_reported_without_resending_or_exposing_token(options, item):
    requests = []

    def handle(request):
        requests.append(request.method)
        raise httpx.ReadTimeout(f"Timed out requesting {request.url}", request=request)

    with pytest.raises(RetryableAdapterError, match="timed out") as error:
        _send(options, item, handle)

    assert _FIXTURE_TOKEN not in str(error.value)
    assert error.value.reason == AdapterFailureReason.TIMEOUT
    assert requests == ["POST"]


def test_flood_control_wait_is_shared_by_the_same_bot_only(options, item, monkeypatch):
    from wireloom.config import default_registry

    monkeypatch.setenv("OTHER_TELEGRAM_TOKEN", "654321:other_fixture-token")
    clock = 100.0
    requests = []
    monkeypatch.setattr(telegram, "monotonic", lambda: clock)

    def handle(request):
        requests.append(json.loads(request.content)["chat_id"])
        if len(requests) == 1:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 10}})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    monkeypatch.setattr(telegram, "open_client", lambda _, **kw: open_client(httpx.MockTransport(handle), **kw))
    registry = default_registry()
    first = registry.publishers.build("telegram", options.model_dump())
    second = registry.publishers.build("telegram", {"token_env": _TOKEN_ENV, "chat_id": "@second"})
    other_bot = registry.publishers.build("telegram", {"token_env": "OTHER_TELEGRAM_TOKEN", "chat_id": "@other"})
    context = PublishContext(feed_id="preview", publisher_id="destination")

    with pytest.raises(RetryableAdapterError):
        asyncio.run(first.publish(item, context))
    with pytest.raises(RetryableAdapterError, match="wait is still active") as error:
        asyncio.run(second.publish(item, context))
    assert error.value.retry_after_seconds == 10
    assert asyncio.run(other_bot.publish(item, context)).remote_id == "42"
    assert requests == ["@technology", "@other"]

    clock += 10
    assert asyncio.run(second.publish(item, context)).remote_id == "42"
    assert requests[-1] == "@second"


def test_unconfirmed_response_is_a_failure(options, item):
    with pytest.raises(RetryableAdapterError, match="delivery is unconfirmed"):
        _send(options, item, lambda _: httpx.Response(200, content=b"unexpected response"))


def test_token_bearing_request_does_not_follow_redirects(options, item):
    def handle(request):
        assert request.url.host == "api.telegram.org"
        return httpx.Response(302, headers={"Location": "https://example.test/other"})

    with pytest.raises(PermanentAdapterError, match="code 302"):
        _send(options, item, handle)


@pytest.fixture
def example_config(tmp_path):
    settings = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    database = tmp_path / "telegram.sqlite3"
    settings["storage"]["path"] = str(database)
    config = tmp_path / "telegram.yaml"
    config.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    return config, database


def test_cli_separates_destination_history_and_retries_only_the_failure(options, example_config, monkeypatch, capsys):
    config, database = example_config
    requested = []
    second_chat_available = False

    def handle(request):
        chat_id = json.loads(request.content)["chat_id"]
        requested.append(chat_id)
        if chat_id == "@your_general_channel" and not second_chat_available:
            return httpx.Response(403, json={"ok": False, "error_code": 403})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(requested)}})

    def mocked_client(transport, **kwargs):
        return open_client(httpx.MockTransport(handle), **kwargs)

    def history():
        with closing(sqlite3.connect(database)) as connection:
            return connection.execute(
                "SELECT destination_id, status, remote_id, error_type FROM delivery_attempts ORDER BY id"
            ).fetchall()

    monkeypatch.setattr(telegram, "open_client", mocked_client)
    command = ["run", "--config", str(config)]
    assert main(command) == 1
    initial = [
        ("technology_telegram", "succeeded", "1", None),
        ("general_telegram", "failed", None, "PermanentAdapterError"),
    ]
    assert history() == initial
    first = capsys.readouterr()
    assert "general_telegram" in first.err and first.out == ""

    second_chat_available = True
    assert main(command) == 0
    assert capsys.readouterr().out.startswith("[console] preview: Python on Linux")
    assert history() == initial + [
        ("general_telegram", "succeeded", "3", None), ("console", "succeeded", None, None),
    ]
    assert main(command) == 0
    assert requested == ["@your_technology_channel", "@your_general_channel", "@your_general_channel"]


def test_cli_dry_run_needs_no_tokens_or_http_clients(example_config, monkeypatch, capsys):
    config, database = example_config
    monkeypatch.delenv(_TOKEN_ENV, raising=False)

    def forbidden_client(*args, **kwargs):
        pytest.fail("Dry-run constructed a Telegram HTTP client")

    monkeypatch.setattr(telegram, "open_client", forbidden_client)
    assert main(["run", "--config", str(config), "--dry-run"]) == 0
    assert "Dry run: 3 planned deliveries" in capsys.readouterr().out
    assert not database.exists()

@pytest.mark.parametrize("has_article", [True, False])
def test_article_publisher_uses_feed_content_and_ignores_summary(options, now, has_article):
    from wireloom.sources.http import Document
    from wireloom.sources.rss.adapter import _parse_feed

    body = "News & analysis. " * 300
    content = (
        f"<content:encoded><![CDATA[<p>{body.replace('&', '&amp;')}</p>"
        "<p>Final paragraph.</p>]]></content:encoded>"
        if has_article else ""
    )
    feed = f"""<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/">
      <channel><title>News</title><item>
      <title>News &amp; analysis</title><link>https://example.test/article</link>
      <description>Only an excerpt.</description>{content}
      </item></channel></rss>"""
    document = Document(feed.encode(), "https://example.test/feed", "application/rss+xml")
    (item,) = _parse_feed(document, "news", "rss", now).items

    def handle(request):
        payload = json.loads(request.content)
        assert payload["chat_id"] == "@technology"
        assert "Only an excerpt." not in request.content.decode()
        if has_article:
            assert request.url.path.endswith("/sendRichMessage")
            assert payload["rich_message"]["html"] == (
                '<p><b>News &amp; analysis</b></p>'
                '<p><a href="https://example.test/article">Original link</a></p>'
                '<details><summary>Read full article</summary>'
                f"<p>{body.replace('&', '&amp;')}</p><p>Final paragraph.</p></details>"
            )
        else:
            assert request.url.path.endswith("/sendMessage")
            assert payload["text"] == "News & analysis\n\nOriginal link"
            assert payload["entities"][-1]["url"] == item.url
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    article_options = telegram.TelegramArticleOptions(token_env=options.token_env, chat_id=options.chat_id)
    publisher = telegram.TelegramArticlePublisher(article_options, transport=httpx.MockTransport(handle))
    context = PublishContext(feed_id="news", publisher_id="telegram-article")
    assert asyncio.run(publisher.publish(item, context)).remote_id == "42"


@pytest.mark.parametrize("include_images", [True, False])
@pytest.mark.parametrize("include_inline_links", [True, False])
def test_article_body_keeps_formatting_with_independent_media_toggles(item, include_images, include_inline_links):
    from wireloom.publishers.telegram.article import format_article_body

    article = replace(item, article_html=(
        '<h2>Section</h2><p><strong>Bold</strong> and <em>emphasis</em> '
        '<a href="/reference">reference</a><img src="/photo.jpg">'
        '<a href="javascript:invalid">invalid link</a></p>'
        '<ul><li>List item</li></ul>'
    ))
    html = format_article_body(article, include_images=include_images, include_inline_links=include_inline_links)
    assert '<h2>Section</h2>' in html
    assert '<strong>Bold</strong> and <em>emphasis</em>' in html
    assert '<ul><li>List item</li></ul>' in html
    assert ('</p><img src="https://example.test/photo.jpg"><p>' in html) == include_images
    assert ('<a href="https://example.test/reference">reference</a>' in html) == include_inline_links
    assert "reference" in html
    assert "invalid link" in html
    assert "javascript:" not in html
