"""Relational store for entities, topology and log templates, on SQLite."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'unknown',
    name TEXT,
    source TEXT,
    attributes TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS relations (
    subject TEXT NOT NULL,
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    source TEXT,
    attributes TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (subject, predicate, object)
);
CREATE INDEX IF NOT EXISTS relations_object ON relations (object);
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY,
    template TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS anomalies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series TEXT NOT NULL,
    entity TEXT,
    template_id INTEGER,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    status TEXT NOT NULL,
    direction TEXT NOT NULL,
    peak_score REAL NOT NULL,
    peak_time TEXT NOT NULL,
    peak_observed REAL,
    peak_expected REAL,
    model TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'live',
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS anomalies_start ON anomalies (start_time);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs (
    name TEXT PRIMARY KEY,
    data BLOB NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class MetaStore:
    def __init__(self, path: Path | str):
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        self._conn.close()

    # Entities

    def upsert_entities(self, entities: Iterable[dict[str, Any]]) -> int:
        rows = [
            (e["id"], e.get("kind") or "unknown", e.get("name"), e.get("source"),
             json.dumps(e.get("attributes") or {}))
            for e in entities
        ]
        with self._lock, self._conn:
            self._conn.executemany(
                """INSERT INTO entities (id, kind, name, source, attributes)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET kind = excluded.kind, name = excluded.name,
                       source = excluded.source, attributes = excluded.attributes""",
                rows,
            )
        return len(rows)

    def ensure_entities(self, seen: Iterable[tuple[str, str]]) -> None:
        """Record (id, source) pairs for entities not yet declared, as placeholders."""
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO entities (id, source) VALUES (?, ?)", list(seen)
            )

    def entity_ids(self) -> set[str]:
        with self._lock:
            return {r[0] for r in self._conn.execute("SELECT id FROM entities")}

    @staticmethod
    def _entity(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["attributes"] = json.loads(d["attributes"])
        return d

    def get_entity(self, entity_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM entities WHERE id = ?", [entity_id]).fetchone()
        return self._entity(row) if row else None

    def list_entities(
        self, *, kind: str | None = None, source: str | None = None, limit: int = 1000, offset: int = 0
    ) -> list[dict[str, Any]]:
        where, params = [], []
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if source is not None:
            where.append("source = ?")
            params.append(source)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM entities {clause} ORDER BY id LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
        return [self._entity(r) for r in rows]

    def delete_entity(self, entity_id: str) -> bool:
        """Delete an entity and every relation that touches it."""
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM entities WHERE id = ?", [entity_id])
            self._conn.execute(
                "DELETE FROM relations WHERE subject = ? OR object = ?", [entity_id, entity_id]
            )
        return cur.rowcount > 0

    # Relations

    def upsert_relations(self, relations: Iterable[dict[str, Any]]) -> int:
        rows = [
            (r["subject"], r["predicate"], r["object"], r.get("source"),
             json.dumps(r.get("attributes") or {}))
            for r in relations
        ]
        with self._lock, self._conn:
            self._conn.executemany(
                """INSERT INTO relations (subject, predicate, object, source, attributes)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (subject, predicate, object) DO UPDATE SET
                       source = excluded.source, attributes = excluded.attributes""",
                rows,
            )
        return len(rows)

    def list_relations(
        self,
        *,
        subject: str | None = None,
        predicate: str | None = None,
        object: str | None = None,
        entity: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where, params = [], []
        for column, value in (("subject", subject), ("predicate", predicate), ("object", object)):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        if entity is not None:
            where.append("(subject = ? OR object = ?)")
            params += [entity, entity]
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM relations {clause} ORDER BY subject, predicate, object LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["attributes"] = json.loads(d["attributes"])
            out.append(d)
        return out

    def delete_relation(self, subject: str, predicate: str, object: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM relations WHERE subject = ? AND predicate = ? AND object = ?",
                [subject, predicate, object],
            )
        return cur.rowcount > 0

    # Templates

    def upsert_template(self, template_id: int, template: str) -> None:
        now = _now()
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO templates (id, template, first_seen, updated) VALUES (?, ?, ?, ?)
                   ON CONFLICT (id) DO UPDATE SET template = excluded.template,
                       updated = excluded.updated""",
                [template_id, template, now, now],
            )

    def list_templates(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM templates ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # Opaque state, used for the template miner's snapshot.

    def save_blob(self, name: str, data: bytes) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO blobs (name, data) VALUES (?, ?) "
                "ON CONFLICT (name) DO UPDATE SET data = excluded.data",
                [name, data],
            )

    def load_blob(self, name: str) -> bytes | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM blobs WHERE name = ?", [name]).fetchone()
        return row[0] if row else None

    # Anomalies. Times are ISO 8601 strings in UTC, so they sort as text.

    _ANOMALY_FIELDS = (
        "series", "entity", "template_id", "start_time", "end_time", "status", "direction",
        "peak_score", "peak_time", "peak_observed", "peak_expected", "model", "origin",
    )

    def insert_anomaly(self, anomaly: dict[str, Any]) -> int:
        now = _now()
        fields = self._ANOMALY_FIELDS
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"INSERT INTO anomalies ({', '.join(fields)}, created, updated) "
                f"VALUES ({', '.join('?' * len(fields))}, ?, ?)",
                [anomaly.get(f) for f in fields] + [now, now],
            )
        return cur.lastrowid

    def update_anomaly(self, anomaly_id: int, changes: dict[str, Any]) -> None:
        fields = [f for f in changes if f in self._ANOMALY_FIELDS]
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE anomalies SET {', '.join(f'{f} = ?' for f in fields)}, updated = ? WHERE id = ?",
                [changes[f] for f in fields] + [_now(), anomaly_id],
            )

    def get_anomaly(self, anomaly_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM anomalies WHERE id = ?", [anomaly_id]).fetchone()
        return dict(row) if row else None

    def list_anomalies(
        self,
        *,
        status: str | None = None,
        series: str | None = None,
        entity: str | None = None,
        origin: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Newest first. ``since`` and ``until`` select anomalies that overlap the range."""
        where, params = [], []
        for column, value in (
            ("status", status), ("series", series), ("entity", entity), ("origin", origin),
        ):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        if since is not None:
            where.append("end_time > ?")
            params.append(since)
        if until is not None:
            where.append("start_time < ?")
            params.append(until)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM anomalies {clause} ORDER BY start_time DESC, id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
        return [dict(r) for r in rows]

    def replace_replay_anomalies(
        self, series: Iterable[str], since: str, until: str, anomalies: Iterable[dict[str, Any]]
    ) -> None:
        """Swap the recorded replay anomalies for these series and range."""
        now = _now()
        fields = self._ANOMALY_FIELDS
        with self._lock, self._conn:
            self._conn.executemany(
                "DELETE FROM anomalies WHERE origin = 'replay' AND series = ? "
                "AND start_time >= ? AND start_time < ?",
                [(s, since, until) for s in series],
            )
            self._conn.executemany(
                f"INSERT INTO anomalies ({', '.join(fields)}, created, updated) "
                f"VALUES ({', '.join('?' * len(fields))}, ?, ?)",
                [[a.get(f) for f in fields] + [now, now] for a in anomalies],
            )

    # Small named values, such as how far detection has run.

    def get_value(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_value(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                [key, value],
            )

    def counts(self) -> dict[str, int]:
        with self._lock:
            return {
                table: self._conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("entities", "relations", "templates")
            }
