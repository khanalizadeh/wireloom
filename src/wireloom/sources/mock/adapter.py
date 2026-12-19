"""A deterministic local batch for trying Wireloom without provider access."""

from datetime import timedelta

from ...interfaces import FetchContext, FetchResult
from ...models import NewsItem


class MockSource:
    async def fetch(self, context: FetchContext, /) -> FetchResult:
        stories = (
            ("python-linux", "Python on Linux", 180),
            ("backups", "A practical Linux backup guide", 45),
            ("sponsored", "Sponsored Python tooling", 190),
            ("release-notes", "Upcoming release notes", None),
        )
        return FetchResult(items=tuple(
            NewsItem(
                source_id=context.source_id,
                provider="mock",
                provider_item_id=slug,
                item_type="story",
                title=title,
                url=f"https://example.test/{slug}",
                published_at=context.now - timedelta(hours=2),
                retrieved_at=context.now,
                metrics={} if score is None else {"score": score},
            )
            for slug, title, score in stories
        ))
