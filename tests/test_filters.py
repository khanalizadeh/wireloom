from dataclasses import replace
from datetime import timedelta, timezone

import pytest

from wireloom.config import default_registry
from wireloom.interfaces import ProcessContext
from wireloom.models import NewsItem


@pytest.fixture
def item(now):
    return NewsItem(
        source_id="fixture_news", provider="fixture", title="A story",
        url="https://example.test/article", item_type="story", retrieved_at=now,
    )


@pytest.mark.parametrize(("rule", "metric"), [("min_score", "score"), ("min_comments", "comment_count")])
@pytest.mark.parametrize("keep_missing", [False, True])
def test_minimum_filters_only_check_their_normalized_metric(item, now, keep_missing, rule, metric):
    low = replace(item, metrics={metric: 9.5})
    boundary = replace(item, metrics={metric: 10})
    high = replace(item, metrics={metric: 12})
    missing = replace(item, metrics={"votes": 25}, metadata={metric: 25})
    options = {"threshold": 10}
    if keep_missing:
        options["on_missing"] = "keep"
    processor = default_registry().processors.build(rule, options)

    selected = processor.process((low, boundary, high, missing), ProcessContext(feed_id="feed", now=now))

    assert selected == ((boundary, high, missing) if keep_missing else (boundary, high))


@pytest.mark.parametrize("keep_missing", [False, True])
def test_max_age_uses_publication_time_with_an_inclusive_cutoff(item, now, keep_missing):
    offset = timezone(timedelta(hours=5, minutes=30))
    cutoff = (now - timedelta(hours=24.5)).astimezone(offset)
    stale = replace(item, published_at=cutoff - timedelta(microseconds=1))
    boundary = replace(item, published_at=cutoff)
    future = replace(item, published_at=now + timedelta(seconds=1))
    options = {"hours": 24.5}
    if keep_missing:
        options["on_missing"] = "keep"
    processor = default_registry().processors.build("max_age", options)

    selected = processor.process((stale, boundary, item, future), ProcessContext(feed_id="feed", now=now))

    assert selected == ((boundary, item, future) if keep_missing else (boundary, future))


def test_keywords_match_casefolded_substrings_in_title_or_summary(item, now):
    title_match = replace(item, title="Straße tour")
    summary_match = replace(item, summary="Try PYTHONIC tooling")
    url_match = replace(item, url="https://example.test/python", metadata={"tag": "python"})
    adapters = default_registry().processors
    keywords = ["STRASSE", "python"]
    include = adapters.build("keyword", {"keywords": keywords})
    exclude = adapters.build("keyword", {"keywords": keywords, "mode": "exclude"})
    items = (item, title_match, summary_match, url_match)
    context = ProcessContext(feed_id="feed", now=now)

    assert include.process(items, context) == (title_match, summary_match)
    assert exclude.process(items, context) == (item, url_match)
