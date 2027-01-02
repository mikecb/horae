"""Conformance kit for the family's agent convention (AGENTS-CONVENTION.md).

Kept in mikecb/pallas beside the convention, and copied into each repository
that runs agents, with `feedcheck.py`. It uses only Python's standard
library and imports nothing from any of the services. When the convention
changes, change this file with it and copy it again; `CONVENTION` says which
version it checks.

A service checks its `agent-work` feed by handing `check_feed` the same
`get` it hands `feedcheck.check_publisher`:

    assert agentcheck.check_feed(get) == []

and what a role reads first by handing `check_earlier_decisions` the job
view (or the task) as the role is given it:

    assert agentcheck.check_earlier_decisions(view) == []

and its evaluation cases by handing `check_evals` its roles and the header
of every case:

    assert agentcheck.check_evals(roles, cases) == []
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime

try:  # beside feedcheck, as a package or as two loose files
    from . import feedcheck
except ImportError:  # pragma: no cover
    import feedcheck  # type: ignore[no-redef]

CONVENTION = "0.2"
FEED = "agent-work"

JOB_STATES = {"queued", "running", "completed", "failed"}
TIERS = {"auto", "proposal", "draft"}
CHANGE_STATES = {"applied", "open", "accepted", "amended", "rejected", "withdrawn", "expired"}
DECIDED = {"accepted", "amended", "rejected"}
DECIDERS = {"person", "service", "agent"}
USAGE = (
    "requests",
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
JOB_FIELDS = (
    "kind",
    "id",
    "role",
    "state",
    "backend",
    "model",
    "prompt",
    "queued_at",
    "started_at",
    "ended_at",
    "usage",
    "cost_usd",
)
CHANGE_FIELDS = (
    "kind",
    "id",
    "role",
    "job",
    "change",
    "tier",
    "state",
    "opened_at",
    "decided_at",
    "decided_by",
    "undone",
)
# An identifier or a word from a fixed list: no spaces, no sentence. This is
# what keeps a reason, a name or a summary out of the feed (section 3).
_WORD = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/|+=-]{0,199}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
EARLIER_MOST = 10

Get = Callable[[str, dict[str, str]], tuple[int, str]]


def _stamp(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _word(value) -> bool:
    return isinstance(value, str) and bool(_WORD.match(value))


def _free_text(value, path: str) -> list[str]:
    """Every string anywhere in a value that is not a word, a time or a
    digest."""
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _free_text(v, f"{path}.{k}")]
    if isinstance(value, list):
        return [p for n, v in enumerate(value) for p in _free_text(v, f"{path}[{n}]")]
    if isinstance(value, str) and not (_word(value) or _stamp(value)):
        return [f"{path}: free text is not published in this feed"]
    return []


def _count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def check_record(record: dict) -> list[str]:
    """What is wrong with one record of the `agent-work` feed."""
    kind, ident = record.get("kind"), record.get("id")
    if not _word(kind):
        return ["a record has no kind"]
    where = f"{kind} {ident}"
    if not _word(ident):
        return [f"{where}: no id"]
    if kind not in ("job", "change"):
        return _free_text(record, where)  # a kind this kit does not know yet
    problems = [
        f"{where}: {field} is left out (a value not held is null)"
        for field in (JOB_FIELDS if kind == "job" else CHANGE_FIELDS)
        if field not in record
    ]
    if problems:
        return problems
    problems += _free_text(record, where)

    def word(field: str, optional: bool = True) -> None:
        value = record[field]
        if value is None and optional:
            return
        if not _word(value):
            problems.append(f"{where}: {field} is not an identifier")

    def stamp(field: str) -> None:
        if record[field] is not None and not _stamp(record[field]):
            problems.append(f"{where}: {field} is not a time")

    word("role", optional=False)
    if kind == "job":
        if record["state"] not in JOB_STATES:
            problems.append(f"{where}: state is none of {sorted(JOB_STATES)}")
        word("backend")
        word("model")
        if record["prompt"] is not None and not _DIGEST.match(str(record["prompt"])):
            problems.append(f"{where}: prompt is not sha256: and a digest")
        for field in ("queued_at", "started_at", "ended_at"):
            stamp(field)
        usage = record["usage"]
        if usage is not None and (
            not isinstance(usage, dict)
            or any(k not in usage or not (usage[k] is None or _count(usage[k])) for k in USAGE)
        ):
            problems.append(f"{where}: usage is not the five counts, each a number or null")
        cost = record["cost_usd"]
        if cost is not None and (isinstance(cost, bool) or not isinstance(cost, int | float)):
            problems.append(f"{where}: cost_usd is not a number")
        return problems
    word("job")
    word("change", optional=False)
    if record["tier"] not in TIERS:
        problems.append(f"{where}: tier is none of {sorted(TIERS)}")
    if record["state"] not in CHANGE_STATES:
        problems.append(f"{where}: state is none of {sorted(CHANGE_STATES)}")
    for field in ("opened_at", "decided_at"):
        stamp(field)
    if record["decided_by"] is not None and record["decided_by"] not in DECIDERS:
        problems.append(f"{where}: decided_by is none of {sorted(DECIDERS)}")
    if record["undone"] is not None and not isinstance(record["undone"], bool):
        problems.append(f"{where}: undone is not true, false or null")
    if record["state"] == "open" and record["decided_at"] is not None:
        problems.append(f"{where}: open, yet decided_at is set")
    if record["tier"] == "auto" and record["state"] != "applied":
        problems.append(f"{where}: an auto change is applied, not {record['state']}")
    return problems


def check_feed(get: Get, anonymous: Get | None = None) -> list[str]:
    """What is wrong with a service's `agent-work` feed: the carrier, by the
    feed convention's own kit, then every record in the snapshot and in the
    changes from the start."""
    problems = feedcheck.check_publisher(get, FEED, anonymous=anonymous)
    status, text = get(f"/feeds/v1/{FEED}/snapshot", {})
    if status != 200:
        return [*problems, f"snapshot: status {status}"]
    lines = feedcheck.parse(text)[:-1]
    pages, _ = feedcheck.follow(get, FEED, "0", feedcheck.LIMIT)
    lines += [x for page in pages for x in page[:-1]]
    seen: set[str] = set()
    for line in lines:
        record = line.get("record")
        if not isinstance(record, dict):
            continue
        key = line.get("key")
        if key != {"kind": record.get("kind"), "id": record.get("id")}:
            problems.append(f"{key}: the key is not the record's kind and id")
        for p in check_record(record):
            if p not in seen:
                seen.add(p)
                problems.append(p)
    return problems


def check_earlier_decisions(view: dict) -> list[str]:
    """What is wrong with `earlier_decisions` as a role is given it."""
    if "earlier_decisions" not in view:
        return ["earlier_decisions is left out (nothing decided is an empty list)"]
    earlier = view["earlier_decisions"]
    if not isinstance(earlier, list):
        return ["earlier_decisions is not a list"]
    problems = []
    if len(earlier) > EARLIER_MOST:
        problems.append(f"earlier_decisions holds more than {EARLIER_MOST}")
    last = None
    for n, d in enumerate(earlier):
        where = f"earlier_decisions[{n}]"
        if not isinstance(d, dict):
            problems.append(f"{where}: not an object")
            continue
        for field in ("id", "change", "state", "decided_at", "decided_by", "what"):
            if field not in d:
                problems.append(f"{where}: {field} is left out")
        if d.get("state") not in DECIDED:
            problems.append(f"{where}: state is none of {sorted(DECIDED)}")
        if d.get("decided_by") is not None and d.get("decided_by") not in DECIDERS:
            problems.append(f"{where}: decided_by is none of {sorted(DECIDERS)}")
        # Text anyone typed travels under an untrusted_ name, and only there.
        for k, v in d.items():
            if k.startswith("untrusted_") or k == "what":
                continue
            problems += _free_text(v, f"{where}.{k}")
        problems += _free_text(d.get("what"), f"{where}.what")
        at = d.get("decided_at")
        if at is not None and not _stamp(at):
            problems.append(f"{where}: decided_at is not a time")
        elif at is not None:
            when = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if last is not None and when > last:
                problems.append(f"{where}: not newest first")
            last = when
    return problems


CASES_LEAST = 3


def check_evals(roles: list[str], cases: list[dict]) -> list[str]:
    """What is wrong with a service's evaluation cases (section 8): `roles`
    are the roles it runs, and `cases` the header of every case, each with
    its `role` and, where they apply, `hostile`, `held_out`, `drawn_from`
    and `confirmed_by`. A problem begins with the role's name."""
    problems = []
    by_role: dict[str, list[dict]] = {role: [] for role in roles}
    for case in cases:
        role = case.get("role")
        if role not in by_role:
            problems.append(f"{role}: a case for a role the service does not run")
            continue
        by_role[role].append(case)
        for field in ("hostile", "held_out"):
            if not isinstance(case.get(field, False), bool):
                problems.append(f"{role}: {field} is not true or false")
        drawn = case.get("drawn_from")
        if drawn is not None and not _word(drawn):
            problems.append(f"{role}: drawn_from is not a change's id")
        if drawn is not None and case.get("confirmed_by") != "person":
            problems.append(f"{role}: a case drawn from a change counts once a person confirms it")
    for role, found in by_role.items():
        if len(found) < CASES_LEAST:
            problems.append(f"{role}: {len(found)} cases, fewer than {CASES_LEAST}")
        if not any(c.get("hostile") is True for c in found):
            problems.append(f"{role}: no hostile case")
        held = sum(1 for c in found if c.get("held_out") is True)
        if held < len(found) // 3:
            problems.append(f"{role}: {held} held out of {len(found)}, fewer than a third")
    return problems
