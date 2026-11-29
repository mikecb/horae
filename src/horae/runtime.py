"""Owns the stores and background tasks for one running Horae core."""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any, Callable, TypeVar

from horae.config import Settings
from horae.ingest.syslog import SyslogServer
from horae.models import EventIn, IngestResult
from horae.normalize import Templater
from horae.pipeline import Pipeline
from horae.store import EventStore, MetaStore

log = logging.getLogger(__name__)
T = TypeVar("T")


class Runtime:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.events = EventStore(
            settings.data_dir / "events.duckdb",
            memory_limit=settings.duckdb_memory_limit,
            threads=settings.duckdb_threads,
        )
        self.meta = MetaStore(settings.data_dir / "meta.sqlite")
        self.templater = Templater(self.meta)
        self.pipeline = Pipeline(self.events, self.meta, self.templater)
        # All writes go through one thread: the template miner is not
        # thread-safe and DuckDB wants a single writer.
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="horae-writer")
        self.syslog: SyslogServer | None = None
        self._retention: asyncio.Task | None = None

    async def write(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._writer, partial(fn, *args, **kwargs))

    async def ingest(self, batch: list[EventIn], **kwargs: Any) -> IngestResult:
        return await self.write(self.pipeline.ingest, batch, **kwargs)

    async def start(self) -> None:
        s = self.settings
        if s.syslog_udp_port or s.syslog_tcp_port:
            self.syslog = SyslogServer(
                partial(self.ingest, dedupe=False), s.syslog_host, s.syslog_udp_port, s.syslog_tcp_port
            )
            await self.syslog.start()
        if s.retention_days > 0:
            self._retention = asyncio.create_task(self._retention_loop())

    async def stop(self) -> None:
        if self._retention:
            self._retention.cancel()
        if self.syslog:
            await self.syslog.stop()
        await self.write(self.templater.flush)
        self._writer.shutdown(wait=True)
        self.events.close()
        self.meta.close()

    async def _retention_loop(self) -> None:
        while True:
            cutoff = datetime.now(timezone.utc) - timedelta(days=self.settings.retention_days)
            try:
                removed = await self.write(self.events.purge_before, cutoff)
                if removed:
                    log.info("retention removed %d events older than %s", removed, cutoff.date())
            except Exception:
                log.exception("retention pass failed")
            await asyncio.sleep(3600)
