import sys
from types import ModuleType

import pytest

from wireloom.config import ConfigError
from wireloom.config.loader import register_plugins
from wireloom.registry import AdapterOptions, PluginManifest, Registry, UnknownAdapterError


def install_plugin(monkeypatch, name, manifest=None):
    module = ModuleType(name)
    if manifest is not None:
        module.MANIFEST = manifest
    monkeypatch.setitem(sys.modules, name, module)


def test_dependencies_register_once_before_dependents(monkeypatch):
    order = []
    for name, dependencies in (
        ("root", ("left", "right")),
        ("left", ("shared",)),
        ("right", ("shared",)),
        ("shared", ()),
    ):
        install_plugin(monkeypatch, name, PluginManifest(lambda _, name=name: order.append(name), dependencies))

    registry = Registry()
    register_plugins(["root", "shared", "left"], registry)
    register_plugins(["root"], registry)
    assert order == ["shared", "left", "right", "root"]


@pytest.mark.parametrize(("dependencies", "message"), [
    (("plugin_under_test",), r"dependency cycle: plugin_under_test -> plugin_under_test"),
    (("missing_dependency",), r"plugin_under_test requires missing_dependency.*not installed"),
    (("without_manifest",), r"without_manifest.*must expose a PluginManifest"),
    (("invalid/path",), r"manifest dependencies must be a tuple of module names"),
])
def test_invalid_dependency_graph_is_rejected_before_registration(monkeypatch, dependencies, message):
    def unexpected_registration(_):
        pytest.fail("Registration ran before dependency validation")

    install_plugin(monkeypatch, "valid_plugin", PluginManifest(unexpected_registration, ()))
    install_plugin(monkeypatch, "plugin_under_test", PluginManifest(unexpected_registration, dependencies))
    install_plugin(monkeypatch, "without_manifest")

    with pytest.raises(ConfigError, match=message):
        register_plugins(["valid_plugin", "plugin_under_test"], Registry())


def test_failed_registration_can_be_retried(monkeypatch):
    def register(registry):
        registry.sources.register("fixture", AdapterOptions, lambda _: None)
        if should_fail:
            raise RuntimeError("registration failed")

    should_fail = True
    install_plugin(monkeypatch, "retry_plugin", PluginManifest(register, ()))
    registry = Registry()

    with pytest.raises(ConfigError, match="could not register adapters"):
        register_plugins(["retry_plugin"], registry)
    with pytest.raises(UnknownAdapterError):
        registry.sources.validate_options("fixture", {})

    should_fail = False
    register_plugins(["retry_plugin"], registry)
    registry.sources.validate_options("fixture", {})
