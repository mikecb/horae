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

    def fits(self, condition: dict[str, Any]) -> bool:
        if condition.get("kind") != self.match.get("kind"):
            return False
        patterns = self.match.get("entity")
        if patterns is None:
            return True
        entity = condition.get("entity") or ""
        return any(fnmatchcase(entity, p) for p in patterns)

    def remedy_for(self, condition: dict[str, Any]) -> str | None:
        state = condition.get("state")
        if isinstance(state, str) and state in self.remedy:
            return self.remedy[state]
        return self.remedy.get("*")


def load(extra_dir: Path | None = None) -> list[Lever]:
    """Load the built-in packs, then any in ``extra_dir``. A later pack with
    the same name replaces an earlier one."""
    packs: dict[str, dict[str, Any]] = {}
    paths = sorted(Path(__file__).parent.glob("*.json"))
    if extra_dir and extra_dir.is_dir():
        paths += sorted(extra_dir.glob("*.json"))
    for path in paths:
        pack = json.loads(path.read_text())
        packs[pack["name"]] = pack
    levers: list[Lever] = []
    for pack in packs.values():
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
                )
            )
    return levers
