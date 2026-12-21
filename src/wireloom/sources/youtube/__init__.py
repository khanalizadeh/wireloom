"""Poll a public YouTube channel's uploads through the RSS/Atom plugin."""

from pydantic import Field

from ...interfaces import Source
from ...registry import AdapterExample, AdapterOptions, PluginManifest, Registry


class YouTubeOptions(AdapterOptions):
    channel_id: str = Field(pattern=r"^UC[A-Za-z0-9_-]{22}$")


def register(registry: Registry) -> None:
    def build(options: YouTubeOptions) -> Source:
        url = f"https://www.youtube.com/xml/feeds/videos.xml?channel_id={options.channel_id}"
        return registry.sources.build("rss", {"url": url})

    registry.sources.register("youtube", YouTubeOptions, build, example=AdapterExample.from_package(__name__))


MANIFEST = PluginManifest(register=register, dependencies=("wireloom.sources.rss",))
