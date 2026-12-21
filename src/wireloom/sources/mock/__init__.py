"""Local mock source adapter."""

from ...registry import AdapterExample, AdapterOptions, PluginManifest, Registry
from .adapter import MockSource

__all__ = ["MockSource", "register"]


def register(registry: Registry) -> None:
    registry.sources.register("mock", AdapterOptions, lambda _: MockSource(),
                              example=AdapterExample.from_package(__name__))


MANIFEST = PluginManifest(register=register, dependencies=())
