"""Scaffold a project and load its optional local environment file."""

import json
import os
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from textwrap import indent

import yaml
from pydantic import ValidationError

from .config import ConfigError, default_registry, parse_config
from .config.loader import register_plugins
from .config.schemas import EngineConfig, StorageConfig
from .registry import AdapterExample, AdapterRegistry, UnknownAdapterError

PROJECT_CONFIG = "wireloom.yaml"
_SOURCE_FILTERS = {
    "hackernews": {"min_score": 50, "min_comments": 5},
    "lobsters": {"min_score": 10, "min_comments": 2},
}
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _adapter_example(catalog: AdapterRegistry, kind: str, name: str) -> AdapterExample:
    try:
        example = catalog.example_for(name)
    except UnknownAdapterError:
        raise ConfigError(f"Unknown {kind} type {name!r}. Use --plugin to load an installed plugin module.") from None
    if example is None:
        try:
            catalog.validate_options(name, {})
        except ValidationError:
            raise ConfigError(f"The {kind} {name!r} requires options and has no scaffold example. "
                              "See the plugin's configuration instructions.") from None
        settings: dict[str, object] = {"type": name}
        if kind == "source":
            settings["interval_seconds"] = 900
        settings["options"] = {}
        return AdapterExample(yaml.safe_dump(settings, sort_keys=False))
    try:
        settings = yaml.safe_load(example.yaml)
    except (yaml.YAMLError, RecursionError):
        raise ConfigError(f"The {kind} {name!r} has an invalid YAML example.") from None
    if not isinstance(settings, dict) or settings.get("type") != name:
        raise ConfigError(f"The {kind} {name!r} example must use the matching type.")
    if any(not isinstance(key, str) or not _ENV_NAME.fullmatch(key) for key in example.environment):
        raise ConfigError(f"The {kind} {name!r} example contains an invalid environment variable name.")
    return example


