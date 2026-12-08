"""Long history: hourly and daily summaries that outlive the raw events (design 4.8).

Every series is kept at two coarser resolutions besides its raw events:

- *hourly*, one row per series (and state) and UTC hour;
- *daily*, one row per series (and state) and local day in the site's zone.

A row keeps what the likelihoods need without the raw events: for readings the
count, sum, sum of squares, minimum and maximum; for log templates the count;
for states the seconds spent in each state and how often it was entered.

Hours are rebuilt from the raw events behind a cursor: whenever events arrive,
the cursor moves back to the earliest hour they touch, and every complete hour
from there on is rebuilt. Days are rebuilt from their hours. Raw events are
deleted only once the hours they fall in have been rolled up, and the latest
state of each entity is always kept, so that the time spent in it can still be
counted. Hours older than the oldest raw event left are final.

Hourly summaries from elsewhere (a connector's long-term statistics) fill hours
that have no raw events. Where both exist, the raw events win.
"""

from __future__ import annotations

from datetime import UTC, datetime, tzinfo
from typing import Any

import numpy as np

from horae.series import offsets
from horae.store import EventStore

HOUR = 3600
DAY = 86400
CHUNK_HOURS = 24 * 14  # hours rebuilt in one write, so the writer is never held long
STEPS = {"hourly": HOUR, "daily": DAY}


