"""Lobsters story listings."""

from ...registry import AdapterExample, PluginManifest, Registry
from .adapter import LobstersOptions, LobstersSource

__all__ = ["LobstersOptions", "LobstersSource"]


def register(registry: Registry) -> None:
    registry.sources.register(
        "lobsters", LobstersOptions, LobstersSource, example=AdapterExample.from_package(__name__),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
