"""The ingest path: normalize events, mine log templates, store."""

from __future__ import annotations

from datetime import UTC, datetime

from horae.models import EventIn, IngestResult
from horae.normalize import Templater
from horae.store.events import EventRow, EventStore
from horae.store.meta import MetaStore


class Pipeline:
    """Synchronous and single-threaded by design; see Runtime for scheduling."""

    def __init__(self, events: EventStore, meta: MetaStore, templater: Templater):
        self._events = events
        self._meta = meta
        self._templater = templater
        self._known_entities = meta.entity_ids()
        # Former entity ids and the ids they go by now.
        self.aliases = meta.aliases()

    def ingest(
        self,
        batch: list[EventIn],
        *,
        dedupe: bool,
        backfill: bool = False,
        resolution: str | None = None,
    ) -> IngestResult:
        received = datetime.now(UTC)
        rows: list[EventRow] = []
        unseen: dict[str, str] = {}
        for e in batch:
            if e.entity in self.aliases:
                e = e.model_copy(update={"entity": self.aliases[e.entity]})
            template_id = None
            if e.kind == "log" and e.message:
                template_id = self._templater.assign(e.message)
            if e.entity and e.entity not in self._known_entities:
                unseen.setdefault(e.entity, e.source)
            rows.append(
                EventRow(
                    time=e.time,
                    received=received,
                    source=e.source,
                    entity=e.entity,
                    kind=e.kind or "log",
                    value=e.value,
                    state=e.state,
                    unit=e.unit,
                    message=e.message,
                    severity=e.severity,
                    template_id=template_id,
                    attributes=e.attributes,
                    backfill=backfill,
                    resolution=resolution,
                )
            )
        stored = self._events.insert(rows, dedupe=dedupe)
        if unseen:
            # Entities seen in events but never declared get a placeholder, so
            # nothing that reports is missing from the topology.
            self._meta.ensure_entities(unseen.items())
            self._known_entities.update(unseen)
        return IngestResult(accepted=len(batch), stored=stored, duplicates=len(batch) - stored)

    def forget_entity(self, entity_id: str) -> None:
        self._known_entities.discard(entity_id)
