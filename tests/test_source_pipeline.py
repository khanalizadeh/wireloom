import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from shutil import copytree

import httpx
import pytest
import yaml

from wireloom.cli import main
from wireloom.config import ConfigError, parse_config
from wireloom.publishers.telegram import publisher as telegram
from wireloom.sources.hackernews import adapter as hackernews
from wireloom.sources.http import open_client
from wireloom.sources.rss import adapter as rss

_EXAMPLE = Path(__file__).parents[1] / "examples" / "sources.yaml"


def test_split_hn_example_filters_posts_and_uses_configured_telegram_links(tmp_path, monkeypatch):
    example = _EXAMPLE.parent / "hn-to-telegram"
    config = copytree(example, tmp_path / "deployment") / "wireloom.yaml"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WIRELOOM_TELEGRAM_TOKEN", "123456:fixture_only")
    messages = []

    def handle(request):
        if request.url.host == "hacker-news.firebaseio.com":
            if request.url.path == "/v0/topstories.json":
                return httpx.Response(200, json=[1, 2, 3])
            item_id = int(request.url.path.removeprefix("/v0/item/").removesuffix(".json"))
            post = {"id": item_id, "type": "story", "title": f"HN story {item_id} 🚀", "score": 48 + item_id}
            if item_id != 3:
                post["url"] = f"https://example.test/article/{item_id}"
            return httpx.Response(200, json=post)
        assert request.url.host == "api.telegram.org"
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(messages)}})

    def mocked_client(transport, **kwargs):
        return open_client(httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(hackernews, "open_client", mocked_client)
    monkeypatch.setattr(telegram, "open_client", mocked_client)

    assert main(["run", "--config", str(config)]) == 0

    assert [payload["text"] for payload in messages] == [
        "HN story 2 🚀\n\nArticle\nDiscussion", "HN story 3 🚀\n\nArticle",
    ]
    assert [[entity["url"] for entity in payload["entities"] if entity["type"] == "text_link"]
            for payload in messages] == [
        ["https://example.test/article/2", "https://news.ycombinator.com/item?id=2"],
        ["https://news.ycombinator.com/item?id=3"],
    ]
    for payload in messages:
        text = payload["text"].encode("utf-16-le")
        labels = [text[entity["offset"] * 2:(entity["offset"] + entity["length"]) * 2].decode("utf-16-le")
                  for entity in payload["entities"] if entity["type"] == "text_link"]
        assert labels == payload["text"].split("\n\n", 1)[1].splitlines()


def test_combined_adapters_fetch_filter_store_and_publish_through_cli(tmp_path, monkeypatch, capsys):
    current_time = datetime.now(timezone.utc)
    feed_fixture = Path(__file__).parent / "fixtures" / "engineering-rss.xml"
    feed = feed_fixture.read_bytes().replace(
        b"Sat, 19 Dec 2026 10:45:00 +0200", format_datetime(current_time).encode("ascii"),
    )
    requested = []

    def handle(request):
        requested.append(str(request.url))
        if request.url.host == "hacker-news.firebaseio.com":
            if request.url.path == "/v0/topstories.json":
                return httpx.Response(200, json=[1, 2])
            item_id = int(request.url.path.removeprefix("/v0/item/").removesuffix(".json"))
            assert item_id in (1, 2)
            return httpx.Response(200, json={
                "id": item_id, "type": "story", "title": f"HN story {item_id}",
                "url": f"https://example.test/hn/{item_id}",
                "time": int(current_time.timestamp()), "score": 150 if item_id == 1 else 99,
            })
        assert str(request.url) == "https://example.org/engineering.xml"
        return httpx.Response(200, headers={"Content-Type": "application/rss+xml"}, content=feed)

    def mocked_client(transport):
        return open_client(httpx.MockTransport(handle))

    monkeypatch.setattr(hackernews, "open_client", mocked_client)
    monkeypatch.setattr(rss, "open_client", mocked_client)
    database = tmp_path / "wireloom.sqlite3"
    document = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    document["storage"]["path"] = str(database)
    config = tmp_path / "sources.yaml"
    config.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")

    assert main(["run", "--config", str(config)]) == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert captured.out.splitlines() == [
        "[console] programming: HN story 1 (https://example.test/hn/1)",
        "[console] programming: RSS & Python (https://example.org/articles/python?lang=en&edition=1)",
    ]
    assert len(requested) == 4
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 5
        assert connection.execute("SELECT status FROM delivery_attempts ORDER BY id").fetchall() == [
            ("succeeded",), ("succeeded",),
        ]


@pytest.mark.parametrize(("source_id", "options", "diagnostic"), [
    ("hn", {"listing": "unknown"}, "listing: unsupported value"),
    ("hn", {"limit": "20"}, "limit: expected an integer"),
    ("hn", {"limit": 0}, "limit: must be at least 1"),
    ("hn", {"limit": 501}, "limit: must be at most 500"),
    ("engineering_rss", {}, "url: required field is missing"),
    ("engineering_rss", {"url": "file:///private.txt"}, "url: expected an HTTP or HTTPS URL"),
])
def test_source_options_validate_at_the_named_instance(source_id, options, diagnostic):
    document = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    document["sources"][source_id]["options"] = options

    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(document))

    assert f"sources.{source_id}.options.{diagnostic}" in str(error.value)
