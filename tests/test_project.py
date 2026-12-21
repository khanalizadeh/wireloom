import asyncio
import json
import os
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import yaml

from wireloom.cli import main
from wireloom.config import ConfigError, default_registry, load_config
from wireloom.engine import run_once
from wireloom.publishers.telegram import publisher as telegram
from wireloom.registry import UnknownAdapterError
from wireloom.sources.hackernews import adapter as hackernews
from wireloom.sources.http import open_client


def test_scaffold_uses_one_commented_yaml_and_start_uses_local_environment(tmp_path, monkeypatch, capsys):
    project = tmp_path / "my feeds"
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WIRELOOM_TELEGRAM_TOKEN", raising=False)
    assert main(["new", str(project), "-s", "hackernews", "-p", "telegram", "-p", "console"]) == 0
    root = project / "wireloom.yaml"
    assert {file.name for file in project.iterdir()} == {"wireloom.yaml", ".gitignore", ".env.example"}
    document = root.read_text(encoding="utf-8")
    parsed = yaml.safe_load(document)
    assert parsed["sources"]["hackernews"]["options"] == {"listing": "top", "limit": 30}
    assert parsed["publishers"]["telegram"]["options"]["token_env"] == "WIRELOOM_TELEGRAM_TOKEN"
    assert parsed["publishers"]["console"]["options"] == {}
    for hint in ("# How long to watch", "# Name of the variable holding the bot token",
                 "# Feed-wide processors", "#   mode: digest", "# This path is relative"):
        assert hint in document
    assert (project / ".env.example").read_text(encoding="utf-8").strip() == "WIRELOOM_TELEGRAM_TOKEN="
    assert ".env\n" in (project / ".gitignore").read_text(encoding="utf-8")
    assert not (project / ".env").exists()
    assert main(["validate", str(project)]) == 0
    before = root.read_bytes()
    assert main(["new", str(project)]) == 1
    assert root.read_bytes() == before
    assert "already exists" in capsys.readouterr().err

    tokens = []

    async def serve(config, registry):
        assert Path(config.storage.path) == project / "data" / "wireloom.sqlite3"
        assert config.feeds["news"].publishers == ["telegram", "console"]
        tokens.append(os.environ.get("WIRELOOM_TELEGRAM_TOKEN"))

    monkeypatch.setattr("wireloom.cli._serve_cli", serve)
    env_file = project / ".env"
    env_file.write_text("WIRELOOM_TELEGRAM_TOKEN='123:fixture'\n", encoding="utf-8")
    assert main(["start", str(project)]) == 0
    assert "WIRELOOM_TELEGRAM_TOKEN" not in os.environ
    monkeypatch.setenv("WIRELOOM_TELEGRAM_TOKEN", "456:inherited")
    assert main(["start", str(project)]) == 0
    assert tokens == ["123:fixture", "456:inherited"]
    env_file.write_text("token-bearing-invalid-line\n", encoding="utf-8")
    assert main(["start", str(project)]) == 1
    assert ".env line 1" in (error := capsys.readouterr().err)
    assert "token-bearing-invalid-line" not in error


def test_scaffold_uses_separate_engagement_thresholds_for_each_source(tmp_path):
    project = tmp_path / "news"
    assert main(["new", str(project), "-s", "hackernews", "-s", "lobsters"]) == 0
    config = load_config(project / "wireloom.yaml")
    thresholds = {
        entry.source: {rule.type: rule.options["threshold"] for rule in entry.processors}
        for entry in config.feeds["news"].sources
    }
    assert thresholds == {
        "hackernews": {"min_score": 50, "min_comments": 5},
        "lobsters": {"min_score": 10, "min_comments": 2},
    }


def test_external_python_plugin_is_discoverable_only_when_listed(tmp_path, monkeypatch, capsys):
    (tmp_path / "my_source.py").write_text(r"""
from wireloom.interfaces import FetchResult
from wireloom.models import NewsItem
from wireloom.registry import AdapterExample, AdapterOptions, PluginManifest

class Options(AdapterOptions):
    title: str

class Source:
    def __init__(self, options):
        self.options = options

    async def fetch(self, context):
        return FetchResult(items=(NewsItem(
            source_id=context.source_id, provider="fixture", provider_item_id="external-story",
            title=self.options.title, url="https://example.test/article", item_type="story",
            retrieved_at=context.now, published_at=context.now,
        ),))

def register(registry):
    registry.sources.register("external", Options, Source, example=AdapterExample(
        'type: external\ninterval_seconds: 45\noptions:\n  # Title used by this fixture.\n  title: External story',
    ))

MANIFEST = PluginManifest(register=register, dependencies=())
""", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in ("mock", "rss", "reddit", "youtube", "external"):
        with pytest.raises(UnknownAdapterError):
            default_registry().sources.validate_options(name, {})
    assert main(["new", str(tmp_path / "missing"), "-s", "external"]) == 1
    assert "Unknown source type" in capsys.readouterr().err
    assert not (tmp_path / "missing").exists()
    assert main(["new", str(tmp_path / "project"), "--plugin", "my_source",
                 "-s", "external", "--processor", "max_age"]) == 0
    path = tmp_path / "project" / "wireloom.yaml"
    original = path.read_text(encoding="utf-8")
    assert "# Title used by this fixture." in original
    data = yaml.safe_load(original)
    assert data["sources"]["external"]["options"]["title"] == "External story"
    assert data["feeds"]["news"]["sources"] == [{"source": "external"}]
    assert data["feeds"]["news"]["processors"][0]["type"] == "max_age"
    data.pop("plugins")
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"sources\.external\.type: unknown source type"):
        load_config(path)
    path.write_text(original, encoding="utf-8")
    assert main(["run", str(path.parent)]) == 0
    assert "[console] news: External story (https://example.test/article)" in capsys.readouterr().out

    data["plugins"] = ["absent_project_plugin"]
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ConfigError, match=r"plugins\[0\].*not installed"):
        load_config(path)


