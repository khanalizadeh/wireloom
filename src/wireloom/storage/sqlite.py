"""SQLite storage for one Wireloom writer and read-only previews."""

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from ..interfaces import AdapterError
from ..models import MetadataValue, NewsItem
from .identity import ItemIdentity, ItemIdentityError, item_identity

_APPLICATION_ID = 0x57495245  # WIRE
_SCHEMA_VERSION = 4
_SCHEMA = (
    """CREATE TABLE items (
        id INTEGER PRIMARY KEY,
        provider TEXT NOT NULL,
        identity_kind TEXT NOT NULL CHECK (identity_kind IN ('id', 'url')),
        identity_value TEXT NOT NULL,
        source_id TEXT NOT NULL,
        provider_item_id TEXT,
        title TEXT NOT NULL,
        url TEXT NOT NULL,
        item_type TEXT NOT NULL,
        retrieved_at TEXT NOT NULL,
        published_at TEXT,
        summary TEXT,
        metrics_json TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        UNIQUE (provider, identity_kind, identity_value)
    )""",
    """CREATE TABLE delivery_attempts (
        id INTEGER PRIMARY KEY,
        item_id INTEGER NOT NULL REFERENCES items (id),
        destination_id TEXT NOT NULL,
        feed_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('started', 'failed', 'succeeded')),
        started_at TEXT NOT NULL,
        finished_at TEXT,
        remote_id TEXT,
        error_type TEXT
    )""",
    """CREATE UNIQUE INDEX one_success_per_destination
        ON delivery_attempts (item_id, destination_id) WHERE status = 'succeeded'""",
)

_QUEUE_SCHEMA = (
    """CREATE TABLE pending_deliveries (
        id INTEGER PRIMARY KEY,
        item_id INTEGER NOT NULL REFERENCES items (id),
        destination_id TEXT NOT NULL,
        feed_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        queued_at TEXT NOT NULL,
        UNIQUE (item_id, destination_id)
    )""",
    """CREATE INDEX pending_deliveries_destination ON pending_deliveries (destination_id, id)""",
)
_CADENCE_INDEX = "CREATE INDEX delivery_attempts_cadence ON delivery_attempts (destination_id, started_at)"
_SOURCE_STATE_SCHEMA = """CREATE TABLE source_state (
    source_id TEXT NOT NULL,
    adapter_type TEXT NOT NULL,
    state_json TEXT NOT NULL,
    PRIMARY KEY (source_id, adapter_type)
)"""

_UPSERT_ITEM = """
    INSERT INTO items (
        provider, identity_kind, identity_value, source_id, provider_item_id,
        title, url, item_type, retrieved_at, published_at, summary, metrics_json, metadata_json
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (provider, identity_kind, identity_value) DO UPDATE SET
        source_id = excluded.source_id,
        provider_item_id = excluded.provider_item_id,
        title = excluded.title,
        url = excluded.url,
        item_type = excluded.item_type,
        retrieved_at = excluded.retrieved_at,
        published_at = excluded.published_at,
        summary = excluded.summary,
        metrics_json = excluded.metrics_json,
        metadata_json = excluded.metadata_json
    WHERE excluded.retrieved_at >= items.retrieved_at
"""

_MATCH_ITEM = "provider = ? AND identity_kind = ? AND identity_value = ?"


class StorageError(RuntimeError):
    """Wireloom could not open or use the configured storage."""


def _timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds")


def _encode_item(item: NewsItem) -> str:
    return json.dumps({
        "source_id": item.source_id, "provider": item.provider, "provider_item_id": item.provider_item_id,
        "title": item.title, "url": item.url, "item_type": item.item_type,
        "retrieved_at": _timestamp(item.retrieved_at),
        "published_at": _timestamp(item.published_at) if item.published_at is not None else None,
        "summary": item.summary, "metrics": item.metrics, "metadata": item.metadata,
        "article_text": item.article_text, "article_html": item.article_html,
    }, default=dict)


@dataclass(frozen=True, slots=True)
class QueuedDelivery:
    id: int
    feed_id: str
    item: NewsItem
    queued_at: datetime


