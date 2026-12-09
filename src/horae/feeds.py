"""Feeds in the platform family's shape: what Horae publishes for its siblings.

Nomos, Pallas and Aletheia integrate only by pulling each other's feeds, all in
one shape (Pallas's FEED-CONVENTION.md): a snapshot and the changes after a
cursor, as JSON Lines, read-only. Horae publishes in the same shape, so the
readers its siblings already have can follow it. See ``docs/feeds.md``.

A feed belongs to a site, as everything else does: a reader is granted one
site's feeds and sees only those. Lines are kept in the site's own store, so
asking again from an old cursor returns the same lines, and a snapshot can be
taken as of any past time.

``readings`` carries numbers about the site that a risk register can read as
indicators: how many anomalies are open and how many opened in the last day,
and where each objective stands. Horae says nothing about what they mean for
risk; which condition an indicator measures is decided by the reader.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

FEEDS = ("readings",)
V = 1
# An objective's standing as a number: higher is worse.
STANDING = {"ok": 0, "at_risk": 1, "breached": 2}


def stamp(when: datetime) -> str:
    """A time as the feeds write it: UTC, to the microsecond, always the same
    length, so that times sort as text."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _iso(when: datetime) -> str:
    """A time as anomalies are kept: UTC, to the second."""
    return when.astimezone(UTC).replace(microsecond=0).isoformat()


def parse_time(text: str) -> datetime:
    """A date or a time from a query; a time without a zone is UTC, and a date
    alone is its first instant."""
    when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class Publisher:
    """Works out the site's readings and records a line for each that changed.
    Runs on the site's write thread."""

    def __init__(self, meta, objectives, site: str, detecting: bool):
        self.meta = meta
        self.objectives = objectives
        self.site = site
        self.detecting = detecting
        # The last line recorded for each key of each feed: (op, record).
        self._last: dict[tuple[str, str], tuple[str, dict[str, Any]]] | None = None

    def indicator(self, name: str) -> str:
        return f"horae:{self.site}:{name}"

    def readings(self, now: datetime) -> dict[str, dict[str, Any]]:
        """Every reading as it stands now, by indicator. A value Horae does not
        have is None: absent is said, never left out or defaulted."""
        at = stamp(now)

        def reading(name: str, label: str, value: float | None, unit: str) -> tuple[str, dict[str, Any]]:
            key = self.indicator(name)
            record = {
                "indicator": key,
                "name": label,
                "value": value,
                "unit": unit,
                "at": at,
                "ref": None,
                "site": self.site,
            }
            return key, record

        found = [
            reading(
                "anomalies.open",
                "Open anomalies",
                self.meta.count_anomalies(status="open") if self.detecting else None,
                "count",
            ),
            reading(
                "anomalies.opened_24h",
                "Anomalies opened in the last 24 hours",
                self.meta.count_anomalies(started_since=_iso(now - timedelta(days=1)))
                if self.detecting
                else None,
                "count",
            ),
        ]
        for obj in self.meta.list_objectives():
            if not obj["enabled"]:
                continue
            st = self.objectives.statuses.get(obj["id"], {"status": "unknown"})
            found.append(
                reading(
                    f"objective.{obj['id']}.standing",
                    f"{obj['name']}: standing (0 ok, 1 at risk, 2 breached)",
                    STANDING.get(st.get("status")),
                    "level",
                )
            )
            if obj["kind"] in ("slo", "budget"):
                share = st.get("remaining_share")
                found.append(
                    reading(
                        f"objective.{obj['id']}.remaining_share",
                        f"{obj['name']}: share of its allowance remaining",
                        float(share) if isinstance(share, int | float) else None,
                        "share",
                    )
                )
        return dict(found)

    def publish(self, now: datetime | None = None) -> int:
        """Record a line for each reading whose value changed, and retire each
        that is no longer published. Returns how many lines were recorded."""
        now = now or datetime.now(UTC)
        if self._last is None:
            self._last = {
                (line["feed"], line["key"]): (line["op"], line["record"])
                for line in self.meta.feed_latest(None)
            }
        current = self.readings(now)
        lines = []
        for key, record in current.items():
            held = self._last.get(("readings", key))
            if held is None or held[0] == "retire" or held[1].get("value") != record["value"]:
                lines.append(("readings", key, "upsert", record))
        for (feed, key), (op, record) in self._last.items():
            if feed == "readings" and op == "upsert" and key not in current:
                lines.append(("readings", key, "retire", record))
        if lines:
            self.meta.append_feed_lines(lines, stamp(now))
            for feed, key, op, record in lines:
                self._last[(feed, key)] = (op, record)
        return len(lines)


def _line(row: dict[str, Any]) -> dict[str, Any]:
    record = row["record"]
    return {
        "feed": row["feed"],
        "v": V,
        "cursor": str(row["seq"]),
        "op": row["op"],
        "recorded_at": row["recorded_at"],
        "effective_at": record.get("at") or row["recorded_at"],
        "key": {"indicator": row["key"]} if row["feed"] == "readings" else {"id": row["key"]},
        "record": record,
    }


def snapshot(meta, feed: str, as_of: datetime | None = None) -> list[dict[str, Any]]:
    """Every record of the feed, as it was last recorded (or as it stood at
    `as_of`, in recorded time), retired ones included and marked so, then a
    trailer naming the cursor the snapshot is consistent with."""
    cursor = meta.feed_cursor(stamp(as_of) if as_of else None)
    rows = meta.feed_latest(feed, cursor)
    trailer = {"feed": feed, "v": V, "trailer": True, "cursor": str(cursor), "count": len(rows)}
    return [_line(r) for r in rows] + [trailer]


def changes(meta, feed: str, after: str) -> list[dict[str, Any]]:
    """Every line of the feed after a cursor, in order. Raises ValueError for a
    cursor Horae never gave."""
    if not after.isdigit() or len(after) > 18:
        raise ValueError("a cursor is a number Horae gave")
    return [_line(r) for r in meta.feed_changes(feed, int(after))]


def body(lines: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(x, sort_keys=True) + "\n" for x in lines)
