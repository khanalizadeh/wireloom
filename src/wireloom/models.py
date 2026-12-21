"""Data passed across the source, processor, and publisher interfaces."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import TypeAlias

MetadataValue: TypeAlias = (
    str | int | float | bool | None | Mapping[str, "MetadataValue"]
    | list["MetadataValue"] | tuple["MetadataValue", ...]
)


def _freeze_metadata(value: MetadataValue) -> MetadataValue:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_metadata(entry) for key, entry in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_metadata(entry) for entry in value)
    return value


def _utc(value: datetime, field_name: str) -> datetime:
    if value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True, kw_only=True)
class NewsItem:
    """One observation of a provider item retrieved by a named source instance.

    Publication time comes from the provider. Retrieval time is when Wireloom
    obtained this observation and can change on each poll.
    """

    source_id: str
    provider: str
    title: str
    url: str
    item_type: str
    retrieved_at: datetime
    provider_item_id: str | None = None
    published_at: datetime | None = None
    summary: str | None = None
    metrics: Mapping[str, int | float] = field(default_factory=dict)
    metadata: Mapping[str, MetadataValue] = field(default_factory=dict)
    article_text: str | None = None
    article_html: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "retrieved_at", _utc(self.retrieved_at, "retrieved_at"))
        if self.published_at is not None:
            object.__setattr__(self, "published_at", _utc(self.published_at, "published_at"))
        object.__setattr__(self, "metrics", MappingProxyType(dict(self.metrics)))
        object.__setattr__(
            self, "metadata",
            MappingProxyType({key: _freeze_metadata(value) for key, value in self.metadata.items()}),
        )
