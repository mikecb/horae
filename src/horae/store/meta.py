"""Relational store for entities, topology and log templates, on SQLite."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
CREATE TABLE IF NOT EXISTS rival_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    effect TEXT NOT NULL,
    since TEXT NOT NULL,
    until TEXT,
    window_seconds INTEGER NOT NULL,
    stratify TEXT NOT NULL,
    exclude TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '[]',
    anomaly_id INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created TEXT NOT NULL,
    evaluated_at TEXT,
    outcome TEXT,
    outcome_why TEXT,
    outcome_at TEXT,
    held_since TEXT
);
CREATE TABLE IF NOT EXISTS hypotheses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rival_set_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    condition TEXT,
    lag_min_seconds INTEGER NOT NULL DEFAULT 0,
    lag_max_seconds INTEGER NOT NULL DEFAULT 0,
    direction TEXT,
    prior REAL NOT NULL DEFAULT 1.0,
    rationale TEXT,
    source TEXT NOT NULL DEFAULT 'user',
    discovered_from TEXT,
    status TEXT NOT NULL DEFAULT 'registered',
    posterior REAL,
    basis TEXT,
    registered_at TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS hypotheses_set ON hypotheses (rival_set_id);
CREATE TABLE IF NOT EXISTS evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rival_set_id INTEGER NOT NULL,
    body TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_set ON evidence (rival_set_id);
CREATE TABLE IF NOT EXISTS interventions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rival_set_id INTEGER NOT NULL,
    hypothesis_id INTEGER NOT NULL,
    since TEXT NOT NULL,
    until TEXT NOT NULL,
    held INTEGER NOT NULL,
    recommendation_id INTEGER,
    note TEXT,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS interventions_hypothesis ON interventions (hypothesis_id);
CREATE TABLE IF NOT EXISTS recommendations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rival_set_id INTEGER NOT NULL,
    hypothesis_id INTEGER,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    reason TEXT NOT NULL,
    plan TEXT,
    lever TEXT,
    effort INTEGER,
    risk TEXT,
    expected_information_bits REAL,
    chance_decisive REAL,
    score REAL NOT NULL,
    effects TEXT,
    executable INTEGER NOT NULL DEFAULT 0,
    posterior_at REAL,
    status TEXT NOT NULL DEFAULT 'open',
    outcome TEXT,
    created TEXT NOT NULL,
    updated TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS recommendations_set ON recommendations (rival_set_id);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recommendation_id INTEGER NOT NULL,
    rival_set_id INTEGER NOT NULL,
    hypothesis_id INTEGER,
    lever TEXT NOT NULL,
    kind TEXT NOT NULL,
    entity TEXT NOT NULL,
    operation TEXT NOT NULL,
    held INTEGER,
    undo_state TEXT,
    not_before TEXT NOT NULL,
    hold_until TEXT,
    status TEXT NOT NULL DEFAULT 'approved',
    approved_by TEXT,
    claimed_by TEXT,
    claimed_at TEXT,
    completed_at TEXT,
    previous_state TEXT,
    note TEXT,
    rolls_back INTEGER,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_recommendation ON actions (recommendation_id);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    actor TEXT NOT NULL,
    event TEXT NOT NULL,
    recommendation_id INTEGER,
    action_id INTEGER,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS objectives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rival_set_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    context TEXT NOT NULL,
    choices TEXT NOT NULL,
    rules_choice TEXT,
    model TEXT,
    probabilities TEXT,
    model_choice TEXT,
    error TEXT,
    mode TEXT NOT NULL,
    state TEXT NOT NULL,
    label TEXT,
    labelled_at TEXT,
    created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_set ON decisions (rival_set_id);
CREATE TABLE IF NOT EXISTS world_models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    definition TEXT NOT NULL,
    params TEXT,
    report TEXT,
    fitted_at TEXT,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recommendation_id INTEGER NOT NULL,
    rival_set_id INTEGER NOT NULL,
    series TEXT NOT NULL,
    predicted_change REAL,
    baseline REAL,
    realized_change REAL,
    window_seconds INTEGER NOT NULL,
    done_at TEXT NOT NULL,
    due_at TEXT NOT NULL,
    measured_at TEXT
);
CREATE TABLE IF NOT EXISTS connectors (
    name TEXT PRIMARY KEY,
    system TEXT NOT NULL,
    version TEXT,
    parts TEXT NOT NULL,
    capabilities TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    last_seen TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS aliases (
    old TEXT PRIMARY KEY,
    new TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS feed_lines (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    feed TEXT NOT NULL,
    key TEXT NOT NULL,
    op TEXT NOT NULL,
    record TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS feed_lines_key ON feed_lines (feed, key, seq);
CREATE INDEX IF NOT EXISTS feed_lines_recorded ON feed_lines (recorded_at);
CREATE TABLE IF NOT EXISTS llm_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL,
    state TEXT NOT NULL,
    backend TEXT,
    model TEXT,
    prompt TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    usage TEXT,
    cost_usd REAL,
    subject TEXT,
    made TEXT
);
CREATE TABLE IF NOT EXISTS roles (
    series TEXT PRIMARY KEY,
    behaviour TEXT NOT NULL,
    basis TEXT,
    pack TEXT,
    rule TEXT,
    provisional INTEGER NOT NULL DEFAULT 1,
    shape TEXT NOT NULL DEFAULT '{}',
    entity TEXT,
    unit TEXT,
    identified INTEGER NOT NULL DEFAULT 0,
    entity_kind TEXT,
    system TEXT,
    note TEXT,
    actor TEXT,
    placed_at TEXT NOT NULL,
    updated TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS roles_behaviour ON roles (behaviour);
CREATE TABLE IF NOT EXISTS rates (
    series TEXT PRIMARY KEY,
    behaviour TEXT NOT NULL,
    unit TEXT,
    status TEXT NOT NULL,
    score REAL,
    rate_now REAL,
    rate_usual REAL,
    days INTEGER NOT NULL DEFAULT 0,
    resets INTEGER NOT NULL DEFAULT 0,
    level REAL,
    limit_level REAL,
    limit_basis TEXT,
    hours_soonest REAL,
    hours_expected REAL,
    hours_latest REAL,
    since TEXT,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS heartbeats (
    series TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    readings INTEGER NOT NULL,
    days REAL NOT NULL,
    usual_gap REAL,
    longest_gap REAL,
    expected_within REAL,
    last TEXT NOT NULL,
    silent_for REAL,
    since TEXT,
    learned_at TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blobs (
    name TEXT PRIMARY KEY,
    data BLOB NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


class MetaStore:
    """SQLite, in write-ahead mode. Writes share one connection, one at a
    time. Reads borrow a connection of their own from a pool, so they never
    wait for a write to finish: each sees the store as it was last committed.
    The pool holds as many connections as reads have run at once, not one per
    thread: the API's worker threads come and go, and a connection kept for
    each would hold its files open until the process ran out of them."""

    def __init__(self, path: Path | str):
        self._path = str(path)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        # An in-memory store exists only in its one connection, so it is read
        # through that connection, under the lock, like a write.
        self._shared = self._path in (":memory:", "") or self._path.startswith("file::memory:")
        self._readers: list[sqlite3.Connection] = []
        self._idle: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        # Told about each change a client may want to hear of, as (event, data).
        self.listener: Callable[[str, dict[str, Any]], None] | None = None
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(SCHEMA)
            # Columns added after a table first shipped.
            for table, column, definition in (
                ("rival_sets", "notes", "TEXT NOT NULL DEFAULT '[]'"),
                ("recommendations", "executable", "INTEGER NOT NULL DEFAULT 0"),
                ("recommendations", "effects", "TEXT"),
                ("roles", "proposed", "TEXT"),
                ("roles", "proposed_why", "TEXT"),
                ("roles", "asked_at", "TEXT"),
                ("rival_sets", "outcome", "TEXT"),
                ("rival_sets", "outcome_why", "TEXT"),
                ("rival_sets", "outcome_at", "TEXT"),
                ("rival_sets", "held_since", "TEXT"),
            ):
                present = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}
                if column not in present:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    def close(self) -> None:
        with self._readers_lock:
            for conn in self._readers:
                conn.close()
            self._readers.clear()
            self._idle.clear()
        self._conn.close()

    @contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """A connection to read through."""
        if self._shared:
            with self._reading() as conn:
                yield self._conn
            return
        with self._readers_lock:
            conn = self._idle.pop() if self._idle else None
        if conn is None:
            conn = sqlite3.connect(self._path, check_same_thread=False, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            with self._readers_lock:
                self._readers.append(conn)
        try:
            yield conn
        finally:
            with self._readers_lock:
                self._idle.append(conn)

    def emit(self, event: str, **data: Any) -> None:
        if self.listener:
            self.listener(event, data)

    # Entities

    def upsert_entities(self, entities: Iterable[dict[str, Any]]) -> int:
        rows = [
            (
                e["id"],
                e.get("kind") or "unknown",
                e.get("name"),
                e.get("source"),
                json.dumps(e.get("attributes") or {}),
            )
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
            self._conn.executemany("INSERT OR IGNORE INTO entities (id, source) VALUES (?, ?)", list(seen))

    # Aliases: an entity renamed keeps its history under the new name.

    def aliases(self) -> dict[str, str]:
        """Every old entity id and the id it now goes by."""
        with self._reading() as conn:
            return {r[0]: r[1] for r in conn.execute("SELECT old, new FROM aliases")}

    def list_aliases(self) -> list[dict[str, Any]]:
        with self._reading() as conn:
            rows = conn.execute("SELECT old, new, created_at FROM aliases ORDER BY created_at, old")
            return [dict(r) for r in rows]

    def add_alias(self, old: str, new: str) -> str:
        """Record that ``old`` is now ``new``, following ``new`` to the name it
        goes by now. Aliases that pointed at ``old`` move on to it too. Returns
        the name ``old`` now goes by."""
        with self._lock, self._conn:
            known = {r[0]: r[1] for r in self._conn.execute("SELECT old, new FROM aliases")}
            final = known.get(new, new)
            if final == old:
                raise ValueError(f"{new!r} is already a former name of {old!r}")
            if old in known:
                raise ValueError(f"{old!r} was already renamed to {known[old]!r}")
            self._conn.execute("INSERT INTO aliases VALUES (?, ?, ?)", [old, final, _now()])
            self._conn.execute("UPDATE aliases SET new = ? WHERE new = ?", [final, old])
        return final

    def entity_ids(self) -> set[str]:
        with self._reading() as conn:
            return {r[0] for r in conn.execute("SELECT id FROM entities")}

    @staticmethod
    def _entity(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["attributes"] = json.loads(d["attributes"])
        return d

    def get_entity(self, entity_id: str) -> dict[str, Any] | None:
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM entities WHERE id = ?", [entity_id]).fetchone()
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
        with self._reading() as conn:
            rows = conn.execute(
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

    def distances(self, entity_id: str, hops: int = 3) -> dict[str, int]:
        """Entities within ``hops`` relations of one entity, with how far each is."""
        with self._reading() as conn:
            edges = conn.execute("SELECT subject, object FROM relations").fetchall()
        near: dict[str, set[str]] = {}
        for a, b in edges:
            near.setdefault(a, set()).add(b)
            near.setdefault(b, set()).add(a)
        found, frontier = {entity_id: 0}, [entity_id]
        for d in range(1, hops + 1):
            reached = []
            for e in frontier:
                for n in near.get(e, ()):
                    if n not in found:
                        found[n] = d
                        reached.append(n)
            frontier = reached
        return found

    def upsert_relations(self, relations: Iterable[dict[str, Any]]) -> int:
        rows = [
            (
                r["subject"],
                r["predicate"],
                r["object"],
                r.get("source"),
                json.dumps(r.get("attributes") or {}),
            )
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
        with self._reading() as conn:
            rows = conn.execute(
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
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM templates ORDER BY id").fetchall()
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
        with self._reading() as conn:
            row = conn.execute("SELECT data FROM blobs WHERE name = ?", [name]).fetchone()
        return row[0] if row else None

    # Anomalies. Times are ISO 8601 strings in UTC, so they sort as text.

    _ANOMALY_FIELDS = (
        "series",
        "entity",
        "template_id",
        "start_time",
        "end_time",
        "status",
        "direction",
        "peak_score",
        "peak_time",
        "peak_observed",
        "peak_expected",
        "model",
        "origin",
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
        if anomaly.get("origin", "live") == "live":
            self.emit("anomaly.opened", anomaly_id=cur.lastrowid, series=anomaly.get("series"))
        return cur.lastrowid

    def update_anomaly(self, anomaly_id: int, changes: dict[str, Any]) -> None:
        fields = [f for f in changes if f in self._ANOMALY_FIELDS]
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE anomalies SET {', '.join(f'{f} = ?' for f in fields)}, updated = ? WHERE id = ?",
                [changes[f] for f in fields] + [_now(), anomaly_id],
            )
        # An open anomaly is updated every bucket; only its closing is news.
        if changes.get("status") == "closed":
            self.emit("anomaly.closed", anomaly_id=anomaly_id)

    def count_anomalies(
        self, *, status: str | None = None, started_since: str | None = None, origin: str = "live"
    ) -> int:
        """How many anomalies, of one origin, have a status or began since a time."""
        where, params = ["origin = ?"], [origin]
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if started_since is not None:
            where.append("start_time >= ?")
            params.append(started_since)
        with self._reading() as conn:
            sql = f"SELECT count(*) FROM anomalies WHERE {' AND '.join(where)}"
            row = conn.execute(sql, params).fetchone()
        return int(row[0])

    def count_anomalies_by_entity(
        self, *, status: str | None = None, started_since: str | None = None, origin: str = "live"
    ) -> dict[str, int]:
        """As `count_anomalies`, by the entity each was seen on; anomalies on
        no entity are left out."""
        where, params = ["origin = ?", "entity IS NOT NULL"], [origin]
        if status is not None:
            where.append("status = ?")
            params.append(status)
        if started_since is not None:
            where.append("start_time >= ?")
            params.append(started_since)
        with self._reading() as conn:
            sql = f"SELECT entity, count(*) FROM anomalies WHERE {' AND '.join(where)} GROUP BY entity"
            rows = conn.execute(sql, params).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def get_anomaly(self, anomaly_id: int) -> dict[str, Any] | None:
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM anomalies WHERE id = ?", [anomaly_id]).fetchone()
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
            ("status", status),
            ("series", series),
            ("entity", entity),
            ("origin", origin),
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
        with self._reading() as conn:
            rows = conn.execute(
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

    # Rival sets, hypotheses and evidence. Structured fields are stored as JSON.

    _JSON = {
        "effect",
        "exclude",
        "notes",
        "condition",
        "discovered_from",
        "plan",
        "operation",
        "detail",
        "effects",
        "parts",
        "capabilities",
        "definition",
        "context",
        "choices",
        "probabilities",
        "params",
        "report",
    }

    def _insert(self, table: str, row: dict[str, Any]) -> int:
        row = {k: json.dumps(v) if k in self._JSON and v is not None else v for k, v in row.items()}
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                list(row.values()),
            )
        return cur.lastrowid

    def _update(self, table: str, row_id: int, changes: dict[str, Any]) -> None:
        changes = {k: json.dumps(v) if k in self._JSON and v is not None else v for k, v in changes.items()}
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in changes)} WHERE id = ?",
                list(changes.values()) + [row_id],
            )

    def _select(
        self,
        table: str,
        where: dict[str, Any],
        order: str,
        limit: int = 10_000,
        columns: str = "*",
    ) -> list[dict[str, Any]]:
        where = {k: v for k, v in where.items() if v is not None}
        clause = f"WHERE {' AND '.join(f'{k} = ?' for k in where)}" if where else ""
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT {columns} FROM {table} {clause} ORDER BY {order} LIMIT ?",
                list(where.values()) + [limit],
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for k in self._JSON & d.keys():
                d[k] = json.loads(d[k]) if d[k] is not None else None
            out.append(d)
        return out

    def insert_rival_set(self, row: dict[str, Any]) -> int:
        return self._insert("rival_sets", {**row, "created": _now()})

    def update_rival_set(self, set_id: int, changes: dict[str, Any]) -> None:
        self._update("rival_sets", set_id, changes)

    def get_rival_set(self, set_id: int) -> dict[str, Any] | None:
        rows = self._select("rival_sets", {"id": set_id}, "id")
        return rows[0] if rows else None

    def list_rival_sets(self, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        return self._select("rival_sets", {"status": status}, "id DESC", limit)

    def insert_hypothesis(self, row: dict[str, Any]) -> int:
        now = _now()
        return self._insert("hypotheses", {**row, "registered_at": now, "updated": now})

    def update_hypothesis(self, hypothesis_id: int, changes: dict[str, Any]) -> None:
        self._update("hypotheses", hypothesis_id, {**changes, "updated": _now()})

    def get_hypothesis(self, hypothesis_id: int) -> dict[str, Any] | None:
        rows = self._select("hypotheses", {"id": hypothesis_id}, "id")
        return rows[0] if rows else None

    def list_hypotheses(
        self, rival_set_id: int | None = None, status: str | None = None, limit: int = 10_000
    ) -> list[dict[str, Any]]:
        return self._select("hypotheses", {"rival_set_id": rival_set_id, "status": status}, "id", limit)

    def insert_evidence(self, rival_set_id: int, body: dict[str, Any]) -> int:
        new_id = self._insert(
            "evidence", {"rival_set_id": rival_set_id, "body": json.dumps(body), "created": _now()}
        )
        self.emit("rival_set.tested", rival_set_id=rival_set_id)
        return new_id

    def list_evidence(self, rival_set_id: int, limit: int = 100) -> list[dict[str, Any]]:
        """Newest first."""
        rows = self._select("evidence", {"rival_set_id": rival_set_id}, "id DESC", limit)
        return [{"id": r["id"], "created": r["created"], **json.loads(r["body"])} for r in rows]

    # Interventions: when a condition was deliberately held on or off.

    def insert_intervention(self, row: dict[str, Any]) -> int:
        return self._insert("interventions", {**row, "held": int(row["held"]), "created": _now()})

    def list_interventions(
        self, hypothesis_id: int | None = None, rival_set_id: int | None = None
    ) -> list[dict[str, Any]]:
        rows = self._select(
            "interventions", {"hypothesis_id": hypothesis_id, "rival_set_id": rival_set_id}, "since"
        )
        for r in rows:
            r["held"] = bool(r["held"])
        return rows

    def shorten_intervention(self, intervention_id: int, until: str) -> None:
        self._update("interventions", intervention_id, {"until": until})

    # Recommendations

    def insert_recommendation(self, row: dict[str, Any]) -> int:
        now = _now()
        new_id = self._insert("recommendations", {**row, "created": now, "updated": now})
        self.emit("recommendation.opened", recommendation_id=new_id, rival_set_id=row.get("rival_set_id"))
        return new_id

    def update_recommendation(self, rec_id: int, changes: dict[str, Any]) -> None:
        self._update("recommendations", rec_id, {**changes, "updated": _now()})
        # Its figures are refreshed at every test; only a change of status is news.
        if "status" in changes:
            self.emit(f"recommendation.{changes['status']}", recommendation_id=rec_id)

    def get_recommendation(self, rec_id: int) -> dict[str, Any] | None:
        rows = self._select("recommendations", {"id": rec_id}, "id")
        return rows[0] if rows else None

    def list_recommendations(
        self, rival_set_id: int | None = None, status: str | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]:
        """Best first."""
        return self._select(
            "recommendations", {"rival_set_id": rival_set_id, "status": status}, "score DESC, id", limit
        )

    # Actions: requests for a client to change something, and their fate.

    def insert_action(self, row: dict[str, Any]) -> int:
        row = {"created": _now(), **row}
        if row.get("held") is not None:
            row["held"] = int(row["held"])
        new_id = self._insert("actions", row)
        self.emit(
            "action.approved",
            action_id=new_id,
            recommendation_id=row.get("recommendation_id"),
            not_before=row.get("not_before"),
        )
        return new_id

    def update_action(self, action_id: int, changes: dict[str, Any]) -> None:
        self._update("actions", action_id, changes)
        if "status" in changes:
            self.emit(f"action.{changes['status']}", action_id=action_id)

    def get_action(self, action_id: int) -> dict[str, Any] | None:
        rows = self._actions({"id": action_id})
        return rows[0] if rows else None

    def list_actions(
        self,
        recommendation_id: int | None = None,
        status: str | None = None,
        entity: str | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        """In the order they are to happen."""
        return self._actions(
            {"recommendation_id": recommendation_id, "status": status, "entity": entity}, limit
        )

    def _actions(self, where: dict[str, Any], limit: int = 1000) -> list[dict[str, Any]]:
        rows = self._select("actions", where, "not_before, id", limit)
        for r in rows:
            r["held"] = None if r["held"] is None else bool(r["held"])
        return rows

    # The audit log. Rows are only ever added.

    def audit(
        self,
        actor: str,
        event: str,
        *,
        recommendation_id: int | None = None,
        action_id: int | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        self._insert(
            "audit",
            {
                "time": _now(),
                "actor": actor,
                "event": event,
                "recommendation_id": recommendation_id,
                "action_id": action_id,
                "detail": detail,
            },
        )

    def list_audit(self, recommendation_id: int | None = None, limit: int = 200) -> list[dict[str, Any]]:
        """Newest first."""
        return self._select("audit", {"recommendation_id": recommendation_id}, "id DESC", limit)

    # Objectives. The declaration is stored whole; name, kind and enabled are
    # also columns so they can be listed without unpacking it.

    def insert_objective(self, spec: dict[str, Any]) -> int:
        return self._insert(
            "objectives",
            {
                "name": spec["name"],
                "kind": spec["kind"],
                "spec": json.dumps(spec, default=str),
                "enabled": int(spec.get("enabled", True)),
                "created": _now(),
            },
        )

    @staticmethod
    def _objective(row: dict[str, Any]) -> dict[str, Any]:
        return {
            **json.loads(row["spec"]),
            "id": row["id"],
            "created": row["created"],
            "enabled": bool(row["enabled"]),
        }

    def get_objective(self, objective_id: int) -> dict[str, Any] | None:
        rows = self._select("objectives", {"id": objective_id}, "id")
        return self._objective(rows[0]) if rows else None

    def update_objective(self, objective_id: int, spec: dict[str, Any]) -> None:
        self._update(
            "objectives",
            objective_id,
            {
                "name": spec["name"],
                "kind": spec["kind"],
                "spec": json.dumps(spec, default=str),
                "enabled": int(spec.get("enabled", True)),
            },
        )

    def list_objectives(self) -> list[dict[str, Any]]:
        return [self._objective(r) for r in self._select("objectives", {}, "id")]

    def delete_objective(self, objective_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM objectives WHERE id = ?", [objective_id])
        return cur.rowcount > 0

    # Decisions: what the decision model was asked, its answer and the rules',
    # and, once known, what the person chose.

    def insert_decision(self, row: dict[str, Any]) -> int:
        return self._insert("decisions", row)

    def update_decision(self, decision_id: int, changes: dict[str, Any]) -> None:
        self._update("decisions", decision_id, changes)

    # Every column of the decision log but the question's full context, which is
    # large and needed only to show or export a decision.
    _DECISION_BRIEF = (
        "id, rival_set_id, kind, fingerprint, choices, rules_choice, model, probabilities, "
        "model_choice, error, mode, state, label, labelled_at, created"
    )

    def list_decisions(
        self,
        state: str | None = None,
        rival_set_id: int | None = None,
        limit: int = 10_000,
        brief: bool = False,
    ) -> list[dict[str, Any]]:
        """Newest first. ``brief`` leaves out each question's context."""
        where = {"state": state, "rival_set_id": rival_set_id}
        columns = self._DECISION_BRIEF if brief else "*"
        return self._select("decisions", where, "id DESC", limit, columns)

    def latest_decisions(self, rival_set_ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        """For each of these questions, the newest answer the decision model gave."""
        ids = sorted(set(rival_set_ids))
        if not ids:
            return {}
        marks = ", ".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                f"""SELECT {self._DECISION_BRIEF} FROM decisions WHERE id IN (
                        SELECT MAX(id) FROM decisions
                        WHERE probabilities IS NOT NULL AND rival_set_id IN ({marks})
                        GROUP BY rival_set_id)""",
                ids,
            ).fetchall()
        out = {}
        for r in rows:
            d = dict(r)
            for k in self._JSON & d.keys():
                d[k] = json.loads(d[k]) if d[k] is not None else None
            out[d["rival_set_id"]] = d
        return out

    # World models: what a site has declared can be predicted and planned over.

    def insert_world_model(self, spec: dict[str, Any]) -> int:
        row = {"name": spec["name"], "definition": spec, "created": _now()}
        return self._insert("world_models", row)

    def update_world_model(self, model_id: int, changes: dict[str, Any]) -> None:
        self._update("world_models", model_id, changes)

    def get_world_model(self, model_id: int) -> dict[str, Any] | None:
        found = [m for m in self.list_world_models() if m["id"] == model_id]
        return found[0] if found else None

    def list_world_models(self) -> list[dict[str, Any]]:
        rows = self._select("world_models", {}, "id")
        return [{**r, "spec": r.pop("definition")} for r in rows]

    def delete_world_model(self, model_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("DELETE FROM world_models WHERE id = ?", [model_id])
        return cur.rowcount > 0

    # Outcomes: what a remedy was predicted to do, and what was then seen.

    def insert_outcome(self, row: dict[str, Any]) -> int:
        return self._insert("outcomes", row)

    def update_outcome(self, outcome_id: int, changes: dict[str, Any]) -> None:
        self._update("outcomes", outcome_id, changes)

    def list_outcomes(self, pending: bool = False, limit: int = 1000) -> list[dict[str, Any]]:
        rows = self._select("outcomes", {}, "id DESC", limit)
        return [r for r in rows if r["measured_at"] is None] if pending else rows

    # Connectors

    def upsert_connector(self, name: str, spec: dict[str, Any], now: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                """INSERT INTO connectors
                       (name, system, version, parts, capabilities, registered_at, last_seen)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (name) DO UPDATE SET system = excluded.system, version = excluded.version,
                       parts = excluded.parts, capabilities = excluded.capabilities,
                       last_seen = excluded.last_seen""",
                [
                    name,
                    spec["system"],
                    spec.get("version"),
                    json.dumps(spec.get("parts") or []),
                    json.dumps(spec.get("capabilities") or []),
                    now,
                    now,
                ],
            )

    def list_connectors(self) -> list[dict[str, Any]]:
        return self._select("connectors", {}, "name")

    # Small named values, such as how far detection has run.

    # Feeds (horae.feeds): one sequence of lines across every feed of the site.

    def append_feed_lines(
        self, lines: Iterable[tuple[str, str, str, dict[str, Any]]], recorded_at: str
    ) -> None:
        """Record (feed, key, op, record) lines, in order, each taking the next cursor."""
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO feed_lines (feed, key, op, record, recorded_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (feed, key, op, json.dumps(record, sort_keys=True), recorded_at)
                    for feed, key, op, record in lines
                ],
            )

    def feed_cursor(self, as_of: str | None = None) -> int:
        """The last cursor given, or the last given at or before a time; 0 if none."""
        with self._reading() as conn:
            if as_of is None:
                row = conn.execute("SELECT max(seq) FROM feed_lines").fetchone()
            else:
                sql = "SELECT max(seq) FROM feed_lines WHERE recorded_at <= ?"
                row = conn.execute(sql, [as_of]).fetchone()
        return int(row[0] or 0)

    @staticmethod
    def _feed_row(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "record": json.loads(row["record"])}

    def feed_latest(self, feed: str | None, upto: int | None = None) -> list[dict[str, Any]]:
        """The last line for each key of a feed (or of every feed), up to a cursor."""
        where, params = ["seq <= ?"], [upto if upto is not None else 2**62]
        if feed is not None:
            where.append("feed = ?")
            params.append(feed)
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT l.* FROM feed_lines l JOIN (SELECT max(seq) AS last FROM feed_lines "
                f"WHERE {' AND '.join(where)} GROUP BY feed, key) x ON l.seq = x.last ORDER BY l.seq",
                params,
            ).fetchall()
        return [self._feed_row(r) for r in rows]

    def feed_changes(self, feed: str, after: int, limit: int | None = None) -> list[dict[str, Any]]:
        """The lines of a feed after a cursor, in order: all, or the first `limit`."""
        sql = "SELECT * FROM feed_lines WHERE feed = ? AND seq > ? ORDER BY seq"
        args: list[Any] = [feed, after]
        if limit is not None:
            sql += " LIMIT ?"
            args.append(limit)
        with self._reading() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._feed_row(r) for r in rows]

    # What each call of the LLM was and used (agentwork.py).

    def add_llm_run(self, run: dict[str, Any]) -> int:
        """Keep one call of the LLM: its role, how it ended, what it ran on and used."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO llm_runs (role, state, backend, model, prompt, started_at, ended_at, "
                "usage, cost_usd, subject) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    run["role"],
                    run["state"],
                    run.get("backend"),
                    run.get("model"),
                    run.get("prompt"),
                    run["started_at"],
                    run.get("ended_at"),
                    json.dumps(run["usage"]) if run.get("usage") is not None else None,
                    run.get("cost_usd"),
                    run.get("subject"),
                ],
            )
        return cur.lastrowid

    def set_llm_run_made(self, run_id: int, made: list[Any]) -> None:
        """Record what came of a call: the hypotheses it added, or the series it spoke of."""
        with self._lock, self._conn:
            self._conn.execute("UPDATE llm_runs SET made = ? WHERE id = ?", [json.dumps(made), run_id])

    def list_llm_runs(self, limit: int = 100_000) -> list[dict[str, Any]]:
        """Oldest first."""
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM llm_runs ORDER BY id LIMIT ?", [limit]).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            row["usage"] = json.loads(row["usage"]) if row["usage"] else None
            row["made"] = json.loads(row["made"]) if row["made"] else []
            out.append(row)
        return out

    def hypotheses_from(self, sources: tuple[str, ...]) -> list[dict[str, Any]]:
        """Every hypothesis from these sources, oldest first: id, set, title, standing, when."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT id, rival_set_id, title, source, status, registered_at FROM hypotheses "
                f"WHERE source IN ({', '.join('?' * len(sources))}) ORDER BY id",
                list(sources),
            ).fetchall()
        return [dict(r) for r in rows]

    def last_hypothesis_id(self) -> int:
        with self._reading() as conn:
            return conn.execute("SELECT coalesce(max(id), 0) FROM hypotheses").fetchone()[0]

    def proposed_roles(self) -> list[dict[str, Any]]:
        """Every role the LLM has proposed a behaviour for."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT series, behaviour, basis, proposed, asked_at, note FROM roles "
                "WHERE proposed IS NOT NULL ORDER BY series"
            ).fetchall()
        return [dict(r) for r in rows]

    # Roles: what each series is placed as (place.py).

    _ROLE_FIELDS = (
        "behaviour",
        "basis",
        "pack",
        "rule",
        "provisional",
        "shape",
        "entity",
        "unit",
        "identified",
        "entity_kind",
        "system",
        "note",
        "actor",
    )

    @staticmethod
    def _role(row: sqlite3.Row) -> dict[str, Any]:
        role = dict(row)
        role["shape"] = json.loads(role["shape"])
        role["provisional"], role["identified"] = bool(role["provisional"]), bool(role["identified"])
        return role

    def put_roles(self, roles: Iterable[dict[str, Any]], now: str, *, asserting: bool = False) -> int:
        """Keep each series' role, and return how many changed behaviour or
        basis. Unless ``asserting``, a role a person asserted is left alone.
        ``placed_at`` moves only when the behaviour or its basis does."""
        changed = 0
        with self._lock, self._conn:
            for role in roles:
                row = [role.get(f) for f in self._ROLE_FIELDS]
                row[self._ROLE_FIELDS.index("shape")] = json.dumps(role.get("shape") or {})
                was = self._conn.execute(
                    "SELECT behaviour, basis FROM roles WHERE series = ?", [role["series"]]
                ).fetchone()
                if was and was["basis"] == "asserted" and not asserting:
                    continue
                moved = was is None or (was["behaviour"], was["basis"]) != (
                    role["behaviour"],
                    role.get("basis"),
                )
                changed += moved
                if was is None:
                    self._conn.execute(
                        f"INSERT INTO roles (series, {', '.join(self._ROLE_FIELDS)}, placed_at, updated) "
                        f"VALUES (?, {', '.join('?' * len(row))}, ?, ?)",
                        [role["series"], *row, now, now],
                    )
                else:
                    self._conn.execute(
                        f"UPDATE roles SET {', '.join(f'{f} = ?' for f in self._ROLE_FIELDS)}, updated = ?"
                        f"{', placed_at = ?' if moved else ''} WHERE series = ?",
                        [*row, now, *([now] if moved else []), role["series"]],
                    )
        return changed

    def note_proposals(self, proposals: Iterable[tuple[str, str | None, str | None]], now: str) -> None:
        """Record what the LLM said of each series, as (series, behaviour or
        None, why), and that it was asked. A person's word is left alone."""
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE roles SET proposed = ?, proposed_why = ?, asked_at = ? "
                "WHERE series = ? AND basis IS NOT 'asserted'",
                [(behaviour, why, now, series) for series, behaviour, why in proposals],
            )

    def get_role(self, series: str) -> dict[str, Any] | None:
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM roles WHERE series = ?", [series]).fetchone()
        return self._role(row) if row else None

    def list_roles(
        self, *, behaviour: str | None = None, basis: str | None = None, limit: int = 1000, offset: int = 0
    ) -> list[dict[str, Any]]:
        where, params = [], []
        if behaviour is not None:
            where.append("behaviour = ?")
            params.append(behaviour)
        if basis is not None:
            where.append("basis = ?")
            params.append(basis)
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT * FROM roles {clause} ORDER BY series LIMIT ? OFFSET ?", [*params, limit, offset]
            ).fetchall()
        return [self._role(r) for r in rows]

    def roles_of(self, series: Iterable[str]) -> dict[str, dict[str, Any]]:
        """The roles of these series, by series, for those that have one."""
        wanted = sorted(set(series))
        found: dict[str, dict[str, Any]] = {}
        with self._reading() as conn:
            for i in range(0, len(wanted), 500):
                part = wanted[i : i + 500]
                rows = conn.execute(
                    f"SELECT * FROM roles WHERE series IN ({', '.join('?' * len(part))})", part
                ).fetchall()
                found.update((r["series"], self._role(r)) for r in rows)
        return found

    def delete_role(self, series: str) -> bool:
        with self._lock, self._conn:
            return self._conn.execute("DELETE FROM roles WHERE series = ?", [series]).rowcount > 0

    # Rates: how each drain and fill stands (rates.py).

    _RATE_FIELDS = (
        "behaviour",
        "unit",
        "status",
        "score",
        "rate_now",
        "rate_usual",
        "days",
        "resets",
        "level",
        "limit_level",
        "limit_basis",
        "hours_soonest",
        "hours_expected",
        "hours_latest",
    )

    def replace_rates(self, rows: Iterable[dict[str, Any]], now: str) -> None:
        """Keep these as the judgement of every drain and fill, dropping any
        other. ``since`` is when a series came to its present status."""
        rows = list(rows)
        with self._lock, self._conn:
            was = {r["series"]: r for r in self._conn.execute("SELECT series, status, since FROM rates")}
            self._conn.execute("DELETE FROM rates")
            for row in rows:
                before = was.get(row["series"])
                since = before["since"] if before and before["status"] == row["status"] else now
                values = [row.get("limit" if f == "limit_level" else f) for f in self._RATE_FIELDS]
                self._conn.execute(
                    f"INSERT INTO rates (series, {', '.join(self._RATE_FIELDS)}, since, checked_at) "
                    f"VALUES (?, {', '.join('?' * len(values))}, ?, ?)",
                    [row["series"], *values, since, now],
                )

    def list_rates(self, *, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        """Out of the ordinary first, then by how soon the limit is reached."""
        where, params = ("WHERE status = ?", [status]) if status is not None else ("", [])
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT * FROM rates {where} ORDER BY status IN ('fast', 'slow') DESC, "
                "hours_expected IS NULL, hours_expected, series LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(r) for r in rows]

    def get_rate(self, series: str) -> dict[str, Any] | None:
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM rates WHERE series = ?", [series]).fetchone()
        return dict(row) if row else None

    # Heartbeats: how often each series reports, and which have gone quiet (heartbeat.py).

    _HEARTBEAT_FIELDS = (
        "status",
        "readings",
        "days",
        "usual_gap",
        "longest_gap",
        "expected_within",
        "last",
        "silent_for",
        "learned_at",
    )

    def replace_heartbeats(self, rows: Iterable[dict[str, Any]], now: str) -> None:
        """Keep these as every series' heartbeat, dropping any other.
        ``since`` is when a series came to its present status."""
        rows = list(rows)
        with self._lock, self._conn:
            was = {r["series"]: r for r in self._conn.execute("SELECT series, status, since FROM heartbeats")}
            self._conn.execute("DELETE FROM heartbeats")
            for row in rows:
                before = was.get(row["series"])
                since = before["since"] if before and before["status"] == row["status"] else now
                self._conn.execute(
                    f"INSERT INTO heartbeats (series, {', '.join(self._HEARTBEAT_FIELDS)}, since, "
                    f"checked_at) VALUES (?, {', '.join('?' * len(self._HEARTBEAT_FIELDS))}, ?, ?)",
                    [row["series"], *(row.get(f) for f in self._HEARTBEAT_FIELDS), since, now],
                )

    def list_heartbeats(self, *, status: str | None = None, limit: int = 1000) -> list[dict[str, Any]]:
        """The silent first, longest silent at the top, then by series."""
        where, params = ("WHERE status = ?", [status]) if status is not None else ("", [])
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT * FROM heartbeats {where} ORDER BY status = 'silent' DESC, "
                "silent_for DESC, series LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [dict(r) for r in rows]

    def get_value(self, key: str) -> str | None:
        with self._reading() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", [key]).fetchone()
        return row[0] if row else None

    def set_value(self, key: str, value: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO kv (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                [key, value],
            )
        if key == "actions_halted":
            self.emit("actions.halted" if value == "1" else "actions.resumed")

    def counts(self) -> dict[str, int]:
        with self._reading() as conn:
            return {
                table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("entities", "relations", "templates", "hypotheses")
            }
