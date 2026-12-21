"""Read YAML and validate its structure, options, and cross-references."""

from collections.abc import Sequence
from importlib import import_module
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from ..registry import AdapterRegistry, Registry, UnknownAdapterError
from .defaults import default_registry
from .schemas import PluginModule, ProcessorConfig, WireloomConfig

_PLUGIN_NAMES = TypeAdapter(list[PluginModule])


class ConfigError(ValueError):
    """Invalid Wireloom configuration, with diagnostics safe to report."""


class _ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        mapping = {}
        for key_node, value_node in node.value:
            mark = key_node.start_mark
            location = f"line {mark.line + 1}, column {mark.column + 1}"
            if key_node.tag != "tag:yaml.org,2002:str":
                raise ConfigError(f"{location}: YAML mapping keys must be strings")
            key = self.construct_object(key_node, deep=deep)
            if key in mapping:
                raise ConfigError(f"{location}: duplicate YAML key")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


_VALIDATION_MESSAGES = {
    "missing": "required field is missing",
    "extra_forbidden": "unknown field",
    "model_type": "expected a mapping",
    "dict_type": "expected a mapping",
    "list_type": "expected a list",
    "string_type": "expected a string",
    "int_type": "expected an integer",
    "float_type": "expected a number",
    "bool_type": "expected a boolean",
    "literal_error": "unsupported value; see the permitted values in the schema",
    "string_pattern_mismatch": "invalid format; see the configuration schema",
    "string_too_short": "expected a nonblank string",
    "too_short": "expected a nonempty collection",
    "too_long": "collection exceeds its permitted length",
    "string_too_long": "string exceeds its permitted length",
    "finite_number": "expected a finite number",
    "recursion_loop": "recursive values are unsupported",
    "url_parsing": "expected a valid URL",
    "url_scheme": "expected an HTTP or HTTPS URL",
    "url_type": "expected a URL string",
}


def _field_path(parts: Sequence[str | int]) -> str:
    path = ""
    for part in parts:
        if isinstance(part, int):
            path += f"[{part}]"
        elif part.isascii() and all(char.isalnum() or char in "_-" for char in part) and part:
            path += f".{part}" if path else part
        else:
            path += "[key]"
    return path or "configuration"


def _validation_errors(error: ValidationError, prefix: tuple[str | int, ...] = ()) -> list[str]:
    diagnostics = []
    for issue in error.errors(include_input=False, include_url=False):
        kind = issue["type"]
        location = prefix + issue["loc"]
        if location == ("version",) and kind != "missing":
            message = "expected the integer 1"
        elif kind == "greater_than":
            message = f"must be greater than {issue['ctx']['gt']}"
        elif kind == "greater_than_equal":
            message = f"must be at least {issue['ctx']['ge']}"
        elif kind == "less_than_equal":
            message = f"must be at most {issue['ctx']['le']}"
        else:
            message = _VALIDATION_MESSAGES.get(kind, "invalid value; check the schema")
        diagnostics.append(f"{_field_path(location)}: {message}")
    return diagnostics


def _check_modules(config: WireloomConfig, registry: Registry) -> list[str]:
    errors = []

    def check_options(
        catalog: AdapterRegistry,
        category: str,
        name: str,
        options: dict[str, Any],
        path: tuple[str | int, ...],
    ) -> None:
        try:
            catalog.validate_options(name, options)
        except UnknownAdapterError:
            errors.append(f"{_field_path((*path, 'type'))}: unknown {category} type")
        except ValidationError as error:
            errors.extend(_validation_errors(error, (*path, "options")))

    def check_processors(processors: list[ProcessorConfig], path: tuple[str | int, ...]) -> None:
        for index, processor in enumerate(processors):
            check_options(registry.processors, "processor", processor.type, processor.options,
                          (*path, "processors", index))

    for name, source in config.sources.items():
        check_options(registry.sources, "source", source.type, source.options, ("sources", name))
    for name, publisher in config.publishers.items():
        check_options(registry.publishers, "publisher", publisher.type, publisher.options,
                      ("publishers", name))
        path = f"publishers.{name}.delivery"
        delivery = publisher.delivery
        limit = registry.publishers.digest_limit(publisher.type)
        if delivery.mode == "digest":
            if limit is None:
                if delivery.batch_size is not None:
                    errors.append(f"{path}.batch_size: omit to include the full window in one digest")
            elif limit == 0:
                errors.append(f"{path}.mode: this publisher does not support digests")
            elif delivery.batch_size is not None and delivery.batch_size > limit:
                errors.append(f"{path}.batch_size: must be at most {limit} for this publisher")
            if delivery.interval_seconds is None:
                errors.append(f"{path}.interval_seconds: required for digest mode")
            if limit is not None and delivery.batch_size is None:
                errors.append(f"{path}.batch_size: required for digest mode")
        elif limit is None:
            errors.append(f"{path}.mode: this publisher requires digest mode")
        elif delivery.batch_size is not None:
            errors.append(f"{path}.batch_size: only supported in digest mode")
    for name, feed in config.feeds.items():
        path = ("feeds", name)
        for index, reference in enumerate(feed.sources):
            reference_path = (*path, "sources", index)
            if reference.source not in config.sources:
                errors.append(f"{_field_path((*reference_path, 'source'))}: ID is not defined in sources")
            check_processors(reference.processors, reference_path)
        check_processors(feed.processors, path)
        for index, publisher in enumerate(feed.publishers):
            if publisher not in config.publishers:
                errors.append(f"{_field_path((*path, 'publishers', index))}: ID is not defined in publishers")
    return errors


