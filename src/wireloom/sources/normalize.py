"""Normalize text and links from public source payloads."""

from html.parser import HTMLParser
from urllib.parse import urlsplit


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"br", "div", "li", "p"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"div", "li", "p"}:
            self.parts.append(" ")


def plain_text(value: object, *, html: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    if html:
        parser = _TextParser()
        try:
            parser.feed(value)
            parser.close()
        except (AssertionError, ValueError):
            return None
        value = "".join(parser.parts)
    # Keep whitespace for word boundaries and discard non-printing controls.
    value = "".join(char for char in value if char.isprintable() or char.isspace())
    return " ".join(value.split()) or None


def web_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if any(char.isspace() or not char.isprintable() for char in url):
        return None
    try:
        parts = urlsplit(url)
        if parts.scheme in {"https", "http"} and parts.hostname and parts.username is None:
            if parts.port == 0:
                return None
            return url
    except ValueError:
        pass
    return None
