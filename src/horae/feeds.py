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

import fnmatch
import json
from datetime import UTC, datetime, timedelta
from typing import Any

from horae import agentwork

FEEDS = ("readings", "anomalies", "agent-work")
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

    def __init__(
        self,
        meta,
        objectives,
        site: str,
        detecting: bool,
        system: str = "",
        *,
        systems: str = "",
        events=None,
        lookback: int = 7200,
    ):
        self.meta = meta
        self.objectives = objectives
        self.site = site
        self.detecting = detecting
        self.system = system or None
        self.rules = system_rules(systems)
        self.events = events
        self.lookback = lookback
        # The last line recorded for each key of each feed: (op, record).
        self._last: dict[tuple[str, str], tuple[str, dict[str, Any]]] | None = None

    def indicator(self, name: str) -> str:
        return f"horae:{self.site}:{name}"

    def readings(self, now: datetime) -> dict[str, dict[str, Any]]:
        """Every reading as it stands now, by indicator. A value Horae does not
        have is None: absent is said, never left out or defaulted."""
        at = stamp(now)

        def reading(
            name: str, label: str, value: float | None, unit: str, counts: dict[str, Any] | None = None
        ) -> tuple[str, dict[str, Any]]:
            key = self.indicator(name)
            record = {
                "indicator": key,
                "name": label,
                "value": value,
                "unit": unit,
                "at": at,
                "ref": None,
                "site": self.site,
                # The anomalies a reading counts, by the fields of the
                # `anomalies` feed, so a reader that also reads them weighs
                # each once; null for a reading that counts no records.
                "counts": counts,
            }
            return key, record

        def counts(system: str | None, *, status: list[str] | None, within: int | None) -> dict[str, Any]:
            return {
                "feed": "anomalies",
                "status": status,
                "started_within_hours": within,
                "site": self.site,
                "system": system,
            }

        since = _iso(now - timedelta(days=1))

        found = [
            reading(
                "anomalies.open",
                "Open anomalies",
                self.meta.count_anomalies(status="open") if self.detecting else None,
                "count",
                counts(None, status=["open"], within=None),
            ),
            reading(
                "anomalies.opened_24h",
                "Anomalies opened in the last 24 hours",
                self.meta.count_anomalies(started_since=since) if self.detecting else None,
                "count",
                counts(None, status=None, within=24),
            ),
        ]
        found += self._system_readings(reading, counts, since)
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

    def _system_readings(self, reading, counts, since: str) -> list[tuple[str, dict[str, Any]]]:
        """Open anomalies and anomalies opened in the last day for each Nomos
        system the site can attach an entity to: every system its rules name,
        every one an anomaly's entity belongs to, and every one already
        published, so a count that falls to none says 0 rather than vanishing.
        An anomaly on no system is counted only for the site."""
        open_by, recent_by = {}, {}
        if self.detecting:
            open_by = self.meta.count_anomalies_by_entity(status="open")
            recent_by = self.meta.count_anomalies_by_entity(started_since=since)
        owner = {e: self.system_of(self.meta.get_entity(e)) for e in set(open_by) | set(recent_by)}
        systems = {s for _, _, s in self.rules} | {s for s in owner.values() if s}
        prefix = self.indicator("system.")
        for (feed, key), (op, _) in (self._last or {}).items():
            if feed == "readings" and op == "upsert" and key.startswith(prefix):
                systems.add(key[len(prefix) :].rsplit(".anomalies.", 1)[0])
        out = []
        for system in sorted(systems):
            n_open = sum(n for e, n in open_by.items() if owner[e] == system)
            n_recent = sum(n for e, n in recent_by.items() if owner[e] == system)
            out.append(
                reading(
                    f"system.{system}.anomalies.open",
                    f"Open anomalies on {system}",
                    n_open if self.detecting else None,
                    "count",
                    counts(system, status=["open"], within=None),
                )
            )
            out.append(
                reading(
                    f"system.{system}.anomalies.opened_24h",
                    f"Anomalies opened on {system} in the last 24 hours",
                    n_recent if self.detecting else None,
                    "count",
                    counts(system, status=None, within=24),
                )
            )
        return out

    def system_of(self, entity: dict[str, Any] | None) -> str | None:
        """The Nomos system an entity belongs to: its own `nomos_system`
        attribute, else the first of the site's `nomos_systems` rules that
        matches it, else None (not known; never the site's default)."""
        if entity is None:
            return None
        own = (entity.get("attributes") or {}).get("nomos_system")
        if isinstance(own, str) and own:
            return own
        for field, pattern, system in self.rules:
            if _matches(entity, field, pattern):
                return system
        return None

    def nomos_events(self, row: dict[str, Any]) -> list[str] | None:
        """The Nomos inventory changes this anomaly may follow: the
        `nomos_event` ids of change events the Nomos connector sent for the
        same entity, from `lookback` before the anomaly began to its peak.
        A reader that also reads Nomos's `inventory-changes` sees by them
        that the two are one event. None when Horae has no events to look in."""
        if self.events is None or not row.get("entity"):
            return None
        start = parse_time(row["start_time"])
        found = self.events.query(
            source="nomos",
            kind="change",
            entity=row["entity"],
            since=start - timedelta(seconds=self.lookback),
            until=max(parse_time(row["peak_time"]), start) + timedelta(seconds=1),
            limit=50,
        )
        ids = {(e.get("attributes") or {}).get("nomos_event") for e in found}
        return sorted(i for i in ids if isinstance(i, str) and i)

    def anomaly(self, row: dict[str, Any]) -> dict[str, Any]:
        """An anomaly as the feed carries it: what it was seen on, and the
        system and host a sibling can attach it to."""
        entity = self.meta.get_entity(row["entity"]) if row.get("entity") else None
        attributes = (entity or {}).get("attributes") or {}
        mac = attributes.get("mac")
        return {
            "id": f"horae:{self.site}:anomaly:{row['id']}",
            "anomaly": row["id"],
            "site": self.site,
            "system": self.system_of(entity),
            "site_system": self.system,
            "entity": row.get("entity"),
            "entity_kind": (entity or {}).get("kind"),
            "entity_name": (entity or {}).get("name"),
            "mac": mac.lower() if isinstance(mac, str) and mac else None,
            "nomos_events": self.nomos_events(row),
            "series": row["series"],
            "status": row["status"],
            "direction": row["direction"],
            "peak_score": row["peak_score"],
            "peak_time": row["peak_time"],
            "peak_observed": row.get("peak_observed"),
            "peak_expected": row.get("peak_expected"),
            "start_time": row["start_time"],
            "end_time": row["end_time"] if row["status"] == "closed" else None,
            "model": row["model"],
        }

    def _anomaly_lines(self) -> list[tuple[str, str, str, dict[str, Any]]]:
        """A line for each live anomaly that opened, and a retiring line for
        each that closed, since the last were recorded."""
        if not self.detecting:
            return []  # with detection off, nothing opens or closes
        lines = []
        open_now = {}
        for row in self.meta.list_anomalies(status="open", origin="live", limit=100_000):
            open_now[f"horae:{self.site}:anomaly:{row['id']}"] = row
        for key, row in sorted(open_now.items(), key=lambda kv: kv[1]["id"]):
            held = self._last.get(("anomalies", key))
            if held is None or held[0] == "retire":
                lines.append(("anomalies", key, "upsert", self.anomaly(row)))
        for (feed, key), (op, record) in list(self._last.items()):
            if feed != "anomalies" or op != "upsert" or key in open_now:
                continue
            row = self.meta.get_anomaly(record["anomaly"])
            ended = self.anomaly(row) if row else record | {"status": "closed"}
            lines.append(("anomalies", key, "retire", ended))
        return lines

    def publish(self, now: datetime | None = None) -> int:
        """Record a line for each reading whose value (or what it counts) changed, and retire each
        that is no longer published; and a line for each anomaly that opened
        or closed. Returns how many lines were recorded."""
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
            if (
                held is None
                or held[0] == "retire"
                or held[1].get("value") != record["value"]
                or held[1].get("counts") != record["counts"]
            ):
                lines.append(("readings", key, "upsert", record))
        for (feed, key), (op, record) in self._last.items():
            if feed == "readings" and op == "upsert" and key not in current:
                lines.append(("readings", key, "retire", record))
        lines += self._anomaly_lines()
        lines += agentwork.lines(self.meta, self._last, stamp(now))
        if lines:
            self.meta.append_feed_lines(lines, stamp(now))
            for feed, key, op, record in lines:
                self._last[(feed, key)] = (op, record)
        return len(lines)


