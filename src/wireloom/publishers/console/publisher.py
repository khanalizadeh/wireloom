"""Local stdout publishing and preview formatting."""

from collections.abc import Sequence

from ...interfaces import DeliveryReceipt, PublishContext
from ...models import NewsItem


def format_delivery(item: NewsItem, context: PublishContext) -> str:
    return f"[{context.publisher_id}] {context.feed_id}: {item.title} ({item.url})"


class ConsolePublisher:
    async def publish(self, item: NewsItem, context: PublishContext, /) -> DeliveryReceipt:
        print(format_delivery(item, context), flush=True)
        return DeliveryReceipt()

    async def publish_digest(
        self, entries: Sequence[tuple[NewsItem, PublishContext]], /,
    ) -> DeliveryReceipt:
        destination = entries[0][1].publisher_id
        lines = [f"[{destination}] Digest ({len(entries)} items)"]
        lines.extend(format_delivery(item, context) for item, context in entries)
        print("\n".join(lines), flush=True)
        return DeliveryReceipt()
