"""What Horae's built-in LLM did, as the family's agent convention asks
(AGENTS-CONVENTION.md in mikecb/pallas; `docs/feeds.md`).

Horae runs no agents of its own: its LLM is given no tools, and is asked three
things. Each is a role here, and each call is a job:

- `placing`: what a batch of unplaced series are (`place.py`);
- `causes`: what may explain an anomaly (`propose.py`);
- `suggestion`: a person's idea written down as hypotheses.

What comes of a call is a change. A hypothesis is a proposal the tests
decide: open while it is tested, accepted when supported, rejected when
refuted, expired when stale. A role the LLM proposed is applied when Horae
placed the series on it, open while the history does not allow it, and
accepted or rejected when a pack, the history or a person placed the series
instead.

The feed carries identifiers, times and counts and no free text. A series is
named by a digest of its id, since an id can hold a device's or a person's
name. Everything here is one site's: it reads that site's store and nothing
else.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any

from horae.llm import USAGE

FEED = "agent-work"
ROLES = ("placing", "causes", "suggestion")
EARLIER = 5  # how many earlier decisions a role is shown
_HYPOTHESIS = {"supported": "accepted", "refuted": "rejected", "stale": "expired"}


def prompt_digest(system: str) -> str:
    """A digest of what a role is told: its instructions and the names of its
    tools, of which it has none (AGENTS-CONVENTION 2)."""
    return "sha256:" + hashlib.sha256((system + "\n\x00").encode()).hexdigest()


def run(
    role: str,
    state: str,
    backend: str | None,
    model: str | None,
    system: str,
    started: datetime,
    ended: datetime,
    told: dict[str, Any] | None = None,
    subject: str | None = None,
) -> dict[str, Any]:
    """One call, as the store keeps it. What the provider did not report is None."""
    told = told or {}
    usage = told.get("usage")
    return {
        "role": role,
        "state": state,
        "backend": backend or None,
        "model": told.get("model") or model or None,
        "prompt": prompt_digest(system),
        "started_at": started.isoformat(),
        "ended_at": ended.isoformat(),
        "usage": {k: usage.get(k) for k in USAGE} if isinstance(usage, dict) else None,
        "cost_usd": told.get("cost_usd"),
        "subject": subject,
    }


def series_id(series: str) -> str:
    return "role_" + hashlib.sha256(series.encode()).hexdigest()[:16]


def key(record: dict[str, Any]) -> str:
    return f"{record['kind']}:{record['id']}"


def _job(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "job",
        "id": f"run_{row['id']}",
        "role": row["role"],
        "state": row["state"],
        "backend": row["backend"],
        "model": row["model"],
        "prompt": row["prompt"],
        "queued_at": None,  # a call is made at once; nothing waits
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "usage": row["usage"],
        "cost_usd": row["cost_usd"],
    }


def _change(ident: str, role: str, job: str | None, change: str, opened: str | None) -> dict[str, Any]:
    return {
        "kind": "change",
        "id": ident,
        "role": role,
        "job": job,
        "change": change,
        "tier": "proposal",
        "state": "open",
        "opened_at": opened,
        "decided_at": None,
        "decided_by": None,
        "undone": None,
    }


def _placed(role: dict[str, Any], held: dict[str, Any] | None) -> dict[str, Any]:
    """Where a proposed role stands. Horae keeps no history of a role, so that
    it was once placed on the LLM's word is known from the line last published."""
    agrees = role["behaviour"] == role["proposed"]
    by = "person" if role["basis"] == "asserted" else "service"
    if role["basis"] == "proposed":
        return {"tier": "auto", "state": "applied", "decided_by": "service", "undone": False}
    if held is not None and held["tier"] == "auto":
        # Placed on the proposal, then placed by something that outranks it.
        return {"tier": "auto", "state": "applied", "decided_by": by, "undone": not agrees}
    if role["behaviour"] == "unplaced":
        return {}
    return {"state": "accepted" if agrees else "rejected", "decided_by": by}