class Storage:
    def __init__(self, connection: sqlite3.Connection, *, schema_version: int) -> None:
        self._connection = connection
        self._schema_version = schema_version

    def load_source_state(self, source_id: str, adapter_type: str) -> dict[str, MetadataValue]:
        if self._schema_version < 4:
            return {}
        row = self._connection.execute(
            "SELECT state_json FROM source_state WHERE source_id = ? AND adapter_type = ?",
            (source_id, adapter_type),
        ).fetchone()
        if row is None:
            return {}
        try:
            state = json.loads(row[0])
        except (ValueError, RecursionError):
            raise StorageError(f"Invalid saved state for source {source_id!r}") from None
        if not isinstance(state, dict):
            raise StorageError(f"Invalid saved state for source {source_id!r}")
        return state

    def save_source_state(
        self, source_id: str, adapter_type: str, state: Mapping[str, MetadataValue],
    ) -> None:
        try:
            encoded = json.dumps(state, default=dict, allow_nan=False)
        except (TypeError, ValueError, RecursionError):
            raise AdapterError(f"Source {source_id!r} must return JSON-compatible state") from None
        with self._connection:
            self._connection.execute(
                """INSERT INTO source_state (source_id, adapter_type, state_json) VALUES (?, ?, ?)
                   ON CONFLICT (source_id, adapter_type) DO UPDATE SET state_json = excluded.state_json
                   WHERE source_state.state_json <> excluded.state_json""",
                (source_id, adapter_type, encoded),
            )

    def upsert_items(self, items: Sequence[NewsItem]) -> None:
        with self._connection:
            self._connection.executemany(_UPSERT_ITEM, (
                (
                    *item_identity(item), item.source_id, item.provider_item_id,
                    item.title, item.url, item.item_type, _timestamp(item.retrieved_at),
                    _timestamp(item.published_at) if item.published_at is not None else None,
                    item.summary, json.dumps(item.metrics, default=dict),
                    json.dumps(item.metadata, default=dict),
                )
                for item in items
            ))

    def was_delivered(self, identity: ItemIdentity, destination_id: str) -> bool:
        return self._connection.execute(
            f"""SELECT 1 FROM delivery_attempts
                WHERE item_id = (SELECT id FROM items WHERE {_MATCH_ITEM})
                  AND destination_id = ? AND status = 'succeeded'""",
            (*identity, destination_id),
        ).fetchone() is not None

    def enqueue(
        self, deliveries: Iterable[tuple[NewsItem, str, str]], *, now: datetime | None = None,
    ) -> set[str]:
        """Queue the first eligible snapshot for each undelivered item and destination."""
        queued = set()
        queued_at = _timestamp((now or datetime.now(timezone.utc)).astimezone(timezone.utc))
        with self._connection:
            for item, destination_id, feed_id in deliveries:
                row = self._connection.execute(
                    f"SELECT id FROM items WHERE {_MATCH_ITEM}", item_identity(item),
                ).fetchone()
                if row is None:
                    raise ItemIdentityError("Processor output has no stored observation")
                item_id = row[0]
                cursor = self._connection.execute(
                    """INSERT INTO pending_deliveries (item_id, destination_id, feed_id, payload_json, queued_at)
                       SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
                           SELECT 1 FROM delivery_attempts
                           WHERE item_id = ? AND destination_id = ? AND status = 'succeeded'
                       ) ON CONFLICT (item_id, destination_id) DO NOTHING""",
                    (item_id, destination_id, feed_id, _encode_item(item), queued_at, item_id, destination_id),
                )
                if cursor.rowcount == 1:
                    queued.add(destination_id)
        return queued

    def next_delivery(self, destination_id: str) -> QueuedDelivery | None:
        jobs = self.next_deliveries(destination_id, 1)
        return jobs[0] if jobs else None

    def next_deliveries(
        self, destination_id: str, limit: int, *, before: datetime | None = None,
    ) -> list[QueuedDelivery]:
        cutoff = _timestamp(before.astimezone(timezone.utc)) if before is not None else None
        rows = self._connection.execute(
            """SELECT id, feed_id, payload_json, queued_at FROM pending_deliveries
               WHERE destination_id = ? AND (? IS NULL OR queued_at < ?) ORDER BY id LIMIT ?""",
            (destination_id, cutoff, cutoff, limit),
        )
        jobs = []
        for job_id, feed_id, payload_json, queued_at in rows:
            try:
                payload = json.loads(payload_json)
                payload["retrieved_at"] = datetime.fromisoformat(payload["retrieved_at"])
                if payload["published_at"] is not None:
                    payload["published_at"] = datetime.fromisoformat(payload["published_at"])
                item = NewsItem(**payload)
                queued_time = datetime.fromisoformat(queued_at)
            except (KeyError, TypeError, ValueError) as error:
                raise StorageError(f"Invalid snapshot for queued delivery {job_id}") from error
            jobs.append(QueuedDelivery(job_id, feed_id, item, queued_time))
        return jobs

    def remove_deliveries(self, job_ids: Iterable[int]) -> None:
        with self._connection:
            self._connection.executemany("DELETE FROM pending_deliveries WHERE id = ?", ((job,) for job in job_ids))

    def reconcile_queue(self, routes: set[tuple[str, str]]) -> None:
        with self._connection:
            self._connection.execute(
                """DELETE FROM pending_deliveries WHERE EXISTS (
                       SELECT 1 FROM delivery_attempts
                       WHERE item_id = pending_deliveries.item_id
                         AND destination_id = pending_deliveries.destination_id AND status = 'succeeded'
                   )""",
            )
            pending_routes = self._connection.execute(
                "SELECT DISTINCT feed_id, destination_id FROM pending_deliveries",
            ).fetchall()
            self._connection.executemany(
                "DELETE FROM pending_deliveries WHERE feed_id = ? AND destination_id = ?",
                (route for route in pending_routes if route not in routes),
            )

    def start_attempt(self, identity: ItemIdentity, destination_id: str, feed_id: str) -> int:
        return self.start_attempts([(identity, feed_id)], destination_id, datetime.now(timezone.utc))[0]

    def last_attempt_started(self, destination_id: str) -> datetime | None:
        value, = self._connection.execute(
            "SELECT MAX(started_at) FROM delivery_attempts WHERE destination_id = ?", (destination_id,),
        ).fetchone()
        return datetime.fromisoformat(value) if value is not None else None

    def start_attempts(
        self, entries: Iterable[tuple[ItemIdentity, str]], destination_id: str, started_at: datetime,
    ) -> list[int]:
        attempts = []
        timestamp = _timestamp(started_at.astimezone(timezone.utc))
        with self._connection:
            for identity, feed_id in entries:
                cursor = self._connection.execute(
                    f"""INSERT INTO delivery_attempts (item_id, destination_id, feed_id, status, started_at)
                        SELECT id, ?, ?, 'started', ? FROM items WHERE {_MATCH_ITEM}""",
                    (destination_id, feed_id, timestamp, *identity),
                )
                if cursor.rowcount != 1 or cursor.lastrowid is None:
                    raise StorageError("Delivery item has no stored observation. Processors must preserve item identity.")
                attempts.append(cursor.lastrowid)
        return attempts

    def finish_attempt(
        self,
        attempt_id: int,
        status: Literal["failed", "succeeded"],
        *,
        remote_id: str | None = None,
        error_type: str | None = None,
    ) -> None:
        self.finish_attempts([attempt_id], status, remote_id=remote_id, error_type=error_type)

    def finish_attempts(
        self,
        attempt_ids: Sequence[int],
        status: Literal["failed", "succeeded"],
        *,
        remote_id: str | None = None,
        error_type: str | None = None,
        completed_jobs: Sequence[int] = (),
    ) -> None:
        finished = _timestamp(datetime.now(timezone.utc))
        with self._connection:
            cursor = self._connection.executemany(
                """UPDATE delivery_attempts SET status = ?, finished_at = ?, remote_id = ?, error_type = ?
                   WHERE id = ? AND status = 'started'""",
                ((status, finished, remote_id, error_type, attempt_id) for attempt_id in attempt_ids),
            )
            if cursor.rowcount != len(attempt_ids):
                raise StorageError("Delivery attempt is missing or already finished")
            self._connection.executemany(
                "DELETE FROM pending_deliveries WHERE id = ?", ((job,) for job in completed_jobs),
            )


