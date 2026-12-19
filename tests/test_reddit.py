import asyncio
import base64
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
import yaml

from wireloom.cli import main
from wireloom.config import ConfigError, default_registry, parse_config
from wireloom.interfaces import FetchContext, PermanentAdapterError, RetryableAdapterError
from wireloom.sources.http import open_client
from wireloom.sources.reddit import RedditOptions, RedditSource
from wireloom.sources.reddit import adapter as reddit
from wireloom.sources.reddit import register

_EXAMPLE = Path(__file__).parents[1] / "examples" / "reddit.yaml"
_USER_AGENT = "server:com.example.fixture:0.1.0 (by /u/test_operator)"


@pytest.fixture
def options(monkeypatch):
    monkeypatch.setenv("WIRELOOM_REDDIT_CLIENT_ID", "fixture-client")
    monkeypatch.setenv("WIRELOOM_REDDIT_CLIENT_SECRET", "fixture-secret")
    return RedditOptions(
        subreddit="chess", client_id_env="WIRELOOM_REDDIT_CLIENT_ID",
        client_secret_env="WIRELOOM_REDDIT_CLIENT_SECRET", user_agent=_USER_AGENT,
    )


def _token(request, *, user_agent=_USER_AGENT):
    assert str(request.url) == "https://www.reddit.com/api/v1/access_token"
    assert request.method == "POST"
    assert request.headers["user-agent"] == user_agent
    assert request.headers["authorization"] == "Basic " + base64.b64encode(b"fixture-client:fixture-secret").decode()
    assert parse_qs(request.content.decode()) == {"grant_type": ["client_credentials"]}
    return httpx.Response(200, json={"access_token": "fixture-token", "token_type": "bearer", "expires_in": 3600})


def _post(post_id, title, **fields):
    return {"kind": "t3", "data": {"id": post_id, "title": title, **fields}}


def _listing(children, headers=None):
    return httpx.Response(200, json={"kind": "Listing", "data": {"children": children}}, headers=headers)


def test_normalizes_posts_and_skips_deleted_or_invalid_entries(options, now):
    def handle(request):
        if request.method == "POST":
            return _token(request)
        assert request.url.host == "oauth.reddit.com"
        assert request.url.path == "/r/chess/new"
        assert dict(request.url.params) == {"limit": "7", "raw_json": "1"}
        assert request.headers["authorization"] == "Bearer fixture-token"
        assert request.headers["user-agent"] == _USER_AGENT
        return _listing([
            _post("abc123", "Openings & tactics", url="https://example.test/tactics?q=1",
                  permalink="/r/chess/comments/abc123/openings/", created_utc=1760000000.5,
                  score=100, num_comments=0, link_flair_text="Analysis", subreddit="chess",
                  author="fixture-author", selftext="body text", is_self=False, over_18=False),
            _post("def456", "Missing optional fields", score=True, num_comments=-1, created_utc="yesterday"),
            _post("deleted", "Deleted body", selftext="[deleted]"),
            _post("removed", "Removed post", removed_by_category="moderator"),
            _post(None, "Missing ID"),
            _post("missingtitle", None),
            None,
            _post("overlimit", "Outside the configured limit"),
        ])

    source = RedditSource(options.model_copy(update={"limit": 7}), transport=httpx.MockTransport(handle))
    first, second = asyncio.run(source.fetch(FetchContext(source_id="chess_feed", now=now))).items

    assert (first.provider, first.source_id, first.provider_item_id) == ("reddit", "chess_feed", "abc123")
    assert first.title == "Openings & tactics"
    assert first.url == "https://example.test/tactics?q=1"
    assert first.published_at == datetime.fromtimestamp(1760000000.5, timezone.utc)
    assert first.retrieved_at.tzinfo is timezone.utc
    assert first.metrics == {"score": 100, "comment_count": 0}
    assert first.metadata == {
        "subreddit": "chess", "fullname": "t3_abc123", "flair": "Analysis",
        "permalink": "https://www.reddit.com/r/chess/comments/abc123/openings/",
        "is_self": False, "over_18": False,
    }
    assert first.summary is None
    assert second.url == "https://www.reddit.com/comments/def456/"
    assert second.published_at is None and second.metrics == {}


def test_missing_credentials_stop_before_a_network_request(options, now, monkeypatch):
    monkeypatch.delenv(options.client_secret_env)

    def handle(request):
        pytest.fail("Missing credentials should prevent HTTP requests")

    source = RedditSource(options, transport=httpx.MockTransport(handle))
    with pytest.raises(PermanentAdapterError, match="WIRELOOM_REDDIT_CLIENT_SECRET") as error:
        asyncio.run(source.fetch(FetchContext(source_id="chess", now=now)))
    assert "fixture-client" not in str(error.value)


@pytest.mark.parametrize("status", [400, 401, 403, 200])
def test_oauth_errors_suppress_provider_error_bodies(options, now, status):
    def handle(request):
        assert request.method == "POST"
        return httpx.Response(status, json={"error": "fixture-client fixture-secret"})

    source = RedditSource(options, transport=httpx.MockTransport(handle))
    with pytest.raises(PermanentAdapterError, match="approved client credentials") as error:
        asyncio.run(source.fetch(FetchContext(source_id="chess", now=now)))
    assert "fixture-client" not in str(error.value) and "fixture-secret" not in str(error.value)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_access_denial_explains_approval_and_never_uses_anonymous_endpoints(options, now, status):
    def handle(request):
        if request.method == "POST":
            return _token(request)
        assert request.url.host == "oauth.reddit.com"
        return httpx.Response(status, content=b"fixture-token")

    source = RedditSource(options, transport=httpx.MockTransport(handle))
    with pytest.raises(PermanentAdapterError, match=f"HTTP {status}.*approved read access") as error:
        asyncio.run(source.fetch(FetchContext(source_id="chess", now=now)))
    assert "fixture-token" not in str(error.value)