RULE_FIELDS = ("entity", "source", "kind", "area")


def system_rules(text: str) -> list[tuple[str, str, str]]:
    """`match=sys_...;match=sys_...` as (field, pattern, system), in order.
    Raises ValueError for a rule it cannot read, so a typing mistake stops
    the site starting rather than leaving anomalies unattached."""
    out = []
    for part in filter(None, (p.strip() for p in text.split(";"))):
        match, sep, system = part.rpartition("=")
        field, colon, pattern = match.partition(":")
        system = system.strip()
        if not sep or not colon or field.strip() not in RULE_FIELDS or not pattern.strip():
            raise ValueError(f"nomos_systems: {part!r} is not entity|source|kind|area:PATTERN=sys_...")
        if not system.startswith("sys_"):
            raise ValueError(f"nomos_systems: {system!r} is not a Nomos system id (sys_...)")
        out.append((field.strip(), pattern.strip(), system))
    return out


def _matches(entity: dict[str, Any], field: str, pattern: str) -> bool:
    if field == "entity":
        return fnmatch.fnmatchcase(entity.get("id") or "", pattern)
    if field == "area":
        area = (entity.get("attributes") or {}).get("area")
        return isinstance(area, str) and area.casefold() == pattern.casefold()
    return fnmatch.fnmatchcase(str(entity.get(field) or ""), pattern)


