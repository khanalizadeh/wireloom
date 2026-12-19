"""Stable identity within a provider namespace."""

import re
from typing import NamedTuple

from ..models import NewsItem


class ItemIdentity(NamedTuple):
    provider: str
    kind: str
    value: str


class ItemIdentityError(ValueError):
    """An item has no usable provider ID or fallback URL."""


_WEB_URL = re.compile(r"(https?)://([a-z0-9.-]+)(:[0-9]+)?([/?#].*)?", re.IGNORECASE | re.ASCII)


def item_identity(item: NewsItem) -> ItemIdentity:
    if item.provider_item_id:
        return ItemIdentity(item.provider, "id", item.provider_item_id)

    url = item.url
    if not url.strip():
        raise ItemIdentityError("An item without a provider ID requires a nonblank URL")
    match = _WEB_URL.fullmatch(url)
    if match:
        scheme, host, port, remainder = match.groups()
        url = f"{scheme.lower()}://{host.lower()}{port or ''}{remainder or ''}"
    return ItemIdentity(item.provider, "url", url)
