"""Grouping: anomalies that begin together under one part of the structure are
one event, and the question belongs to that part (design.md 4.10, step 4).

Each series sits under the things it rests on: its device, its room, whatever
collects it, the connector that sends it, and the site. When more series under
one of those turn anomalous inside a short window than their own records make
likely, the anomalies are grouped, on the part under which the burst is least
likely to be chance. It is a report. It opens no question and closes none.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from typing import Any

from horae.store import MetaStore

SITE = "site"
WINDOW = 1800  # seconds: anomalies that begin this close together may be one event
MIN_SERIES = 3  # fewer than this is a pair, which chance makes too often to name
# How unlikely a burst must be, were every series acting alone. It is tested at
# every part of the structure and every window, a few thousand times a day.
ALPHA = 1e-6
WHOLE = 0.9  # a part holding this share of the site's series is the site
MAX_DEPTH = 6  # relations followed upward from an entity

# Which end of a relation the other rests on. A predicate in neither set says
# nothing about what depends on what, and is not followed.
UPSTREAM_IS_OBJECT = frozenset(
    {"part_of", "located_in", "provided_by", "connects_to", "runs_on", "depends_on", "member_of"}
)
UPSTREAM_IS_SUBJECT = frozenset({"contains", "feeds", "serves", "owns"})


def poisson_tail(k: int, mean: float) -> float:
    """The chance of ``k`` or more from a Poisson distribution with this mean."""
    if k <= 0:
        return 1.0
    if not mean > 0:
        return 0.0
    # Summed upward from k, where every term is small and none cancels.
    log_term = -mean + k * math.log(mean) - math.lgamma(k + 1)
    total, term, j = 0.0, math.exp(log_term), k
    while term > 0 and (j < mean or term > total * 1e-17):
        total += term
        j += 1
        term *= mean / j
    return min(1.0, total)


def entity_of(series: str) -> str | None:
    kind, _, rest = series.partition(":")
    return rest if kind == "reading" and rest else None


@dataclass
class Structure:
    """What each entity rests on."""

    above: dict[str, frozenset[str]] = field(default_factory=dict)  # entity -> every part over it
    unread: int = 0  # relations whose predicate says nothing of dependence

    @classmethod
    def build(cls, entities: Iterable[dict[str, Any]], relations: Iterable[dict[str, Any]]) -> Structure:
        parents: dict[str, set[str]] = {}
        unread = 0
        for r in relations:
            if r["predicate"] in UPSTREAM_IS_OBJECT:
                parents.setdefault(r["subject"], set()).add(r["object"])
            elif r["predicate"] in UPSTREAM_IS_SUBJECT:
                parents.setdefault(r["object"], set()).add(r["subject"])
            else:
                unread += 1
        above: dict[str, frozenset[str]] = {}
        for e in entities:
            found: set[str] = set()
            frontier = {e["id"]}
            for _ in range(MAX_DEPTH):
                frontier = {p for x in frontier for p in parents.get(x, ())} - found - {e["id"]}
                if not frontier:
                    break
                found |= frontier
            # Whatever sends an entity's readings is something all of them share.
            if e.get("source"):
                found.add(f"source:{e['source']}")
            above[e["id"]] = frozenset(found)
        return cls(above, unread)

    def over(self, series: str) -> frozenset[str]:
        """Every part a series rests on, the site among them."""
        entity = entity_of(series)
        return (self.above.get(entity, frozenset()) if entity else frozenset()) | {SITE}


def find_groups(
    anomalies: list[dict[str, Any]],
    structure: Structure,
    series: Iterable[str],
    *,
    since: datetime,
    until: datetime,
    history_since: datetime,
    zone: tzinfo | None = None,
    window: int = WINDOW,
    alpha: float = ALPHA,
) -> list[dict[str, Any]]:
    """Groups among the anomalies that begin in [since, until).

    ``anomalies`` are those that began in [history_since, until): the record
    each series' own rate is taken from. ``series`` is every series that
    could have had one.
    """
    starts = sorted(
        ((datetime.fromisoformat(a["start_time"]), a) for a in anomalies), key=lambda pair: pair[0]
    )
    starts = [(t, a) for t, a in starts if history_since <= t < until]
    # The record may be shorter than asked for. Taking it from the first
    # anomaly there is can only make a series look busier, and a burst less odd.
    began = max(history_since, starts[0][0]) if starts else history_since
    windows = max((until - began).total_seconds(), 86400.0) / window

    # Each series' chance of beginning an anomaly in one window, from its own
    # record. One is added to every count, so a series with a clean record is
    # unlikely to begin one, not incapable of it.
    count: dict[str, int] = dict.fromkeys(series, 0)
    # Anomalies keep the hours people do: a household waking up is not news
    # every morning. So a series is also held to its record at that hour: the
    # share of other days on which it began one then.
    habit: dict[int, dict[str, set[int]]] = {}  # hour -> series -> the days it began one
    for t, a in starts:
        count[a["series"]] = count.get(a["series"], 0) + 1
        local = t.astimezone(zone)
        habit.setdefault(local.hour, {}).setdefault(a["series"], set()).add(local.toordinal())
    rate = {s: (c + 1) / windows for s, c in count.items()}
    days = max(windows * window / 86400, 2.0)

    over = {s: structure.over(s) for s in rate}
    usual: dict[str, float] = {SITE: 0.0}  # part -> anomalies expected under it in a window
    size: dict[str, int] = {SITE: 0}
    for s, parts in over.items():
        for part in parts:
            usual[part] = usual.get(part, 0.0) + rate[s]
            size[part] = size.get(part, 0) + 1
    # A part that holds nearly every series is the site under another name:
    # the one connector that sends almost everything, above all.
    whole = {p for p, n in size.items() if p != SITE and n >= WHOLE * size[SITE]}
    if whole:
        over = {s: parts - whole for s, parts in over.items()}
        for part in whole:
            del usual[part], size[part]

    def expected_at(t: datetime) -> dict[str, float]:
        """What each part expects in the window opening at ``t``."""
        end = (t + timedelta(seconds=window - 1)).astimezone(zone)
        local = t.astimezone(zone)
        extra: dict[str, float] = {}
        for hour in {local.hour, end.hour}:
            for s, on in habit.get(hour, {}).items():
                share = len(on - {local.toordinal(), end.toordinal()}) / (days - 1)
                extra[s] = max(extra.get(s, 0.0), share - rate[s])
        out = dict(usual)
        for s, more in extra.items():
            if more > 0:
                for part in over[s]:
                    out[part] += more
        return out

    todo = [(t, a) for t, a in starts if t >= since]
    span = timedelta(seconds=window)
    taken: set[int] = set()

    def judge(i: int) -> tuple[float, str, list[tuple[datetime, dict[str, Any]]], int, float] | None:
        """The group, if any, that the window opening at anomaly ``i`` holds."""
        t = todo[i][0]
        inside = []
        for u, a in todo[i:]:
            if u >= t + span:
                break
            if id(a) not in taken:
                inside.append((u, a))
        hit: dict[str, set[str]] = {}  # part -> its series that began an anomaly here
        for _, a in inside:
            for part in over.get(a["series"], ()):
                hit.setdefault(part, set()).add(a["series"])
        expected = expected_at(t)
        everything = hit.get(SITE, set())
        able = [
            p
            for p, found in hit.items()
            if len(found) >= MIN_SERIES and poisson_tail(len(found), expected[p]) < alpha
        ]
        if not able:
            return None
        # The part under which the burst is least likely to be chance. A burst
        # across a room is odd for the room and odder still for one device in
        # it only if the device holds most of it. Between equals, the smaller.
        chance, _, part = min((poisson_tail(len(hit[p]), expected[p]), size[p], p) for p in able)
        members = [(u, a) for u, a in inside if a["series"] in hit[part]]
        return chance, part, members, len(everything - hit[part]), expected[part]

    groups: list[dict[str, Any]] = []
    judged = {j: judge(j) for j in range(len(todo))}
    while True:
        # The least likely burst first, so that it is taken whole and not
        # split by a window that an unrelated anomaly happened to open.
        found = [(j, g) for j, g in judged.items() if g is not None]
        if not found:
            break
        j, (chance, part, members, left, mean) = min(found, key=lambda f: (f[1][0], -len(f[1][2]), f[0]))
        taken.update(id(a) for _, a in members)
        # Only windows that could hold one of its anomalies need judging again.
        first, last = members[0][0], members[-1][0]
        for k in list(judged):
            if id(todo[k][1]) in taken:
                del judged[k]
            elif first - span < todo[k][0] <= last:
                judged[k] = judge(k)
        groups.append(
            {
                "part": part,
                "start_time": members[0][0].isoformat(),
                "end_time": members[-1][0].isoformat(),
                "series": len({a["series"] for _, a in members}),
                "series_under_part": size[part],
                "expected": round(mean, 4),
                "chance": chance,
                "others_at_the_time": left,
                "anomalies": [{"id": a.get("id"), "series": a["series"]} for _, a in members],
            }
        )
    groups.sort(key=lambda g: g["start_time"])
    return groups


class Groups:
    """Reads the stores and reports the groups. It writes nothing."""

    def __init__(self, meta: MetaStore, *, history_days: int = 28, zone: tzinfo | None = None):
        self.meta = meta
        self.history_days = history_days
        self.zone = zone

    def report(self, since: datetime, until: datetime) -> dict[str, Any]:
        history_since = until - timedelta(days=self.history_days)
        anomalies = [
            a
            for a in self.meta.list_anomalies(
                origin="live", since=history_since.isoformat(), until=until.isoformat(), limit=200_000
            )
            if a["series"]
        ]
        entities = self.meta.list_entities(limit=1_000_000)
        relations = self.meta.list_relations(limit=1_000_000)
        structure = Structure.build(entities, relations)
        known = {r["series"] for r in self.meta.list_roles(limit=1_000_000)}
        groups = find_groups(
            anomalies,
            structure,
            known | {a["series"] for a in anomalies},
            since=since,
            until=until,
            history_since=history_since,
            zone=self.zone,
        )
        names = {e["id"]: e for e in entities}
        for g in groups:
            part = names.get(g["part"])
            g["part_kind"] = (
                "site"
                if g["part"] == SITE
                else "source"
                if g["part"].startswith("source:")
                else (part or {}).get("kind")
            )
            g["part_name"] = (part or {}).get("name")
        began = [a for a in anomalies if since <= datetime.fromisoformat(a["start_time"]) < until]
        grouped = sum(len(g["anomalies"]) for g in groups)
        return {
            "since": since,
            "until": until,
            "anomalies": len(began),
            "grouped": grouped,
            "groups": groups,
            # What a person would face: one question a group, one for each anomaly left.
            "questions_if_grouped": len(began) - grouped + len(groups),
            "relations_not_read": structure.unread,
        }
