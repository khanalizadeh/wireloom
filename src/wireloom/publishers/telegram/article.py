"""Render feed HTML as the subset supported inside a Telegram rich message."""

from html import escape
from html.parser import HTMLParser
from urllib.parse import urljoin

from ...models import NewsItem
from ...sources.normalize import web_url

_INLINE = {"a", "b", "code", "del", "em", "i", "s", "strong", "u"}
_BLOCKS = {"blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "li", "ol", "p", "pre", "ul"}
_HIDDEN = {"script", "style", "template"}


class _ArticleParser(HTMLParser):
    def __init__(self, base_url: str, *, include_images: bool, include_inline_links: bool) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.include_images = include_images
        self.include_inline_links = include_inline_links
        self.parts: list[str] = []
        self.tags: list[tuple[str, str, str]] = []
        self.hidden: str | None = None
        self.has_body = False

    def _url(self, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        try:
            return web_url(urljoin(self.base_url, value.strip()))
        except ValueError:
            return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.hidden:
            return
        if tag in _HIDDEN:
            self.hidden = tag
            return
        attributes = dict(attrs)
        if tag == "img" and self.include_images:
            url = self._url(attributes.get("src"))
            if url:
                self._image(url)
            return
        if tag in {"br", "hr"}:
            self.parts.append(f"<{tag}>")
            return

        element = "p" if tag == "div" else tag
        if element not in _INLINE | _BLOCKS:
            return
        if tag == "a":
            url = self._url(attributes.get("href")) if self.include_inline_links else None
            if not url:
                return
            opening = f'<a href="{escape(url)}">'
        else:
            opening = f"<{element}>"
        self.tags.append((tag, element, opening))
        self.parts.append(opening)

    def _image(self, url: str) -> None:
        # Keep media outside paragraphs, headings, and inline formatting.
        split = len(self.tags)
        while split and self.tags[split - 1][1] not in {"li", "blockquote"}:
            split -= 1
        tail = self.tags[split:]
        self.parts.extend(f"</{element}>" for _, element, _ in reversed(tail))
        self.parts.append(f'<img src="{escape(url)}">')
        self.parts.extend(opening for _, _, opening in tail)
        self.has_body = True

    def handle_endtag(self, tag: str) -> None:
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
            return
        for index in range(len(self.tags) - 1, -1, -1):
            if self.tags[index][0] == tag:
                self._close(index)
                break

    def _close(self, index: int) -> None:
        self.parts.extend(f"</{element}>" for _, element, _ in reversed(self.tags[index:]))
        del self.tags[index:]

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(escape(data))
            self.has_body |= bool(data.strip())

    def close(self) -> None:
        super().close()
        self._close(0)


def format_article_body(item: NewsItem, *, include_images: bool, include_inline_links: bool) -> str:
    if item.article_html:
        parser = _ArticleParser(
            item.url, include_images=include_images, include_inline_links=include_inline_links,
        )
        try:
            parser.feed(item.article_html)
            parser.close()
        except (AssertionError, ValueError):
            pass
        else:
            return "".join(parser.parts) if parser.has_body else ""

    if item.article_text and item.article_text.strip():
        body = "<br>".join(escape(line) for line in item.article_text.splitlines())
        return f"<p>{body}</p>"
    return ""