def _scaffold(
    sources: Sequence[str], publishers: Sequence[str], processors: Sequence[str], plugins: Sequence[str],
) -> tuple[str, list[str]]:
    registry = default_registry()
    modules = list(dict.fromkeys(plugins))
    register_plugins(modules, registry)
    source_examples = {name: _adapter_example(registry.sources, "source", name) for name in dict.fromkeys(sources)}
    publisher_examples = {name: _adapter_example(registry.publishers, "publisher", name)
                          for name in dict.fromkeys(publishers)}
    processor_examples = {name: _adapter_example(registry.processors, "processor", name)
                          for name in dict.fromkeys(processors)}
    environment = list(dict.fromkeys(
        key for examples in (source_examples, publisher_examples, processor_examples)
        for example in examples.values() for key in example.environment
    ))
    engine = EngineConfig()
    lines = ["""# Wireloom project settings
# Edit this file, then run `wireloom validate .` from the project directory.
# Try `wireloom run . --dry-run` to preview eligible items. Restart the service
# after changing settings. Use spaces for indentation.
#
# Keep credentials in the environment or in .env beside this file. For adapters
# that need credentials, copy .env.example to .env and fill in the values there.
version: 1

# Installed Python modules to load. Use trusted modules that register Wireloom adapters.""",
             yaml.safe_dump({"plugins": modules}, sort_keys=False).rstrip(), f"""
storage:
  # This path is relative to this YAML. Each project directory gets its own SQLite file.
  # SQLite records observed items, pending deliveries, and what each destination received.
  path: {StorageConfig().path}

engine:
  # Maximum number of sources that can fetch at once.
  max_concurrent_sources: {engine.max_concurrent_sources}
  # Deadline in seconds for each complete fetch or send attempt.
  request_timeout_seconds: {engine.request_timeout_seconds:g}
  retry:
    # Total attempts per retry cycle, including the first one.
    max_attempts: {engine.retry.max_attempts}
    # Backoff grows between these bounds. Providers can request a longer wait.
    initial_delay_seconds: {engine.retry.initial_delay_seconds:g}
    max_delay_seconds: {engine.retry.max_delay_seconds:g}

# Define each source once. Feeds can share it and apply different filters.
sources:"""]
    for name, example in source_examples.items():
        lines.extend((f"  {json.dumps(name)}:", indent(example.yaml.rstrip(), "    ")))

    lines.extend(("", "# Define a named instance for each destination. Keep the ID stable for deduplication.",
                  "publishers:"))
    for name, example in publisher_examples.items():
        lines.extend((f"  {json.dumps(name)}:", indent(example.yaml.rstrip(), "    ")))
        digest_limit = registry.publishers.digest_limit(name)
        if digest_limit is not None:
            lines.extend(("    # Items are sent individually by default. To space them out, uncomment:",
                          "    # delivery:", "    #   mode: individual", "    #   interval_seconds: 300"))
        if digest_limit:
            lines.extend(("    # To group items into one digest per interval, use these delivery settings:",
                          "    # delivery:", "    #   mode: digest",
                          "    #   interval_seconds: 3600  # The first digest waits this long.",
                          f"    #   batch_size: {min(8, digest_limit)}  # Valid range is 2–{digest_limit}."))

    lines.extend(("", "# Feeds connect source IDs to publisher IDs.",
                  "feeds:", "  news:", "    sources:"))
    for name in source_examples:
        lines.append(f"      - source: {json.dumps(name)}")
        filters = {
            rule: threshold for rule, threshold in _SOURCE_FILTERS.get(name, {}).items()
            if rule not in processor_examples
        }
        if filters:
            lines.extend(("        # Stories must meet all thresholds listed for this source.",
                          "        processors:"))
            for rule, threshold in filters.items():
                lines.extend((f"          - type: {rule}",
                              f"            options: {{threshold: {threshold}, on_missing: drop}}"))
    lines.append("    # Feed-wide processors run in order after the filters on individual sources.")
    if processor_examples:
        lines.append("    processors:")
        for example in processor_examples.values():
            lines.extend(("      -", indent(example.yaml.rstrip(), "        ")))
    else:
        lines.extend(("    # To enable these examples, uncomment the following lines:",
                      "    # processors:",
                      "    #   - type: keyword  # Matches the title or summary, ignoring case.",
                      "    #     options: {keywords: [python, linux], mode: include}  # Or use exclude.",
                      "    #   - type: max_age  # Uses the publication time when supplied.",
                      "    #     options: {hours: 48, on_missing: drop}"))
    lines.append("    publishers:")
    lines.extend(f"      - {json.dumps(name)}" for name in publisher_examples)
    document = "\n".join(lines) + "\n"
    parse_config(document, registry=registry)
    return document, environment


def create_project(
    path: Path, sources: Sequence[str], publishers: Sequence[str], *,
    processors: Sequence[str] = (), plugins: Sequence[str] = (),
) -> Path:
    if path.exists() or path.is_symlink():
        raise ConfigError("Project directory already exists. Choose a new directory name.")
    document, environment = _scaffold(sources, publishers, processors, plugins)

    try:
        path.mkdir()
    except FileExistsError:
        raise ConfigError("Project directory already exists. Choose a new directory name.") from None
    except OSError:
        raise ConfigError("Could not create the project directory. Check its parent path and permissions.") from None

    try:
        (path / PROJECT_CONFIG).write_text(document, encoding="utf-8")
        (path / ".gitignore").write_text(".env\n.env.*\n!.env.example\ndata/\n", encoding="utf-8")
        if environment:
            (path / ".env.example").write_text("".join(f"{key}=\n" for key in environment), encoding="utf-8")
    except OSError:
        raise ConfigError("Could not write the scaffold. Check the new project directory and its permissions.") from None
    return path / PROJECT_CONFIG


@contextmanager
def project_environment(directory: Path) -> Iterator[None]:
    path = directory / ".env"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        lines = []
    except (OSError, UnicodeError):
        raise ConfigError("Could not read the project .env file as UTF-8") from None

    values = {}
    for number, line in enumerate(lines, start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not _ENV_NAME.fullmatch(key) or key in values or "\0" in value:
            raise ConfigError(f".env line {number}: expected a unique NAME=value assignment")
        if len(value) >= 2 and value[0] in ("'", '"') and value[-1] == value[0]:
            value = value[1:-1]
        values[key] = value

    added = []
    try:
        for key, value in values.items():
            if key not in os.environ:
                os.environ[key] = value
                added.append(key)
        yield
    finally:
        for key in added:
            os.environ.pop(key, None)
