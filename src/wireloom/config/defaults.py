"""Load the plugins enabled in every Wireloom project."""

from ..registry import Registry
from .loader import register_plugins

_DEFAULT_PLUGINS = (
    "wireloom.sources.hackernews",
    "wireloom.sources.lobsters",
    "wireloom.publishers.telegram",
    "wireloom.publishers.console",
    "wireloom.publishers.discord",
    "wireloom.publishers.mail",
    "wireloom.publishers.mail_digest",
    "wireloom.processors",
)


def default_registry() -> Registry:
    """Return a fresh registry of built-in adapter types."""
    registry = Registry()
    register_plugins(_DEFAULT_PLUGINS, registry)
    return registry
