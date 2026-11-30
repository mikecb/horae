"""Connectors: the clients that link Horae to a system.

A connector says which system it speaks for, which parts it plays, and which
operations it can carry out on which entities. Horae marks a recommendation
as something a client could carry out only if a connector that is still in
touch has said it can.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from horae.operations import OPERATIONS
from horae.store import MetaStore

ONLINE = 900  # seconds since it last registered that a connector counts as in touch
Part = Literal["events", "topology", "changes", "actions"]
PARTS: tuple[str, ...] = ("events", "topology", "changes", "actions")


class Capability(BaseModel):
    operation: str = Field(description="An operation from the contract, such as set_state.")
    entities: list[str] = Field(min_length=1, description="Entity ids or patterns it applies to.")

    @model_validator(mode="after")
    def _check(self) -> Capability:
        if self.operation not in OPERATIONS:
            raise ValueError(f"unknown operation {self.operation!r}")
        return self


class ConnectorIn(BaseModel):
    """What a connector tells Horae about itself. Sent at start and every few
    minutes after, which is also how Horae knows it is still there."""

    system: str = Field(min_length=1, description="The system it speaks for, such as home_assistant.")
    version: str | None = None
    parts: list[Part] = Field(
        default_factory=list, description="What it does: send events, declare topology, …"
    )
    capabilities: list[Capability] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> ConnectorIn:
        if self.capabilities and "actions" not in self.parts:
            raise ValueError("a connector that lists capabilities must include the actions part")
        return self


class Connectors:
    def __init__(self, meta: MetaStore):
        self.meta = meta

    def register(self, name: str, spec: dict[str, Any], now: datetime) -> dict[str, Any]:
        self.meta.upsert_connector(name, spec, now.isoformat())
        return self.get(name, now)

    def get(self, name: str, now: datetime) -> dict[str, Any] | None:
        return next((c for c in self.list(now) if c["name"] == name), None)

    def list(self, now: datetime) -> list[dict[str, Any]]:
        cutoff = (now - timedelta(seconds=ONLINE)).isoformat()
        return [{**c, "online": c["last_seen"] >= cutoff} for c in self.meta.list_connectors()]

    def capable(self, operation: str, entity: str, now: datetime) -> list[str]:
        """Names of the connectors in touch that can do this to this entity."""
        return [c["name"] for c in self.list(now) if c["online"] and _can(c, operation, entity)]

    def registered(self, name: str, operation: str, entity: str) -> bool:
        """Whether this connector has said it can do this, in touch or not."""
        return any(c["name"] == name and _can(c, operation, entity) for c in self.meta.list_connectors())


def _can(connector: dict[str, Any], operation: str, entity: str) -> bool:
    return any(
        cap["operation"] == operation and any(fnmatchcase(entity, p) for p in cap["entities"])
        for cap in connector["capabilities"]
    )
