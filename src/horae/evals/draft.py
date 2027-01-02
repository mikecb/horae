"""Drafting a case from a role a person corrected (AGENTS-CONVENTION 8, rule
5; `docs/evals.md`). The drafting itself is the family's kit, `casedraft.py`,
copied whole from Pallas; this is what Horae knows that the kit does not.

In Horae a person decides one thing the LLM proposes: what a series is. When
a person asserts a behaviour other than the one the LLM proposed, that is an
amended proposal, and a `placing` case can be drawn from it. What `causes`
and `suggestion` propose is decided by the tests, not by a person, so nothing
is drafted for them.

A draft is a file under `HORAE_EVAL_DRAFTS`. A confirmed one is a file under
`HORAE_EVAL_CASES`, which `evals.load` reads beside the cases that come with
Horae. A person starts each draft, through the API like any other client;
nothing in Horae queues or schedules one, and the core never calls a model
for it.
"""

from __future__ import annotations

import os
import tomllib
from importlib import resources
from pathlib import Path
from typing import Any

from horae import agentwork, llm
from horae.evals import casedraft

DRAFTS = "HORAE_EVAL_DRAFTS"
CASES = "HORAE_EVAL_CASES"
ROLE = "placing"
# The drafter answers through the same providers as every other call, which
# take a schema: the case is the one string in it.
SCHEMA = {
    "type": "object",
    "properties": {"toml": {"type": "string", "description": "The case, as TOML."}},
    "required": ["toml"],
    "additionalProperties": False,
}


def folder(variable: str) -> Path | None:
    value = os.environ.get(variable)
    return Path(value) if value else None


def kept(variable: str, role: str | None = None) -> list[tuple[Path, dict[str, Any]]]:
    """The cases or drafts kept on this machine, as files that parse."""
    root = folder(variable)
    if root is None or not root.is_dir():
        return []
    out = []
    for f in sorted(root.glob(f"{role or '*'}/*.toml")):
        try:
            out.append((f, tomllib.loads(f.read_text())))
        except tomllib.TOMLDecodeError:
            continue
    return out


def corrected(roles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Of a site's roles (`GET /v1/roles?basis=asserted`), those where a
    person put a behaviour in place of the one the LLM proposed."""
    return [
        r
        for r in roles
        if r.get("basis") == "asserted" and r.get("proposed") and r["proposed"] != r["behaviour"]
    ]


def decision(role: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": agentwork.series_id(role["series"]),
        "role": ROLE,
        "change": "role",
        "state": "amended",
        "what": {"proposed": role["proposed"], "why": role.get("proposed_why")},
        "amended_to": role["behaviour"],
        "untrusted_reason": role.get("note"),
    }


def waiting(roles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Corrected roles with no case or draft drawn from them yet. A series is
    named by its digest, as in the `agent-work` feed."""
    have = [c for _, c in kept(CASES) + kept(DRAFTS)]
    brief = [{k: d[k] for k in ("id", "role", "change", "state")} for d in map(decision, corrected(roles))]
    return casedraft.undrawn(brief, have)


def job(role: dict[str, Any]) -> dict[str, Any]:
    """The signal as the placing role is given it."""
    signal = {
        "series": role["series"],
        "unit": role.get("unit"),
        "kind": role.get("entity_kind"),
        "history": role.get("shape"),
    }
    return {"signals": [{k: v for k, v in signal.items() if v is not None}]}


def examples(role: str = ROLE) -> list[str]:
    found = resources.files(__package__).joinpath("scenarios", role)
    return [f.read_text() for f in sorted(found.iterdir(), key=lambda f: f.name) if f.name.endswith(".toml")]


def fits(text: str) -> list[str]:
    """Horae's own reading of a draft: the role can be asked it, and an
    answer can be scored against it."""
    from horae import evals

    case = tomllib.loads(text) | {"name": "draft"}
    if not case.get("expect"):
        return ["the case does not say what it expects"]
    try:
        evals.prompt(case)
        evals.score(case, {"signals": [], "hypotheses": []})
    except Exception as exc:  # noqa: BLE001 - whatever stops it being asked is the answer
        return [f"the case cannot be asked or scored: {exc!r}"]
    return []


def asker(provider: Any):
    """`ask` for the kit, through one of Horae's providers."""

    def ask(system: str, prompt: str) -> str:
        try:
            answer, _ = llm.ask(provider, system, prompt, SCHEMA)
        except llm.LLMError as exc:
            raise casedraft.DraftFailed(str(exc)) from exc
        return str(answer.get("toml") or "")

    return ask


def draft(role: dict[str, Any], ask) -> Path:
    """Draft one case and keep it as a file for a person to read."""
    root = folder(DRAFTS)
    if root is None:
        raise casedraft.DraftFailed(f"set {DRAFTS} to the folder drafts are kept in")
    if role not in corrected([role]):
        raise casedraft.DraftFailed("a case is drafted from a role a person corrected")
    d = decision(role)
    text = casedraft.draft(ask, ROLE, d, job(role), examples(), fits)
    out = root / ROLE / f"{d['id']}.toml"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    return out


def confirm(path: Path, held_out: bool = False) -> Path:
    """A person has read a draft: it becomes one of this machine's cases."""
    root = folder(CASES)
    if root is None:
        raise casedraft.DraftFailed(f"set {CASES} to the folder confirmed cases are kept in")
    text = casedraft.confirm(path.read_text(), held_out)
    out = root / tomllib.loads(text)["role"] / path.name
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    path.unlink()
    return out
