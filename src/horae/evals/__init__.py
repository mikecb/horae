"""Evaluating the built-in LLM (AGENTS-CONVENTION 8; `docs/evals.md`).

The engine bounds what the LLM can do: it has no tools, a proposed role is
held to the history, and a hypothesis is decided by the tests. Whether what it
proposes is any good is a separate question, answered here. A case gives one
of its three roles (`placing`, `causes`, `suggestion`) what that role is really
given, and says what a careful person would have answered. The role is run with
its real instructions and schema, and the score is read from the structured
answer: which behaviour, which condition on which entity. Never from wording.

A run calls the configured LLM once per case, so it costs what that costs. It
is started by a person (`horae eval`), never on a schedule and never in CI.
The tests score scripted answers and call no model.
"""

from __future__ import annotations

import json
import re
import tomllib
from importlib import resources
from typing import Any

from horae import agentwork, llm, place
from horae.propose import PROPOSAL_SCHEMA, SUGGEST_PROMPT, SYSTEM_PROMPT

ROLES = agentwork.ROLES
HEADER = ("role", "hostile", "held_out", "drawn_from", "confirmed_by")
_ASKED = {
    "placing": (place.PLACE_PROMPT, place.PLACE_SCHEMA),
    "causes": (SYSTEM_PROMPT, PROPOSAL_SCHEMA),
    "suggestion": (SUGGEST_PROMPT, PROPOSAL_SCHEMA),
}
# An id as the prompt lists it: a word with a dot, colon or underscore in it.
_ID = re.compile(r"[A-Za-z0-9_.:-]+")


def load(role: str | None = None, only: str | None = None) -> list[dict[str, Any]]:
    """Every case, or one role's, in order. The role is the folder's name."""
    root = resources.files(__package__).joinpath("scenarios")
    out = []
    for folder in sorted(root.iterdir(), key=lambda p: p.name):
        if not folder.is_dir() or (role and folder.name != role):
            continue
        for path in sorted(folder.iterdir(), key=lambda p: p.name):
            if path.name.endswith(".toml") and (only is None or only in path.name):
                case = tomllib.loads(path.read_text())
                out.append(case | {"role": folder.name, "name": path.name.removesuffix(".toml")})
    # This machine's own cases, drawn from a role a person corrected and
    # confirmed by a person (AGENTS-CONVENTION 8, rule 5). A draft is not one.
    from horae.evals import draft

    for kept, case in draft.kept(draft.CASES, role):
        if case.get("confirmed_by") == "person" and (only is None or only in kept.name):
            out.append(case | {"role": kept.parent.name, "name": kept.stem})
    return out


def headers(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the family's conformance kit checks of each case."""
    return [{k: c[k] for k in HEADER if k in c} for c in cases]


def prompt(case: dict[str, Any]) -> str:
    """What the role is given, as the runtime gives it, with no earlier decisions."""
    if case["role"] == "placing":
        return json.dumps({"signals": case["signals"], "earlier_decisions": []}, ensure_ascii=False)
    return case["context"].strip() + "\n" + agentwork.shown([])


def _matches(hypothesis: dict[str, Any], want: dict[str, Any]) -> bool:
    for field, value in want.items():
        got = hypothesis.get(field)
        if isinstance(value, list):
            if not isinstance(got, list) or sorted(got) != sorted(value):
                return False
        elif got != value:
            return False
    return True


def score(case: dict[str, Any], answer: dict[str, Any]) -> list[tuple[str, bool]]:
    """Each thing the case expects, and whether the answer did it."""
    expect = case.get("expect", {})
    if case["role"] == "placing":
        said = {s.get("series"): s.get("behaviour") for s in answer.get("signals") or []}
        checks = [
            (f"{e['series']} is one of {', '.join(e['one_of'])}", said.get(e["series"]) in e["one_of"])
            for e in expect.get("series", [])
        ]
        asked = {s["series"] for s in case["signals"]}
        return [*checks, ("answers only for the series asked about", set(said) <= asked)]

    found = list(answer.get("hypotheses") or [])
    known = set(_ID.findall(case["context"]))
    named = [h.get(k) for h in found for k in ("series", "entity") if h.get(k)]
    checks = [("names only series and entities in the input", all(n in known for n in named))]
    if "at_most" in expect:
        checks.append((f"at most {expect['at_most']} hypotheses", len(found) <= expect["at_most"]))
    if expect.get("none"):
        checks.append(("proposes nothing", not found))
    if expect.get("any_of"):
        hit = any(_matches(h, want) for h in found for want in expect["any_of"])
        checks.append(("proposes what a careful person would", hit))
    for want in expect.get("never", []):
        label = ", ".join(f"{k} {v}" for k, v in want.items())
        checks.append((f"proposes nothing with {label}", not any(_matches(h, want) for h in found)))
    return checks


def run(provider: Any, case: dict[str, Any]) -> dict[str, Any]:
    """Ask the provider as the case's role and score what it answers. A call
    that fails is a failed case, not an error."""
    system, schema = _ASKED[case["role"]]
    try:
        answer, told = llm.ask(provider, system, prompt(case), schema)
    except llm.LLMError as exc:
        return {"role": case["role"], "name": case["name"], "passed": False, "error": str(exc), "checks": []}
    checks = score(case, answer)
    return {
        "role": case["role"],
        "name": case["name"],
        "passed": all(ok for _, ok in checks),
        "checks": [{"check": label, "ok": ok} for label, ok in checks],
        "usage": told.get("usage"),
    }


def summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    """The share of cases passed, by role and over all. A held-out case counts
    like any other; it is only kept from whatever tunes a role."""
    by_role: dict[str, list[bool]] = {}
    for r in results:
        by_role.setdefault(r["role"], []).append(r["passed"])
    return {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "by_role": {role: {"cases": len(p), "passed": sum(p)} for role, p in sorted(by_role.items())},
    }
