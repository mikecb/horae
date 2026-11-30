"""Operations: the things a connector can be asked to do.

The list is the contract between Horae and every connector. Each operation
says what it needs and how it is undone, because Horae asks for nothing it
could not put back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class OperationError(ValueError):
    """An operation is unknown or badly formed."""


@dataclass(frozen=True)
class Operation:
    name: str
    params: tuple[str, ...]
    summary: str
    # How it is undone. "restore": the same operation with the value it had
    # before. Another operation's name: that operation, on the same target.
    # None: it cannot be undone, so Horae will not plan it.
    undo: str | None
    value: str | None = None  # the parameter "restore" puts back


OPERATIONS: dict[str, Operation] = {
    op.name: op
    for op in (
        Operation("set_state", ("entity", "state"), "Put an entity into a named state.", "restore", "state"),
        Operation("set_value", ("entity", "value"), "Set a number, such as a setpoint.", "restore", "value"),
        Operation("scale", ("entity", "replicas"), "Change how many copies run.", "restore", "replicas"),
        Operation("isolate", ("entity",), "Cut an entity off from the network.", "release"),
        Operation("release", ("entity",), "Reconnect an isolated entity.", "isolate"),
        Operation("revert_change", ("entity", "change"), "Undo a recorded change.", "reapply_change"),
        Operation("reapply_change", ("entity", "change"), "Apply a reverted change again.", "revert_change"),
        Operation("restart", ("entity",), "Restart an entity.", None),
    )
}


def make(name: str, **params: Any) -> dict[str, Any]:
    """Build an operation, checking that it is known and complete."""
    op = OPERATIONS.get(name)
    if op is None:
        raise OperationError(f"unknown operation {name!r}")
    missing = [p for p in op.params if params.get(p) is None]
    extra = [p for p in params if p not in op.params]
    if missing or extra:
        raise OperationError(f"{name} takes exactly {', '.join(op.params)}")
    return {"operation": name, **params}


def undo_of(operation: dict[str, Any], previous: Any = None) -> dict[str, Any] | None:
    """The operation that puts things back, or None if there is none.

    ``previous`` is the value the target had before, needed by operations
    that are undone by restoring it."""
    op = OPERATIONS[operation["operation"]]
    if op.undo is None:
        return None
    if op.undo == "restore":
        if previous is None:
            return None
        return {**operation, op.value: previous}
    other = OPERATIONS[op.undo]
    return {"operation": other.name, **{p: operation[p] for p in other.params}}


def undoable(name: str) -> bool:
    return name in OPERATIONS and OPERATIONS[name].undo is not None
