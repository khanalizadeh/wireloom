# Contribute to Wireloom

Use Python 3.11 or newer in a virtual environment. From the repository root, install the package and test dependencies.

```sh
python -m pip install -e '.[test]'
python -m pytest
wireloom validate --config examples/hn-to-telegram/wireloom.yaml
```

The unit and integration tests use mock adapters or HTTP transports, a controlled service clock where needed, and temporary SQLite databases. Keep tests independent of provider credentials and public network access. The [Compose smoke test](docs/deployment.md#fixture-only-smoke-test) exercises the installed Linux package separately.

## Add a source

Implement the async `Source.fetch(context)` protocol in your Python package and include a `config.example.yaml` for users. Built-in sources live under `src/wireloom/sources/`. Return a `FetchResult` with normalized `NewsItem` objects. `source_id` is the configured instance ID. Use a stable provider namespace and native item ID where available. If identifiers are only feed-local, scope the namespace accordingly. Use timezone-aware timestamps, preserve missing scores and publication dates, put common numeric values in `metrics`, and keep provider-specific fields in `metadata`.

Keep fetch options in a strict `AdapterOptions` subclass. Fetch once per call, use a bounded request timeout, and report provider backoff through `RetryableAdapterError.retry_after_seconds`. A partially successful batch can also supply `FetchResult.retry_after_seconds`. For resumable retrieval, return a complete JSON-compatible `FetchResult.state`. Wireloom saves it after routing observations and passes it back as `FetchContext.state` on future polls, including after a restart. Keep credentials out of saved state. The service owns retries. Consult the provider's documented API and access requirements, and keep credential values in environment variables referenced by name. Test valid, malformed, and partial responses, identity stability, and failures with `httpx.MockTransport`.

## Add a processor

Implement the synchronous `Processor.process(items, context)` protocol. Accept normalized items, return a sequence, and preserve the provider identity across transformations. Use `context.now` for time-dependent logic. Keep filtering settings in the processor's options model so feeds can share a source with different rules. Test ordered composition, empty input, and missing values where relevant.

## Add a publisher

Implement the async `Publisher.publish(item, context)` protocol and include a `config.example.yaml`. The factory receives validated options for one named destination. Format the item, attempt one bounded send, and return a `DeliveryReceipt` only for confirmed success. Include a remote ID when the provider supplies one. Raise `PermanentAdapterError` for a rejected configuration or access failure, or `RetryableAdapterError` for a transient failure. Keep error messages safe to display. The engine owns retries and SQLite history. Test the request and redaction, success receipts, and failed or rate-limited sends using mocked responses.

Pass an applicable `AdapterFailureReason` to an adapter exception to include a predefined reason and hint in service logs. Keep provider response text, credentials, and token-bearing URLs out of error messages.

To support digests, also implement `DigestPublisher.publish_digest(entries)` and register with `registry.publishers.register_digest(..., max_items=...)`. Each entry is an item and its route context. Send the entire group in one operation and return one receipt after the destination accepts it. Wireloom records that receipt for every item in the group. Test one-item and full batches, formatting limits, and whole-batch failures.

## Register and verify

Expose `MANIFEST` as a `PluginManifest` in an importable module. Its registration hook adds each type name, its `AdapterOptions` subclass, and its factory to the corresponding registry. One hook can register several adapter types. Existing plugins that exposed only `register(registry)` can keep their hook and add the manifest shown here.

```python
from wireloom.registry import AdapterExample, PluginManifest

from .adapter import MySource, MySourceOptions


def register(registry):
    registry.sources.register(
        "my_source",
        MySourceOptions,
        MySource,
        example=AdapterExample.from_package(__package__, "MY_SOURCE_TOKEN"),
    )


MANIFEST = PluginManifest(register=register, dependencies=())
```

List required Wireloom plugin modules by their dotted import names in `dependencies`. For example, the YouTube plugin declares `("wireloom.sources.rss",)`. Wireloom validates the dependency graph before registration and registers each dependency once before any plugin that requires it. Declare Python distribution requirements in your package metadata.

Ship `config.example.yaml` as package data. Use the same YAML mapping you would put under a named source, publisher, or processor. Keep comments that explain the options and supply safe placeholders for required settings. List credential variable names when constructing the example so scaffolding can populate `.env.example`. `AdapterExample` also accepts inline YAML text. Adapters whose options can be empty can use the generated minimal example.

Generate and validate a project with your plugin installed.

```sh
wireloom new my-news --plugin my_package.wireloom_plugin -s my_source -p console
wireloom validate my-news
```

For an existing project, add the installed module and its instance to the root YAML.

```yaml
plugins: [my_package.wireloom_plugin]
sources:
  latest:
    type: my_source
    interval_seconds: 900
    options: {}
```

You can now reference `latest` from a feed. The same registration pattern works for processors and publishers. Wireloom loads the default plugins, the modules listed by the project, and their declared dependencies. Plugin modules execute Python code when imported, including during `validate`, so use trusted module lists and packages. Keep registration limited to factory and schema setup. Read credentials and perform I/O in fetch or publish methods. Factories receive validated options and are constructed by the engine when needed.

Python callers that run the engine directly should create a fresh `default_registry()` per project and pass it to both `load_config(..., registry=registry)` and the engine. For Docker, install the plugin package in your image. Test validation and a full pipeline run with the module declared in YAML and mocked provider I/O.

Rebuild and run the [Compose smoke test](docs/deployment.md#fixture-only-smoke-test) when changing packaging, storage, or entry points. The image pins a Python base manifest, build backend, and runtime dependencies. Update `requirements-runtime.txt` with dependency changes and verify the image with `pip check` and the smoke test. Include a transactional migration and an existing-database test for a SQLite schema change.
