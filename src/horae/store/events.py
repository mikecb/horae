"""Columnar store for events, on DuckDB."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

# Column name -> DuckDB type, in table order.
_MEMORY = re.compile(r"\d+(\.\d+)?\s*(B|KB|MB|GB|TB|KiB|MiB|GiB|TiB)", re.IGNORECASE)

COLUMNS: dict[str, str] = {
    "time": "TIMESTAMP",  # UTC
    "received": "TIMESTAMP",  # UTC
    "source": "VARCHAR",
    "entity": "VARCHAR",
    "kind": "VARCHAR",
    "value": "DOUBLE",
    "state": "VARCHAR",
    "unit": "VARCHAR",
    "message": "VARCHAR",
    "severity": "VARCHAR",
    "template_id": "INTEGER",
    "attributes": "VARCHAR",  # JSON text
    "backfill": "BOOLEAN",
    "resolution": "VARCHAR",
}

TIERS = ("hourly", "daily")
TIER_COLUMNS = (
    "series VARCHAR, state VARCHAR, b BIGINT, n BIGINT, total DOUBLE, total_sq DOUBLE, "
    "lo DOUBLE, hi DOUBLE, seconds DOUBLE, origin VARCHAR"
)

# Two events that agree on all of these are the same event.
DEDUPE_KEY = ("time", "source", "entity", "kind", "value", "state", "message")


def _naive(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(tzinfo=None)


def _aware(t: datetime | None) -> datetime | None:
    return None if t is None else t.replace(tzinfo=UTC)


@dataclass
class EventRow:
    time: datetime
    received: datetime
    source: str
    entity: str | None
    kind: str
    value: float | None
    state: str | None
    unit: str | None
    message: str | None
    severity: str | None
    template_id: int | None
    attributes: dict[str, Any]
    backfill: bool
    resolution: str | None


class EventStore:
    """Events live in one DuckDB table.

    A connection is not safe to share between threads, so every call takes
    its own cursor. Writes are expected to come from a single thread.
    """

    def __init__(self, path: Path | str, memory_limit: str = "512MB", threads: int = 2):
        # A setting cannot be passed as a query parameter, so it is checked
        # before it is written into one.
        if not _MEMORY.fullmatch(memory_limit.strip()):
            raise ValueError(
                f"the DuckDB memory limit must be a size such as 512MB or 2GB, not {memory_limit!r}"
            )
        memory_limit = memory_limit.strip()
        self._conn = duckdb.connect(str(path))
        self._conn.execute(f"SET memory_limit = '{memory_limit}'")
        self._conn.execute(f"SET threads = {int(threads)}")
        cols = ", ".join(f"{name} {type_}" for name, type_ in COLUMNS.items())
        self._conn.execute(f"CREATE TABLE IF NOT EXISTS events ({cols})")
        # Summaries that outlive the raw events (design 4.8): one row per series,
        # state and hour (UTC) or local day. See horae.history.
        for tier in TIERS:
            self._conn.execute(f"CREATE TABLE IF NOT EXISTS {tier} ({TIER_COLUMNS})")
        self._conn.execute("CREATE TABLE IF NOT EXISTS marks (name VARCHAR PRIMARY KEY, value BIGINT)")

    @property
    def conn(self) -> duckdb.DuckDBPyConnection:
        """A cursor of its own, for one call on one thread."""
        return self._conn.cursor()

    def close(self) -> None:
        self._conn.close()

    def insert(self, rows: list[EventRow], *, dedupe: bool) -> int:
        """Write rows and return how many were stored.

        With ``dedupe``, rows that repeat one another or an event already
        stored are skipped, which makes retried and resumed uploads safe.
        """
        if not rows:
            return 0
        columns: dict[str, list[Any]] = {name: [] for name in COLUMNS}
        for r in rows:
            columns["time"].append(_naive(r.time))
            columns["received"].append(_naive(r.received))
            columns["source"].append(r.source)
            columns["entity"].append(r.entity)
            columns["kind"].append(r.kind)
            columns["value"].append(r.value)
            columns["state"].append(r.state)
            columns["unit"].append(r.unit)
            columns["message"].append(r.message)
            columns["severity"].append(r.severity)
            columns["template_id"].append(r.template_id)
            columns["attributes"].append(json.dumps(r.attributes) if r.attributes else None)
            columns["backfill"].append(r.backfill)
            columns["resolution"].append(r.resolution)

        # One list parameter per column is far faster than a row at a time.
        select = ", ".join(f"unnest(?::{type_}[]) AS {name}" for name, type_ in COLUMNS.items())
        params: list[Any] = list(columns.values())
        cur = self._conn.cursor()
        if not dedupe:
            return cur.execute(f"INSERT INTO events SELECT {select}", params).fetchone()[0]

        key = ", ".join(DEDUPE_KEY)
        same = " AND ".join(f"e.{c} IS NOT DISTINCT FROM s.{c}" for c in DEDUPE_KEY)
        sql = f"""
            INSERT INTO events
            SELECT s.* FROM (SELECT DISTINCT ON ({key}) * FROM (SELECT {select})) s
            WHERE NOT EXISTS (
                SELECT 1 FROM events e
                WHERE e.time BETWEEN ? AND ? AND {same}
            )
        """
        params += [min(columns["time"]), max(columns["time"])]
        return cur.execute(sql, params).fetchone()[0]

    def query(
        self,
        *,
        source: str | None = None,
        entity: str | None = None,
        kind: str | None = None,
        template_id: int | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        backfill: bool | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return matching events, newest first."""
        where: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("source", source),
            ("entity", entity),
            ("kind", kind),
            ("template_id", template_id),
            ("backfill", backfill),
        ):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        if since is not None:
            where.append("time >= ?")
            params.append(_naive(since))
        if until is not None:
            where.append("time < ?")
            params.append(_naive(until))
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        names = list(COLUMNS)
        cur = self._conn.cursor()
        cur.execute(
            f"SELECT {', '.join(names)} FROM events {clause} ORDER BY time DESC LIMIT ?",
            params + [limit],
        )
        out = []
        for row in cur.fetchall():
            d = dict(zip(names, row))
            d["time"] = _aware(d["time"])
            d["received"] = _aware(d["received"])
            d["attributes"] = json.loads(d["attributes"]) if d["attributes"] else {}
            out.append(d)
        return out

    def bucketed(
        self,
        start: datetime,
        end: datetime,
        bucket: int,
        *,
        min_template_events: int = 20,
        only: str | None = None,
    ) -> dict[str, Any]:
        """Aggregate events into series, as parallel arrays of series id, bucket
        number (event time // bucket) and value.

        ``reading:<entity>`` is the mean reading per bucket. ``template:<id>`` is
        the count of log lines per bucket, for templates seen at least
        ``min_template_events`` times in the range. ``only`` restricts the result
        to one series id.
        """
        want_readings = want_templates = True
        entity = template_id = None
        if only is not None:
            prefix, _, rest = only.partition(":")
            want_readings, want_templates = prefix == "reading", prefix == "template"
            if want_readings:
                entity = rest
            elif want_templates and rest.isdigit():
                template_id = int(rest)
            else:
                want_templates = False
        span = [_naive(start), _naive(end)]
        parts: list[str] = []
        params: list[Any] = []
        if want_readings:
            parts.append(
                f"""SELECT 'reading:' || entity AS series,
                           CAST(floor(epoch(time) / {int(bucket)}) AS BIGINT) AS b,
                           avg(value) AS v
                    FROM events
                    WHERE kind = 'reading' AND entity IS NOT NULL AND isfinite(value)
                      AND time >= ? AND time < ? {"AND entity = ?" if entity is not None else ""}
                    GROUP BY 1, 2"""
            )
            params += span + ([entity] if entity is not None else [])
        if want_templates:
            parts.append(
                f"""SELECT 'template:' || template_id AS series, b, CAST(n AS DOUBLE) AS v FROM (
                        SELECT template_id,
                               CAST(floor(epoch(time) / {int(bucket)}) AS BIGINT) AS b,
                               count(*) AS n,
                               sum(count(*)) OVER (PARTITION BY template_id) AS total
                        FROM events
                        WHERE template_id IS NOT NULL AND time >= ? AND time < ?
                          {"AND template_id = ?" if template_id is not None else ""}
                        GROUP BY 1, 2
                    ) WHERE total >= ?"""
            )
            params += span + ([template_id] if template_id is not None else [])
            params.append(0 if only is not None else min_template_events)
        if not parts:
            return {"series": [], "b": [], "v": []}
        cur = self._conn.cursor()
        return cur.execute(" UNION ALL ".join(parts), params).fetchnumpy()

    def series_summary(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """List the series that have data in the range."""
        cur = self._conn.cursor()
        cur.execute(
            """SELECT 'reading:' || entity, count(*), min(time), max(time) FROM events
               WHERE kind = 'reading' AND entity IS NOT NULL AND isfinite(value)
                 AND time >= ? AND time < ? GROUP BY 1
               UNION ALL
               SELECT 'template:' || template_id, count(*), min(time), max(time) FROM events
               WHERE template_id IS NOT NULL AND time >= ? AND time < ? GROUP BY 1
               ORDER BY 1""",
            [_naive(start), _naive(end)] * 2,
        )
        return [
            {"id": sid, "events": n, "first": _aware(first), "last": _aware(last)}
            for sid, n, first, last in cur.fetchall()
        ]

    def units(self, start: datetime, end: datetime) -> dict[str, str]:
        """The unit each entity's readings last carried in the range."""
        cur = self._conn.cursor()
        cur.execute(
            """SELECT entity, arg_max(unit, time) FROM events
               WHERE kind = 'reading' AND entity IS NOT NULL AND unit IS NOT NULL AND unit <> ''
                 AND time >= ? AND time < ? GROUP BY entity""",
            [_naive(start), _naive(end)],
        )
        return dict(cur.fetchall())

    def reporting(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """How each entity's readings have come in over the range: how many,
        the first and last, the longest gap between two, the median and the
        99th percentile of the log of the gaps, and the 99th percentile of how
        long a reading took to arrive. Readings sent as history are left out."""
        cur = self._conn.cursor()
        cur.execute(
            """WITH g AS (
                 SELECT entity, time,
                        epoch(time) - epoch(lag(time) OVER (PARTITION BY entity ORDER BY time)) AS gap,
                        epoch(received) - epoch(time) AS delay
                 FROM events
                 WHERE kind = 'reading' AND entity IS NOT NULL AND NOT backfill AND time >= ? AND time < ?)
               SELECT entity, count(*), min(time), max(time), max(gap),
                      count(gap) FILTER (gap > 0),
                      median(ln(gap)) FILTER (gap > 0),
                      quantile_cont(ln(gap), 0.99) FILTER (gap > 0),
                      quantile_cont(delay, 0.99)
               FROM g GROUP BY entity ORDER BY entity""",
            [_naive(start), _naive(end)],
        )
        return [
            {
                "entity": entity,
                "readings": n,
                "first": _aware(first),
                "last": _aware(last),
                "longest_gap": longest,
                "gaps": gaps,
                "log_gap_median": mid,
                "log_gap_p99": high,
                "delay": max(float(delay or 0.0), 0.0),
            }
            for entity, n, first, last, longest, gaps, mid, high, delay in cur.fetchall()
        ]

    def last_readings(self, since: datetime) -> dict[str, datetime]:
        """When each entity that has reported since ``since`` last did."""
        cur = self._conn.cursor()
        cur.execute(
            """SELECT entity, max(time) FROM events
               WHERE kind = 'reading' AND entity IS NOT NULL AND NOT backfill AND time >= ?
               GROUP BY entity""",
            [_naive(since)],
        )
        return {entity: _aware(last) for entity, last in cur.fetchall()}

    def first_state_time(self, entity: str) -> datetime | None:
        """When the entity first reported a state, or None if it never has."""
        found = (
            self._conn.cursor()
            .execute("SELECT min(time) FROM events WHERE kind = 'state' AND entity = ?", [entity])
            .fetchone()[0]
        )
        return _aware(found) if found is not None else None

    def state_changes(self, entity: str, start: datetime, end: datetime) -> list[tuple[datetime, str]]:
        """The entity's state events in [start, end), preceded by the state it
        was already in at ``start`` (stamped ``start``), oldest first."""
        cur = self._conn.cursor()
        prior = cur.execute(
            "SELECT state FROM events WHERE kind = 'state' AND entity = ? AND time < ? "
            "ORDER BY time DESC LIMIT 1",
            [entity, _naive(start)],
        ).fetchone()
        rows = cur.execute(
            "SELECT time, state FROM events WHERE kind = 'state' AND entity = ? "
            "AND time >= ? AND time < ? ORDER BY time",
            [entity, _naive(start), _naive(end)],
        ).fetchall()
        out = [(start, prior[0])] if prior else []
        return out + [(_aware(t), s) for t, s in rows]

    def event_counts(
        self, filters: dict[str, Any], start: datetime, end: datetime, bucket: int
    ) -> list[tuple[int, int]]:
        """Count events matching the filters per bucket, as (bucket number, count)."""
        where = ["time >= ?", "time < ?"]
        params: list[Any] = [_naive(start), _naive(end)]
        for column, key in (
            ("source", "source"),
            ("entity", "entity"),
            ("kind", "event_kind"),
            ("template_id", "template_id"),
        ):
            if filters.get(key) is not None:
                where.append(f"{column} = ?")
                params.append(filters[key])
        if filters.get("contains"):
            where.append("contains(lower(message), lower(?))")
            params.append(filters["contains"])
        cur = self._conn.cursor()
        cur.execute(
            f"SELECT CAST(floor(epoch(time) / {int(bucket)}) AS BIGINT), count(*) FROM events "
            f"WHERE {' AND '.join(where)} GROUP BY 1",
            params,
        )
        return cur.fetchall()

    def state_transitions(self, start: datetime, end: datetime, limit: int = 200) -> list[dict[str, Any]]:
        """For each entity that changed state in [start, end): its latest state and when."""
        cur = self._conn.cursor()
        cur.execute(
            "SELECT entity, arg_max(state, time), max(time), count(*) FROM events "
            "WHERE kind = 'state' AND entity IS NOT NULL AND state IS NOT NULL "
            "AND time >= ? AND time < ? GROUP BY entity ORDER BY max(time) DESC LIMIT ?",
            [_naive(start), _naive(end), limit],
        )
        return [{"entity": e, "state": s, "time": _aware(t), "changes": n} for e, s, t, n in cur.fetchall()]

    def template_counts(self) -> dict[int, int]:
        cur = self._conn.cursor()
        cur.execute("SELECT template_id, count(*) FROM events WHERE template_id IS NOT NULL GROUP BY 1")
        return dict(cur.fetchall())

    def stats(self) -> dict[str, Any]:
        cur = self._conn.cursor()
        count, last = cur.execute(
            "SELECT count(*), max(received) FILTER (WHERE NOT backfill) FROM events"
        ).fetchone()
        return {"count": count, "last_received": _aware(last)}
