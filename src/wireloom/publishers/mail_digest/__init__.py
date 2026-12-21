"""Send one SMTP email for a window of queued news items."""

from collections.abc import Sequence

from ...interfaces import DeliveryReceipt, PublishContext
from ...models import NewsItem
from ...registry import AdapterExample, PluginManifest, Registry
from ..mail.publisher import MailOptions, MailPublisher, format_item


class MailDigestPublisher(MailPublisher):
    async def publish_digest(
        self, entries: Sequence[tuple[NewsItem, PublishContext]], /,
    ) -> DeliveryReceipt:
        subject = f"Wireloom digest ({len(entries)} {'item' if len(entries) == 1 else 'items'})"
        body = "\n\n".join(format_item(item, context) for item, context in entries)
        return await self.send_message(subject, body)


def register(registry: Registry) -> None:
    registry.publishers.register_digest(
        "mail-digest", MailOptions, MailDigestPublisher, max_items=None,
        example=AdapterExample.from_package(__name__, "WIRELOOM_SMTP_PASSWORD"),
    )


MANIFEST = PluginManifest(register=register, dependencies=("wireloom.publishers.mail",))
