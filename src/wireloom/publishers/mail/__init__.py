"""Send individual news items by SMTP."""

from ...registry import AdapterExample, PluginManifest, Registry
from .publisher import MailOptions, MailPublisher

__all__ = ["MailOptions", "MailPublisher"]


def register(registry: Registry) -> None:
    registry.publishers.register(
        "mail", MailOptions, MailPublisher, example=AdapterExample.from_package(__name__, "WIRELOOM_SMTP_PASSWORD"),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
