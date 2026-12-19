import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest

from wireloom.models import NewsItem
from wireloom.storage import StorageError, open_storage
from wireloom.storage.identity import ItemIdentityError, item_identity


@pytest.fixture
def item(now):
    return NewsItem(
        source_id="first", provider="provider", provider_item_id="story-1",
        title="Original", url="https://example.test/story", item_type="story",
        published_at=now - timedelta(hours=1), retrieved_at=now, summary="A summary",
        metrics={"score": 20}, metadata={"tags": ["test"], "details": {"visible": True}},
    )


def test_identity_prefers_provider_id_and_ignores_source_instance(item):
    another_instance = replace(item, source_id="second", url="https://example.test/new-url")
    assert item_identity(item) == item_identity(another_instance)
    assert item_identity(item) != item_identity(replace(item, provider="other"))
    assert item_identity(item) != item_identity(replace(item, provider_item_id="STORY-1"))


def test_fallback_preserves_url_significant_parts(item):
    url = "https://example.test:443/A%2fb?a=1&b=2#part"
    fallback = replace(item, provider_item_id=None, url=url)
    same = replace(fallback, url="HTTPS://EXAMPLE.TEST:443/A%2fb?a=1&b=2#part")
    assert item_identity(fallback) == item_identity(same)
    assert item_identity(fallback) != item_identity(replace(item, provider_item_id=url))
    for different_url in (
        url.replace("?a=1&b=2", "?b=2&a=1"), url.replace("a=1", "a=2"),
        url.replace("#part", "#other"), url.replace(":443", ""), url.replace("A%2f", "a%2f"),
    ):
        assert item_identity(fallback) != item_identity(replace(fallback, url=different_url))
    with pytest.raises(ItemIdentityError, match="requires a nonblank URL"):
        item_identity(replace(fallback, url=" "))


def test_upsert_keeps_one_row_with_the_latest_observation(item, now, tmp_path):
    path = tmp_path / "state.sqlite3"
    updated = replace(item, source_id="second", title="Updated", retrieved_at=now + timedelta(seconds=1))
    with open_storage(path) as storage:
        storage.upsert_items((item, updated))
    with open_storage(path) as storage:
        storage.upsert_items((updated, item))

    with closing(sqlite3.connect(path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT * FROM items").fetchall()
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
    assert len(rows) == 1
    row = rows[0]
    assert row["source_id"] == "second"
    assert row["title"] == "Updated"
    assert row["published_at"] == item.published_at.isoformat(timespec="microseconds")
    assert row["retrieved_at"] == updated.retrieved_at.isoformat(timespec="microseconds")
    assert row["summary"] == item.summary
    assert json.loads(row["metrics_json"]) == {"score": 20}
    assert json.loads(row["metadata_json"]) == {"tags": ["test"], "details": {"visible": True}}


@pytest.mark.parametrize("read_only", [False, True])
def test_unrecognized_databases_are_left_intact(tmp_path, read_only):
    path = tmp_path / "foreign.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE foreign_data (content TEXT)")
    original = path.read_bytes()

    with pytest.raises(StorageError, match="did not initialize"):
        with open_storage(path, read_only=read_only):
            pytest.fail("a foreign database was opened as Wireloom storage")

    assert path.read_bytes() == original


def test_unsupported_schema_is_rejected_without_migration(tmp_path):
    path = tmp_path / "future.sqlite3"
    with open_storage(path):
        pass
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA user_version = 5")
    original = path.read_bytes()

    with pytest.raises(StorageError, match="Unsupported Wireloom SQLite schema version 5"):
        with open_storage(path):
            pytest.fail("a newer schema was accepted")

    assert path.read_bytes() == original


def test_v1_history_survives_migration_and_preview_does_not_upgrade(item, tmp_path):
    path = tmp_path / "legacy.sqlite3"
    identity = item_identity(item)
    with open_storage(path) as storage:
        storage.upsert_items((item,))
        attempt = storage.start_attempt(identity, "delivered", "feed")
        storage.finish_attempt(attempt, "succeeded", remote_id="legacy-receipt")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE pending_deliveries")
        connection.execute("DROP INDEX delivery_attempts_cadence")
        connection.execute("DROP TABLE source_state")
        connection.execute("PRAGMA user_version = 1")

    before = path.read_bytes()
    with open_storage(path, read_only=True) as storage:
        assert storage.was_delivered(identity, "delivered")
    assert path.read_bytes() == before

    with open_storage(path) as storage:
        assert storage.was_delivered(identity, "delivered")
        assert storage.enqueue([(item, "delivered", "feed"), (item, "pending", "feed")]) == {"pending"}
        assert storage.next_delivery("pending").item == item
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4
        assert connection.execute("SELECT remote_id FROM delivery_attempts").fetchone() == ("legacy-receipt",)


def test_v2_queue_survives_migration(item, tmp_path):
    path = tmp_path / "queued.sqlite3"
    with open_storage(path) as storage:
        storage.upsert_items((item,))
        storage.enqueue([(item, "pending", "feed")])
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("ALTER TABLE pending_deliveries DROP COLUMN queued_at")
        connection.execute("DROP INDEX delivery_attempts_cadence")
        connection.execute("DROP TABLE source_state")
        connection.execute("PRAGMA user_version = 2")
    with open_storage(path) as storage:
        job = storage.next_delivery("pending")
        assert job.item == item
        assert job.queued_at.year == 1970
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (4,)


def test_v3_migrates_source_state_without_resetting_delivery_history(item, tmp_path):
    path = tmp_path / "previous.sqlite3"
    identity = item_identity(item)
    with open_storage(path) as storage:
        storage.upsert_items((item,))
        attempt = storage.start_attempt(identity, "telegram", "news")
        storage.finish_attempt(attempt, "succeeded")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE source_state")
        connection.execute("PRAGMA user_version = 3")

    before = path.read_bytes()
    with open_storage(path, read_only=True) as storage:
        assert storage.load_source_state("hn", "hackernews") == {}
        assert storage.was_delivered(identity, "telegram")
    assert before == path.read_bytes()

    with open_storage(path) as storage:
        storage.save_source_state("hn", "hackernews", {"after_id": 100, "watch": {"101": {"checked": True}}})
        assert storage.was_delivered(identity, "telegram")
    with open_storage(path, read_only=True) as storage:
        assert storage.load_source_state("hn", "hackernews") == {"after_id": 100, "watch": {"101": {"checked": True}}}
        assert storage.load_source_state("different-hn", "hackernews") == {}
        assert storage.load_source_state("hn", "other") == {}
