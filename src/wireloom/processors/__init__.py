"""Built-in processors for normalized items."""

from ..registry import AdapterExample, PluginManifest, Registry
from .filters import (
    KeywordFilter, KeywordOptions, MaxAgeFilter, MaxAgeOptions, MinScoreFilter, MinScoreOptions,
    MinimumMetricFilter, MinimumMetricOptions,
)


def register(registry: Registry) -> None:
    registry.processors.register("min_score", MinScoreOptions, MinScoreFilter, example=AdapterExample(
        "type: min_score\noptions: {threshold: 50, on_missing: drop}\n",
    ))
    registry.processors.register(
        "min_comments", MinimumMetricOptions, lambda options: MinimumMetricFilter(options, "comment_count"),
        example=AdapterExample("type: min_comments\noptions: {threshold: 5, on_missing: drop}\n"),
    )
    registry.processors.register("max_age", MaxAgeOptions, MaxAgeFilter, example=AdapterExample(
        "type: max_age\noptions: {hours: 48, on_missing: drop}\n",
    ))
    registry.processors.register("keyword", KeywordOptions, KeywordFilter, example=AdapterExample(
        "type: keyword\noptions: {keywords: [python, linux], mode: include}\n",
    ))


MANIFEST = PluginManifest(register=register, dependencies=())
