"""Convert a normalized item to Telegram text and link entities."""

from collections.abc import Sequence
from typing import Annotated

from pydantic import Field, StringConstraints

from ...interfaces import PermanentAdapterError
from ...models import NewsItem
from ...registry import AdapterOptions
from ...sources.normalize import web_url

_MESSAGE_LIMIT = 4096
DIGEST_MAX_ITEMS = 10
Entity = dict[str, int | str]


class TelegramLink(AdapterOptions):
    field: str = Field(pattern=r"^(url|metadata\.[A-Za-z0-9_][A-Za-z0-9_-]*)$")
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class TelegramFormat(AdapterOptions):
    show_source: bool = True
    links: list[TelegramLink] = Field(
        default_factory=lambda: [TelegramLink(field="url", label="Original link")], max_length=8,
    )


def _utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _fit(text: str, limit: int) -> str:
    encoded = " ".join(text.split()).encode("utf-16-le", errors="ignore")
    if len(encoded) <= limit * 2:
        return encoded.decode("utf-16-le")
    return encoded[: (limit - 1) * 2].decode("utf-16-le", errors="ignore").rstrip() + "…"


def _links(item: NewsItem, options: TelegramFormat, label_limit: int) -> dict[str, str]:
    links = {}
    for spec in options.links:
        value = item.url if spec.field == "url" else item.metadata.get(spec.field.removeprefix("metadata."))
        url = web_url(value)
        label = _fit(spec.label, label_limit)
        if url and label:
            links.setdefault(url, label)
    return links


def _format_item(
    item: NewsItem, options: TelegramFormat, limit: int, source_limit: int, label_limit: int,
) -> tuple[str, list[Entity]]:
    source = _fit(item.source_id, source_limit) if options.show_source else ""
    links = _links(item, options, label_limit)
    link_text = "\n".join(links.values())
    footer = "\n".join(part for part in (f"Source: {source}" if source else "", link_text) if part)
    title_budget = limit - _utf16_length(footer) - (2 if footer else 0)
    title = _fit(item.title, title_budget)
    text = "\n\n".join(part for part in (title, footer) if part)
    if not text:
        raise PermanentAdapterError("Telegram message requires a title, source, or HTTP(S) link")

    entities: list[Entity] = []
    if title:
        entities.append({"type": "bold", "offset": 0, "length": _utf16_length(title)})
    offset = _utf16_length(text) - _utf16_length(link_text)
    for url, label in links.items():
        length = _utf16_length(label)
        entities.append({"type": "text_link", "offset": offset, "length": length, "url": url})
        offset += length + 1
    return text, entities


def _payload(text: str, entities: list[Entity]) -> dict[str, object]:
    return {"text": text, "entities": entities, "link_preview_options": {"is_disabled": True}}


def format_message(item: NewsItem, options: TelegramFormat) -> dict[str, object]:
    return _payload(*_format_item(item, options, _MESSAGE_LIMIT, 256, 128))


def format_digest(items: Sequence[NewsItem], options: TelegramFormat) -> dict[str, object]:
    if not 1 <= len(items) <= DIGEST_MAX_ITEMS:
        raise PermanentAdapterError("Telegram digest requires 1 to 10 items")
    separator = "\n\n"
    parts = [f"Digest ({len(items)} {'item' if len(items) == 1 else 'items'})"]
    # Budget per entry so every item keeps its title and available links.
    offset = _utf16_length(parts[0]) + len(separator)
    limit = (_MESSAGE_LIMIT - offset - (len(items) - 1) * len(separator)) // len(items)
    label_limit = min(128, limit // (2 * max(1, len(options.links))) - 1)
    entities: list[Entity] = []
    for item in items:
        text, item_entities = _format_item(item, options, limit, min(256, limit // 8), label_limit)
        parts.append(text)
        for entity in item_entities:
            entity["offset"] = int(entity["offset"]) + offset
        entities.extend(item_entities)
        offset += _utf16_length(text) + len(separator)
    return _payload(separator.join(parts), entities)
