"""Conformance kit for the family's feed convention (FEED-CONVENTION.md).

Kept in mikecb/pallas beside the convention, and copied into each repository
that publishes or reads a feed. It uses only Python's standard library and
imports nothing from any of the four services, so a copy runs anywhere.
When the convention changes, change this file with it and copy it again;
`CONVENTION` says which version it checks.

A publisher checks itself with `check_publisher`, handing it a function that
makes a GET against its own app (a test client is enough):

    problems = feedcheck.check_publisher(get, "catalog")
    assert problems == []

A reader checks itself against `FakePublisher`, which serves recorded lines
the way the convention says, including paging, and records what was asked:

    pub = feedcheck.FakePublisher("catalog")
    ... point the reader at pub.get and run it ...
    assert pub.problems_with_reader() == []

The publisher must be quiet while it is checked: nothing written between the
snapshot and the changes the check reads.
"""

from __future__ import annotations

import json
import urllib.parse
from collections.abc import Callable
from datetime import UTC, datetime

CONVENTION = "0.3"
LIMIT = 10_000
LINE_FIELDS = ("feed", "v", "cursor", "op", "recorded_at", "effective_at", "key", "record")
TRAILER_FIELDS = ("feed", "v", "trailer", "cursor", "count", "more")

# get(path, query) -> (status, body text). `path` is
# /feeds/v1/{feed}/snapshot or /feeds/v1/{feed}/changes.
Get = Callable[[str, dict[str, str]], tuple[int, str]]


# --- lines -----------------------------------------------------------------------------


def parse(text: str) -> list[dict]:
    """JSON Lines as objects. Raises ValueError on a line that is not one."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError(f"line {n} is not an object")
        out.append(item)
    return out


def _stamp(value) -> bool:
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def check_response(
    lines: list[dict],
    feed: str,
    kind: str,
    after: str | None = None,
    limit: int | None = None,
) -> list[str]:
    """What is wrong with one response (`kind` is "snapshot" or "changes")
    under the convention's line, trailer and paging rules."""
    problems: list[str] = []
    if not lines or not lines[-1].get("trailer"):
        return [f"{kind}: the last line is not a trailer"]
    *body, trailer = lines
    for field in TRAILER_FIELDS:
        if field not in trailer:
            problems.append(f"{kind}: the trailer has no {field}")
    if trailer.get("feed") != feed:
        problems.append(f"{kind}: the trailer names feed {trailer.get('feed')!r}")
    if trailer.get("count") != len(body):
        problems.append(f"{kind}: the trailer counts {trailer.get('count')}, not {len(body)}")
    if not isinstance(trailer.get("cursor"), str):
        problems.append(f"{kind}: the trailer's cursor is not a string")
    if kind == "snapshot" and trailer.get("more") is not False:
        problems.append("snapshot: more is not false; a snapshot is never paged")
    if kind == "changes" and not isinstance(trailer.get("more"), bool):
        problems.append("changes: more is not true or false")
    for n, line in enumerate(body, 1):
        where = f"{kind} line {n}"
        if line.get("trailer"):
            problems.append(f"{where}: a trailer before the last line")
            continue
        for field in LINE_FIELDS:
            if field not in line:
                problems.append(f"{where}: no {field} (absent is said, rule 6)")
        if line.get("feed") != feed:
            problems.append(f"{where}: feed {line.get('feed')!r}")
        if not isinstance(line.get("v"), int):
            problems.append(f"{where}: v is not a whole number")
        if not isinstance(line.get("cursor"), str):
            problems.append(f"{where}: cursor is not a string")
        if line.get("op") not in ("upsert", "retire"):
            problems.append(f"{where}: op {line.get('op')!r} is not upsert or retire")
        if kind == "snapshot" and line.get("op") == "retire" and not line.get("record"):
            problems.append(f"{where}: a retired record without its last record")
        if not isinstance(line.get("key"), dict) or not line.get("key"):
            problems.append(f"{where}: key is not an object")
        if not isinstance(line.get("record"), dict):
            problems.append(f"{where}: record is not an object")
        if not _stamp(line.get("recorded_at")) or line.get("recorded_at") is None:
            problems.append(f"{where}: recorded_at is not a time")
        if not _stamp(line.get("effective_at")):
            problems.append(f"{where}: effective_at is not a time or null")
    if kind == "changes":
        # The trailer's cursor is the last position covered: the last line's,
        # or a later one where nothing between belongs to this feed. With no
        # lines it is `after`, unless the publisher skipped ahead.
        if not body and trailer.get("more"):
            problems.append("changes: more is true on an empty page")
        # Past the limit only to finish the lines of one cursor.
        over = limit is not None and len(body) > limit
        if over and len({x.get("cursor") for x in body[limit - 1 :]}) > 1:
            problems.append(f"changes: {len(body)} lines for a limit of {limit}")
    return problems


# --- a publisher -----------------------------------------------------------------------