def records(meta, held: dict[str, dict[str, Any]], now: str) -> dict[str, dict[str, Any]]:
    """Every record as it stands, by key. `held` is what was last published:
    a change keeps the time it was first seen decided, since the store keeps
    only how a hypothesis or a role stands now."""
    out: dict[str, dict[str, Any]] = {}
    made_by: dict[tuple[str, Any], tuple[str, str]] = {}
    for row in meta.list_llm_runs():
        job = _job(row)
        out[key(job)] = job
        kind = "role" if row["role"] == "placing" else "hypothesis"
        for thing in row["made"]:
            made_by[(kind, thing)] = (job["id"], row["role"])

    found = []
    for h in meta.hypotheses_from(("llm", "user")):
        job_id, role = made_by.get(("hypothesis", h["id"]), (None, "causes"))
        if h["source"] != "llm" and job_id is None:
            continue  # a person's own hypothesis, not one the LLM wrote down
        record = _change(f"hyp_{h['id']}", role, job_id, "hypothesis", h["registered_at"])
        state = _HYPOTHESIS.get(h["status"])
        if state:
            record |= {"state": state, "decided_by": "service"}
        found.append(record)
    for r in meta.proposed_roles():
        job_id, _ = made_by.get(("role", r["series"]), (None, "placing"))
        record = _change(series_id(r["series"]), "placing", job_id, "role", r["asked_at"])
        record |= _placed(r, held.get(key(record)))
        found.append(record)

    for record in found:
        before = held.get(key(record))
        if record["state"] != "open":
            record["decided_at"] = now
            stands = ("state", "decided_by", "undone", "tier")
            if before and before.get("decided_at") and all(before.get(k) == record[k] for k in stands):
                record["decided_at"] = before["decided_at"]
        out[key(record)] = record
    return out


def lines(meta, last: dict[tuple[str, str], tuple[str, dict[str, Any]]], now: str) -> list[tuple]:
    """A line for each record that is new or changed since the last were
    recorded. Nothing is retired: a job or a change is a fact that stays."""
    held = {k: record for (feed, k), (op, record) in last.items() if feed == FEED and op == "upsert"}
    return [
        (FEED, k, "upsert", record) for k, record in records(meta, held, now).items() if held.get(k) != record
    ]


def earlier_decisions(meta, role: str) -> list[dict[str, Any]]:
    """The last few decisions on what this role proposed, newest first, as the
    role is shown them before it proposes again (AGENTS-CONVENTION 4). They are
    the ones the feed has published, with the words put back from the store.

    For `placing` they are proposals a pack, the history or a person judged;
    for `causes` and `suggestion`, hypotheses the tests supported or refuted."""
    decided = []
    for line in meta.feed_latest(FEED):
        r = line["record"]
        if r.get("kind") != "change" or r.get("role") != role or not r.get("decided_at"):
            continue
        state = "rejected" if r.get("undone") else r["state"]
        if state in ("accepted", "rejected") and not (r["tier"] == "auto" and not r.get("undone")):
            decided.append((r, state))
    decided.sort(key=lambda d: d[0]["decided_at"], reverse=True)
    out: list[dict[str, Any]] = []
    roles: dict[str, dict[str, Any]] | None = None
    known: dict[int, dict[str, Any]] | None = None
    for r, state in decided:
        if len(out) == EARLIER:
            break
        # Words a person or the model wrote travel under an untrusted_ name.
        words: dict[str, Any] = {"untrusted_reason": None}
        if r["change"] == "role":
            if roles is None:
                roles = {series_id(x["series"]): x for x in meta.proposed_roles()}
            held = roles.get(r["id"])
            if held is None:
                continue
            what = {"series": held["series"], "proposed": held["proposed"], "placed": held["behaviour"]}
            if held["basis"] == "asserted":
                words["untrusted_reason"] = held["note"]
        else:
            if known is None:
                known = {h["id"]: h for h in meta.hypotheses_from(("llm", "user"))}
            h = known.get(int(r["id"].removeprefix("hyp_")))
            if h is None:
                continue
            what = {"rival_set": h["rival_set_id"], "standing": h["status"]}
            words["untrusted_title"] = h["title"]
        out.append(
            {
                "id": r["id"],
                "change": r["change"],
                "state": state,
                "decided_at": r["decided_at"],
                "decided_by": r["decided_by"],
                "what": what,
            }
            | words
        )
    return out


def shown(decisions: list[dict[str, Any]]) -> str:
    """Earlier decisions as a prompt made of lines carries them: one line of
    JSON, marked as data like everything else the model is given."""
    return (
        "<earlier_decisions>  (how hypotheses you proposed before for this site fared when tested)\n"
        + json.dumps(decisions, ensure_ascii=False)
        + "\n</earlier_decisions>"
    )
