"""Heartbeats: noticing that a signal which reports as a rule has gone quiet.

Step 2 of the ecosystem model (design 4.10), for the behaviour that the
forecast cannot see: a reading that stops is carried forward and then simply
missing, and nothing says so. Each series' own history of gaps says how long
a silence is ordinary for it.

This reads the stores and reports. It opens no anomaly.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from statistics import NormalDist
from typing import Any

from horae.store.events import EventStore
from horae.store.meta import MetaStore

MIN_GAPS = 30  # gaps seen before a series' silence can be judged
MIN_DAYS = 14  # of history, so that two weekends' quiet has been seen
FLOOR = 600.0  # seconds: no silence shorter than this is called one
LONGEST = 2.0  # a silence is at least this many times the longest gap seen
CEILING = 5.0  # and the tail's estimate is never taken beyond this many
PER_WEEK = 0.003  # false silences a week the tail's estimate aims at, per series


def expected_within(stats: dict[str, Any]) -> float | None:
    """How long a series may stay quiet before that is out of the ordinary,
    in seconds, or None while there is too little to say.

    Two estimates, and the larger is used. Twice the longest gap seen. And a
    gap that, by the upper tail of the gaps seen (the median and the 99th
    percentile of their logs, read as a log-normal tail), should be passed
    about PER_WEEK times a week. The second matters for a series that reports
    in bursts, whose longest gap so far understates the next; it is capped at
    CEILING times the longest gap, so that one that is quiet every night is
    not given days."""
    span = (stats["last"] - stats["first"]).total_seconds()
    if stats["gaps"] < MIN_GAPS or span < MIN_DAYS * 86400 or not stats["longest_gap"]:
        return None
    longest = float(stats["longest_gap"])
    per_week = max(stats["gaps"] * 7 * 86400 / span, 2.0)
    z = NormalDist().inv_cdf(1 - PER_WEEK / per_week)
    spread = max(stats["log_gap_p99"] - stats["log_gap_median"], 0.0) / 2.326
    tail = math.exp(stats["log_gap_median"] + z * spread)
    return max(LONGEST * longest, min(tail, CEILING * longest), FLOOR) + stats["delay"]


class Heartbeats:
    """Keeps every series' usual reporting, and says which are silent."""

    def __init__(self, events: EventStore, meta: MetaStore, *, history_days: int = 28):
        self.events, self.meta, self.history_days = events, meta, history_days

    # Reading: safe off the event loop.

    def learn(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Each series' usual reporting, from the history window. The heavy
        pass: it orders every reading, so it is run a few times a day."""
        now = now or datetime.now(UTC)
        skipped = {r["entity"] for r in self.meta.list_roles(behaviour="none", limit=1_000_000)}
        learned = []
        for stats in self.events.reporting(now - timedelta(days=self.history_days), now):
            if stats["entity"] in skipped:
                continue  # an anomaly in it would say nothing, and so would its silence
            within = expected_within(stats)
            learned.append(
                {
                    "series": f"reading:{stats['entity']}",
                    "readings": stats["readings"],
                    "days": round((stats["last"] - stats["first"]).total_seconds() / 86400, 2),
                    "usual_gap": math.exp(stats["log_gap_median"]) if stats["gaps"] else None,
                    "longest_gap": stats["longest_gap"],
                    "expected_within": within,
                    "last": stats["last"].isoformat(),
                    "learned_at": now.isoformat(),
                }
            )
        return [self._judged(row, now) for row in learned]

    def check(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Every series judged again on what was last learned and on the
        readings since. The light pass."""
        now = now or datetime.now(UTC)
        rows = self.meta.list_heartbeats(limit=1_000_000)
        if not rows:
            return []
        oldest = min(datetime.fromisoformat(r["learned_at"]) for r in rows)
        heard = self.events.last_readings(oldest - timedelta(hours=1))
        for row in rows:
            last = heard.get(row["series"].split(":", 1)[1])
            if last is not None and last.isoformat() > row["last"]:
                row["last"] = last.isoformat()
        return [self._judged(row, now) for row in rows]

    @staticmethod
    def _judged(row: dict[str, Any], now: datetime) -> dict[str, Any]:
        quiet = max((now - datetime.fromisoformat(row["last"])).total_seconds(), 0.0)
        within = row["expected_within"]
        status = "learning" if within is None else "silent" if quiet > within else "reporting"
        return {**row, "status": status, "silent_for": quiet if status == "silent" else None}

    # Writing: through Runtime.write.

    def store(self, rows: list[dict[str, Any]], now: datetime | None = None) -> dict[str, int]:
        now = now or datetime.now(UTC)
        self.meta.replace_heartbeats(rows, now.isoformat())
        return {"series": len(rows), "silent": sum(1 for r in rows if r["status"] == "silent")}