class History:
    def __init__(
        self, events: EventStore, where: tzinfo | None, keep_hourly_days: int = 1825, keep_daily_days: int = 0
    ):
        self.events = events
        self.where = where
        self.keep_hourly_days = keep_hourly_days
        self.keep_daily_days = keep_daily_days

    # Where the roll-up stands

    def _mark(self, name: str) -> int | None:
        row = self.events.conn.execute("SELECT value FROM marks WHERE name = ?", [name]).fetchone()
        return None if row is None else int(row[0])

    def _set(self, name: str, value: int) -> None:
        self.events.conn.execute(
            "INSERT INTO marks VALUES (?, ?) ON CONFLICT (name) DO UPDATE SET value = excluded.value",
            [name, int(value)],
        )

    def status(self) -> dict[str, Any]:
        cursor, floor = self._mark("cursor"), self._mark("raw_floor")
        cur = self.events.conn
        out: dict[str, Any] = {
            "rolled_up_to": None if cursor is None else datetime.fromtimestamp(cursor * HOUR, UTC),
            "raw_from": None if floor is None else datetime.fromtimestamp(floor * HOUR, UTC),
        }
        for tier in STEPS:
            rows, first = cur.execute(f"SELECT count(*), min(b) FROM {tier}").fetchone()
            out[tier] = {"rows": rows, "from": None if first is None else self._start(tier, first)}
        return out

    # Local days

    def day_of(self, hours: np.ndarray) -> np.ndarray:
        """The local day each UTC hour belongs to, by its middle, as days since
        1970-01-01 in the site's zone. A zone whose offset is not a whole number
        of hours puts each hour in the day where most of it falls."""
        middle = np.asarray(hours, dtype=np.int64) * HOUR + HOUR // 2
        return (middle + offsets(middle, self.where)) // DAY

    def _start(self, tier: str, b: int) -> datetime:
        """When bucket ``b`` of a tier begins, in UTC."""
        if tier == "hourly":
            return datetime.fromtimestamp(b * HOUR, UTC)
        return datetime.fromtimestamp(int(self.day_starts(b, b)[0]), UTC)

    def day_starts(self, lo: int, hi: int) -> np.ndarray:
        """When each local day lo..hi (both included) begins, in UTC seconds: the
        first hour whose middle falls in it."""
        hours = np.arange(lo * 24 - 30, (hi + 1) * 24 + 30, dtype=np.int64)
        return hours[np.searchsorted(self.day_of(hours), np.arange(lo, hi + 1))] * HOUR

    def first_day_from(self, at: float) -> int:
        """The first local day that begins at or after ``at`` (UTC seconds)."""
        day = int(self.day_of(np.array([int(at) // HOUR]))[0])
        return day if self.day_starts(day, day)[0] >= at else day + 1

    def days_done_by(self, at: float) -> int:
        """The first local day not wholly rolled up by ``at``: every day before
        it is complete in the daily tier."""
        cursor = self._mark("cursor")
        if cursor is None:
            return -(2**40)
        return int(self.day_of(np.array([min(int(at) // HOUR, cursor)]))[0])

    def day_rows(self, series: str, lo: int, hi: int) -> list[tuple]:
        """The daily rows of a series for days [lo, hi): (day, state, n, total,
        lo, hi, seconds)."""
        return self.events.conn.execute(
            "SELECT b, state, n, total, lo, hi, seconds FROM daily WHERE series = ? AND b >= ? AND b < ?",
            [series, lo, hi],
        ).fetchall()

    # Rolling up

    def roll_up(self, now: datetime | None = None, max_hours: int = CHUNK_HOURS) -> dict[str, int]:
        """Rebuild the hours (and their days) that events have arrived for, up
        to ``max_hours`` of them. ``behind`` says how many complete hours remain."""
        now = now or datetime.now(UTC)
        cur = self.events.conn
        seen = self._mark("received") or -1
        first, latest = cur.execute(
            "SELECT min(epoch(time)), max(epoch_us(received)) FROM events WHERE epoch_us(received) > ?",
            [seen],
        ).fetchone()
        cursor = self._mark("cursor")
        if first is not None:
            touched = int(first) // HOUR
            cursor = touched if cursor is None else min(cursor, touched)
            # The cursor is saved before the watermark moves, so an interruption
            # can only repeat work, never skip it.
            self._set("cursor", cursor)
            self._set("received", latest)
        if cursor is None:
            return {"hours": 0, "days": 0, "behind": 0}
        complete = int(now.timestamp()) // HOUR
        lo = max(cursor, self._mark("raw_floor") or cursor)
        hi = min(lo + max_hours, complete)
        if lo >= hi:
            return {"hours": 0, "days": 0, "behind": 0}
        self._rebuild_hours(lo, hi)
        days = np.unique(self.day_of(np.arange(lo, hi)))
        self._rebuild_days(days)
        self._set("cursor", hi)
        return {"hours": hi - lo, "days": len(days), "behind": complete - hi}

    def _rebuild_hours(self, lo: int, hi: int) -> None:
        cur = self.events.conn
        start, end = datetime.fromtimestamp(lo * HOUR, UTC), datetime.fromtimestamp(hi * HOUR, UTC)
        span = [start.replace(tzinfo=None), end.replace(tzinfo=None)]
        cur.execute("DELETE FROM hourly WHERE origin = 'events' AND b >= ? AND b < ?", [lo, hi])
        cur.execute(
            """INSERT INTO hourly
               SELECT 'reading:' || entity, '', CAST(floor(epoch(time) / 3600) AS BIGINT),
                      count(*), sum(value), sum(value * value), min(value), max(value), NULL, 'events'
               FROM events
               WHERE kind = 'reading' AND entity IS NOT NULL AND isfinite(value) AND time >= ? AND time < ?
               GROUP BY 1, 3""",
            span,
        )
        cur.execute(
            """INSERT INTO hourly
               SELECT 'template:' || template_id, '', CAST(floor(epoch(time) / 3600) AS BIGINT),
                      count(*), count(*), NULL, NULL, NULL, NULL, 'events'
               FROM events WHERE template_id IS NOT NULL AND time >= ? AND time < ?
               GROUP BY 1, 3""",
            span,
        )
        # The time each entity spent in each state: every stretch from one state
        # event to the next, starting from the state it was already in, cut at
        # hour boundaries.
        cur.execute(
            f"""INSERT INTO hourly
                WITH changes AS (
                    SELECT entity, arg_max(state, time) AS state, max(epoch(time)) AS t, false AS inside
                    FROM events
                    WHERE kind = 'state' AND entity IS NOT NULL AND state IS NOT NULL AND time < ?
                    GROUP BY entity
                    UNION ALL
                    SELECT entity, state, epoch(time), true FROM events
                    WHERE kind = 'state' AND entity IS NOT NULL AND state IS NOT NULL
                      AND time >= ? AND time < ?
                ),
                stretches AS (
                    SELECT entity, state,
                           -- Entered only when the state differs from the one before.
                           inside AND state IS DISTINCT FROM lag(state) OVER (PARTITION BY entity ORDER BY t)
                               AS inside,
                           greatest(t, {lo * HOUR}) AS a,
                           least(coalesce(lead(t) OVER (PARTITION BY entity ORDER BY t), {hi * HOUR}),
                                 {hi * HOUR}) AS z
                    FROM changes
                ),
                cut AS (
                    SELECT entity, state, inside, a, z,
                           unnest(range(CAST(floor(a / 3600) AS BIGINT), CAST(ceil(z / 3600) AS BIGINT))) AS h
                    FROM stretches WHERE z > a
                )
                SELECT 'state:' || entity, state, h,
                       sum(CASE WHEN inside AND a >= h * 3600 THEN 1 ELSE 0 END),
                       NULL, NULL, NULL, NULL,
                       sum(least(z, (h + 1) * 3600) - greatest(a, h * 3600)), 'events'
                FROM cut GROUP BY 1, 2, 3""",
            [span[0], *span],
        )
        # Raw events outrank a summary sent for the same hour.
        cur.execute(
            """DELETE FROM hourly WHERE origin = 'summary' AND b >= ? AND b < ?
               AND (series, state, b) IN (
                   SELECT series, state, b FROM hourly WHERE origin = 'events' AND b >= ? AND b < ?)""",
            [lo, hi, lo, hi],
        )

    def _rebuild_days(self, days: np.ndarray) -> None:
        if not len(days):
            return
        hours = np.arange(int(days.min()) * 24 - 30, (int(days.max()) + 1) * 24 + 30, dtype=np.int64)
        which = self.day_of(hours)
        keep = np.isin(which, days)
        cur = self.events.conn
        wanted = [int(d) for d in days]
        cur.execute("DELETE FROM daily WHERE b IN (SELECT unnest(?::BIGINT[]))", [wanted])
        cur.execute(
            """INSERT INTO daily
               SELECT series, state, m.d, sum(n), sum(total), sum(total_sq), min(lo), max(hi),
                      sum(seconds), CASE WHEN bool_and(origin = 'events') THEN 'events' ELSE 'summary' END
               FROM hourly
               JOIN (SELECT unnest(?::BIGINT[]) AS h, unnest(?::BIGINT[]) AS d) m ON hourly.b = m.h
               GROUP BY series, state, m.d""",
            [hours[keep].tolist(), which[keep].tolist()],
        )

    # Summaries sent from elsewhere

    def add_summaries(self, rows: list[dict[str, Any]], now: datetime | None = None) -> dict[str, int]:
        """Store hourly summaries of readings, for hours with no raw events.

        Each row has ``series`` (``reading:<entity>``), ``start`` (the start of
        a UTC hour), ``mean``, and optionally ``min``, ``max`` and ``count``. A
        summary carries no spread, so it counts as ``count`` readings all at the
        mean: enough for levels and trends, not for variance. Hours not yet
        complete, or older than the hourly tier is kept, are skipped: a day is
        rebuilt from its hours, so a day whose hours are gone must not be."""
        hour = int((now or datetime.now(UTC)).timestamp()) // HOUR
        oldest = hour - self.keep_hourly_days * 24 if self.keep_hourly_days > 0 else -(2**62)
        sent = len(rows)
        rows = [r for r in rows if oldest <= int(r["start"].timestamp()) // HOUR < hour]
        if not rows:
            return {"stored": 0, "skipped": sent}
        series, b, n, total, total_sq, lo, hi = [], [], [], [], [], [], []
        for r in rows:
            at = int(r["start"].timestamp())
            count = int(r.get("count") or 1)
            series.append(r["series"])
            b.append(at // HOUR)
            n.append(count)
            total.append(r["mean"] * count)
            total_sq.append(r["mean"] * r["mean"] * count)
            lo.append(r["min"] if r.get("min") is not None else r["mean"])
            hi.append(r["max"] if r.get("max") is not None else r["mean"])
        cur = self.events.conn
        cur.execute(
            """CREATE TEMP TABLE IF NOT EXISTS incoming
               (series VARCHAR, b BIGINT, n BIGINT, total DOUBLE, total_sq DOUBLE, lo DOUBLE, hi DOUBLE)"""
        )
        cur.execute("DELETE FROM incoming")
        cur.execute(
            """INSERT INTO incoming SELECT unnest(?::VARCHAR[]), unnest(?::BIGINT[]), unnest(?::BIGINT[]),
                      unnest(?::DOUBLE[]), unnest(?::DOUBLE[]), unnest(?::DOUBLE[]), unnest(?::DOUBLE[])""",
            [series, b, n, total, total_sq, lo, hi],
        )
        cur.execute(
            """DELETE FROM hourly WHERE origin = 'summary' AND state = ''
               AND (series, b) IN (SELECT series, b FROM incoming)"""
        )
        stored = cur.execute(
            """INSERT INTO hourly
               SELECT DISTINCT ON (series, b) series, '', b, n, total, total_sq, lo, hi, NULL, 'summary'
               FROM incoming i
               WHERE NOT EXISTS (SELECT 1 FROM hourly h WHERE h.series = i.series AND h.state = ''
                                 AND h.b = i.b AND h.origin = 'events')"""
        ).fetchone()[0]
        self._rebuild_days(np.unique(self.day_of(np.asarray(b, dtype=np.int64))))
        return {"stored": int(stored), "skipped": sent - int(stored)}

    # Renamed entities

    def rename(self, old: str, new: str) -> dict[str, int]:
        """Merge an entity's history under a new id: its raw events, and its
        hourly and daily rows. Hours that still have raw events are rebuilt
        from them; older rows are added together, so an hour in which both
        names reported counts both."""
        cur = self.events.conn
        first = cur.execute("SELECT min(epoch(time)) FROM events WHERE entity = ?", [old]).fetchone()[0]
        moved = cur.execute("UPDATE events SET entity = ? WHERE entity = ?", [new, old]).fetchone()[0]
        merged = 0
        for tier in STEPS:
            for prefix in ("reading:", "state:"):
                a, b = prefix + old, prefix + new
                if not cur.execute(f"SELECT count(*) FROM {tier} WHERE series = ?", [a]).fetchone()[0]:
                    continue
                cur.execute(
                    f"""CREATE OR REPLACE TEMP TABLE merging AS
                        SELECT ? AS series, state, b, sum(n) AS n, sum(total) AS total,
                               sum(total_sq) AS total_sq, min(lo) AS lo, max(hi) AS hi,
                               sum(seconds) AS seconds, max(origin) AS origin
                        FROM {tier} WHERE series IN (?, ?) GROUP BY state, b""",
                    [b, a, b],
                )
                merged += cur.execute(f"DELETE FROM {tier} WHERE series = ?", [a]).fetchone()[0]
                cur.execute(f"DELETE FROM {tier} WHERE series = ?", [b])
                cur.execute(f"INSERT INTO {tier} SELECT * FROM merging")
                cur.execute("DROP TABLE merging")
        cursor = self._mark("cursor")
        if first is not None and cursor is not None:
            self._set("cursor", min(cursor, int(first) // HOUR))
        return {"events": int(moved), "summaries": merged}

    # Keeping within bounds

    def purge_raw(self, cutoff: datetime) -> int:
        """Delete raw events before ``cutoff`` that have been rolled up, keeping
        each entity's latest state before it. Hours before what is deleted are
        final from then on."""
        cursor, seen = self._mark("cursor"), self._mark("received")
        if cursor is None or seen is None:
            return 0  # nothing has been rolled up yet, so nothing may go
        # Events that arrive late for hours already final are deleted with the
        # rest: they can no longer be rolled up.
        bound = max(min(int(cutoff.timestamp()) // HOUR, cursor), self._mark("raw_floor") or -(2**62))
        removed = self.events.conn.execute(
            """DELETE FROM events
                   WHERE time < ? AND epoch_us(received) <= ?
                     AND NOT (kind = 'state' AND entity IS NOT NULL AND (entity, time) IN (
                         SELECT entity, max(time) FROM events
                         WHERE kind = 'state' AND entity IS NOT NULL AND time < ? GROUP BY entity))""",
            [datetime.fromtimestamp(bound * HOUR, UTC).replace(tzinfo=None), seen]
            + [datetime.fromtimestamp(bound * HOUR, UTC).replace(tzinfo=None)],
        ).fetchone()[0]
        self._set("raw_floor", bound)
        return int(removed)

    def purge_tiers(self, now: datetime | None = None) -> dict[str, int]:
        """Drop summaries older than each tier is kept for. 0 keeps them forever."""
        now = now or datetime.now(UTC)
        hour = int(now.timestamp()) // HOUR
        out = {"hourly": 0, "daily": 0}
        cur = self.events.conn
        if self.keep_hourly_days > 0:
            out["hourly"] = cur.execute(
                "DELETE FROM hourly WHERE b < ?", [hour - self.keep_hourly_days * 24]
            ).fetchone()[0]
        if self.keep_daily_days > 0:
            today = int(self.day_of(np.array([hour]))[0])
            out["daily"] = cur.execute(
                "DELETE FROM daily WHERE b < ?", [today - self.keep_daily_days]
            ).fetchone()[0]
        return out

    # Reading

    def read(self, series: str, tier: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """A series' summaries in [start, end), oldest first. A state series
        (``state:<entity>``) gives the seconds spent in each state."""
        if tier not in STEPS:
            raise ValueError(f"no tier {tier!r}")
        if tier == "hourly":
            lo, hi = int(start.timestamp()) // HOUR, -(-int(end.timestamp()) // HOUR)
        else:
            hours = np.array([int(start.timestamp()) // HOUR, (int(end.timestamp()) - 1) // HOUR])
            lo, hi = (int(d) for d in self.day_of(hours))
            hi += 1
        rows = self.events.conn.execute(
            f"SELECT b, state, n, total, total_sq, lo, hi, seconds, origin FROM {tier} "
            "WHERE series = ? AND b >= ? AND b < ? ORDER BY b, state",
            [series, lo, hi],
        ).fetchall()
        out: list[dict[str, Any]] = []
        for b, state, n, total, total_sq, low, high, seconds, origin in rows:
            if series.startswith("state:"):
                if out and out[-1]["b"] == b:
                    out[-1]["states"][state] = seconds
                    out[-1]["changes"] += n
                    continue
                out.append({"b": b, "states": {state: seconds}, "changes": n, "origin": origin})
                continue
            point: dict[str, Any] = {"b": b, "count": n, "origin": origin}
            if series.startswith("reading:"):
                mean = total / n
                point.update(mean=mean, min=low, max=high)
                if total_sq is not None and n > 1:
                    point["std"] = float(np.sqrt(max(total_sq / n - mean * mean, 0.0) * n / (n - 1)))
            out.append(point)
        for p in out:
            p["time"] = self._start(tier, p.pop("b"))
        return out