@pytest.mark.parametrize(("status", "headers", "wait"), [
    (429, {"Retry-After": "12", "X-Ratelimit-Reset": "10"}, 12),
    (429, {"X-Ratelimit-Reset": "24"}, 24),
    (503, {"Retry-After": "30"}, 30),
    (502, {}, None),
])
def test_temporary_failures_are_reported_with_available_wait_hint(options, now, status, headers, wait):
    requests = []

    def handle(request):
        requests.append(request.method)
        return _token(request) if request.method == "POST" else httpx.Response(status, headers=headers)

    source = RedditSource(options, transport=httpx.MockTransport(handle))
    with pytest.raises(RetryableAdapterError, match=f"HTTP {status}") as error:
        asyncio.run(source.fetch(FetchContext(source_id="chess", now=now)))
    assert error.value.retry_after_seconds == wait
    assert requests == ["POST", "GET"]


def test_oauth_requests_do_not_follow_redirects(options, now):
    def handle(request):
        assert str(request.url) == "https://www.reddit.com/api/v1/access_token"
        return httpx.Response(302, headers={"Location": "https://example.test/other"})

    source = RedditSource(options, transport=httpx.MockTransport(handle))
    with pytest.raises(PermanentAdapterError, match="HTTP 302"):
        asyncio.run(source.fetch(FetchContext(source_id="chess", now=now)))


def test_exhausted_budget_applies_to_other_instances_with_the_same_client(options, now, monkeypatch):
    clock = 100.0
    monkeypatch.setattr(reddit, "monotonic", lambda: clock)
    requested = []

    def handle(request):
        requested.append(request.url.path)
        if request.method == "POST":
            return _token(request)
        return _listing([], headers={"X-Ratelimit-Remaining": "0.0", "X-Ratelimit-Reset": "15"})

    def mocked_client(transport, **kwargs):
        return open_client(httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(reddit, "open_client", mocked_client)
    registry = default_registry()
    register(registry)
    chess = registry.sources.build("reddit", options.model_dump())
    other = registry.sources.build("reddit", options.model_dump() | {"subreddit": "GlobalOffensive"})
    asyncio.run(chess.fetch(FetchContext(source_id="chess", now=now)))
    with pytest.raises(RetryableAdapterError, match="still rate limited") as error:
        asyncio.run(other.fetch(FetchContext(source_id="cs", now=now)))
    assert error.value.retry_after_seconds == 15
    assert requested == ["/api/v1/access_token", "/r/chess/new"]

    clock += 16
    asyncio.run(other.fetch(FetchContext(source_id="cs", now=now)))
    assert requested[-2:] == ["/api/v1/access_token", "/r/GlobalOffensive/new"]


@pytest.mark.parametrize(("field", "value"), [
    ("subreddit", "r/chess"), ("subreddit", "chess+other"), ("limit", 101),
    ("client_id_env", "bad-name"), ("user_agent", "Python"),
])
def test_reddit_options_validate_at_the_named_source(field, value):
    settings = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    settings["sources"]["chess_reddit"]["options"][field] = value
    with pytest.raises(ConfigError, match=rf"sources\.chess_reddit\.options\.{field}:"):
        parse_config(yaml.safe_dump(settings))


def test_cli_shares_one_subreddit_fetch_across_feeds_with_different_thresholds(options, tmp_path, monkeypatch, capsys):
    settings = yaml.safe_load(_EXAMPLE.read_text(encoding="utf-8"))
    settings["storage"]["path"] = str(tmp_path / "reddit.sqlite3")
    settings["publishers"]["chess_featured"] = {"type": "console"}
    settings["feeds"]["chess_featured"] = {
        "sources": [{"source": "chess_reddit", "processors": [{"type": "min_score", "options": {"threshold": 150}}]}],
        "publishers": ["chess_featured"],
    }
    for source in settings["sources"].values():
        source["options"]["user_agent"] = options.user_agent
    config = tmp_path / "reddit.yaml"
    config.write_text(yaml.safe_dump(settings, sort_keys=False), encoding="utf-8")
    listings = []

    def handle(request):
        if request.method == "POST":
            return _token(request)
        listings.append(request.url.path)
        if request.url.path == "/r/chess/new":
            return _listing([_post("abc", "Chess 100", score=100), _post("def", "Chess 180", score=180)])
        assert request.url.path == "/r/GlobalOffensive/new"
        return _listing([_post("ghi", "CS 220", score=220), _post("jkl", "CS 175", score=175)])

    def mocked_client(transport, **kwargs):
        return open_client(httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(reddit, "open_client", mocked_client)

    assert main(["run", "--config", str(config)]) == 0

    assert listings == ["/r/chess/new", "/r/GlobalOffensive/new"]
    assert capsys.readouterr().out.splitlines() == [
        "[chess_preview] chess: Chess 100 (https://www.reddit.com/comments/abc/)",
        "[chess_preview] chess: Chess 180 (https://www.reddit.com/comments/def/)",
        "[cs_preview] counter_strike: CS 220 (https://www.reddit.com/comments/ghi/)",
        "[chess_featured] chess_featured: Chess 180 (https://www.reddit.com/comments/def/)",
    ]
