"""Events in the shape Horae takes them."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def _event(source: str, entity: str, time: datetime | str | None, **fields: Any) -> dict[str, Any]:
    when = time or datetime.now(UTC)
    event = {"time": when if isinstance(when, str) else when.isoformat(), "source": source, "entity": entity}
    event.update({k: v for k, v in fields.items() if v is not None})
    return event


def reading(
    entity: str,
    value: float,
    *,
    source: str,
    time: datetime | str | None = None,
    unit: str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A number measured at a moment."""
    return _event(source, entity, time, value=float(value), unit=unit, attributes=attributes)


def state(
    entity: str,
    value: str,
    *,
    source: str,
    time: datetime | str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A named state an entity entered. Send "unavailable" too: a gap is evidence."""
    return _event(source, entity, time, state=str(value), attributes=attributes)


def log(
    entity: str,
    message: str,
    *,
    source: str,
    severity: str | None = None,
    time: datetime | str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A line of text from a system."""
    return _event(source, entity, time, kind="log", message=message, severity=severity, attributes=attributes)


def change(
    entity: str,
    message: str,
    *,
    source: str,
    time: datetime | str | None = None,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Something a person or a system did on purpose: a deploy, an update, a restart."""
    return _event(source, entity, time, kind="change", message=message, attributes=attributes)