def _key(line: dict) -> str:
    return json.dumps(line.get("key"), sort_keys=True)


def _read(get: Get, path: str, query: dict[str, str]) -> tuple[int, list[dict] | None]:
    status, text = get(path, query)
    if status != 200:
        return status, None
    return status, parse(text)


def follow(get: Get, feed: str, after: str, limit: int) -> tuple[list[list[dict]], list[str]]:
    """Every page of changes after a cursor, and what was wrong with them."""
    path = f"/feeds/v1/{feed}/changes"
    pages: list[list[dict]] = []
    problems: list[str] = []
    for _ in range(100_000):
        status, lines = _read(get, path, {"after": after, "limit": str(limit)})
        if lines is None:
            return pages, problems + [f"changes after {after}: status {status}"]
        problems += check_response(lines, feed, "changes", after, limit)
        pages.append(lines)
        trailer = lines[-1]
        if not trailer.get("more") or trailer.get("cursor") == after:
            return pages, problems
        after = trailer["cursor"]
    return pages, problems + ["changes: more than 100,000 pages"]


def check_publisher(
    get: Get,
    feed: str,
    *,
    anonymous: Get | None = None,
    limit: int = 2,
    replays_from_zero: bool = True,
) -> list[str]:
    """What is wrong with one feed of a publisher, under the convention.
    `get` carries a reader's grant to this feed; `anonymous`, if given,
    carries none. `limit` is small so that paging is exercised.
    `replays_from_zero` says that the changes after `0` are the whole
    history, so that they rebuild the snapshot (Nomos and Pallas keep it in
    full); a publisher that thins its log passes False."""
    snap_path = f"/feeds/v1/{feed}/snapshot"
    changes_path = f"/feeds/v1/{feed}/changes"
    problems: list[str] = []

    status, snap = _read(get, snap_path, {})
    if snap is None:
        return [f"snapshot: status {status}"]
    problems += check_response(snap, feed, "snapshot")
    if problems:
        return problems
    *records, trailer = snap
    cursor = trailer["cursor"]
    keys = [_key(x) for x in records]
    if len(keys) != len(set(keys)):
        problems.append("snapshot: a key appears more than once")

    # Rule 4: as of a date.
    today = datetime.now(UTC).date().isoformat()
    status, dated = _read(get, snap_path, {"as_of": today})
    if dated is None:
        problems.append(f"snapshot as_of={today}: status {status}")
    else:
        problems += check_response(dated, feed, "snapshot")

    # Rule 3: nothing after the snapshot's cursor while the publisher is quiet.
    status, after = _read(get, changes_path, {"after": cursor})
    if after is None:
        problems.append(f"changes after the snapshot's cursor: status {status}")
    else:
        problems += check_response(after, feed, "changes", cursor)
        if len(after) != 1:
            problems.append("changes after the snapshot's cursor: lines on a quiet publisher")

    # Paging, and rule 2: the same request gives the same lines.
    pages, found = follow(get, feed, "0", limit)
    problems += found
    again, _ = follow(get, feed, "0", limit)
    if again != pages:
        problems.append("changes after 0: asking again gave different lines (rule 2)")
    seen: dict[str, int] = {}
    for n, page in enumerate(pages):
        for line in page[:-1]:
            if seen.setdefault(line["cursor"], n) != n:
                problems.append(f"changes: cursor {line['cursor']} split across two pages")
    status, tail = _read(get, changes_path, {"after": pages[-1][-1]["cursor"]} if pages else {})
    if pages and (tail is None or len(tail) != 1):
        problems.append("changes after the last page's cursor: not an empty page")

    # Complete: the changes from 0 rebuild the snapshot (rule 7: retired,
    # not deleted, so a retired key is either absent or marked).
    if replays_from_zero and not found:
        held: dict[str, dict] = {}
        for page in pages:
            for line in page[:-1]:
                held[_key(line)] = line
        for line in records:
            last = held.get(_key(line))
            if last is None:
                problems.append(f"snapshot: {_key(line)} is not in the changes after 0")
            elif last["record"] != line["record"] or last["op"] != line["op"]:
                problems.append(f"snapshot: {_key(line)} differs from its last change")
        for k, line in held.items():
            if line["op"] == "upsert" and k not in set(keys):
                problems.append(f"changes: {k} is current but not in the snapshot")

    # Errors.
    for query, what in (
        ({}, "changes with no after"),
        ({"after": "not a cursor"}, "changes after a cursor it never gave"),
        ({"after": "0", "limit": "0"}, "changes with limit 0"),
        ({"after": "0", "no_such_parameter": "1"}, "changes with an unknown parameter"),
    ):
        status, _ = get(changes_path, query)
        if status != 400:
            problems.append(f"{what}: status {status}, not 400")
    status, _ = get(snap_path, {"no_such_parameter": "1"})
    if status != 400:
        problems.append(f"snapshot with an unknown parameter: status {status}, not 400")
    status, _ = get("/feeds/v1/no-such-feed/snapshot", {})
    if status not in (403, 404):
        problems.append(f"an unknown feed: status {status}, not 404")
    if anonymous is not None:
        status, _ = anonymous(snap_path, {})
        if status != 401:
            problems.append(f"snapshot with no token: status {status}, not 401")
    return problems


