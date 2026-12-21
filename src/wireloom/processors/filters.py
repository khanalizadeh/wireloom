"""Feed filters and their option schemas."""

from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from ..interfaces import ProcessContext
from ..models import NewsItem
from ..registry import AdapterOptions


class MinimumMetricOptions(AdapterOptions):
    threshold: int = Field(ge=0)
    on_missing: Literal["drop", "keep"] = "drop"


class MinimumMetricFilter:
    def __init__(self, options: MinimumMetricOptions, metric: str) -> None:
        self.threshold = options.threshold
        self.keep_missing = options.on_missing == "keep"
        self.metric = metric

    def process(self, items: Sequence[NewsItem], context: ProcessContext, /) -> tuple[NewsItem, ...]:
        return tuple(item for item in items if self._passes(item.metrics.get(self.metric)))

    def _passes(self, value: int | float | None) -> bool:
        return self.keep_missing if value is None else value >= self.threshold


class MinScoreOptions(MinimumMetricOptions):
    pass


class MinScoreFilter(MinimumMetricFilter):
    def __init__(self, options: MinScoreOptions) -> None:
        super().__init__(options, "score")


class MaxAgeOptions(AdapterOptions):
    hours: float = Field(gt=0, allow_inf_nan=False)
    on_missing: Literal["drop", "keep"] = "drop"


class MaxAgeFilter:
    def __init__(self, options: MaxAgeOptions) -> None:
        self.hours = options.hours
        self.keep_missing = options.on_missing == "keep"

    def process(self, items: Sequence[NewsItem], context: ProcessContext, /) -> tuple[NewsItem, ...]:
        return tuple(item for item in items if self._passes(item.published_at, context.now))

    def _passes(self, published_at: datetime | None, now: datetime) -> bool:
        if published_at is None:
            return self.keep_missing
        age_hours = (now - published_at).total_seconds() / 3600
        return age_hours <= self.hours


Keyword = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class KeywordOptions(AdapterOptions):
    keywords: list[Keyword] = Field(min_length=1)
    mode: Literal["include", "exclude"] = "include"


class KeywordFilter:
    def __init__(self, options: KeywordOptions) -> None:
        self.keywords = tuple(keyword.casefold() for keyword in options.keywords)
        self.include = options.mode == "include"

    def process(self, items: Sequence[NewsItem], context: ProcessContext, /) -> tuple[NewsItem, ...]:
        return tuple(item for item in items if self._matches(item) == self.include)

    def _matches(self, item: NewsItem) -> bool:
        title = item.title.casefold()
        summary = (item.summary or "").casefold()
        return any(keyword in title or keyword in summary for keyword in self.keywords)