def _key(row: dict[str, Any]) -> dict[str, Any]:
    if row["feed"] == "readings":
        return {"indicator": row["key"]}
    if row["feed"] == agentwork.FEED:
        kind, _, ident = row["key"].partition(":")
        return {"kind": kind, "id": ident}
    return {"id": row["key"]}


def _line(row: dict[str, Any]) -> dict[str, Any]:
    record = row["record"]
    effective = record.get("at")
    if row["feed"] == agentwork.FEED:
        effective = next(
            (record[k] for k in ("decided_at", "ended_at", "started_at", "opened_at") if record.get(k)), None
        )
    if row["feed"] == "anomalies":
        effective = record.get("end_time") if row["op"] == "retire" else record.get("start_time")
    return {
        "feed": row["feed"],
        "v": V,
        "cursor": str(row["seq"]),
        "op": row["op"],
        "recorded_at": row["recorded_at"],
        "effective_at": effective or row["recorded_at"],
        "key": _key(row),
        "record": record,
    }


def snapshot(meta, feed: str, as_of: datetime | None = None) -> list[dict[str, Any]]:
    """Every record of the feed, as it was last recorded (or as it stood at
    `as_of`, in recorded time), retired ones included and marked so, then a
    trailer naming the cursor the snapshot is consistent with."""
    cursor = meta.feed_cursor(stamp(as_of) if as_of else None)
    rows = meta.feed_latest(feed, cursor)
    trailer = {"feed": feed, "v": V, "trailer": True, "cursor": str(cursor), "count": len(rows)}
    return [_line(r) for r in rows] + [trailer | {"more": False}]


def changes(meta, feed: str, after: str) -> list[dict[str, Any]]:
    """Every line of the feed after a cursor, in order. Raises ValueError for a
    cursor Horae never gave."""
    if not after.isdigit() or len(after) > 18:
        raise ValueError("a cursor is a number Horae gave")
    return [_line(r) for r in meta.feed_changes(feed, int(after))]


LIMIT = 10_000  # the most lines in one page of changes (FEED-CONVENTION v0.3)


def page(meta, feed: str, after: str, limit: int = LIMIT) -> list[dict[str, Any]]:
    """One page of changes after a cursor, then a trailer naming the last
    cursor covered and whether there is more. Each cursor is one line, so a
    page never splits a change. Raises ValueError for a bad cursor or limit."""
    if not 1 <= limit <= LIMIT:
        raise ValueError("limit is from 1 to 10000")
    if not after.isdigit() or len(after) > 18:
        raise ValueError("a cursor is a number Horae gave")
    lines = [_line(r) for r in meta.feed_changes(feed, int(after), limit + 1)]
    more = len(lines) > limit
    lines = lines[:limit]
    cursor = lines[-1]["cursor"] if lines else str(int(after))
    trailer = {"feed": feed, "v": V, "trailer": True, "cursor": cursor, "count": len(lines)}
    return [*lines, trailer | {"more": more}]


def body(lines: list[dict[str, Any]]) -> str:
    return "".join(json.dumps(x, sort_keys=True) + "\n" for x in lines)