def _check_schema(connection: sqlite3.Connection, *, read_only: bool) -> int:
    application_id = connection.execute("PRAGMA application_id").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if application_id == _APPLICATION_ID and version == _SCHEMA_VERSION:
        return version
    if application_id == _APPLICATION_ID and version in (1, 2, 3):
        if not read_only:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                if version == 1:
                    for statement in _QUEUE_SCHEMA:
                        connection.execute(statement)
                elif version == 2:
                    # Previously queued work has already started waiting.
                    connection.execute(
                        "ALTER TABLE pending_deliveries ADD COLUMN queued_at TEXT NOT NULL "
                        "DEFAULT '1970-01-01T00:00:00.000000+00:00'",
                    )
                if version < 3:
                    connection.execute(_CADENCE_INDEX)
                connection.execute(_SOURCE_STATE_SCHEMA)
                connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            return _SCHEMA_VERSION
        return version
    if application_id == _APPLICATION_ID:
        raise StorageError(f"Unsupported Wireloom SQLite schema version {version}; expected {_SCHEMA_VERSION}")
    has_objects = connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is not None
    if application_id != 0 or version != 0 or has_objects:
        raise StorageError("storage.path points to a database that Wireloom did not initialize")
    if read_only:
        return 0

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for statement in (*_SCHEMA, *_QUEUE_SCHEMA, _CADENCE_INDEX, _SOURCE_STATE_SCHEMA):
            connection.execute(statement)
        connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    return _SCHEMA_VERSION


@contextmanager
def _writer_lock(path: Path) -> Iterator[None]:
    # The OS releases this lock on process exit. Leave the file in place so
    # overlapping processes always lock the same file.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = path.with_name(f"{path.name}.lock").open("a+b")
    except OSError as error:
        raise StorageError("Could not create the SQLite directory or writer lock for storage.path") from error

    with lock_file:
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise StorageError(
                "Another Wireloom run is writing to storage.path or the writer lock is unavailable"
            ) from error
        yield


@contextmanager
def open_storage(path: str | Path, *, read_only: bool = False) -> Iterator[Storage | None]:
    database = Path(path).resolve()
    if read_only and not database.exists():
        yield None
        return

    lock = nullcontext() if read_only else _writer_lock(database)
    mode = "ro" if read_only else "rwc"
    with lock, closing(sqlite3.connect(f"{database.as_uri()}?mode={mode}", uri=True)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        if read_only:
            connection.execute("BEGIN")
        schema_version = _check_schema(connection, read_only=read_only)
        yield Storage(connection, schema_version=schema_version) if schema_version else None
