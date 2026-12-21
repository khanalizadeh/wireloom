from pathlib import Path
from importlib.resources import files
from unittest.mock import Mock

import pytest
import yaml
from pydantic import field_validator

from wireloom.config import ConfigError, load_config, parse_config
from wireloom.registry import AdapterOptions


@pytest.fixture
def fixture_document(fixture_path):
    return yaml.safe_load(fixture_path.read_text(encoding="utf-8"))


def test_example_parses_without_credentials(monkeypatch):
    monkeypatch.delenv("WIRELOOM_TELEGRAM_TOKEN", raising=False)
    example = Path(__file__).parents[1] / "examples" / "wireloom.yaml"
    config = load_config(example)

    assert config.version == 1
    assert config.sources["hn"].options == {"listing": "top", "limit": 30}
    assert config.feeds["technology"].publishers == ["tech_telegram", "console"]
    first, second = (config.feeds[name].sources[0] for name in ("technology", "technology_preview"))
    assert first.source == second.source == "hn"
    assert first.processors[0].options["threshold"] == 150
    assert second.processors[0].options["threshold"] == 50


def test_test_only_types_need_explicit_registration(registry, fixture_path):
    with pytest.raises(ConfigError, match="sources.fixture_news.type: unknown source type"):
        load_config(fixture_path)
    config = load_config(fixture_path, registry=registry)
    assert config.feeds["example"].sources[0].source == "fixture_news"
    assert Path(config.storage.path) == fixture_path.parent / "data" / "wireloom.sqlite3"


@pytest.mark.parametrize(("replacement", "expected"), [
    ("", "interval_seconds: required field is missing"),
    ("    interval_seconds: 0", "interval_seconds: must be greater than 0"),
    ("    interval_seconds: -5", "interval_seconds: must be greater than 0"),
    ("    interval_seconds: '300'", "interval_seconds: expected an integer"),
    ("    interval_seconds: true", "interval_seconds: expected an integer"),
    ("    interval_seconds: 300.0", "interval_seconds: expected an integer"),
])
def test_invalid_intervals_report_source_path(registry, fixture_path, replacement, expected):
    content = fixture_path.read_text(encoding="utf-8").replace("    interval_seconds: 300", replacement)
    with pytest.raises(ConfigError) as error:
        parse_config(content, registry=registry)
    assert str(error.value) == f"sources.fixture_news.{expected}"


@pytest.mark.parametrize("value", [True, 1.0, "1", 2])
def test_version_is_a_strict_integer(registry, fixture_document, value):
    fixture_document["version"] = value
    with pytest.raises(ConfigError, match="version: expected the integer 1"):
        parse_config(yaml.safe_dump(fixture_document), registry=registry)


def test_unknown_types_and_dangling_references_report_all_locations(registry, fixture_document):
    fixture_document["sources"]["fixture_news"]["type"] = "unknown_source"
    fixture_document["publishers"]["preview"]["type"] = "unknown_publisher"
    feed = fixture_document["feeds"]["example"]
    feed["sources"][0]["source"] = "missing"
    feed["processors"] = [{"type": "unknown_processor"}]
    feed["publishers"] = ["missing"]

    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(fixture_document), registry=registry)
    assert set(str(error.value).splitlines()) == {
        "sources.fixture_news.type: unknown source type",
        "publishers.preview.type: unknown publisher type",
        "feeds.example.sources[0].source: ID is not defined in sources",
        "feeds.example.processors[0].type: unknown processor type",
        "feeds.example.publishers[0]: ID is not defined in publishers",
    }


