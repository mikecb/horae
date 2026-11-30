"""Domain packs: what can be done to a system, declared up front.

Horae never invents an action. A test or remedy can only be recommended if a
pack declares a lever that matches the hypothesis's condition.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any


@dataclass
class Lever:
    pack: str
    id: str
    match: dict[str, Any]
    how: str
    effort: int  # 1 (trivial) to 5 (a project)
    risk: str
    one_sided: bool = False  # the condition can be undone but not re-applied
    remedy: dict[str, str] = field(default_factory=dict)  # by condition state, or "*"
    # Whether a client may be asked to set it, and if so the two states it
    # moves between. Anything not actuated can only be done by hand.
    actuated: bool = False
    operation: str = "set_state"  # the operation a client is asked for
    states: list[str] = field(default_factory=list)
    blast_radius: str = ""  # what an action on this lever can affect
    max_per_day: int = 2  # approved plans per entity in any 24 hours
    # Conditions that must hold before acting. Each is a signal (with {entity}
    # standing for the lever's entity), the value it must have, and why.
    preconditions: list[dict[str, Any]] = field(default_factory=list)

    def other_state(self, state: Any) -> str | None:
        """The state this lever moves to from ``state``, if it has exactly two."""
        if len(self.states) != 2 or state not in self.states:
            return None
        return self.states[1 - self.states.index(state)]

    def fits(self, condition: dict[str, Any], entity_kind: str | None = None, by_kind: bool = False) -> bool:
        """Whether this lever sets the condition. An entity matches by its kind,
        as its connector declared it, or failing that by the shape of its id.
        With ``by_kind``, only a match on the declared kind counts."""
        if condition.get("kind") != self.match.get("kind"):
            return False
        patterns, kinds = self.match.get("entity"), self.match.get("entity_kind")
        if kinds and (entity_kind or "").lower() in kinds:
            return True
        if by_kind:
            return False
        if patterns is None and kinds is None:
            return True
        entity = condition.get("entity") or ""
        return any(fnmatchcase(entity, p) for p in patterns or [])

    def remedy_for(self, condition: dict[str, Any]) -> str | None:
        state = condition.get("state")
        if isinstance(state, str) and state in self.remedy:
            return self.remedy[state]
        return self.remedy.get("*")


def read(extra_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """The packs as written, by name: the built-in ones, then any in
    ``extra_dir``. A later pack with the same name replaces an earlier one."""
    packs: dict[str, dict[str, Any]] = {}
    paths = sorted(Path(__file__).parent.glob("*.json"))
    if extra_dir and extra_dir.is_dir():
        paths += sorted(extra_dir.glob("*.json"))
    for path in paths:
        pack = json.loads(path.read_text())
        packs[pack["name"]] = pack
    return packs


def kinds(extra_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """The kinds of entity each domain knows, which a connector maps its own onto."""
    return {name: pack.get("kinds", {}) for name, pack in read(extra_dir).items()}


def load(extra_dir: Path | None = None) -> list[Lever]:
    """The levers of every pack."""
    levers: list[Lever] = []
    for pack in read(extra_dir).values():
        for raw in pack.get("levers", []):
            levers.append(
                Lever(
                    pack=pack["name"],
                    id=raw["id"],
                    match=raw["match"],
                    how=raw["how"],
                    effort=int(raw["effort"]),
                    risk=raw["risk"],
                    one_sided=bool(raw.get("one_sided", False)),
                    remedy=raw.get("remedy", {}),
                    actuated=bool(raw.get("actuated", False)),
                    operation=raw.get("operation", "set_state"),
                    states=list(raw.get("states", [])),
                    blast_radius=raw.get("blast_radius", ""),
                    max_per_day=int(raw.get("max_per_day", 2)),
                    preconditions=list(raw.get("preconditions", [])),
                )
            )
    return levers
