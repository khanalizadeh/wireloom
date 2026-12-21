"""Console publisher."""

from ...registry import AdapterExample, AdapterOptions, PluginManifest, Registry
from .publisher import ConsolePublisher, format_delivery

__all__ = ["ConsolePublisher", "format_delivery"]


def register(registry: Registry) -> None:
    registry.publishers.register_digest(
        "console", AdapterOptions, lambda _: ConsolePublisher(), max_items=100,
        example=AdapterExample.from_package(__name__),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