@pytest.mark.parametrize(("rule", "diagnostic"), [
    ({"type": "min_score"}, "threshold: required field is missing"),
    ({"type": "min_score", "options": {"threshold": -1}}, "threshold: must be at least 0"),
    ({"type": "min_score", "options": {"threshold": "10"}}, "threshold: expected an integer"),
    ({"type": "max_age", "options": {"hours": 0}}, "hours: must be greater than 0.0"),
    ({"type": "max_age", "options": {"hours": float("inf")}}, "hours: expected a finite number"),
    ({"type": "keyword", "options": {"keywords": []}}, "keywords: expected a nonempty collection"),
    ({"type": "keyword", "options": {"keywords": [" "]}}, "keywords[0]: expected a nonblank string"),
    ({"type": "fixture_processor", "options": {"threshold": -1}}, "threshold: must be at least 0"),
])
def test_processor_options_have_nested_error_paths(registry, fixture_document, rule, diagnostic):
    fixture_document["feeds"]["example"]["sources"][0]["processors"] = [rule]

    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(fixture_document), registry=registry)
    assert str(error.value) == f"feeds.example.sources[0].processors[0].options.{diagnostic}"


def test_wrong_shape_and_misplaced_retrieval_options(registry, fixture_document):
    fixture_document["sources"]["fixture_news"]["options"] = []
    fixture_document["feeds"]["example"]["sources"][0]["options"] = {"limit": 5}

    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(fixture_document), registry=registry)
    assert set(str(error.value).splitlines()) == {
        "sources.fixture_news.options: expected a mapping",
        "feeds.example.sources[0].options: unknown field",
    }


def test_adapter_errors_do_not_report_option_values_or_instantiate_factory(registry, fixture_document):
    class SecretOptions(AdapterOptions):
        token_env: str

        @field_validator("token_env")
        @classmethod
        def verify_reference(cls, value):
            if not value.isupper():
                raise ValueError(f"Invalid environment reference: {value}")
            return value

    factory = Mock()
    registry.publishers.register("fixture_secret", SecretOptions, factory)
    publisher = fixture_document["publishers"]["preview"]
    publisher.update(type="fixture_secret", options={"token_env": "fake-secret-value"})

    with pytest.raises(ConfigError) as error:
        parse_config(yaml.safe_dump(fixture_document), registry=registry)
    assert "publishers.preview.options.token_env: invalid value" in str(error.value)
    assert "fake-secret-value" not in str(error.value)

    publisher["options"]["token_env"] = "UNSET_SERVICE_TOKEN"
    parse_config(yaml.safe_dump(fixture_document), registry=registry)
    factory.assert_not_called()


@pytest.mark.parametrize(("document", "diagnostic"), [
    ("version: 1\nversion: secret\n", "line 2, column 1: duplicate YAML key"),
    ("sources:\n  42: secret\n", "line 2, column 3: YAML mapping keys must be strings"),
    ("version:\n  - secret\n other: value\n", "Invalid YAML at line 3"),
    ("version: !!python/object:secret {}\n", "Invalid YAML at line 1"),
])
def test_yaml_errors_do_not_report_document_snippets(document, diagnostic):
    with pytest.raises(ConfigError) as error:
        parse_config(document)
    assert diagnostic in str(error.value)
    assert "secret" not in str(error.value)