def test_generated_projects_write_independent_databases_from_the_same_working_directory(tmp_path, monkeypatch, capsys):
    working = tmp_path / "working"
    working.mkdir()
    monkeypatch.chdir(working)
    projects = [tmp_path / name for name in ("personal", "work")]
    outputs = []
    for project in projects:
        assert main(["new", str(project), "--plugin", "wireloom.sources.mock", "-s", "mock"]) == 0
        capsys.readouterr()
        assert main(["run", str(project)]) == 0
        outputs.append(capsys.readouterr().out)
        db = project / "data" / "wireloom.sqlite3"
        assert db.is_file()
        with closing(sqlite3.connect(db)) as connection:
            assert connection.execute("SELECT COUNT(*) FROM delivery_attempts WHERE status = 'succeeded'").fetchone() == (4,)
    assert len(outputs[0].splitlines()) == 4 and outputs[0] == outputs[1]
    assert main(["run", str(projects[0])]) == 0
    assert capsys.readouterr().out == ""
    assert not list(working.iterdir())


def test_scaffolded_hn_shares_fetch_and_sends_telegram_digest_once(tmp_path, monkeypatch, now, capsys):
    project = tmp_path / "news"
    assert main(["new", str(project), "-p", "console", "-p", "telegram"]) == 0
    root = project / "wireloom.yaml"
    data = yaml.safe_load(root.read_text(encoding="utf-8"))
    data["feeds"]["news"]["publishers"] = ["console"]
    data["feeds"]["featured"] = {
        "sources": [{"source": "hackernews", "processors": [{"type": "min_score", "options": {"threshold": 100}}]}],
        "publishers": ["telegram"],
    }
    data["publishers"]["telegram"]["delivery"] = {"mode": "digest", "interval_seconds": 900, "batch_size": 5}
    root.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("WIRELOOM_TELEGRAM_TOKEN", "123:fixture")
    messages = []
    listings = []

    def handle(request):
        if request.url.host == "hacker-news.firebaseio.com":
            if request.url.path == "/v0/topstories.json":
                listings.append(request.url.path)
                return httpx.Response(200, json=[1, 2, 3])
            item_id = int(request.url.path.removesuffix(".json").split("/")[-1])
            return httpx.Response(200, json={
                "id": item_id, "type": "story", "title": f"Story {item_id} 🗞️",
                "url": f"https://example.test/{item_id}", "score": item_id * 50,
                "descendants": 4 if item_id == 1 else 5,
            })
        assert request.url.host == "api.telegram.org"
        messages.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 404}})

    def mocked_client(transport, **kwargs):
        return open_client(httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(hackernews, "open_client", mocked_client)
    monkeypatch.setattr(telegram, "open_client", mocked_client)

    def run(at, *, dry_run=False):
        registry = default_registry()
        config = load_config(root, registry=registry)
        return asyncio.run(run_once(config, registry, now=at, dry_run=dry_run))

    database = project / "data" / "wireloom.sqlite3"
    assert len(run(now, dry_run=True)) == 4
    assert not database.exists()
    assert [delivery.item.provider_item_id for delivery in run(now)] == ["2", "3"]
    assert not messages
    assert run(now + timedelta(seconds=899)) == ()
    assert len(run(now + timedelta(seconds=900))) == 2
    assert run(now + timedelta(seconds=1800)) == ()
    assert len(listings) == 5
    message, = messages
    assert message["text"] == "Digest (2 items)\n\nStory 2 🗞️\n\nArticle\nDiscussion\n\nStory 3 🗞️\n\nArticle\nDiscussion"
    text = message["text"].encode("utf-16-le")
    links = [
        (text[link["offset"] * 2:(link["offset"] + link["length"]) * 2].decode("utf-16-le"), link["url"])
        for link in message["entities"] if link["type"] == "text_link"
    ]
    assert links == [
        ("Article", "https://example.test/2"), ("Discussion", "https://news.ycombinator.com/item?id=2"),
        ("Article", "https://example.test/3"), ("Discussion", "https://news.ycombinator.com/item?id=3"),
    ]
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute(
            "SELECT status, remote_id FROM delivery_attempts WHERE destination_id = 'telegram' ORDER BY id"
        ).fetchall() == [("succeeded", "404"), ("succeeded", "404")]
