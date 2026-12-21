"""Register adapter types independently of configuration and orchestration."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Generic, TypeVar

from pydantic import BaseModel, ConfigDict

from .interfaces import DigestPublisher, Processor, Publisher, Source

AdapterT = TypeVar("AdapterT")
OptionsT = TypeVar("OptionsT", bound="AdapterOptions")


class AdapterOptions(BaseModel):
    """Base for adapter-specific option schemas."""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class UnknownAdapterError(LookupError):
    """The type has no declaration or registration in this registry."""


class UnavailableAdapterError(LookupError):
    """The type is declared for configuration but has no implementation."""


@dataclass(frozen=True, slots=True)
class AdapterExample:
    """Public YAML settings and environment variable names for project scaffolds."""

    yaml: str
    environment: tuple[str, ...] = ()

    @classmethod
    def from_package(cls, package: str, *environment: str) -> "AdapterExample":
        resource = files(package).joinpath("config.example.yaml")
        return cls(resource.read_text(encoding="utf-8"), environment)


@dataclass(frozen=True, slots=True)
class _Definition(Generic[AdapterT]):
    options_model: type[AdapterOptions] | None
    build: Callable[[Mapping[str, object]], AdapterT] | None = None
    example: AdapterExample | None = None


class AdapterRegistry(Generic[AdapterT]):
    def __init__(self) -> None:
        self._definitions: dict[str, _Definition[AdapterT]] = {}

    def declare(self, name: str, options_model: type[AdapterOptions] | None = None) -> None:
        """Recognize a type before an implementation is available."""
        if name in self._definitions:
            raise ValueError(f"Adapter type {name!r} is already declared or registered")
        self._definitions[name] = _Definition(options_model)

    def register(
        self,
        name: str,
        options_model: type[OptionsT],
        factory: Callable[[OptionsT], AdapterT],
        *,
        example: AdapterExample | None = None,
    ) -> None:
        """Add a factory, optionally filling an existing declaration."""
        existing = self._definitions.get(name)
        if existing is not None:
            if existing.build is not None:
                raise ValueError(f"Adapter type {name!r} already has a factory")
            if existing.options_model is not None and existing.options_model is not options_model:
                raise ValueError(f"Adapter type {name!r} already has a different options schema")

        def build(options: Mapping[str, object]) -> AdapterT:
            return factory(options_model.model_validate(dict(options)))

        self._definitions[name] = _Definition(options_model, build, example)

    def _resolve(self, name: str) -> _Definition[AdapterT]:
        if name not in self._definitions:
            raise UnknownAdapterError(f"Unknown adapter type {name!r}")
        return self._definitions[name]

    def validate_options(self, name: str, options: Mapping[str, object]) -> None:
        schema = self._resolve(name).options_model
        if schema is not None:
            schema.model_validate(dict(options))

    def example_for(self, name: str) -> AdapterExample | None:
        definition = self._resolve(name)
        if definition.build is None:
            raise UnavailableAdapterError(f"Adapter type {name!r} has no registered implementation")
        return definition.example

    def build(self, name: str, options: Mapping[str, object]) -> AdapterT:
        factory = self._resolve(name).build
        if factory is None:
            raise UnavailableAdapterError(f"Adapter type {name!r} has no registered implementation")
        return factory(options)


class PublisherRegistry(AdapterRegistry[Publisher]):
    def __init__(self) -> None:
        super().__init__()
        self._digest_limits: dict[str, int | None] = {}

    def register_digest(
        self, name: str, options_model: type[OptionsT],
        factory: Callable[[OptionsT], DigestPublisher], *, max_items: int | None,
        example: AdapterExample | None = None,
    ) -> None:
        """Register a digest publisher. None requires digest mode without a batch cap."""
        if max_items is not None and max_items < 2:
            raise ValueError("A digest publisher must support at least two items")
        self.register(name, options_model, factory, example=example)
        self._digest_limits[name] = max_items

    def digest_limit(self, name: str) -> int | None:
        return self._digest_limits.get(name, 0)


@dataclass(slots=True)
class Registry:
    sources: AdapterRegistry[Source] = field(default_factory=AdapterRegistry)
    processors: AdapterRegistry[Processor] = field(default_factory=AdapterRegistry)
    publishers: PublisherRegistry = field(default_factory=PublisherRegistry)
    _loaded_plugins: set[str] = field(default_factory=set, init=False, repr=False)

    def _register_plugin(self, name: str, manifest: "PluginManifest") -> None:
        # A failed hook must leave its adapter names available for a retry.
        sources = self.sources._definitions.copy()
        processors = self.processors._definitions.copy()
        publishers = self.publishers._definitions.copy()
        digest_limits = self.publishers._digest_limits.copy()
        try:
            manifest.register(self)
        except BaseException:
            self.sources._definitions = sources
            self.processors._definitions = processors
            self.publishers._definitions = publishers
            self.publishers._digest_limits = digest_limits
            raise
        self._loaded_plugins.add(name)


@dataclass(frozen=True, slots=True)
class PluginManifest:
    """Registration hook and required Wireloom plugin module names."""

    register: Callable[[Registry], None]
    dependencies: tuple[str, ...]