def _parse_yaml(document: str) -> Any:
    try:
        return yaml.load(document, Loader=_ConfigLoader)
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ConfigError(f"Invalid YAML{location}") from None
    except (yaml.YAMLError, RecursionError):
        raise ConfigError("Invalid YAML") from None


def _read_yaml(path: Path) -> Any:
    try:
        document = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise ConfigError("Configuration file was not found") from None
    except (OSError, UnicodeError, ValueError):
        raise ConfigError("Could not read the configuration file as UTF-8") from None
    return _parse_yaml(document)


def _resolve_instances(data: Any, directory: Path | None) -> Any:
    if not isinstance(data, dict):
        return data
    resolved = dict(data)
    for category in ("sources", "publishers"):
        instances = data.get(category)
        if not isinstance(instances, dict):
            continue
        resolved[category] = dict(instances)
        for name, instance in instances.items():
            if not isinstance(instance, dict) or "file" not in instance:
                continue
            diagnostic_path = _field_path((category, name, "file"))
            try:
                resolved[category][name] = _read_instance(instance, directory)
            except ConfigError as error:
                raise ConfigError(f"{diagnostic_path}: {error}") from None
    return resolved


def _read_instance(instance: dict, directory: Path | None) -> dict:
    if len(instance) != 1:
        raise ConfigError("Use either inline settings or a file reference for this instance")
    reference = instance["file"]
    if not isinstance(reference, str) or not reference.strip():
        raise ConfigError("Expected a relative YAML file path")
    if directory is None:
        raise ConfigError("File references require load_config with a root YAML file")
    reference_path = Path(reference)
    if reference_path.is_absolute() or PureWindowsPath(reference).anchor or "://" in reference:
        raise ConfigError("Expected a relative YAML file path within the configuration directory")
    try:
        base = directory.resolve()
        path = (base / reference_path).resolve()
    except (OSError, RuntimeError, ValueError):
        raise ConfigError("Could not resolve the configuration file path") from None
    if not path.is_relative_to(base):
        raise ConfigError("File references must stay within the configuration directory")

    settings = _read_yaml(path)
    if not isinstance(settings, dict) or "file" in settings:
        raise ConfigError("Referenced files must contain an inline instance mapping")
    return settings


def register_plugins(modules: Sequence[str], registry: Registry) -> None:
    try:
        names = _PLUGIN_NAMES.validate_python(list(modules))
    except ValidationError as error:
        raise ConfigError("\n".join(_validation_errors(error, ("plugins",)))) from None
    for index, name in enumerate(names):
        if name in registry._loaded_plugins:
            continue
        try:
            module = import_module(name)
        except ModuleNotFoundError as error:
            message = (
                f"plugin module {name!r} is not installed"
                if error.name and (name == error.name or name.startswith(error.name + "."))
                else f"plugin {name!r} has a missing dependency"
            )
            raise ConfigError(f"plugins[{index}]: {message}") from None
        except Exception as error:
            raise ConfigError(f"plugins[{index}]: could not import {name!r} ({type(error).__name__})") from None
        register = getattr(module, "register", None)
        if not callable(register):
            raise ConfigError(f"plugins[{index}]: {name!r} must define register(registry)")
        try:
            register(registry)
        except Exception as error:
            raise ConfigError(f"plugins[{index}]: {name!r} could not register adapters ({type(error).__name__})") from None
        registry._loaded_plugins.add(name)


def _validate_config(data: Any, registry: Registry | None) -> WireloomConfig:
    try:
        config = WireloomConfig.model_validate(data)
    except ValidationError as error:
        raise ConfigError("\n".join(_validation_errors(error))) from None

    registry = registry if registry is not None else default_registry()
    register_plugins(config.plugins, registry)
    errors = _check_modules(config, registry)
    if errors:
        raise ConfigError("\n".join(errors))
    return config


def parse_config(document: str, *, registry: Registry | None = None) -> WireloomConfig:
    """Parse trusted inline YAML, including any explicit plugin registrations."""
    return _validate_config(_resolve_instances(_parse_yaml(document), None), registry)


def load_config(path: str | Path, *, registry: Registry | None = None) -> WireloomConfig:
    """Load trusted project YAML and resolve paths relative to its directory."""
    root = Path(path).absolute()
    config = _validate_config(_resolve_instances(_read_yaml(root), root.parent), registry)
    if not Path(config.storage.path).is_absolute():
        config.storage.path = str(root.parent / config.storage.path)
    return config
