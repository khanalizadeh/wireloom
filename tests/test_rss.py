import asyncio
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from wireloom.interfaces import FetchContext, PermanentAdapterError, RetryableAdapterError
from wireloom.sources import http as source_http
from wireloom.sources.rss import RssOptions, RssSource

_FIXTURES = Path(__file__).parent / "fixtures"


def test_rss_normalizes_entries_and_skips_unusable_items(now):
    def handle(request):
        if request.url.path == "/latest.xml":
            return httpx.Response(302, headers={"Location": "/feeds/engineering.xml"})
        assert request.url.path == "/feeds/engineering.xml"
        return httpx.Response(200, headers={"Content-Type": "application/rss+xml"},
                              content=(_FIXTURES / "engineering-rss.xml").read_bytes())

    source = RssSource(RssOptions(url="https://example.test/latest.xml"), transport=httpx.MockTransport(handle))
    valid, undated, invalid_date = asyncio.run(source.fetch(FetchContext(source_id="rss_feed", now=now))).items

    assert valid.source_id == "rss_feed"
    assert valid.provider == "rss:https://example.test/latest.xml"
    assert valid.provider_item_id == "article-1"
    assert valid.title == "RSS & Python"
    assert valid.url == "https://example.test/feeds/articles/python?lang=en&edition=1"
    assert valid.summary == "A feed summary."
    assert valid.published_at == datetime(2026, 12, 19, 8, 45, tzinfo=timezone.utc)
    assert valid.retrieved_at.tzinfo is timezone.utc
    assert valid.metrics == {}
    assert undated.provider_item_id is None and undated.published_at is None
    assert invalid_date.published_at is None


def test_atom_uses_alternate_link_and_explicit_publication_date(now):
    transport = httpx.MockTransport(lambda _: httpx.Response(
        200, headers={"Content-Type": "application/atom+xml"},
        content=(_FIXTURES / "engineering-atom.xml").read_bytes(),
    ))
    source = RssSource(RssOptions(url="https://example.test/feed.xml"), transport=transport)
    published, updated = asyncio.run(source.fetch(FetchContext(source_id="atom", now=now))).items

    assert published.provider_item_id == "urn:example:published"
    assert published.title == "Systems research"
    assert published.summary == "Notes on caching"
    assert published.url == "https://example.test/notes/article"
    assert published.published_at == datetime(2026, 12, 19, tzinfo=timezone.utc)
    assert updated.published_at is None


def test_rdf_rss_entries_are_supported(now):
    feed = b"""<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
                          xmlns="http://purl.org/rss/1.0/">
                  <channel rdf:about="https://example.test/feed">
                    <title>RSS 1.0</title><link>https://example.test/</link><description>RDF feed</description>
                    <items><rdf:Seq><rdf:li rdf:resource="https://example.test/item"/></rdf:Seq></items>
                  </channel>
                  <item rdf:about="https://example.test/item">
                    <title>RDF item</title><link>https://example.test/item</link>
                  </item>
                </rdf:RDF>"""
    source = RssSource(RssOptions(url="https://example.test/feed"), transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"Content-Type": "application/rdf+xml"}, content=feed),
    ))
    (item,) = asyncio.run(source.fetch(FetchContext(source_id="rdf", now=now))).items
    assert item.title == "RDF item"
    assert item.url == "https://example.test/item"


@pytest.mark.parametrize(("body", "error"), [
    (b"<html><title>Error page</title></html>", "not a recognizable RSS or Atom feed"),
    (b'<rss version="2.0"><channel><item><title>unterminated', "malformed XML and no usable entries"),
])
def test_malformed_feed_reports_a_safe_error(now, body, error):
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    source = RssSource(RssOptions(url="https://example.test/feed.xml"), transport=transport)
    with pytest.raises(PermanentAdapterError, match=error):
        asyncio.run(source.fetch(FetchContext(source_id="rss", now=now)))


def test_recognizable_feed_can_recover_complete_entries_from_malformed_xml(now, caplog):
    body = b"""<rss version="2.0"><channel>
                <item><title>Complete</title><link>https://example.test/complete</link></item>
                <item><title>Interrupted"""
    source = RssSource(RssOptions(url="https://example.test/feed.xml"), transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"Content-Type": "application/rss+xml"}, content=body),
    ))

    (item,) = asyncio.run(source.fetch(FetchContext(source_id="rss", now=now))).items

    assert item.title == "Complete"
    assert "using entries it could read" in caplog.text


def test_feed_http_failure_preserves_retry_hint_without_exposing_url(now):
    transport = httpx.MockTransport(lambda _: httpx.Response(503, headers={"Retry-After": "15"}))
    source = RssSource(RssOptions(url="https://example.test/feed.xml?sample=opaque"), transport=transport)
    with pytest.raises(RetryableAdapterError, match="RSS feed returned HTTP 503") as error:
        asyncio.run(source.fetch(FetchContext(source_id="rss", now=now)))
    assert error.value.retry_after_seconds == 15
    assert "opaque" not in str(error.value)


def test_request_has_a_total_deadline(now, monkeypatch):
    async def stalled_response(request):
        await asyncio.sleep(10)
        raise AssertionError("the request should have timed out")

    monkeypatch.setattr(source_http, "_TIMEOUT_SECONDS", 0.01)
    source = RssSource(RssOptions(url="https://example.test/feed.xml"), transport=httpx.MockTransport(stalled_response))
    with pytest.raises(RetryableAdapterError, match="timed out"):
        asyncio.run(source.fetch(FetchContext(source_id="rss", now=now)))


def test_response_over_size_limit_is_rejected_before_feed_parsing(now, monkeypatch):
    monkeypatch.setattr(source_http, "_MAX_RESPONSE_BYTES", 10)
    source = RssSource(RssOptions(url="https://example.test/feed.xml"), transport=httpx.MockTransport(
        lambda _: httpx.Response(200, content=b"a response larger than the limit"),
    ))
    with pytest.raises(PermanentAdapterError, match="response exceeds the size limit"):
        asyncio.run(source.fetch(FetchContext(source_id="rss", now=now)))
