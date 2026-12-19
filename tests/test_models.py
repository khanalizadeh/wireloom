from dataclasses import FrozenInstanceError, replace
from datetime import timedelta, timezone

import pytest

from wireloom.models import NewsItem


@pytest.fixture
def item(now):
    return NewsItem(
        source_id="fixture_news", provider="fixture", title="A story",
        url="https://example.test/article", item_type="story", retrieved_at=now,
    )


def test_missing_publication_time_is_preserved(item, now):
    assert item.published_at is None
    assert item.retrieved_at == now
    assert item.provider_item_id is None
    assert item.summary is None


def test_known_times_are_normalized_to_utc_independently(item, now):
    offset = timezone(timedelta(hours=3))
    published = (now - timedelta(hours=2)).astimezone(offset)
    updated = replace(item, published_at=published, retrieved_at=now.astimezone(offset))

    assert updated.published_at == now - timedelta(hours=2)
    assert updated.published_at.tzinfo is timezone.utc
    assert updated.retrieved_at.tzinfo is timezone.utc


@pytest.mark.parametrize("field", ["published_at", "retrieved_at"])
def test_naive_times_are_rejected(item, now, field):
    with pytest.raises(ValueError, match=field):
        replace(item, **{field: now.replace(tzinfo=None)})


def test_normalized_item_is_a_snapshot(item):
    metrics = {"score": 5}
    tags = ["news"]
    article = replace(item, metrics=metrics, metadata={"details": {"tags": tags}})
    metrics["score"] = 8
    tags.append("later")

    assert article.metrics["score"] == 5
    assert article.metadata["details"]["tags"] == ("news",)
    with pytest.raises(FrozenInstanceError):
        article.title = "Updated title"
    with pytest.raises(TypeError):
        article.metadata["details"]["tags"] = ()