def test_source_and_publisher_fragments_can_mix_with_inline_instances(tmp_path, registry, fixture_document, monkeypatch):
    config_directory = tmp_path / "deployment"
    source_directory = config_directory / "sources" / "fixture"
    publisher_directory = config_directory / "publishers" / "preview"
    source_directory.mkdir(parents=True)
    publisher_directory.mkdir(parents=True)

    for kind, name, directory in (
        ("sources", "fixture_news", source_directory), ("publishers", "preview", publisher_directory),
    ):
        fragment = directory / "config.yaml"
        fragment.write_text(yaml.safe_dump(fixture_document[kind][name]), encoding="utf-8")
        fixture_document[kind][name] = {"file": fragment.relative_to(config_directory).as_posix()}
    fixture_document["publishers"]["console"] = {"type": "console"}
    fixture_document["feeds"]["example"]["publishers"].append("console")
    root = config_directory / "wireloom.yaml"
    document = yaml.safe_dump(fixture_document)
    root.write_text(document, encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    config = load_config(root, registry=registry)

    assert config.sources["fixture_news"].interval_seconds == 300
    assert config.publishers["preview"].type == "fixture_publisher"
    assert config.feeds["example"].publishers == ["preview", "console"]
    with pytest.raises(ConfigError, match="File references require load_config"):
        parse_config(document, registry=registry)


@pytest.mark.parametrize(("reference", "fragment", "message"), [
    ({"file": "fragment.yaml"}, None, "Configuration file was not found"),
    ({"file": "fragment.yaml", "type": "mock"}, None, "either inline settings or a file reference"),
    ({"file": "../other.yaml"}, None, "must stay within the configuration directory"),
    ({"file": "https://example.test/config.yaml"}, None, "Expected a relative YAML file path"),
    ({"file": "fragment.yaml"}, "file: another.yaml\n", "must contain an inline instance mapping"),
    ({"file": "fragment.yaml"}, "type: [\n", "Invalid YAML at line"),
    ({"file": "fragment.yaml"}, "type: mock\ntype: rss\n", "duplicate YAML key"),
])
def test_bad_fragment_references_identify_instance_and_problem(tmp_path, fixture_document, registry,
                                                               reference, fragment, message):
    fixture_document["sources"]["fixture_news"] = reference
    root = tmp_path / "wireloom.yaml"
    root.write_text(yaml.safe_dump(fixture_document), encoding="utf-8")
    if fragment is not None:
        (tmp_path / "fragment.yaml").write_text(fragment, encoding="utf-8")

    with pytest.raises(ConfigError) as error:
        load_config(root, registry=registry)

    assert str(error.value).startswith("sources.fixture_news.file:")
    assert message in str(error.value)


def test_bundled_adapter_examples_validate_as_instance_fragments():
    sources = {
        name: yaml.safe_load(files(f"wireloom.sources.{name}").joinpath("config.example.yaml").read_text(encoding="utf-8"))
        for name in ("hackernews", "lobsters", "mock", "reddit", "rss")
    }
    publishers = {
        name: yaml.safe_load(files(f"wireloom.publishers.{name}").joinpath("config.example.yaml").read_text(encoding="utf-8"))
        for name in ("console", "telegram")
    }

    config = parse_config(yaml.safe_dump({
        "version": 1,
        "plugins": ["wireloom.sources.mock", "wireloom.sources.reddit", "wireloom.sources.rss"],
        "sources": sources,
        "publishers": publishers,
        "feeds": {"demo": {"sources": [{"source": name} for name in sources], "publishers": list(publishers)}},
    }))

    assert set(config.sources) == set(sources)
    assert set(config.publishers) == set(publishers)


@pytest.mark.parametrize(("publisher_type", "delivery", "field"), [
    ("console", {"interval_seconds": -1}, "interval_seconds"),
    ("console", {"mode": "digest", "batch_size": 5}, "interval_seconds"),
    ("console", {"mode": "digest", "interval_seconds": 20}, "batch_size"),
    ("telegram", {"mode": "digest", "interval_seconds": 20, "batch_size": 11}, "batch_size"),
    ("console", {"mode": "individual", "batch_size": 5}, "batch_size"),
    ("fixture_publisher", {"mode": "digest", "interval_seconds": 20, "batch_size": 5}, "mode"),
])
def test_invalid_delivery_settings_identify_the_field(registry, fixture_document, publisher_type, delivery, field):
    publisher = {"type": publisher_type, "delivery": delivery}
    if publisher_type == "telegram":
        publisher["options"] = {"token_env": "WIRELOOM_TELEGRAM_TOKEN", "chat_id": "@preview"}
    fixture_document["publishers"]["preview"] = publisher
    with pytest.raises(ConfigError, match=rf"publishers\.preview\.delivery\.{field}:"):
        parse_config(yaml.safe_dump(fixture_document), registry=registry)