# --- a reader --------------------------------------------------------------------------


def _line(feed: str, cursor: int, key: str, op: str = "upsert", **record) -> dict:
    at = f"2026-12-01T09:{cursor // 60:02d}:{cursor % 60:02d}Z"
    return {
        "feed": feed,
        "v": 1,
        "cursor": str(cursor),
        "op": op,
        "recorded_at": at,
        "effective_at": at,
        "key": {"id": key},
        "record": {"id": key, **record},
    }


class FakePublisher:
    """A publisher of recorded lines, for testing a reader. Its history is
    a snapshot at cursor 3 (keys a, b, c), then five changes: b changed, d
    added, a retired, c changed, e added. It serves changes `page_size` at a
    time, so a reader that does not follow `more` misses some. `cut_short`
    leaves the trailer off the next response, which a reader must refuse.

    `get(path, query)` answers as a publisher would; `url_get(url)` takes a
    whole URL. `asked` records each request."""

    def __init__(self, feed: str = "things", page_size: int = 2):
        self.feed = feed
        self.page_size = page_size
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.cut_short = False
        self.last_more: bool | None = None  # what the last changes page said
        f = feed
        self.snapshot_lines = [
            _line(f, 1, "a", value=1),
            _line(f, 2, "b", value=1),
            _line(f, 3, "c", value=1),
        ]
        self.change_lines = [
            *self.snapshot_lines,
            _line(f, 4, "b", value=2),
            _line(f, 5, "d", value=1),
            _line(f, 6, "a", "retire", value=1),
            _line(f, 7, "c", value=2),
            _line(f, 8, "e", value=1),
        ]

    def expected(self) -> dict[str, dict]:
        """What a reader holds once it has read everything: each current
        key's record (a is retired)."""
        return {
            "b": {"id": "b", "value": 2},
            "c": {"id": "c", "value": 2},
            "d": {"id": "d", "value": 1},
            "e": {"id": "e", "value": 1},
        }

    def _trailer(self, cursor: str, count: int, more: bool) -> dict:
        return {
            "feed": self.feed,
            "v": 1,
            "trailer": True,
            "cursor": cursor,
            "count": count,
            "more": more,
        }

    def get(self, path: str, query: dict[str, str]) -> tuple[int, str]:
        self.asked.append((path, dict(query)))
        base = f"/feeds/v1/{self.feed}/"
        if not path.startswith(base):
            return 404, ""
        if path == base + "snapshot":
            if set(query) - {"as_of"}:
                return 400, "unknown parameter\n"
            lines = [*self.snapshot_lines, self._trailer("3", 3, False)]
        elif path == base + "changes":
            if set(query) - {"after", "limit"} or "after" not in query:
                return 400, "after: required\n"
            after = query["after"]
            cursors = ["0", *(x["cursor"] for x in self.change_lines)]
            if after not in cursors:
                return 400, "after: a cursor this feed gave\n"
            try:
                limit = min(int(query.get("limit", LIMIT)), self.page_size)
            except ValueError:
                return 400, "limit: a whole number\n"
            if limit < 1:
                return 400, "limit: at least 1\n"
            rest = self.change_lines[cursors.index(after) :]
            page = rest[:limit]
            last = page[-1]["cursor"] if page else after
            lines = [*page, self._trailer(last, len(page), len(rest) > len(page))]
            self.last_more = len(rest) > len(page)
        else:
            return 404, ""
        if self.cut_short:
            self.cut_short = False
            lines = lines[:-1]
        return 200, "".join(json.dumps(x) + "\n" for x in lines)

    def url_get(self, url: str) -> tuple[int, str]:
        parts = urllib.parse.urlsplit(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        return self.get(parts.path, query)

    def problems_with_reader(self) -> list[str]:
        """What a reader did wrong in what it asked, once it has read to the
        end: it must take the snapshot first, follow changes from the
        snapshot's cursor, and keep asking while `more` was true."""
        problems = []
        paths = [p.rsplit("/", 1)[-1] for p, _ in self.asked]
        if not paths:
            return ["the reader asked for nothing"]
        if "changes" not in paths:
            problems.append("the reader never asked for changes")
        afters = [q.get("after") for p, q in self.asked if p.endswith("/changes")]
        if paths[0] == "snapshot" and afters and afters[0] != "3":
            problems.append(f"after the snapshot the reader asked after {afters[0]}, not 3")
        if self.last_more:
            problems.append("the reader stopped while the last page said more")
        for p, q in self.asked:
            extra = set(q) - ({"as_of"} if p.endswith("/snapshot") else {"after", "limit"})
            if extra:
                problems.append(f"the reader sent {sorted(extra)}, which the convention lacks")
        return problems
