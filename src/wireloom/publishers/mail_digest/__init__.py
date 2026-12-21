"""Send one SMTP email for a window of queued news items."""

from collections.abc import Sequence

from ...interfaces import DeliveryReceipt, PublishContext
from ...models import NewsItem
from ..mail.publisher import MailPublisher, format_item


class MailDigestPublisher(MailPublisher):
    async def publish_digest(
        self, entries: Sequence[tuple[NewsItem, PublishContext]], /,
    ) -> DeliveryReceipt:
        subject = f"Wireloom digest ({len(entries)} {'item' if len(entries) == 1 else 'items'})"
        body = "\n\n".join(format_item(item, context) for item, context in entries)
        return await self.send_message(subject, body)
